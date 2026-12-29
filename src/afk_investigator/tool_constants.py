"""Dependency-free shared tool allowlist constants and sanitizers."""
from __future__ import annotations

from typing import Any, Optional

CLUSTER_OVERVIEW_TOOL_NAME = "cluster_overview"
OPENCODE_ACTIVITY_TOOL_NAME = "opencode_activity"
OPENCODE_RUNNER_TOOL_NAME = "opencode_runner"
FASTAPI_GATEWAY_TOOL_NAME = "fastapi_gateway"
MAX_SUPPLEMENTAL_CALLS = 3
# Diagnostics saturate at one call beyond the execution budget so a single
# over-budget request can be distinguished while counts remain bounded.
MAX_DIAGNOSTIC_TOOL_CALL_COUNT = MAX_SUPPLEMENTAL_CALLS + 1

ALLOWED_TOOL_NAMES = frozenset(
    (
        CLUSTER_OVERVIEW_TOOL_NAME,
        FASTAPI_GATEWAY_TOOL_NAME,
        OPENCODE_ACTIVITY_TOOL_NAME,
        OPENCODE_RUNNER_TOOL_NAME,
    )
)
TOOL_CALL_REJECTION_REASONS = frozenset(
    (
        "malformed",
        "unknown_tool",
        "unavailable_tool",
        "invalid_arguments",
        "over_budget",
    )
)


def safe_tool_name(value: Any) -> Optional[str]:
    if isinstance(value, str) and value in ALLOWED_TOOL_NAMES:
        return value
    return None
