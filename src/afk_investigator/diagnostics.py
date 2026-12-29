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
from typing import Any, Dict, List, Optional

from .tool_constants import (
    ALLOWED_TOOL_NAMES,
    MAX_DIAGNOSTIC_TOOL_CALL_COUNT,
    MAX_SUPPLEMENTAL_CALLS,
    TOOL_CALL_REJECTION_REASONS,
    safe_tool_name,
)
from .transport import normalize_provider_name

logger = logging.getLogger(__name__)

EVENT_NAME = "provider_diagnostic"
OPERATIONS = frozenset(("summary", "explanation"))
OUTCOMES = frozenset(("success", "failed", "skipped"))
PROVIDERS = frozenset(("openai", "opencode_go", "openrouter"))
SAFE_TOOL_NAMES = ALLOWED_TOOL_NAMES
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
MAX_VALIDATION_REASONS = 5
MAX_VALIDATION_REASON_LENGTH = 120
_VALIDATION_REASON_PATTERN = re.compile(
    r"\A[a-z][a-z0-9_]{0,39}(?:\[\d{1,3}\])?"
    r"(?:\.[a-z][a-z0-9_]{0,39}(?:\[\d{1,3}\])?)*"
    r":[a-z][a-z0-9_]{0,39}\Z"
)
_VALIDATION_FAILURE_CATEGORIES = frozenset(
    (
        "empty_output",
        "malformed_output",
        "policy_violation",
        "ungrounded_output",
    )
)
STRUCTURED_OUTPUT_MODES = frozenset(
    ("json_schema", "json_object", "prompt_only")
)
STRUCTURED_OUTPUT_REASONS = frozenset(
    (
        "provider_unsupported",
        "json_schema_provider_unsupported",
        "json_schema_model_unsupported",
        "tools_bound",
    )
)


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


def _safe_rejection_reason(value: Any) -> Optional[str]:
    if isinstance(value, str) and value in TOOL_CALL_REJECTION_REASONS:
        return value
    return None


def _safe_tool_call_count(value: Any) -> Optional[int]:
    if type(value) is int and 0 <= value <= MAX_SUPPLEMENTAL_CALLS:
        return value
    return None


def _safe_diagnostic_tool_call_count(value: Any) -> Optional[int]:
    if (
        type(value) is int
        and 0 <= value <= MAX_DIAGNOSTIC_TOOL_CALL_COUNT
    ):
        return value
    return None


def _safe_tool_names(value: Any) -> Optional[List[str]]:
    if not isinstance(value, (list, tuple)):
        return None
    names: List[str] = []
    for item in value:
        if len(names) >= len(ALLOWED_TOOL_NAMES):
            break
        safe = safe_tool_name(item)
        if safe is None or safe in names:
            continue
        names.append(safe)
    return names


def _safe_rejection_reasons(value: Any) -> Optional[List[str]]:
    if not isinstance(value, (list, tuple)):
        return None
    reasons: List[str] = []
    for item in value:
        if len(reasons) >= len(TOOL_CALL_REJECTION_REASONS):
            break
        if not isinstance(item, str) or item not in TOOL_CALL_REJECTION_REASONS:
            continue
        if item not in reasons:
            reasons.append(item)
    return reasons


def _safe_validation_reasons(value: Any) -> Optional[List[str]]:
    if not isinstance(value, (list, tuple)):
        return None
    reasons: List[str] = []
    for item in value:
        if len(reasons) >= MAX_VALIDATION_REASONS:
            break
        if not isinstance(item, str):
            continue
        if not item or len(item) > MAX_VALIDATION_REASON_LENGTH:
            continue
        if not _VALIDATION_REASON_PATTERN.fullmatch(item):
            continue
        if item not in reasons:
            reasons.append(item)
    return reasons or None


