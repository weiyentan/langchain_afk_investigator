"""Shared monotonic request budget for one read-only investigation.

One :class:`RequestBudget` is created when a request is accepted and reused by
every source lookup and any later optional step (for example explanation).
Starting a new source or step never resets the deadline.
"""
from __future__ import annotations

import math
import os
import time
from typing import Callable, Mapping, Optional

DEFAULT_DEADLINE_SECONDS = 60.0
DEADLINE_ENV_VAR = "AFK_INVESTIGATION_DEADLINE_SECONDS"
DEFAULT_GRAPH_DEADLINE_SECONDS = 180.0
GRAPH_DEADLINE_ENV_VAR = "AFK_GRAPH_DEADLINE_SECONDS"


def normalize_deadline_seconds(
    value: object, default: float = DEFAULT_DEADLINE_SECONDS
) -> float:
    """Return a positive finite deadline in seconds or the configured default."""
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(parsed) or parsed <= 0.0:
        return float(default)
    return parsed


def deadline_seconds_from_env(
    environ: Optional[Mapping[str, str]] = None,
    default: float = DEFAULT_DEADLINE_SECONDS,
) -> float:
    """Read ``AFK_INVESTIGATION_DEADLINE_SECONDS`` with safe fallback."""
    env = os.environ if environ is None else environ
    raw = env.get(DEADLINE_ENV_VAR)
    if raw is None:
        return normalize_deadline_seconds(default, default=default)
    return normalize_deadline_seconds(raw, default=default)


def graph_deadline_seconds_from_env(
    environ: Optional[Mapping[str, str]] = None,
    default: float = DEFAULT_GRAPH_DEADLINE_SECONDS,
) -> float:
    """Read the graph hard-deadline setting with a 180-second safe default."""
    env = os.environ if environ is None else environ
    raw = env.get(GRAPH_DEADLINE_ENV_VAR)
    if raw is None:
        return normalize_deadline_seconds(default, default=default)
    return normalize_deadline_seconds(raw, default=default)


def resolve_timeout(
    configured_seconds: float, budget: Optional["RequestBudget"]
) -> Optional[float]:
    """Bound a configured source timeout by the shared budget.

    Returns ``None`` when a supplied budget has already expired.
    """
    try:
        configured = float(configured_seconds)
    except (TypeError, ValueError):
        configured = 0.0
    if budget is None:
        return configured
    remaining = budget.remaining_seconds()
    if remaining <= 0.0:
        return None
    if configured <= 0.0 or not math.isfinite(configured):
        return remaining
    return min(configured, remaining)


class RequestBudget:
    """A single monotonic deadline shared across all work for one request."""

    def __init__(
        self,
        deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
        *,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.deadline_seconds = normalize_deadline_seconds(deadline_seconds)
        self._clock = clock if clock is not None else time.monotonic
        self._started_at = float(self._clock())
        self._deadline_at = self._started_at + self.deadline_seconds

    @classmethod
    def from_env(
        cls,
        environ: Optional[Mapping[str, str]] = None,
        *,
        clock: Optional[Callable[[], float]] = None,
    ) -> "RequestBudget":
        return cls(deadline_seconds_from_env(environ), clock=clock)

    @property
    def started_at(self) -> float:
        return self._started_at

    @property
    def deadline(self) -> float:
        return self._deadline_at

    def elapsed_seconds(self) -> float:
        elapsed = float(self._clock()) - self._started_at
        return elapsed if elapsed > 0.0 else 0.0

    def now(self) -> float:
        """Return the current monotonic time from the shared budget clock."""
        return float(self._clock())

    def remaining_seconds(self) -> float:
        remaining = self._deadline_at - float(self._clock())
        return remaining if remaining > 0.0 else 0.0

    def expired(self) -> bool:
        return self.remaining_seconds() <= 0.0

    def timeout_for(self, cap_seconds: Optional[float] = None) -> float:
        """Return the remaining time, optionally capped by another timeout."""
        remaining = self.remaining_seconds()
        if remaining <= 0.0 or cap_seconds is None:
            return remaining
        try:
            cap = float(cap_seconds)
        except (TypeError, ValueError):
            return remaining
        if cap <= 0.0 or not math.isfinite(cap):
            return remaining
        return min(cap, remaining)
