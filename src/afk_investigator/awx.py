"""Read-only AWX job lookup and mapping into contract evidence.

AWX location and credentials are supplied by runtime configuration only.  The
client issues read-only HTTP GETs for AWX jobs whose identifiers come from
Gateway execution bindings (bounded to the configured AWX origin and job-list
endpoint when following pagination), never follows redirects, ignores
environment proxies, and never places credentials, raw response bodies or
exception text in results, errors or logs.  AWX job evidence is attached only
when the returned job identity matches the Gateway binding, the job's
``extra_vars`` JSON declares the requested AFK run, and the Gateway binding
supplies the execution identity and session attribution.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from .budget import RequestBudget, resolve_timeout
from .gateway import (
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    ResponseTooLargeError,
    _encode_segment,
    _is_valid_timestamp,
    _optional_identifier,
    _safe_now,
    valid_token,
    normalize_base_url,
    normalize_max_response_bytes,
    read_bounded_response_bytes,
    read_bounded_response_bytes_async,
    utc_now_iso,
)

logger = logging.getLogger(__name__)
AWX_MAX_RESPONSE_BYTES_ENV = "AFK_AWX_MAX_RESPONSE_BYTES"

_AWX_STATUS_MAP = {
    "successful": "succeeded",
    "succeeded": "succeeded",
    "failed": "failed",
    "error": "failed",
    "running": "running",
    "pending": "pending",
    "waiting": "pending",
    "new": "pending",
    "canceled": "cancelled",
    "cancelled": "cancelled",
    "timed_out": "timed_out",
}


def _encode_query_value(value: str) -> str:
    return quote(value, safe="")


def build_bound_jobs_url(base_url: str, job_ids: Sequence[str]) -> str:
    """Build the read-only AWX job-list URL for Gateway-bound job IDs."""
    encoded_ids = ",".join(_encode_query_value(job_id) for job_id in job_ids)
    return "{}/api/v2/jobs/?id__in={}".format(base_url, encoded_ids)


MAX_JOB_PAGES = 10
MAX_JOB_RECORDS = 50
_SHAPE_ERROR_DETAIL = "AWX returned an unexpected response shape."
_PAGINATION_CAP_DETAIL = (
    "AWX pagination exceeded the page or record limit; evidence is incomplete."
)
_BOUND_JOB_CAP_DETAIL = (
    "AWX bound job lookup exceeded the record limit; evidence is incomplete."
)
_PAGINATION_INCOMPLETE_DETAIL = (
    "AWX pagination ended before all reported jobs were retrieved; "
    "evidence is incomplete."
)
_UNSAFE_PAGINATION_DETAIL = "AWX returned an unsafe pagination link."
_BOUND_JOB_FILTER_PAGINATION_DETAIL = (
    "AWX pagination link did not preserve the bound job filter."
)
_MALFORMED_PAGINATION_DETAIL = "AWX returned malformed pagination data."
_REPEATED_PAGINATION_DETAIL = "AWX pagination repeated a page link."


def _origin_parts(parsed: Any) -> Optional[Tuple[str, str, int]]:
    """Return a normalized (scheme, host, port) tuple for a parsed URL."""
    try:
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if not host or scheme not in ("http", "https"):
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host.lower(), port


def _validate_jobs_next_url(
    next_url: Any, base_url: str, bound_job_ids: Sequence[str]
) -> Tuple[Optional[str], Optional[str]]:
    """Validate an AWX job-list next link before attaching credentials.

    Returns ``(absolute_url, None)`` for a same-origin link on the configured
    job-list endpoint that preserves the exact ``id__in`` bound-job filter.
    Otherwise returns ``(None, fixed_detail)`` without echoing the link.
    """
    if not isinstance(next_url, str):
        return None, _MALFORMED_PAGINATION_DETAIL
    raw = next_url.strip()
    if not raw or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw
    ):
        return None, _MALFORMED_PAGINATION_DETAIL
    if "\\" in raw:
        return None, _UNSAFE_PAGINATION_DETAIL
    try:
        parsed = urlsplit(raw)
        base = urlsplit(base_url)
    except ValueError:
        return None, _MALFORMED_PAGINATION_DETAIL
    if parsed.username is not None or parsed.password is not None:
        return None, _UNSAFE_PAGINATION_DETAIL
    if "@" in parsed.netloc:
        return None, _UNSAFE_PAGINATION_DETAIL
    if parsed.fragment:
        return None, _UNSAFE_PAGINATION_DETAIL
    base_origin = _origin_parts(base)
    if base_origin is None:
        return None, _UNSAFE_PAGINATION_DETAIL
    if parsed.scheme or parsed.netloc:
        if _origin_parts(parsed) != base_origin:
            return None, _UNSAFE_PAGINATION_DETAIL
        absolute = raw
    else:
        if not raw.startswith("/") or raw.startswith("//"):
            return None, _UNSAFE_PAGINATION_DETAIL
        absolute = "{}://{}{}".format(base.scheme, base.netloc, raw)
        try:
            parsed = urlsplit(absolute)
        except ValueError:
            return None, _UNSAFE_PAGINATION_DETAIL
    expected_path = base.path.rstrip("/") + "/api/v2/jobs/"
    if parsed.path != expected_path:
        return None, _UNSAFE_PAGINATION_DETAIL
    try:
        params = parse_qs(parsed.query, keep_blank_values=True)
    except ValueError:
        return None, _MALFORMED_PAGINATION_DETAIL
    if (
        "afk_run_id" in params
        or "search" in params
        or any(key.startswith("extra_vars") for key in params)
    ):
        return None, _BOUND_JOB_FILTER_PAGINATION_DETAIL
    expected_ids = ",".join(bound_job_ids)
    id_values = params.get("id__in")
    if id_values is None or len(id_values) != 1 or id_values[0] != expected_ids:
        return None, _BOUND_JOB_FILTER_PAGINATION_DETAIL
    return absolute, None


def build_job_url(base_url: str, job_id: str) -> str:
    """Build the source link for one AWX job."""
    return "{}/api/v2/jobs/{}/".format(base_url, _encode_segment(job_id))


# Template IDs are deployment-specific. Read trusted process configuration
# once at startup; missing, invalid or duplicate IDs cannot be launched.
_TEMPLATE_ID_ENV = {
    "kubernetes": "AFK_AWX_KUBERNETES_TEMPLATE_ID",
    "opencode_activity": "AFK_AWX_OPENCODE_ACTIVITY_TEMPLATE_ID",
    "opencode_runner": "AFK_AWX_OPENCODE_RUNNER_TEMPLATE_ID",
    "fastapi_gateway": "AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID",
}


def _configured_inspection_template_ids(environ: Mapping[str, str]) -> Dict[str, int]:
    ids: Dict[str, int] = {}
    for family, key in _TEMPLATE_ID_ENV.items():
        raw = environ.get(key, "").strip()
        value = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 10 else 0
        ids[family] = value if 0 < value <= 2147483647 else 0
    # A single AWX ID must never authorize two different inspection contracts.
    return {
        family: value if value and list(ids.values()).count(value) == 1 else 0
        for family, value in ids.items()
    }


_TEMPLATE_IDS = _configured_inspection_template_ids(os.environ)
KUBERNETES_TEMPLATE_ID = _TEMPLATE_IDS["kubernetes"]
OPENCODE_ACTIVITY_TEMPLATE_ID = _TEMPLATE_IDS["opencode_activity"]
OPENCODE_RUNNER_TEMPLATE_ID = _TEMPLATE_IDS["opencode_runner"]
FASTAPI_GATEWAY_TEMPLATE_ID = _TEMPLATE_IDS["fastapi_gateway"]

KUBERNETES_CLUSTER_OVERVIEW_QUERY = "cluster_overview"
OPENCODE_ACTIVITY_QUERY = "opencode_activity"
OPENCODE_RUNNER_QUERY = "opencode_runner"
FASTAPI_GATEWAY_QUERY = "fastapi_gateway"

# Query names and allowed input fields are fixed security contracts.
_INSPECTION_CONTRACTS = (
    (OPENCODE_ACTIVITY_TEMPLATE_ID, OPENCODE_ACTIVITY_QUERY,
     frozenset(("query", "database_path", "session_id"))),
    (OPENCODE_RUNNER_TEMPLATE_ID, OPENCODE_RUNNER_QUERY,
     frozenset(("query", "session_id"))),
    (KUBERNETES_TEMPLATE_ID, KUBERNETES_CLUSTER_OVERVIEW_QUERY,
     frozenset(("query", "cluster_context"))),
    (FASTAPI_GATEWAY_TEMPLATE_ID, FASTAPI_GATEWAY_QUERY,
     frozenset(("query", "gateway_url", "namespace", "pod"))),
)
APPROVED_INSPECTION_TEMPLATE_IDS = frozenset(
    template_id for template_id, _, _ in _INSPECTION_CONTRACTS if template_id
)
FASTAPI_GATEWAY_APPROVED_TEMPLATE_IDS = frozenset(
    (FASTAPI_GATEWAY_TEMPLATE_ID,) if FASTAPI_GATEWAY_TEMPLATE_ID else ()
)
APPROVED_INSPECTION_QUERIES = {
    template_id: frozenset((query,))
    for template_id, query, _ in _INSPECTION_CONTRACTS if template_id
}
APPROVED_INSPECTION_EXTRA_VARS = {
    template_id: keys for template_id, _, keys in _INSPECTION_CONTRACTS if template_id
}
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_DATABASE_PATH_RE = re.compile(r"^/[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}$")
_NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_POD_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
_CLUSTER_CONTEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
MAX_CLUSTER_CONTEXT_CHARS = 128


def validate_fastapi_gateway_url(value: Any) -> Optional[str]:
    """Validate and normalize the trusted FastAPI Gateway target URL."""
    normalized = normalize_base_url(value)
    return normalized if normalized else None


def validate_fastapi_gateway_namespace(value: Any) -> Optional[str]:
    """Validate the trusted Kubernetes namespace for pod-log collection."""
    if not isinstance(value, str) or not value or len(value) > 63:
        return None
    if not _NAMESPACE_RE.match(value):
        return None
    return value


def validate_fastapi_gateway_pod(value: Any) -> Optional[str]:
    """Validate the trusted pod name for FastAPI Gateway log collection."""
    if not isinstance(value, str) or not value or len(value) > 253:
        return None
    if ".." in value or not _POD_NAME_RE.match(value):
        return None
    return value


def validate_inspection_session_id(value: Any) -> Optional[str]:
    """Validate a proven OpenCode session identifier for template #219."""
    if not isinstance(value, str) or not value or len(value) > 128:
        return None
    if not _SESSION_ID_RE.match(value) or ".." in value:
        return None
    return value


