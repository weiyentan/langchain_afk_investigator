"""Read-only AWX job lookup and mapping into contract evidence.

AWX location and credentials are supplied by runtime configuration only.  The
client issues a single HTTP GET, never follows redirects, ignores environment
proxies, and never places credentials, raw response bodies or exception text in
results, errors or logs.  AWX job evidence is attached only when the job
declares the requested AFK run and an execution identity.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote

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
    _valid_token,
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


def build_jobs_url(base_url: str, afk_run_id: str) -> str:
    """Build the single read-only AWX job-list lookup URL for one run."""
    return "{}/api/v2/jobs/?afk_run_id={}".format(
        base_url, _encode_query_value(afk_run_id)
    )


def build_job_url(base_url: str, job_id: str) -> str:
    """Build the source link for one AWX job."""
    return "{}/api/v2/jobs/{}/".format(base_url, _encode_segment(job_id))


KUBERNETES_TEMPLATE_ID = 500
OPENCODE_ACTIVITY_TEMPLATE_ID = 219
OPENCODE_RUNNER_TEMPLATE_ID = 303
FASTAPI_GATEWAY_TEMPLATE_ID = 501
KUBERNETES_CLUSTER_OVERVIEW_QUERY = "cluster_overview"
OPENCODE_ACTIVITY_QUERY = "opencode_activity"
OPENCODE_RUNNER_QUERY = "opencode_runner"
FASTAPI_GATEWAY_QUERY = "fastapi_gateway"
FASTAPI_GATEWAY_APPROVED_TEMPLATE_IDS = frozenset((FASTAPI_GATEWAY_TEMPLATE_ID,))
APPROVED_INSPECTION_TEMPLATE_IDS = frozenset(
    (
        OPENCODE_ACTIVITY_TEMPLATE_ID,
        OPENCODE_RUNNER_TEMPLATE_ID,
        KUBERNETES_TEMPLATE_ID,
        FASTAPI_GATEWAY_TEMPLATE_ID,
    )
)
APPROVED_INSPECTION_QUERIES = {
    OPENCODE_ACTIVITY_TEMPLATE_ID: frozenset((OPENCODE_ACTIVITY_QUERY,)),
    OPENCODE_RUNNER_TEMPLATE_ID: frozenset((OPENCODE_RUNNER_QUERY,)),
    KUBERNETES_TEMPLATE_ID: frozenset((KUBERNETES_CLUSTER_OVERVIEW_QUERY,)),
    FASTAPI_GATEWAY_TEMPLATE_ID: frozenset((FASTAPI_GATEWAY_QUERY,)),
}
APPROVED_INSPECTION_EXTRA_VARS = {
    OPENCODE_ACTIVITY_TEMPLATE_ID: frozenset(
        ("query", "database_path", "session_id")
    ),
    OPENCODE_RUNNER_TEMPLATE_ID: frozenset(("query", "session_id")),
    KUBERNETES_TEMPLATE_ID: frozenset(("query", "cluster_context")),
    FASTAPI_GATEWAY_TEMPLATE_ID: frozenset(
        ("query", "gateway_url", "namespace", "pod")
    ),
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
    if template_id not in FASTAPI_GATEWAY_APPROVED_TEMPLATE_IDS:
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


def build_job_events_url(base_url: str, job_id: str) -> str:
    """Build the bounded job-events URL for one inspection job."""
    return "{}/api/v2/jobs/{}/events/?page_size=50".format(
        base_url, _encode_segment(job_id)
    )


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


def _map_wire_payload(
    afk_run_id: str,
    base_url: str,
    payload: Any,
    now: Callable[[], str],
) -> AwxFetchResult:
    if not isinstance(payload, dict):
        return _failure("failed", "AWX returned an unexpected response shape.")
    results = payload.get("results")
    if not isinstance(results, list):
        return _failure("failed", "AWX returned an unexpected response shape.")

    seen_job_ids = set()
    for item in results:
        if not isinstance(item, dict):
            return _failure("failed", "AWX returned an unexpected response shape.")
        job_id = _normalize_job_id(item.get("id"))
        if job_id is None:
            return _failure("failed", "AWX returned an unexpected response shape.")
        if job_id in seen_job_ids:
            return _failure("failed", "AWX returned duplicate job identities.")
        seen_job_ids.add(job_id)
        for field_name in (
            "afk_run_id",
            "execution_id",
            "session_id",
            "status",
            "started",
            "finished",
            "observed_at",
        ):
            value = item.get(field_name)
            if value is not None and not isinstance(value, str):
                return _failure("failed", "AWX returned an unexpected response shape.")

    fallback_time = _safe_now(now)
    evidence: List[Dict[str, Any]] = []
    execution_bindings: List[Dict[str, Any]] = []
    uncertainties: List[Dict[str, Any]] = []
    saw_run_match = False

    for item in results:
        job_id = _normalize_job_id(item.get("id"))
        assert job_id is not None
        raw_run_id = item.get("afk_run_id")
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

        raw_execution_id = item.get("execution_id")
        if not isinstance(raw_execution_id, str) or not raw_execution_id.strip():
            uncertainties.append(
                {
                    "topic": "execution_binding",
                    "state": "ambiguous",
                    "evidence_ids": [],
                    "detail": (
                        "AWX job {} did not identify an execution; "
                        "binding was not established."
                    ).format(job_id),
                }
            )
            continue
        execution_id = raw_execution_id
        _, session_id = _optional_identifier(item.get("session_id"))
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


class AwxClient:
    """HTTP client for one read-only AWX job lookup."""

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

    def _map_response(
        self, response: httpx.Response, base_url: str, afk_run_id: str
    ) -> AwxFetchResult:
        status_code = response.status_code
        if status_code == 404:
            return AwxFetchResult(
                source_state={
                    "source": "awx",
                    "status": "answered_no_match",
                    "detail": (
                        "AWX reported that no job evidence matched the AFK run "
                        "(HTTP 404)."
                    ),
                }
            )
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
            return _failure("failed", detail)
        if status_code != 200:
            logger.warning("AWX returned non-success HTTP status %s", status_code)
            return _failure("failed", "AWX returned HTTP {}.".format(status_code))
        try:
            payload = response.json()
        except (ValueError, UnicodeDecodeError):
            return _failure(
                "failed", "AWX returned a response that was not valid JSON."
            )
        return _map_wire_payload(afk_run_id, base_url, payload, self._now)

    def fetch_run(
        self, afk_run_id: str, *, budget: Optional[RequestBudget] = None
    ) -> AwxFetchResult:
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            logger.warning("AWX request skipped: base URL is not configured or invalid")
            return _failure("failed", "AWX base URL is not configured or invalid.")
        if not _valid_token(self.config.token):
            logger.warning("AWX request skipped: credentials are not configured")
            return _failure("failed", "AWX credentials are not configured.")

        timeout_seconds = resolve_timeout(self._timeout_seconds, budget)
        if timeout_seconds is None:
            logger.warning("AWX request skipped: request deadline exceeded")
            return _failure("timed_out", "AWX request timed out.")

        url = build_jobs_url(base_url, afk_run_id)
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
        return self._map_response(mapped_response, base_url, afk_run_id)

    async def fetch_run_async(
        self, afk_run_id: str, *, budget: Optional[RequestBudget] = None
    ) -> AwxFetchResult:
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            logger.warning("AWX request skipped: base URL is not configured or invalid")
            return _failure("failed", "AWX base URL is not configured or invalid.")
        if not _valid_token(self.config.token):
            logger.warning("AWX request skipped: credentials are not configured")
            return _failure("failed", "AWX credentials are not configured.")

        timeout_seconds = resolve_timeout(self._timeout_seconds, budget)
        if timeout_seconds is None:
            logger.warning("AWX request skipped: request deadline exceeded")
            return _failure("timed_out", "AWX request timed out.")

        url = build_jobs_url(base_url, afk_run_id)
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
        return self._map_response(response, base_url, afk_run_id)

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
        if not _valid_token(self.config.token):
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
        payload = await self._inspection_request_json(
            "POST",
            url,
            budget=budget,
            json_body={"extra_vars": dict(extra_vars)},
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
        payload = await self._inspection_request_json(
            "GET", build_job_events_url(base_url, job_id), budget=budget
        )
        if not isinstance(payload, (dict, list)):
            raise AwxInspectionError("malformed_response")
        return payload
