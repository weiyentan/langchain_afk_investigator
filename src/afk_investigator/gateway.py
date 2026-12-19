"""Read-only Gateway client and mapping into contract evidence.

Gateway location and credentials are supplied by runtime configuration only.
The client performs GET requests only, sends the configured bearer token, and
never places credentials, raw response bodies or exception text in results,
errors or logs.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from .budget import RequestBudget, resolve_timeout

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024
GATEWAY_MAX_RESPONSE_BYTES_ENV = "AFK_GATEWAY_MAX_RESPONSE_BYTES"
_RUN_STATUS_VALUES = frozenset(
    ("succeeded", "failed", "running", "pending", "cancelled")
)
_EXECUTION_STATUS_VALUES = frozenset(
    ("succeeded", "failed", "running", "pending", "cancelled", "timed_out")
)
_RFC3339_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)


class ResponseTooLargeError(Exception):
    """Raised when an upstream response exceeds the configured byte limit."""


def normalize_max_response_bytes(
    value: Any, default: int = DEFAULT_MAX_RESPONSE_BYTES
) -> int:
    """Return a positive integer byte limit or the configured default."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value > 0 else default
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            parsed = int(text)
            if parsed > 0:
                return parsed
    return default


def _check_declared_response_size(response: httpx.Response, max_bytes: int) -> None:
    raw = response.headers.get("content-length")
    if raw is None:
        return
    try:
        declared = int(raw.strip())
    except (TypeError, ValueError):
        return
    if declared > max_bytes:
        raise ResponseTooLargeError()