def validate_inspection_database_path(value: Any) -> Optional[str]:
    """Validate the trusted OpenCode database path for template #219."""
    if not isinstance(value, str) or not value or len(value) > 256:
        return None
    if not _DATABASE_PATH_RE.match(value) or ".." in value:
        return None
    return value


def validate_fastapi_gateway_template_id(value: Any) -> Optional[int]:
    """Validate the trusted FastAPI Gateway AWX job template identifier."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        template_id = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        template_id = int(text)
    else:
        return None
    if not template_id or template_id not in FASTAPI_GATEWAY_APPROVED_TEMPLATE_IDS:
        return None
    return template_id


def validate_cluster_context(value: Any) -> Optional[str]:
    """Return a safe configured cluster context or None."""
    if not isinstance(value, str):
        return None
    if not value or len(value) > MAX_CLUSTER_CONTEXT_CHARS:
        return None
    if not _CLUSTER_CONTEXT_RE.match(value):
        return None
    if ".." in value or value.startswith("-"):
        return None
    return value


def build_template_launch_url(base_url: str, template_id: int) -> str:
    """Build the launch URL for an approved read-only inspection template."""
    if (
        isinstance(template_id, bool)
        or template_id not in APPROVED_INSPECTION_TEMPLATE_IDS
    ):
        raise ValueError("Unapproved AWX inspection template")
    return "{}/api/v2/job_templates/{}/launch/".format(base_url, template_id)


MAX_JOB_EVENT_PAGES = 10
MAX_JOB_EVENT_RECORDS = 200


def build_job_events_url(base_url: str, job_id: str) -> str:
    """Build the bounded job-events URL for one inspection job."""
    return "{}/api/v2/jobs/{}/job_events/?page_size=50".format(
        base_url, _encode_segment(job_id)
    )


def _validate_job_events_next_url(
    next_url: Any, base_url: str, job_id: str
) -> Optional[str]:
    """Validate an AWX job-events next link before attaching credentials."""
    if not isinstance(next_url, str):
        return None
    raw = next_url.strip()
    if not raw or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw
    ):
        return None
    if "\\" in raw:
        return None
    try:
        parsed = urlsplit(raw)
        base = urlsplit(base_url)
    except ValueError:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if "@" in parsed.netloc or parsed.fragment:
        return None
    base_origin = _origin_parts(base)
    if base_origin is None:
        return None
    if parsed.scheme or parsed.netloc:
        if _origin_parts(parsed) != base_origin:
            return None
        absolute = raw
    else:
        if not raw.startswith("/") or raw.startswith("//"):
            return None
        absolute = "{}://{}{}".format(base.scheme, base.netloc, raw)
    try:
        absolute_parsed = urlsplit(absolute)
    except ValueError:
        return None
    expected_path = "{}/api/v2/jobs/{}/job_events/".format(
        base.path.rstrip("/"), _encode_segment(job_id)
    )
    if absolute_parsed.path != expected_path:
        return None
    try:
        params = parse_qs(absolute_parsed.query, keep_blank_values=True)
    except ValueError:
        return None
    for key, values in params.items():
        if key not in ("page", "page_size"):
            return None
        if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
            return None
    return absolute


class AwxInspectionError(Exception):
    """Fixed-code, sanitized AWX supplemental-inspection failure."""

    DETAILS = {
        "unapproved_template": "AWX inspection template is not allowlisted.",
        "missing_template": "AWX job template was not found.",
        "not_found": "AWX inspection job was not found.",
        "unauthorized": "AWX rejected the configured credentials.",
        "unavailable": "AWX could not be reached.",
        "timed_out": "AWX inspection request timed out.",
        "malformed_response": "AWX returned malformed inspection data.",
        "failed": "AWX inspection request failed.",
    }

    def __init__(self, code: str) -> None:
        selected = code if code in self.DETAILS else "failed"
        super().__init__(self.DETAILS[selected])
        self.code = selected


@dataclass(frozen=True)
class AwxConfig:
    """Runtime AWX configuration (normally loaded from the environment)."""

    base_url: str = ""
    token: Optional[str] = field(default=None, repr=False)
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    cluster_context: str = ""
    opencode_database_path: str = ""
    fastapi_gateway_url: str = ""
    fastapi_gateway_namespace: str = ""
    fastapi_gateway_pod: str = ""
    fastapi_gateway_template_id: int = FASTAPI_GATEWAY_TEMPLATE_ID
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "AwxConfig":
        env = os.environ if environ is None else environ
        timeout_seconds = DEFAULT_TIMEOUT_SECONDS
        raw_timeout = env.get("AFK_AWX_TIMEOUT_SECONDS")
        if raw_timeout is not None:
            try:
                parsed = float(raw_timeout)
            except (TypeError, ValueError):
                parsed = 0.0
            if parsed > 0:
                timeout_seconds = parsed
        raw_fastapi_gateway_template_id = env.get(
            "AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID"
        )
        if raw_fastapi_gateway_template_id is None:
            fastapi_gateway_template_id = FASTAPI_GATEWAY_TEMPLATE_ID
        else:
            validated_template_id = validate_fastapi_gateway_template_id(
                raw_fastapi_gateway_template_id
            )
            fastapi_gateway_template_id = (
                validated_template_id if validated_template_id is not None else 0
            )
        return cls(
            base_url=env.get("AFK_AWX_BASE_URL", ""),
            token=env.get("AFK_AWX_TOKEN"),
            timeout_seconds=timeout_seconds,
            cluster_context=env.get("AFK_AWX_CLUSTER_CONTEXT", ""),
            opencode_database_path=env.get(
                "AFK_AWX_OPENCODE_DATABASE_PATH", ""
            ),
            fastapi_gateway_url=env.get("AFK_AWX_FASTAPI_GATEWAY_URL", ""),
            fastapi_gateway_namespace=env.get(
                "AFK_AWX_FASTAPI_GATEWAY_NAMESPACE", ""
            ),
            fastapi_gateway_pod=env.get("AFK_AWX_FASTAPI_GATEWAY_POD", ""),
            fastapi_gateway_template_id=fastapi_gateway_template_id,
            max_response_bytes=normalize_max_response_bytes(
                env.get(AWX_MAX_RESPONSE_BYTES_ENV)
            ),
        )

    @property
    def is_configured(self) -> bool:
        """Whether any AWX runtime configuration was supplied."""
        return bool(self.base_url) or bool(self.token)


@dataclass
class AwxFetchResult:
    """Structured source state plus contract-ready AWX evidence."""

    source_state: Dict[str, Any]
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    execution_bindings: List[Dict[str, Any]] = field(default_factory=list)
    uncertainties: List[Dict[str, Any]] = field(default_factory=list)


def _failure(status: str, detail: str) -> AwxFetchResult:
    return AwxFetchResult(
        source_state={"source": "awx", "status": status, "detail": detail}
    )


def _normalize_job_id(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str) and value.strip():
        return value
    return None


def _job_observed_at(item: Dict[str, Any], fallback: str) -> str:
    for field_name in ("finished", "started", "observed_at"):
        value = item.get(field_name)
        if _is_valid_timestamp(value):
            return value
    return fallback


def _map_awx_status(raw_status: Any) -> Tuple[str, Optional[str], Optional[str]]:
    if raw_status is None or (isinstance(raw_status, str) and not raw_status.strip()):
        return "not_established", None, "missing"
    if isinstance(raw_status, str) and raw_status in _AWX_STATUS_MAP:
        return "established", _AWX_STATUS_MAP[raw_status], None
    return "unknown", None, "unrecognized"


@dataclass(frozen=True)
class _BoundJob:
    """One AWX job bound to a Gateway execution binding."""

    job_id: str
    execution_id: str
    session_id: Optional[str] = None


def _binding_session_id(
    binding: Mapping[str, Any],
) -> Tuple[bool, Optional[str]]:
    ok, external_session_id = _optional_identifier(
        binding.get("external_session_id")
    )
    if not ok:
        return False, None
    if external_session_id is not None:
        return True, external_session_id
    ok, session_id = _optional_identifier(binding.get("session_id"))
    if not ok:
        return False, None
    if session_id is not None:
        return True, session_id
    raw_session_ids = binding.get("external_session_ids")
    if raw_session_ids is None:
        return True, None
    if not isinstance(raw_session_ids, list):
        return False, None
    for raw_session in raw_session_ids:
        if not isinstance(raw_session, str):
            return False, None
        if raw_session.strip():
            return True, raw_session
    return True, None


def _binding_job_id(binding: Mapping[str, Any]) -> Optional[str]:
    raw_job_id = binding.get("job_id")
    if raw_job_id is None:
        awx_job = binding.get("awx_job")
        if isinstance(awx_job, dict):
            raw_job_id = awx_job.get("job_id")
    return _normalize_job_id(raw_job_id)


def _bound_job_cap_uncertainty() -> Dict[str, Any]:
    return {
        "topic": "execution_binding",
        "state": "missing",
        "evidence_ids": [],
        "detail": (
            "Gateway returned more than {} bound AWX job bindings; "
            "bindings beyond the limit were not queried."
        ).format(MAX_JOB_RECORDS),
    }


def _bound_job_cap_result() -> AwxFetchResult:
    return AwxFetchResult(
        source_state={
            "source": "awx",
            "status": "failed",
            "detail": _BOUND_JOB_CAP_DETAIL,
        },
        uncertainties=[_bound_job_cap_uncertainty()],
    )


def _scan_bound_jobs(
    bindings: Any,
) -> Tuple[List[_BoundJob], List[Dict[str, Any]], Optional[str]]:
    """Normalize, validate, de-duplicate and cap Gateway execution bindings.

    Returns the accepted bound jobs in order, binding uncertainties found
    while normalizing, and a failure marker (``"malformed"`` or ``"cap"``)
    when the bindings must fail closed. Both the graph pre-flight check and
    the AWX client use this single implementation of the bound-job rules.
    """
    if bindings is None:
        return [], [], None
    if not isinstance(bindings, list):
        return [], [], "malformed"
    bound: List[_BoundJob] = []
    by_job_id: Dict[str, _BoundJob] = {}
    uncertainties: List[Dict[str, Any]] = []
    for binding in bindings:
        if not isinstance(binding, dict):
            return [], [], "malformed"
        job_id = _binding_job_id(binding)
        if job_id is None:
            continue
        raw_execution_id = binding.get("binding_id")
        if not isinstance(raw_execution_id, str) or not raw_execution_id.strip():
            raw_execution_id = binding.get("execution_id")
        if not isinstance(raw_execution_id, str) or not raw_execution_id.strip():
            uncertainties.append(
                {
                    "topic": "execution_binding",
                    "state": "ambiguous",
                    "evidence_ids": [],
                    "detail": (
                        "Gateway binding for AWX job {} did not identify an "
                        "execution; binding was not established."
                    ).format(job_id),
                }
            )
            continue
        ok_session, session_id = _binding_session_id(binding)
        if not ok_session:
            return [], [], "malformed"
        candidate = _BoundJob(
            job_id=job_id,
            execution_id=raw_execution_id,
            session_id=session_id,
        )
        existing = by_job_id.get(job_id)
        if existing is not None:
            if existing == candidate:
                continue
            uncertainties.append(
                {
                    "topic": "execution_binding",
                    "state": "conflicting",
                    "evidence_ids": [],
                    "detail": (
                        "Gateway returned conflicting execution bindings for "
                        "AWX job {}."
                    ).format(job_id),
                }
            )
            continue
        if len(bound) >= MAX_JOB_RECORDS:
            return [], [_bound_job_cap_uncertainty()], "cap"
        by_job_id[job_id] = candidate
        bound.append(candidate)
    return bound, uncertainties, None


def bound_job_cap_failure(bindings: Any) -> Optional[AwxFetchResult]:
    """Fail closed before AWX dispatch when bindings exceed MAX_JOB_RECORDS.

    Uses the same bound-job normalization, validation and de-duplication as
    ``_extract_bound_jobs`` so the graph can reject oversized Gateway binding
    lists using the same limit as the AWX client. Malformed or ambiguous
    bindings return ``None`` and are left to the AWX client's normal
    fail-closed handling.
    """
    _, _, failure = _scan_bound_jobs(bindings)
    if failure == "cap":
        return _bound_job_cap_result()
    return None


def _extract_bound_jobs(
    bindings: Any,
) -> Tuple[List[_BoundJob], List[Dict[str, Any]], Optional[AwxFetchResult]]:
    """Resolve unique AWX job bindings from Gateway execution bindings."""
    bound, uncertainties, failure = _scan_bound_jobs(bindings)
    if failure == "malformed":
        return [], [], _failure("failed", _SHAPE_ERROR_DETAIL)
    if failure == "cap":
        return [], uncertainties, _failure("failed", _BOUND_JOB_CAP_DETAIL)
    return bound, uncertainties, None


def _parse_extra_vars(
    item: Mapping[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    raw = item.get("extra_vars")
    if raw is None:
        return {}, None
    if not isinstance(raw, str):
        return None, _SHAPE_ERROR_DETAIL
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None, _SHAPE_ERROR_DETAIL
    if not isinstance(parsed, dict):
        return None, _SHAPE_ERROR_DETAIL
    return parsed, None


def _validate_wire_results(
    results: List[Any], seen_job_ids: Set[str]
) -> Optional[str]:
    for item in results:
        if not isinstance(item, dict):
            return _SHAPE_ERROR_DETAIL
        job_id = _normalize_job_id(item.get("id"))
        if job_id is None:
            return _SHAPE_ERROR_DETAIL
        if job_id in seen_job_ids:
            return "AWX returned duplicate job identities."
        seen_job_ids.add(job_id)
        for field_name in (
            "status",
            "started",
            "finished",
            "observed_at",
        ):
            value = item.get(field_name)
            if value is not None and not isinstance(value, str):
                return _SHAPE_ERROR_DETAIL
        extra_vars = item.get("extra_vars")
        if extra_vars is not None and not isinstance(extra_vars, str):
            return _SHAPE_ERROR_DETAIL
    return None


def _map_wire_results(
    afk_run_id: str,
    base_url: str,
    results: List[Any],
    bound_jobs: Mapping[str, _BoundJob],
    now: Callable[[], str],
) -> AwxFetchResult:
    fallback_time = _safe_now(now)
    evidence: List[Dict[str, Any]] = []
    execution_bindings: List[Dict[str, Any]] = []
    uncertainties: List[Dict[str, Any]] = []
    saw_run_match = False
    mapped_job_ids: Set[str] = set()

    for item in results:
        job_id = _normalize_job_id(item.get("id"))
        assert job_id is not None
        binding = bound_jobs.get(job_id)
        if binding is None:
            # Only AWX jobs bound by Gateway are execution evidence; watcher or
            # otherwise unrequested jobs are never converted into bindings.
            continue
        mapped_job_ids.add(job_id)
        extra_vars, parse_error = _parse_extra_vars(item)
        if parse_error is not None:
            return _failure("failed", parse_error)
        assert extra_vars is not None
        raw_run_id = extra_vars.get("afk_run_id")
        if not isinstance(raw_run_id, str) or not raw_run_id.strip():
            uncertainties.append(
                {
                    "topic": "execution_binding",
                    "state": "missing",
                    "evidence_ids": [],
                    "detail": (
                        "AWX job {} did not declare the requested AFK run; "
                        "binding was not established."
                    ).format(job_id),
                }
            )
            continue
        if raw_run_id != afk_run_id:
            # A job explicitly bound to another AFK run is never reassigned.
            continue
        saw_run_match = True

        execution_id = binding.execution_id
        session_id = binding.session_id
        fact_state, fact_value, status_issue = _map_awx_status(item.get("status"))

        evidence_id = "ev-awx-job-{}".format(job_id)
        job_link = build_job_url(base_url, job_id)
        evidence.append(
            {
                "evidence_id": evidence_id,
                "source": "awx",
                "source_link": job_link,
                "identity": {"afk_run_id": afk_run_id, "execution_id": execution_id},
                "observed_at": _job_observed_at(item, fallback_time),
                "fact_kind": "execution_status",
                "fact_state": fact_state,
                "fact_value": fact_value,
            }
        )
        execution_bindings.append(
            {
                "binding_id": "awx-binding-{}".format(job_id),
                "afk_run_id": afk_run_id,
                "execution_id": execution_id,
                "job_id": job_id,
                "session_id": session_id,
                "status": "established",
                "source": "awx",
                "source_link": job_link,
                "evidence_ids": [evidence_id],
            }
        )
        if status_issue == "missing":
            uncertainties.append(
                {
                    "topic": "execution_outcome",
                    "state": "missing",
                    "evidence_ids": [evidence_id],
                    "detail": "AWX did not report a status for the job.",
                }
            )
        elif status_issue == "unrecognized":
            uncertainties.append(
                {
                    "topic": "execution_outcome",
                    "state": "unknown",
                    "evidence_ids": [evidence_id],
                    "detail": "AWX reported an unrecognized job status.",
                }
            )

    if saw_run_match:
        for missing_job_id in sorted(set(bound_jobs) - mapped_job_ids):
            uncertainties.append(
                {
                    "topic": "execution_binding",
                    "state": "missing",
                    "evidence_ids": [],
                    "detail": (
                        "AWX did not return bound job {}; "
                        "binding was not established."
                    ).format(missing_job_id),
                }
            )
        source_state: Dict[str, Any] = {
            "source": "awx",
            "status": "answered_with_match",
        }
    else:
        source_state = {
            "source": "awx",
            "status": "answered_no_match",
            "detail": "AWX returned no job evidence matching the AFK run.",
        }
    return AwxFetchResult(
        source_state=source_state,
        evidence=evidence,
        execution_bindings=execution_bindings,
        uncertainties=uncertainties,
    )


@dataclass
class _BoundJobPagination:
    """Bounded page accumulator for one baseline AWX bound-job lookup."""

    base_url: str
    bound_job_ids: List[str]
    results: List[Any] = field(default_factory=list)
    seen_job_ids: Set[str] = field(default_factory=set)
    visited_urls: Set[str] = field(default_factory=set)
    page_number: int = 1
    reported_count: Optional[int] = None

    def add_page(
        self, payload: Any
    ) -> Tuple[Optional[str], Optional[AwxFetchResult]]:
        if not isinstance(payload, dict):
            return None, _failure("failed", _SHAPE_ERROR_DETAIL)
        page_results = payload.get("results")
        if not isinstance(page_results, list):
            return None, _failure("failed", _SHAPE_ERROR_DETAIL)
        count = payload.get("count")
        if count is not None and (
            isinstance(count, bool) or not isinstance(count, int) or count < 0
        ):
            return None, _failure("failed", _SHAPE_ERROR_DETAIL)
        if count is not None:
            self.reported_count = count
        error_detail = _validate_wire_results(page_results, self.seen_job_ids)
        if error_detail is not None:
            return None, _failure("failed", error_detail)
        if len(self.results) + len(page_results) > MAX_JOB_RECORDS:
            return None, _failure("failed", _PAGINATION_CAP_DETAIL)
        self.results.extend(page_results)
        next_link = payload.get("next")
        if next_link is None:
            if (
                self.reported_count is not None
                and self.reported_count > len(self.results)
            ):
                return None, _failure("failed", _PAGINATION_INCOMPLETE_DETAIL)
            return None, None
        next_url, link_error = _validate_jobs_next_url(
            next_link, self.base_url, self.bound_job_ids
        )
        if link_error is not None:
            logger.warning("AWX pagination link rejected")
            return None, _failure("failed", link_error)
        if self.page_number >= MAX_JOB_PAGES:
            return None, _failure("failed", _PAGINATION_CAP_DETAIL)
        if len(self.results) >= MAX_JOB_RECORDS:
            return None, _failure("failed", _PAGINATION_CAP_DETAIL)
        assert next_url is not None
        if next_url in self.visited_urls:
            return None, _failure("failed", _REPEATED_PAGINATION_DETAIL)
        self.page_number += 1
        self.visited_urls.add(next_url)
        return next_url, None


class AwxClient:
    """HTTP client for one read-only, bounded AWX job lookup."""

    def __init__(
        self,
        config: Optional[AwxConfig] = None,
        *,
        transport: Optional[httpx.BaseTransport] = None,
        now: Optional[Callable[[], str]] = None,
        timeout_seconds: Optional[float] = None,
        max_response_bytes: Optional[int] = None,
    ) -> None:
        self.config = config if config is not None else AwxConfig.from_env()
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

    def _decode_page(
        self, response: httpx.Response, page_number: int
    ) -> Tuple[Any, Optional[AwxFetchResult]]:
        status_code = response.status_code
        if status_code == 404:
            if page_number == 1:
                return None, AwxFetchResult(
                    source_state={
                        "source": "awx",
                        "status": "answered_no_match",
                        "detail": (
                            "AWX reported that no job evidence matched the AFK run "
                            "(HTTP 404)."
                        ),
                    }
                )
            logger.warning("AWX pagination page returned HTTP 404")
            return None, _failure("failed", "AWX returned HTTP 404.")
        if status_code in (401, 403):
            logger.warning(
                "AWX rejected authentication or authorization (HTTP %s)",
                status_code,
            )
            detail = (
                "AWX rejected the configured credentials (HTTP 401)."
                if status_code == 401
                else "AWX refused the request (HTTP 403)."
            )
            return None, _failure("failed", detail)
        if status_code != 200:
            logger.warning("AWX returned non-success HTTP status %s", status_code)
            return None, _failure("failed", "AWX returned HTTP {}.".format(status_code))
        try:
            payload = response.json()
        except (ValueError, UnicodeDecodeError):
            return None, _failure(
                "failed", "AWX returned a response that was not valid JSON."
            )
        return payload, None

    def fetch_run(
        self,
        afk_run_id: str,
        *,
        bindings: Optional[Sequence[Mapping[str, Any]]] = None,
        budget: Optional[RequestBudget] = None,
    ) -> AwxFetchResult:
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            logger.warning("AWX request skipped: base URL is not configured or invalid")
            return _failure("failed", "AWX base URL is not configured or invalid.")
        if not valid_token(self.config.token):
            logger.warning("AWX request skipped: credentials are not configured")
            return _failure("failed", "AWX credentials are not configured.")

        timeout_seconds = resolve_timeout(self._timeout_seconds, budget)
        if timeout_seconds is None:
            logger.warning("AWX request skipped: request deadline exceeded")
            return _failure("timed_out", "AWX request timed out.")

        bound_jobs, lookup_uncertainties, lookup_failure = _extract_bound_jobs(
            bindings
        )
        if lookup_failure is not None:
            if lookup_uncertainties:
                lookup_failure.uncertainties = list(
                    lookup_uncertainties
                ) + list(lookup_failure.uncertainties)
            return lookup_failure
        bound_by_id = {item.job_id: item for item in bound_jobs}
        if not bound_jobs:
            source_state: Dict[str, Any] = (
                {"source": "awx", "status": "answered_with_match"}
                if lookup_uncertainties
                else {
                    "source": "awx",
                    "status": "answered_no_match",
                    "detail": "AWX returned no job evidence matching the AFK run.",
                }
            )
            return AwxFetchResult(
                source_state=source_state,
                uncertainties=list(lookup_uncertainties),
            )

        bound_job_ids = [item.job_id for item in bound_jobs]
        url = build_bound_jobs_url(base_url, bound_job_ids)
        headers = {
            "Authorization": "Bearer {}".format(self.config.token),
            "Accept": "application/json",
        }
        pagination = _BoundJobPagination(
            base_url=base_url, bound_job_ids=bound_job_ids
        )
        pagination.visited_urls.add(url)
        try:
            with httpx.Client(
                transport=self._transport,
                timeout=httpx.Timeout(float(timeout_seconds)),
                follow_redirects=False,
                trust_env=False,
            ) as http_client:
                while True:
                    page_timeout = resolve_timeout(self._timeout_seconds, budget)
                    if page_timeout is None:
                        logger.warning(
                            "AWX request skipped: request deadline exceeded"
                        )
                        return _failure("timed_out", "AWX request timed out.")
                    with http_client.stream(
                        "GET",
                        url,
                        headers=headers,
                        timeout=httpx.Timeout(float(page_timeout)),
                    ) as response:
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
                    payload, error = self._decode_page(
                        mapped_response, pagination.page_number
                    )
                    if error is not None:
                        return error
                    next_url, error = pagination.add_page(payload)
                    if error is not None:
                        return error
                    if next_url is None:
                        break
                    url = next_url
        except ResponseTooLargeError:
            logger.warning("AWX response exceeded configured byte limit")
            return _failure(
                "failed", "AWX response exceeded the configured size limit."
            )
        except httpx.TimeoutException:
            logger.warning("AWX request timed out")
            return _failure("timed_out", "AWX request timed out.")
        except httpx.RequestError:
            logger.warning("AWX request failed before a response was received")
            return _failure("unavailable", "AWX could not be reached.")
        except Exception:
            logger.warning("AWX request failed unexpectedly")
            return _failure("failed", "AWX request failed.")
        result = _map_wire_results(
            afk_run_id,
            base_url,
            pagination.results,
            bound_by_id,
            self._now,
        )
        if lookup_uncertainties and result.source_state.get("status") != "failed":
            result.uncertainties = list(lookup_uncertainties) + list(
                result.uncertainties
            )
        return result

    async def fetch_run_async(
        self,
        afk_run_id: str,
        *,
        bindings: Optional[Sequence[Mapping[str, Any]]] = None,
        budget: Optional[RequestBudget] = None,
    ) -> AwxFetchResult:
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            logger.warning("AWX request skipped: base URL is not configured or invalid")
            return _failure("failed", "AWX base URL is not configured or invalid.")
        if not valid_token(self.config.token):
            logger.warning("AWX request skipped: credentials are not configured")
            return _failure("failed", "AWX credentials are not configured.")

        timeout_seconds = resolve_timeout(self._timeout_seconds, budget)
        if timeout_seconds is None:
            logger.warning("AWX request skipped: request deadline exceeded")
            return _failure("timed_out", "AWX request timed out.")

        bound_jobs, lookup_uncertainties, lookup_failure = _extract_bound_jobs(
            bindings
        )
        if lookup_failure is not None:
            if lookup_uncertainties:
                lookup_failure.uncertainties = list(
                    lookup_uncertainties
                ) + list(lookup_failure.uncertainties)
            return lookup_failure
        bound_by_id = {item.job_id: item for item in bound_jobs}
        if not bound_jobs:
            source_state: Dict[str, Any] = (
                {"source": "awx", "status": "answered_with_match"}
                if lookup_uncertainties
                else {
                    "source": "awx",
                    "status": "answered_no_match",
                    "detail": "AWX returned no job evidence matching the AFK run.",
                }
            )
            return AwxFetchResult(
                source_state=source_state,
                uncertainties=list(lookup_uncertainties),
            )

        bound_job_ids = [item.job_id for item in bound_jobs]
        url = build_bound_jobs_url(base_url, bound_job_ids)
        headers = {
            "Authorization": "Bearer {}".format(self.config.token),
            "Accept": "application/json",
        }
        pagination = _BoundJobPagination(
            base_url=base_url, bound_job_ids=bound_job_ids
        )
        pagination.visited_urls.add(url)

        async def _send(request_url: str, request_timeout: float) -> httpx.Response:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(float(request_timeout)),
                follow_redirects=False,
                trust_env=False,
            ) as http_client:
                async with http_client.stream(
                    "GET", request_url, headers=headers
                ) as response:
                    body = (
                        await read_bounded_response_bytes_async(
                            response, self._max_response_bytes
                        )
                        if response.status_code == 200
                        else b""
                    )
                    return httpx.Response(response.status_code, content=body)

        while True:
            page_timeout = resolve_timeout(self._timeout_seconds, budget)
            if page_timeout is None:
                logger.warning("AWX request skipped: request deadline exceeded")
                return _failure("timed_out", "AWX request timed out.")
            try:
                response = await asyncio.wait_for(
                    _send(url, page_timeout), timeout=page_timeout
                )
            except ResponseTooLargeError:
                logger.warning("AWX response exceeded configured byte limit")
                return _failure(
                    "failed", "AWX response exceeded the configured size limit."
                )
            except asyncio.TimeoutError:
                logger.warning("AWX request timed out")
                return _failure("timed_out", "AWX request timed out.")
            except httpx.TimeoutException:
                logger.warning("AWX request timed out")
                return _failure("timed_out", "AWX request timed out.")
            except httpx.RequestError:
                logger.warning("AWX request failed before a response was received")
                return _failure("unavailable", "AWX could not be reached.")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("AWX request failed unexpectedly")
                return _failure("failed", "AWX request failed.")
            payload, error = self._decode_page(response, pagination.page_number)
            if error is not None:
                return error
            next_url, error = pagination.add_page(payload)
            if error is not None:
                return error
            if next_url is None:
                break
            url = next_url
        result = _map_wire_results(
            afk_run_id,
            base_url,
            pagination.results,
            bound_by_id,
            self._now,
        )
        if lookup_uncertainties and result.source_state.get("status") != "failed":
            result.uncertainties = list(lookup_uncertainties) + list(
                result.uncertainties
            )
        return result

    async def _inspection_request_json(
        self,
        method: str,
        url: str,
        *,
        budget: Optional[RequestBudget] = None,
        json_body: Optional[Dict[str, Any]] = None,
        launch: bool = False,
    ) -> Any:
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            raise AwxInspectionError("unavailable")
        if not valid_token(self.config.token):
            raise AwxInspectionError("unauthorized")
        timeout_seconds = resolve_timeout(self._timeout_seconds, budget)
        if timeout_seconds is None:
            raise AwxInspectionError("timed_out")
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
                    method, url, headers=headers, json=json_body
                ) as response:
                    accepted = (
                        200 <= response.status_code < 300
                        if launch
                        else response.status_code == 200
                    )
                    body = (
                        await read_bounded_response_bytes_async(
                            response, self._max_response_bytes
                        )
                        if accepted
                        else b""
                    )
                    return httpx.Response(response.status_code, content=body)

        try:
            response = await asyncio.wait_for(_send(), timeout=timeout_seconds)
        except ResponseTooLargeError:
            logger.warning(
                "AWX inspection response exceeded configured byte limit"
            )
            raise AwxInspectionError("malformed_response")
        except asyncio.TimeoutError:
            logger.warning("AWX inspection request timed out")
            raise AwxInspectionError("timed_out")
        except httpx.TimeoutException:
            logger.warning("AWX inspection request timed out")
            raise AwxInspectionError("timed_out")
        except httpx.RequestError:
            logger.warning("AWX inspection request failed before a response")
            raise AwxInspectionError("unavailable")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("AWX inspection request failed unexpectedly")
            raise AwxInspectionError("failed")
        status_code = response.status_code
        if status_code in (401, 403):
            logger.warning(
                "AWX rejected inspection authentication (HTTP %s)", status_code
            )
            raise AwxInspectionError("unauthorized")
        if status_code == 404:
            raise AwxInspectionError(
                "missing_template" if launch else "not_found"
            )
        accepted = 200 <= status_code < 300 if launch else status_code == 200
        if not accepted:
            logger.warning("AWX inspection request returned HTTP %s", status_code)
            raise AwxInspectionError("failed")
        try:
            return response.json()
        except (ValueError, UnicodeDecodeError):
            raise AwxInspectionError("malformed_response")

    async def launch_approved_inspection_job(
        self,
        template_id: int,
        extra_vars: Mapping[str, Any],
        *,
        budget: Optional[RequestBudget] = None,
    ) -> Dict[str, Any]:
        if (
            isinstance(template_id, bool)
            or template_id not in APPROVED_INSPECTION_TEMPLATE_IDS
        ):
            raise AwxInspectionError("unapproved_template")
        allowed_queries = APPROVED_INSPECTION_QUERIES.get(
            template_id, frozenset()
        )
        allowed_keys = APPROVED_INSPECTION_EXTRA_VARS.get(
            template_id, frozenset()
        )
        if not isinstance(extra_vars, Mapping):
            raise AwxInspectionError("unapproved_template")
        if set(extra_vars.keys()) != set(allowed_keys):
            raise AwxInspectionError("unapproved_template")
        query = extra_vars.get("query")
        if query not in allowed_queries:
            raise AwxInspectionError("unapproved_template")
        if template_id == KUBERNETES_TEMPLATE_ID:
            cluster_context = extra_vars.get("cluster_context")
            trusted_context = validate_cluster_context(self.config.cluster_context)
            if (
                not isinstance(cluster_context, str)
                or not cluster_context
                or any(ch.isspace() for ch in cluster_context)
                or trusted_context is None
                or cluster_context != trusted_context
            ):
                raise AwxInspectionError("unapproved_template")
        elif template_id == OPENCODE_ACTIVITY_TEMPLATE_ID:
            trusted_database_path = validate_inspection_database_path(
                self.config.opencode_database_path
            )
            if (
                validate_inspection_database_path(
                    extra_vars.get("database_path")
                )
                is None
                or validate_inspection_session_id(
                    extra_vars.get("session_id")
                )
                is None
                or trusted_database_path is None
                or extra_vars.get("database_path") != trusted_database_path
            ):
                raise AwxInspectionError("unapproved_template")
        elif template_id == OPENCODE_RUNNER_TEMPLATE_ID:
            if (
                validate_inspection_session_id(extra_vars.get("session_id"))
                is None
            ):
                raise AwxInspectionError("unapproved_template")
        elif template_id == FASTAPI_GATEWAY_TEMPLATE_ID:
            trusted_gateway_url = validate_fastapi_gateway_url(
                self.config.fastapi_gateway_url
            )
            trusted_namespace = validate_fastapi_gateway_namespace(
                self.config.fastapi_gateway_namespace
            )
            trusted_pod = validate_fastapi_gateway_pod(
                self.config.fastapi_gateway_pod
            )
            trusted_template_id = validate_fastapi_gateway_template_id(
                self.config.fastapi_gateway_template_id
            )
            if (
                validate_fastapi_gateway_url(extra_vars.get("gateway_url"))
                is None
                or validate_fastapi_gateway_namespace(
                    extra_vars.get("namespace")
                )
                is None
                or validate_fastapi_gateway_pod(extra_vars.get("pod")) is None
                or trusted_gateway_url is None
                or trusted_namespace is None
                or trusted_pod is None
                or trusted_template_id is None
                or trusted_template_id != template_id
                or extra_vars.get("gateway_url") != trusted_gateway_url
                or extra_vars.get("namespace") != trusted_namespace
                or extra_vars.get("pod") != trusted_pod
            ):
                raise AwxInspectionError("unapproved_template")
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            raise AwxInspectionError("unavailable")
        url = build_template_launch_url(base_url, template_id)
        # Translate the validated internal contract to the dedicated playbook inputs.
        launch_vars = dict(extra_vars)
        if template_id == FASTAPI_GATEWAY_TEMPLATE_ID:
            launch_vars = {
                "inspection_query": extra_vars["query"],
                "gateway_url": extra_vars["gateway_url"],
                "target_namespace": extra_vars["namespace"],
                "pod": extra_vars["pod"],
            }
        payload = await self._inspection_request_json(
            "POST",
            url,
            budget=budget,
            json_body={"extra_vars": launch_vars},
            launch=True,
        )
        if not isinstance(payload, dict):
            raise AwxInspectionError("malformed_response")
        return payload

    async def fetch_job_status(
        self, job_id: str, *, budget: Optional[RequestBudget] = None
    ) -> Dict[str, Any]:
        if not isinstance(job_id, str) or not job_id.strip():
            raise AwxInspectionError("malformed_response")
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            raise AwxInspectionError("unavailable")
        payload = await self._inspection_request_json(
            "GET", build_job_url(base_url, job_id), budget=budget
        )
        if not isinstance(payload, dict):
            raise AwxInspectionError("malformed_response")
        return payload

    async def fetch_job_events(
        self, job_id: str, *, budget: Optional[RequestBudget] = None
    ) -> Any:
        if not isinstance(job_id, str) or not job_id.strip():
            raise AwxInspectionError("malformed_response")
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            raise AwxInspectionError("unavailable")
        first_url = build_job_events_url(base_url, job_id)
        payload = await self._inspection_request_json(
            "GET", first_url, budget=budget
        )
        if isinstance(payload, list):
            return payload
        if not isinstance(payload, dict):
            raise AwxInspectionError("malformed_response")
        first_results = payload.get("results")
        if not isinstance(first_results, list):
            return payload
        collected = list(first_results)
        truncated = False
        if len(collected) > MAX_JOB_EVENT_RECORDS:
            collected = collected[:MAX_JOB_EVENT_RECORDS]
            truncated = True
        next_link = payload.get("next")
        pages = 1
        seen_urls = {first_url}
        while next_link is not None:
            if pages >= MAX_JOB_EVENT_PAGES or len(collected) >= MAX_JOB_EVENT_RECORDS:
                truncated = True
                break
            next_url = _validate_job_events_next_url(
                next_link, base_url, job_id
            )
            if next_url is None or next_url in seen_urls:
                raise AwxInspectionError("malformed_response")
            seen_urls.add(next_url)
            page_payload = await self._inspection_request_json(
                "GET", next_url, budget=budget
            )
            if (
                not isinstance(page_payload, dict)
                or not isinstance(page_payload.get("results"), list)
            ):
                raise AwxInspectionError("malformed_response")
            page_results = list(page_payload["results"])
            remaining = MAX_JOB_EVENT_RECORDS - len(collected)
            if len(page_results) > remaining:
                page_results = page_results[:remaining]
                truncated = True
            collected.extend(page_results)
            pages += 1
            next_link = page_payload.get("next")
        aggregate = dict(payload)
        aggregate["results"] = collected
        aggregate["next"] = None if not truncated else (
            next_link if next_link is not None else "truncated"
        )
        if truncated:
            aggregate["truncated"] = True
        return aggregate