def _safe_structured_output(
    value: Any, allowed: frozenset
) -> Optional[str]:
    if isinstance(value, str) and value in allowed:
        return value
    return None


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
    rejection_reason: Any = None,
    tool_name: Any = None,
    tool_call_count: Any = None,
    tool_calls_requested: Any = None,
    tool_calls_accepted: Any = None,
    tool_calls_rejected: Any = None,
    awx_inspection_launches_executed: Any = None,
    tool_names: Any = None,
    rejection_reasons: Any = None,
    validation_reasons: Any = None,
    structured_output: Any = None,
    structured_output_reason: Any = None,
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
    tool_rejected = category == "tool_call_rejected"
    summary_operation = operation == "summary"
    event = {
        "event": EVENT_NAME,
        "correlation_id": ensure_correlation_id(correlation_id),
        "operation": operation,
        "provider": canonical_provider(provider),
        "outcome": outcome,
        "failure_category": category,
        "http_status": http_status if _is_http_status(http_status) else None,
        "rejection_reason": (
            _safe_rejection_reason(rejection_reason) if tool_rejected else None
        ),
        "tool_name": safe_tool_name(tool_name) if tool_rejected else None,
        "tool_call_count": (
            _safe_tool_call_count(tool_call_count) if tool_rejected else None
        ),
        "validation_reasons": (
            _safe_validation_reasons(validation_reasons)
            if summary_operation
            and category in _VALIDATION_FAILURE_CATEGORIES
            else None
        ),
        "structured_output": (
            _safe_structured_output(structured_output, STRUCTURED_OUTPUT_MODES)
            if summary_operation
            else None
        ),
        "structured_output_reason": (
            _safe_structured_output(
                structured_output_reason, STRUCTURED_OUTPUT_REASONS
            )
            if summary_operation
            else None
        ),
    }
    if summary_operation:
        event.update(
            {
                "tool_calls_requested": _safe_diagnostic_tool_call_count(
                    tool_calls_requested
                ),
                "tool_calls_accepted": _safe_diagnostic_tool_call_count(
                    tool_calls_accepted
                ),
                "tool_calls_rejected": _safe_diagnostic_tool_call_count(
                    tool_calls_rejected
                ),
                "awx_inspection_launches_executed": (
                    _safe_diagnostic_tool_call_count(
                        awx_inspection_launches_executed
                    )
                ),
                "tool_names": _safe_tool_names(tool_names),
                "rejection_reasons": _safe_rejection_reasons(
                    rejection_reasons
                ),
            }
        )
    return event


def emit_provider_diagnostic(
    *,
    correlation_id: Any,
    operation: Any,
    provider: Any,
    outcome: Any,
    failure_category: Any = None,
    http_status: Any = None,
    rejection_reason: Any = None,
    tool_name: Any = None,
    tool_call_count: Any = None,
    tool_calls_requested: Any = None,
    tool_calls_accepted: Any = None,
    tool_calls_rejected: Any = None,
    awx_inspection_launches_executed: Any = None,
    tool_names: Any = None,
    rejection_reasons: Any = None,
    validation_reasons: Any = None,
    structured_output: Any = None,
    structured_output_reason: Any = None,
) -> Optional[Dict[str, Any]]:
    """Emit one bounded diagnostic event; failures/skips are WARNING, success INFO."""
    event = build_diagnostic_event(
        correlation_id=correlation_id,
        operation=operation,
        provider=provider,
        outcome=outcome,
        failure_category=failure_category,
        http_status=http_status,
        rejection_reason=rejection_reason,
        tool_name=tool_name,
        tool_call_count=tool_call_count,
        tool_calls_requested=tool_calls_requested,
        tool_calls_accepted=tool_calls_accepted,
        tool_calls_rejected=tool_calls_rejected,
        awx_inspection_launches_executed=awx_inspection_launches_executed,
        tool_names=tool_names,
        rejection_reasons=rejection_reasons,
        validation_reasons=validation_reasons,
        structured_output=structured_output,
        structured_output_reason=structured_output_reason,
    )
    if event is None:
        return None
    rendered = json.dumps(event, sort_keys=True, separators=(",", ":"))
    level = logging.INFO if event["outcome"] == "success" else logging.WARNING
    logger.log(level, rendered, extra={"provider_diagnostic": event})
    return event