def read_bounded_response_bytes(response: httpx.Response, max_bytes: int) -> bytes:
    """Stream a response body, aborting once the configured limit is exceeded."""
    cap = normalize_max_response_bytes(max_bytes)
    _check_declared_response_size(response, cap)
    chunks: List[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > cap:
            raise ResponseTooLargeError()
        chunks.append(chunk)
    return b"".join(chunks)


async def read_bounded_response_bytes_async(
    response: httpx.Response, max_bytes: int
) -> bytes:
    """Async variant of :func:`read_bounded_response_bytes`."""
    cap = normalize_max_response_bytes(max_bytes)
    _check_declared_response_size(response, cap)
    chunks: List[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > cap:
            raise ResponseTooLargeError()
        chunks.append(chunk)
    return b"".join(chunks)


def utc_now_iso() -> str:
    """Return the current UTC time as an RFC 3339 string."""
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _is_valid_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not _RFC3339_PATTERN.match(value):
        return False
    normalized = value[:-1] + "+00:00" if value[-1] in ("Z", "z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def normalize_base_url(raw_url: Optional[str]) -> Optional[str]:
    """Normalize a configured http(s) base URL or return None when unsafe."""
    if not isinstance(raw_url, str):
        return None
    raw = raw_url.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.query or parsed.fragment:
        return None
    return urlunsplit((scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def _encode_segment(value: str) -> str:
    # Percent-encode path/query delimiters and dots to avoid path traversal or
    # URL dot-segment normalization when identifiers are used in paths.
    return quote(value, safe="").replace(".", "%2E")


def build_run_url(base_url: str, afk_run_id: str) -> str:
    return "{}/api/v1/afk-runs/{}".format(base_url, _encode_segment(afk_run_id))


@dataclass(frozen=True)
class GatewayConfig:
    """Runtime Gateway configuration (normally loaded from the environment)."""

    base_url: str = ""
    token: Optional[str] = field(default=None, repr=False)
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "GatewayConfig":
        env = os.environ if environ is None else environ
        return cls(
            base_url=env.get("AFK_GATEWAY_BASE_URL", ""),
            token=env.get("AFK_GATEWAY_TOKEN"),
            max_response_bytes=normalize_max_response_bytes(
                env.get(GATEWAY_MAX_RESPONSE_BYTES_ENV)
            ),
        )


@dataclass
class GatewayFetchResult:
    """Structured source state plus contract-ready evidence from one lookup."""

    source_state: Dict[str, Any]
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    execution_bindings: List[Dict[str, Any]] = field(default_factory=list)
    uncertainties: List[Dict[str, Any]] = field(default_factory=list)


def _failure(status: str, detail: str) -> GatewayFetchResult:
    return GatewayFetchResult(
        source_state={"source": "gateway", "status": status, "detail": detail}
    )


def _valid_token(token: Any) -> bool:
    # Bearer tokens must be non-empty visible ASCII without control characters.
    return (
        isinstance(token, str)
        and bool(token)
        and all(33 <= ord(ch) <= 126 for ch in token)
    )


def _optional_identifier(value: Any) -> Tuple[bool, Optional[str]]:
    if value is None:
        return True, None
    if isinstance(value, str):
        return True, value if value.strip() else None
    return False, None


def _map_status(
    raw_status: Any, allowed: FrozenSet[str]
) -> Tuple[str, Optional[str], Optional[str]]:
    if raw_status is None or (isinstance(raw_status, str) and not raw_status.strip()):
        return "not_established", None, "missing"
    if isinstance(raw_status, str) and raw_status in allowed:
        return "established", raw_status, None
    return "unknown", None, "unrecognized"


def _safe_now(now: Callable[[], str]) -> str:
    try:
        value = now()
    except Exception:
        value = None
    return value if _is_valid_timestamp(value) else utc_now_iso()


def _observed_at(value: Any, fallback: str) -> str:
    return value if _is_valid_timestamp(value) else fallback


def _map_wire_payload(
    afk_run_id: str,
    base_url: str,
    payload: Any,
    now: Callable[[], str],
) -> GatewayFetchResult:
    if not isinstance(payload, dict):
        return _failure("failed", "Gateway returned an unexpected response shape.")
    run = payload.get("run")
    if not isinstance(run, dict):
        return _failure("failed", "Gateway returned an unexpected response shape.")
    wire_run_id = run.get("afk_run_id")
    if not isinstance(wire_run_id, str) or not wire_run_id.strip():
        return _failure("failed", "Gateway response did not identify the requested AFK run.")
    if wire_run_id != afk_run_id:
        return _failure("failed", "Gateway returned evidence for a different AFK run.")

    executions = payload.get("executions", [])
    if not isinstance(executions, list):
        return _failure("failed", "Gateway returned an unexpected response shape.")
    bindings = payload.get("execution_bindings", [])
    if not isinstance(bindings, list):
        return _failure("failed", "Gateway returned an unexpected response shape.")

    normalized_executions: List[Tuple[str, Dict[str, Any]]] = []
    seen_execution_ids = set()
    for item in executions:
        if not isinstance(item, dict):
            return _failure("failed", "Gateway returned an unexpected response shape.")
        execution_id = item.get("execution_id")
        if not isinstance(execution_id, str) or not execution_id.strip():
            return _failure("failed", "Gateway returned an unexpected response shape.")
        if execution_id in seen_execution_ids:
            return _failure("failed", "Gateway returned duplicate execution identities.")
        if "afk_run_id" in item and item.get("afk_run_id") != afk_run_id:
            return _failure("failed", "Gateway returned evidence for a different AFK run.")
        seen_execution_ids.add(execution_id)
        normalized_executions.append((execution_id, item))

    normalized_bindings: List[Tuple[str, str, Optional[str], Optional[str]]] = []
    seen_binding_ids = set()
    for item in bindings:
        if not isinstance(item, dict):
            return _failure("failed", "Gateway returned an unexpected response shape.")
        binding_id = item.get("binding_id")
        execution_id = item.get("execution_id")
        if not isinstance(binding_id, str) or not binding_id.strip():
            return _failure("failed", "Gateway returned an unexpected response shape.")
        if not isinstance(execution_id, str) or not execution_id.strip():
            return _failure("failed", "Gateway returned an unexpected response shape.")
        if binding_id in seen_binding_ids:
            return _failure("failed", "Gateway returned duplicate binding identities.")
        if "afk_run_id" in item and item.get("afk_run_id") != afk_run_id:
            return _failure("failed", "Gateway returned evidence for a different AFK run.")
        ok_job, job_id = _optional_identifier(item.get("job_id"))
        ok_session, session_id = _optional_identifier(item.get("session_id"))
        if not ok_job or not ok_session:
            return _failure("failed", "Gateway returned an unexpected response shape.")
        seen_binding_ids.add(binding_id)
        normalized_bindings.append((binding_id, execution_id, job_id, session_id))

    fallback_time = _safe_now(now)
    run_link = build_run_url(base_url, afk_run_id)
    evidence: List[Dict[str, Any]] = []
    uncertainties: List[Dict[str, Any]] = []

    run_state, run_value, run_issue = _map_status(run.get("status"), _RUN_STATUS_VALUES)
    evidence.append(
        {
            "evidence_id": "ev-gw-run",
            "source": "gateway",
            "source_link": run_link,
            "identity": {"afk_run_id": afk_run_id, "execution_id": None},
            "observed_at": _observed_at(run.get("observed_at"), fallback_time),
            "fact_kind": "run_status",
            "fact_state": run_state,
            "fact_value": run_value,
        }
    )
    if run_issue == "missing":
        uncertainties.append(
            {
                "topic": "evidence",
                "state": "missing",
                "evidence_ids": ["ev-gw-run"],
                "detail": "Gateway did not report a status for the AFK run.",
            }
        )
    elif run_issue == "unrecognized":
        uncertainties.append(
            {
                "topic": "evidence",
                "state": "unknown",
                "evidence_ids": ["ev-gw-run"],
                "detail": "Gateway reported an unrecognized status for the AFK run.",
            }
        )

    execution_evidence_ids: Dict[str, str] = {}
    for execution_id, execution in normalized_executions:
        evidence_id = "ev-gw-execution-{}".format(execution_id)
        execution_evidence_ids[execution_id] = evidence_id
        state, value, issue = _map_status(
            execution.get("status"), _EXECUTION_STATUS_VALUES
        )
        evidence.append(
            {
                "evidence_id": evidence_id,
                "source": "gateway",
                "source_link": "{}#execution-{}".format(
                    run_link, _encode_segment(execution_id)
                ),
                "identity": {"afk_run_id": afk_run_id, "execution_id": execution_id},
                "observed_at": _observed_at(execution.get("observed_at"), fallback_time),
                "fact_kind": "execution_status",
                "fact_state": state,
                "fact_value": value,
            }
        )
        if issue == "missing":
            uncertainties.append(
                {
                    "topic": "execution_outcome",
                    "state": "missing",
                    "evidence_ids": [evidence_id],
                    "detail": "Gateway did not report a status for an execution.",
                }
            )
        elif issue == "unrecognized":
            uncertainties.append(
                {
                    "topic": "execution_outcome",
                    "state": "unknown",
                    "evidence_ids": [evidence_id],
                    "detail": "Gateway reported an unrecognized execution status.",
                }
            )

    execution_bindings: List[Dict[str, Any]] = []
    for binding_id, execution_id, job_id, session_id in normalized_bindings:
        binding = {
            "binding_id": binding_id,
            "afk_run_id": afk_run_id,
            "execution_id": execution_id,
            "job_id": None,
            "session_id": None,
            "status": "unknown",
            "source": "gateway",
            "source_link": None,
            "evidence_ids": [],
        }
        if execution_id not in execution_evidence_ids:
            execution_bindings.append(binding)
            uncertainties.append(
                {
                    "topic": "execution_binding",
                    "state": "unknown",
                    "evidence_ids": [],
                    "detail": (
                        "Gateway returned a binding for an execution that was not "
                        "identified in the response."
                    ),
                }
            )
        elif job_id is not None or session_id is not None:
            binding.update(
                {
                    "job_id": job_id,
                    "session_id": session_id,
                    "status": "established",
                    "source_link": "{}#binding-{}".format(
                        run_link, _encode_segment(binding_id)
                    ),
                    "evidence_ids": [execution_evidence_ids[execution_id]],
                }
            )
            execution_bindings.append(binding)
        else:
            binding["status"] = "missing"
            execution_bindings.append(binding)
            uncertainties.append(
                {
                    "topic": "execution_binding",
                    "state": "missing",
                    "evidence_ids": [],
                    "detail": (
                        "Gateway recorded an execution binding without a job or session."
                    ),
                }
            )

    return GatewayFetchResult(
        source_state={"source": "gateway", "status": "answered_with_match"},
        evidence=evidence,
        execution_bindings=execution_bindings,
        uncertainties=uncertainties,
    )


class GatewayClient:
    """HTTP client for one read-only Gateway run lookup."""

    def __init__(
        self,
        config: Optional[GatewayConfig] = None,
        *,
        transport: Optional[httpx.BaseTransport] = None,
        now: Optional[Callable[[], str]] = None,
        timeout_seconds: Optional[float] = None,
        max_response_bytes: Optional[int] = None,
    ) -> None:
        self.config = config if config is not None else GatewayConfig.from_env()
        self._transport = transport
        self._now = now if now is not None else utc_now_iso
        self._timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else self.config.timeout_seconds
        )
        self._max_response_bytes = normalize_max_response_bytes(
            max_response_bytes
            if max_response_bytes is not None
            else self.config.max_response_bytes
        )

    def _map_response(
        self, response: httpx.Response, base_url: str, afk_run_id: str
    ) -> GatewayFetchResult:
        status_code = response.status_code
        if status_code == 404:
            return GatewayFetchResult(
                source_state={
                    "source": "gateway",
                    "status": "answered_no_match",
                    "detail": "Gateway reported that the AFK run was not found (HTTP 404).",
                }
            )
        if status_code in (401, 403):
            logger.warning(
                "Gateway rejected authentication or authorization (HTTP %s)",
                status_code,
            )
            detail = (
                "Gateway rejected the configured credentials (HTTP 401)."
                if status_code == 401
                else "Gateway refused the request (HTTP 403)."
            )
            return _failure("failed", detail)
        if status_code != 200:
            logger.warning("Gateway returned non-success HTTP status %s", status_code)
            return _failure("failed", "Gateway returned HTTP {}.".format(status_code))
        try:
            payload = response.json()
        except (ValueError, UnicodeDecodeError):
            return _failure(
                "failed", "Gateway returned a response that was not valid JSON."
            )
        return _map_wire_payload(afk_run_id, base_url, payload, self._now)

    def fetch_run(
        self, afk_run_id: str, *, budget: Optional[RequestBudget] = None
    ) -> GatewayFetchResult:
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            logger.warning(
                "Gateway request skipped: base URL is not configured or invalid"
            )
            return _failure(
                "failed", "Gateway base URL is not configured or invalid."
            )
        if not _valid_token(self.config.token):
            logger.warning("Gateway request skipped: credentials are not configured")
            return _failure("failed", "Gateway credentials are not configured.")

        timeout_seconds = resolve_timeout(self._timeout_seconds, budget)
        if timeout_seconds is None:
            logger.warning("Gateway request skipped: request deadline exceeded")
            return _failure("timed_out", "Gateway request timed out.")

        url = build_run_url(base_url, afk_run_id)
        headers = {
            "Authorization": "Bearer {}".format(self.config.token),
            "Accept": "application/json",
        }
        try:
            with httpx.Client(
                transport=self._transport,
                timeout=httpx.Timeout(float(timeout_seconds)),
                follow_redirects=False,
                trust_env=False,
            ) as http_client:
                with http_client.stream("GET", url, headers=headers) as response:
                    body = (
                        read_bounded_response_bytes(
                            response, self._max_response_bytes
                        )
                        if response.status_code == 200
                        else b""
                    )
                    mapped_response = httpx.Response(
                        response.status_code, content=body
                    )
        except ResponseTooLargeError:
            logger.warning("Gateway response exceeded configured byte limit")
            return _failure(
                "failed", "Gateway response exceeded the configured size limit."
            )
        except httpx.TimeoutException:
            logger.warning("Gateway request timed out")
            return _failure("timed_out", "Gateway request timed out.")
        except httpx.RequestError:
            logger.warning("Gateway request failed before a response was received")
            return _failure("unavailable", "Gateway could not be reached.")
        except Exception:
            logger.warning("Gateway request failed unexpectedly")
            return _failure("failed", "Gateway request failed.")
        return self._map_response(mapped_response, base_url, afk_run_id)

    async def fetch_run_async(
        self, afk_run_id: str, *, budget: Optional[RequestBudget] = None
    ) -> GatewayFetchResult:
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            logger.warning(
                "Gateway request skipped: base URL is not configured or invalid"
            )
            return _failure(
                "failed", "Gateway base URL is not configured or invalid."
            )
        if not _valid_token(self.config.token):
            logger.warning("Gateway request skipped: credentials are not configured")
            return _failure("failed", "Gateway credentials are not configured.")

        timeout_seconds = resolve_timeout(self._timeout_seconds, budget)
        if timeout_seconds is None:
            logger.warning("Gateway request skipped: request deadline exceeded")
            return _failure("timed_out", "Gateway request timed out.")

        url = build_run_url(base_url, afk_run_id)
        headers = {
            "Authorization": "Bearer {}".format(self.config.token),
            "Accept": "application/json",
        }

        async def _send() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(float(timeout_seconds)),
                follow_redirects=False,
                trust_env=False,
            ) as http_client:
                async with http_client.stream(
                    "GET", url, headers=headers
                ) as response:
                    body = (
                        await read_bounded_response_bytes_async(
                            response, self._max_response_bytes
                        )
                        if response.status_code == 200
                        else b""
                    )
                    return httpx.Response(response.status_code, content=body)

        try:
            response = await asyncio.wait_for(_send(), timeout=timeout_seconds)
        except ResponseTooLargeError:
            logger.warning("Gateway response exceeded configured byte limit")
            return _failure(
                "failed", "Gateway response exceeded the configured size limit."
            )
        except asyncio.TimeoutError:
            logger.warning("Gateway request timed out")
            return _failure("timed_out", "Gateway request timed out.")
        except httpx.TimeoutException:
            logger.warning("Gateway request timed out")
            return _failure("timed_out", "Gateway request timed out.")
        except httpx.RequestError:
            logger.warning("Gateway request failed before a response was received")
            return _failure("unavailable", "Gateway could not be reached.")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Gateway request failed unexpectedly")
            return _failure("failed", "Gateway request failed.")
        return self._map_response(response, base_url, afk_run_id)
