"""Structured, bounded provider diagnostics for model call paths.

Diagnostic events are single-line JSON objects emitted on the
``afk_investigator.diagnostics`` logger.  Only allowlisted, bounded fields are
serialized so prompts, credentials, raw provider errors, session identifiers,
base URLs and environment values can never appear in log output.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any, Dict, Optional

from .transport import normalize_provider_name

logger = logging.getLogger(__name__)

EVENT_NAME = "provider_diagnostic"
OPERATIONS = frozenset(("summary", "explanation"))
OUTCOMES = frozenset(("success", "failed", "skipped"))
PROVIDERS = frozenset(("openai", "opencode_go", "openrouter"))
FAILURE_CATEGORIES = frozenset(
    (
        "not_configured",
        "invalid_configuration",
        "credential_rejected",
        "rate_limited",
        "provider_error",
        "unavailable",
        "timed_out",
        "deadline_exceeded",
        "empty_output",
        "malformed_output",
        "policy_violation",
        "decision_mismatch",
        "action_claim",
        "tool_call_rejected",
        "ungrounded_output",
        "unexpected_error",
    )
)
_CORRELATION_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


def new_correlation_id() -> str:
    """Return a fresh opaque correlation identifier for one request/investigation."""
    return uuid.uuid4().hex


def ensure_correlation_id(value: Any = None) -> str:
    """Return ``value`` when it is a safe correlation identifier, else a fresh one."""
    if isinstance(value, str) and _CORRELATION_ID_PATTERN.fullmatch(value):
        return value
    return new_correlation_id()


def canonical_provider(value: Any) -> Optional[str]:
    """Return a supported canonical provider name or ``None`` when unknown."""
    if not isinstance(value, str):
        return None
    normalized = normalize_provider_name(value)
    if normalized in PROVIDERS:
        return normalized
    return None


def _is_http_status(value: Any) -> bool:
    return type(value) is int and 100 <= value <= 599


def extract_http_status(exc: BaseException) -> Optional[int]:
    """Extract only a bounded numeric upstream HTTP status from an exception."""
    status_code = getattr(exc, "status_code", None)
    if not _is_http_status(status_code):
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
    if _is_http_status(status_code):
        return status_code
    return None


def build_diagnostic_event(
    *,
    correlation_id: Any,
    operation: Any,
    provider: Any,
    outcome: Any,
    failure_category: Any = None,
    http_status: Any = None,
) -> Optional[Dict[str, Any]]:
    """Build an allowlisted diagnostic event; invalid operations are dropped."""
    if (
        not isinstance(operation, str)
        or not isinstance(outcome, str)
        or operation not in OPERATIONS
        or outcome not in OUTCOMES
    ):
        return None
    category: Optional[str] = None
    if outcome != "success":
        if isinstance(failure_category, str) and failure_category in FAILURE_CATEGORIES:
            category = failure_category
        else:
            category = "unexpected_error"
    return {
        "event": EVENT_NAME,
        "correlation_id": ensure_correlation_id(correlation_id),
        "operation": operation,
        "provider": canonical_provider(provider),
        "outcome": outcome,
        "failure_category": category,
        "http_status": http_status if _is_http_status(http_status) else None,
    }


def emit_provider_diagnostic(
    *,
    correlation_id: Any,
    operation: Any,
    provider: Any,
    outcome: Any,
    failure_category: Any = None,
    http_status: Any = None,
) -> Optional[Dict[str, Any]]:
    """Emit one bounded diagnostic event; failures/skips are WARNING, success INFO."""
    event = build_diagnostic_event(
        correlation_id=correlation_id,
        operation=operation,
        provider=provider,
        outcome=outcome,
        failure_category=failure_category,
        http_status=http_status,
    )
    if event is None:
        return None
    rendered = json.dumps(event, sort_keys=True, separators=(",", ":"))
    level = logging.INFO if event["outcome"] == "success" else logging.WARNING
    logger.log(level, rendered, extra={"provider_diagnostic": event})
    return event
