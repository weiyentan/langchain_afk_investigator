"""Request admission: bearer-token authentication and rate/concurrency limits.

The guard is enforced by the FastAPI application for ``POST /v1/investigations``
only. ``GET /healthz`` is always exempt. Credentials are compared in constant
time and are never logged or echoed in responses.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import math
import os
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Mapping, Optional

logger = logging.getLogger(__name__)

AUTH_TOKEN_ENV_VAR = "AFK_API_AUTH_TOKEN"
RATE_LIMIT_REQUESTS_ENV_VAR = "AFK_API_RATE_LIMIT_REQUESTS"
RATE_LIMIT_WINDOW_ENV_VAR = "AFK_API_RATE_LIMIT_WINDOW_SECONDS"
MAX_CONCURRENT_REQUESTS_ENV_VAR = "AFK_API_MAX_CONCURRENT_REQUESTS"
QUEUE_TIMEOUT_ENV_VAR = "AFK_API_QUEUE_TIMEOUT_SECONDS"

DEFAULT_RATE_LIMIT_REQUESTS = 60
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60.0
DEFAULT_MAX_CONCURRENT_REQUESTS = 4
DEFAULT_QUEUE_TIMEOUT_SECONDS = 0.0
MAX_RETRY_AFTER_SECONDS = 3600


def _parse_positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return default
    else:
        return default
    return parsed if parsed > 0 else default


def _parse_float(value: Any, default: float) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _parse_positive_float(value: Any, default: float) -> float:
    parsed = _parse_float(value, default)
    if parsed is None or parsed <= 0.0:
        return float(default)
    return parsed


def _parse_non_negative_float(value: Any, default: float) -> float:
    parsed = _parse_float(value, default)
    if parsed is None or parsed < 0.0:
        return float(default)
    return parsed


@dataclass(frozen=True)
class AdmissionConfig:
    """Admission controls for ``POST /v1/investigations``.

    ``auth_token`` is optional for backward compatibility: when unset,
    authentication is disabled (a warning is logged) and deployments are
    expected to set ``AFK_API_AUTH_TOKEN``. ``repr`` never includes the token.
    """

    auth_token: Optional[str] = field(default=None, repr=False)
    rate_limit_requests: int = DEFAULT_RATE_LIMIT_REQUESTS
    rate_limit_window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_SECONDS
    max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS
    queue_timeout_seconds: float = DEFAULT_QUEUE_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        token = self.auth_token
        if isinstance(token, str):
            token = token.strip() or None
        else:
            token = None
        object.__setattr__(self, "auth_token", token)
        object.__setattr__(
            self,
            "rate_limit_requests",
            _parse_positive_int(
                self.rate_limit_requests, DEFAULT_RATE_LIMIT_REQUESTS
            ),
        )
        object.__setattr__(
            self,
            "rate_limit_window_seconds",
            _parse_positive_float(
                self.rate_limit_window_seconds,
                DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
            ),
        )
        object.__setattr__(
            self,
            "max_concurrent_requests",
            _parse_positive_int(
                self.max_concurrent_requests, DEFAULT_MAX_CONCURRENT_REQUESTS
            ),
        )
        object.__setattr__(
            self,
            "queue_timeout_seconds",
            _parse_non_negative_float(
                self.queue_timeout_seconds, DEFAULT_QUEUE_TIMEOUT_SECONDS
            ),
        )

    @property
    def authentication_enabled(self) -> bool:
        return self.auth_token is not None

    @classmethod
    def from_env(
        cls, environ: Optional[Mapping[str, str]] = None
    ) -> "AdmissionConfig":
        env = os.environ if environ is None else environ
        return cls(
            auth_token=env.get(AUTH_TOKEN_ENV_VAR),
            rate_limit_requests=_parse_positive_int(
                env.get(RATE_LIMIT_REQUESTS_ENV_VAR),
                DEFAULT_RATE_LIMIT_REQUESTS,
            ),
            rate_limit_window_seconds=_parse_positive_float(
                env.get(RATE_LIMIT_WINDOW_ENV_VAR),
                DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
            ),
            max_concurrent_requests=_parse_positive_int(
                env.get(MAX_CONCURRENT_REQUESTS_ENV_VAR),
                DEFAULT_MAX_CONCURRENT_REQUESTS,
            ),
            queue_timeout_seconds=_parse_non_negative_float(
                env.get(QUEUE_TIMEOUT_ENV_VAR),
                DEFAULT_QUEUE_TIMEOUT_SECONDS,
            ),
        )


def _extract_bearer_token(header: Optional[str]) -> Optional[str]:
    if not isinstance(header, str):
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


class RequestAdmissionGuard:
    """Constant-time bearer authentication plus in-process admission limits."""

    def __init__(
        self,
        config: AdmissionConfig,
        *,
        monotonic_clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._config = config
        self._clock = monotonic_clock or time.monotonic
        self._window_started_at: Optional[float] = None
        self._window_count = 0
        self._in_flight = 0
        self._waiters: Deque[Any] = deque()
        if not config.authentication_enabled:
            logger.warning(
                "API bearer-token authentication is disabled; set %s to "
                "require authentication on POST /v1/investigations",
                AUTH_TOKEN_ENV_VAR,
            )

    @property
    def config(self) -> AdmissionConfig:
        return self._config

    def authenticate(self, authorization_header: Optional[str]) -> bool:
        expected = self._config.auth_token
        if expected is None:
            return True
        provided = _extract_bearer_token(authorization_header)
        if provided is None:
            return False
        return hmac.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        )

    def check_rate_limit(self) -> Optional[int]:
        """Record one authorized request; return Retry-After seconds if denied."""
        now = float(self._clock())
        window = self._config.rate_limit_window_seconds
        if (
            self._window_started_at is None
            or now < self._window_started_at
            or now - self._window_started_at >= window
        ):
            self._window_started_at = now
            self._window_count = 0
        if self._window_count >= self._config.rate_limit_requests:
            elapsed = now - self._window_started_at
            return _clamp_retry_after(int(math.ceil(window - elapsed)))
        self._window_count += 1
        return None

    def concurrency_retry_after(self) -> int:
        return _clamp_retry_after(
            int(math.ceil(self._config.queue_timeout_seconds))
        )

    async def acquire(self) -> bool:
        if self._in_flight < self._config.max_concurrent_requests:
            self._in_flight += 1
            return True
        timeout = self._config.queue_timeout_seconds
        if timeout <= 0.0:
            return False
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await asyncio.wait_for(waiter, timeout=timeout)
            return True
        except asyncio.TimeoutError:
            self._discard_waiter(waiter)
            return False
        except asyncio.CancelledError:
            if not self._discard_waiter(waiter):
                self.release()
            raise

    def release(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return
        if self._in_flight > 0:
            self._in_flight -= 1

    def _discard_waiter(self, waiter: Any) -> bool:
        try:
            self._waiters.remove(waiter)
            return True
        except ValueError:
            return False


def _clamp_retry_after(value: int) -> int:
    return max(1, min(MAX_RETRY_AFTER_SECONDS, int(value)))
