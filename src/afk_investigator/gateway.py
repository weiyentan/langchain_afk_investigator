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
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple, Union
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from .budget import RequestBudget, resolve_timeout

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024
GATEWAY_MAX_RESPONSE_BYTES_ENV = "AFK_GATEWAY_MAX_RESPONSE_BYTES"
_RUN_OUTCOME_VALUES = frozenset(("merged", "closed", "abandoned", "open"))
_EXECUTION_OUTCOME_MAP = {
    "completed": "succeeded",
    "failed": "failed",
    "cancelled": "cancelled",
    "running": "running",
}
_STAGE_VALUES = frozenset(("develop_loop", "mr_reviewer", "mr_developer"))
_RFC3339_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)
_SHAPE_ERROR_DETAIL = "Gateway returned an unexpected response shape."


class ResponseTooLargeError(Exception):
    """Raised when an upstream response exceeds the configured byte limit."""


class _WireError(Exception):
    """Internal validation error carrying a fixed, safe detail message."""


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
    return "{}/api/v1/afk/runs/{}".format(base_url, _encode_segment(afk_run_id))


def build_execution_bindings_url(base_url: str, afk_run_id: str) -> str:
    return "{}/api/v1/afk/executions/runs/{}".format(
        base_url, _encode_segment(afk_run_id)
    )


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


def _bindings_failure_with_run_evidence(
    failure: GatewayFetchResult,
    run_evidence: List[Dict[str, Any]],
    run_uncertainties: List[Dict[str, Any]],
) -> GatewayFetchResult:
    """Keep already-mapped run evidence when the bindings lookup fails."""
    detail = failure.source_state.get("detail")
    uncertainty_detail = "Gateway execution-binding lookup failed."
    if isinstance(detail, str) and detail:
        uncertainty_detail = "Gateway execution-binding lookup failed: {}".format(
            detail
        )
    return GatewayFetchResult(
        source_state=dict(failure.source_state),
        evidence=list(run_evidence),
        execution_bindings=[],
        uncertainties=list(run_uncertainties)
        + [
            {
                "topic": "execution_binding",
                "state": "missing",
                "evidence_ids": [],
                "detail": uncertainty_detail,
            }
        ],
    )


def _request_failure_from_exception(
    exc: BaseException, *, asyncio_timeout: bool = False
) -> GatewayFetchResult:
    """Map a transport-layer exception to a fixed safe Gateway failure."""
    if isinstance(exc, ResponseTooLargeError):
        logger.warning("Gateway response exceeded configured byte limit")
        return _failure(
            "failed", "Gateway response exceeded the configured size limit."
        )
    if isinstance(exc, httpx.TimeoutException) or (
        asyncio_timeout and isinstance(exc, asyncio.TimeoutError)
    ):
        logger.warning("Gateway request timed out")
        return _failure("timed_out", "Gateway request timed out.")
    if isinstance(exc, httpx.RequestError):
        logger.warning("Gateway request failed before a response was received")
        return _failure("unavailable", "Gateway could not be reached.")
    logger.warning("Gateway request failed unexpectedly")
    return _failure("failed", "Gateway request failed.")


def valid_token(token: Any) -> bool:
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


def _optional_text(value: Any) -> Tuple[bool, Optional[str]]:
    if value is None:
        return True, None
    if isinstance(value, str):
        return True, value if value.strip() else None
    return False, None


def _optional_timestamp(value: Any) -> Optional[str]:
    return value if _is_valid_timestamp(value) else None


def _first_timestamp(
    item: Mapping[str, Any], fields: Tuple[str, ...], fallback: str
) -> str:
    for field_name in fields:
        value = item.get(field_name)
        if _is_valid_timestamp(value):
            return value
    return fallback


def _map_status(
    raw_status: Any, allowed: FrozenSet[str]
) -> Tuple[str, Optional[str], Optional[str]]:
    if raw_status is None or (isinstance(raw_status, str) and not raw_status.strip()):
        return "not_established", None, "missing"
    if isinstance(raw_status, str) and raw_status in allowed:
        return "established", raw_status, None
    return "unknown", None, "unrecognized"


def _map_execution_outcome(
    raw_outcome: Any,
) -> Tuple[str, Optional[str], Optional[str]]:
    if raw_outcome is None or (
        isinstance(raw_outcome, str) and not raw_outcome.strip()
    ):
        return "not_established", None, "missing"
    if isinstance(raw_outcome, str) and raw_outcome in _EXECUTION_OUTCOME_MAP:
        return "established", _EXECUTION_OUTCOME_MAP[raw_outcome], None
    return "unknown", None, "unrecognized"


def _safe_now(now: Callable[[], str]) -> str:
    try:
        value = now()
    except Exception:
        value = None
    return value if _is_valid_timestamp(value) else utc_now_iso()


def _unwrap_envelope(payload: Any) -> Any:
    if not isinstance(payload, dict):
        raise _WireError(_SHAPE_ERROR_DETAIL)
    if payload.get("status") != "ok" or "data" not in payload:
        raise _WireError(_SHAPE_ERROR_DETAIL)
    return payload.get("data")


def _map_run_payload(
    afk_run_id: str,
    base_url: str,
    payload: Any,
    fallback_time: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    data = _unwrap_envelope(payload)
    if not isinstance(data, dict):
        raise _WireError(_SHAPE_ERROR_DETAIL)
    run = data.get("run")
    if not isinstance(run, dict):
        raise _WireError(_SHAPE_ERROR_DETAIL)
    wire_run_id = run.get("afk_run_id")
    if not isinstance(wire_run_id, str) or not wire_run_id.strip():
        raise _WireError("Gateway response did not identify the requested AFK run.")
    if wire_run_id != afk_run_id:
        raise _WireError("Gateway returned evidence for a different AFK run.")

    observed_at = _first_timestamp(
        run,
        ("finished_at", "started_at", "last_seen_at", "first_seen_at"),
        fallback_time,
    )
    fact_state, fact_value, issue = _map_status(
        run.get("outcome_status"), _RUN_OUTCOME_VALUES
    )
    evidence: List[Dict[str, Any]] = [
        {
            "evidence_id": "ev-gw-run",
            "source": "gateway",
            "source_link": build_run_url(base_url, afk_run_id),
            "identity": {"afk_run_id": afk_run_id, "execution_id": None},
            "observed_at": observed_at,
            "fact_kind": "run_outcome",
            "fact_state": fact_state,
            "fact_value": fact_value,
        }
    ]
    uncertainties: List[Dict[str, Any]] = []
    if issue == "missing":
        uncertainties.append(
            {
                "topic": "evidence",
                "state": "missing",
                "evidence_ids": ["ev-gw-run"],
                "detail": "Gateway did not report an outcome_status for the AFK run.",
            }
        )
    elif issue == "unrecognized":
        uncertainties.append(
            {
                "topic": "evidence",
                "state": "unknown",
                "evidence_ids": ["ev-gw-run"],
                "detail": "Gateway reported an unrecognized outcome_status for the AFK run.",
            }
        )
    return evidence, uncertainties


def _map_bindings_payload(
    afk_run_id: str,
    base_url: str,
    payload: Any,
    fallback_time: str,
) -> Tuple[
    List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]
]:
    data = _unwrap_envelope(payload)
    if not isinstance(data, list):
        raise _WireError(_SHAPE_ERROR_DETAIL)
    bindings_link = build_execution_bindings_url(base_url, afk_run_id)
    evidence: List[Dict[str, Any]] = []
    execution_bindings: List[Dict[str, Any]] = []
    uncertainties: List[Dict[str, Any]] = []
    seen_binding_ids = set()

    for item in data:
        if not isinstance(item, dict):
            raise _WireError(_SHAPE_ERROR_DETAIL)
        binding_id = item.get("binding_id")
        if not isinstance(binding_id, str) or not binding_id.strip():
            raise _WireError(_SHAPE_ERROR_DETAIL)
        if binding_id in seen_binding_ids:
            raise _WireError("Gateway returned duplicate binding identities.")
        if "afk_run_id" in item and item.get("afk_run_id") != afk_run_id:
            raise _WireError("Gateway returned evidence for a different AFK run.")
        seen_binding_ids.add(binding_id)

        job_id: Optional[str] = None
        job_template_id: Optional[int] = None
        awx_job = item.get("awx_job")
        if awx_job is not None:
            if not isinstance(awx_job, dict):
                raise _WireError(_SHAPE_ERROR_DETAIL)
            ok_job, job_id = _optional_identifier(awx_job.get("job_id"))
            if not ok_job:
                raise _WireError(_SHAPE_ERROR_DETAIL)
            template_id = awx_job.get("job_template_id")
            if template_id is not None:
                if (
                    isinstance(template_id, bool)
                    or not isinstance(template_id, int)
                    or template_id <= 0
                ):
                    raise _WireError(_SHAPE_ERROR_DETAIL)
                job_template_id = template_id
        if job_id is None:
            # Legacy/readback bindings may carry the AWX job id directly.
            ok_legacy_job, job_id = _optional_identifier(item.get("job_id"))
            if not ok_legacy_job:
                raise _WireError(_SHAPE_ERROR_DETAIL)

        ok_session, external_session_id = _optional_identifier(
            item.get("external_session_id")
        )
        if not ok_session:
            raise _WireError(_SHAPE_ERROR_DETAIL)
        ok_legacy_session, legacy_session_id = _optional_identifier(
            item.get("session_id")
        )
        if not ok_legacy_session:
            raise _WireError(_SHAPE_ERROR_DETAIL)
        raw_session_ids = item.get("external_session_ids")
        if raw_session_ids is None:
            external_session_ids: List[str] = (
                [external_session_id] if external_session_id is not None else []
            )
        elif isinstance(raw_session_ids, list):
            external_session_ids = []
            seen_sessions = set()
            for raw_session in raw_session_ids:
                if not isinstance(raw_session, str) or not raw_session.strip():
                    raise _WireError(_SHAPE_ERROR_DETAIL)
                if raw_session not in seen_sessions:
                    seen_sessions.add(raw_session)
                    external_session_ids.append(raw_session)
        else:
            raise _WireError(_SHAPE_ERROR_DETAIL)

        stage = item.get("stage")
        if stage is not None and not isinstance(stage, str):
            raise _WireError(_SHAPE_ERROR_DETAIL)
        mapped_stage = stage if stage in _STAGE_VALUES else None

        fact_state, mapped_outcome, outcome_issue = _map_execution_outcome(
            item.get("outcome")
        )
        started_at = _optional_timestamp(item.get("started_at"))
        finished_at = _optional_timestamp(item.get("finished_at"))
        observed_at = finished_at or started_at or fallback_time
        ok_reason, failure_reason = _optional_text(item.get("failure_reason"))
        ok_summary, failure_summary = _optional_text(item.get("failure_summary"))
        if not ok_reason or not ok_summary:
            raise _WireError(_SHAPE_ERROR_DETAIL)

        evidence_id = "ev-gw-execution-{}".format(binding_id)
        execution_link = "{}#execution-{}".format(
            bindings_link, _encode_segment(binding_id)
        )
        evidence.append(
            {
                "evidence_id": evidence_id,
                "source": "gateway",
                "source_link": execution_link,
                "identity": {"afk_run_id": afk_run_id, "execution_id": binding_id},
                "observed_at": observed_at,
                "fact_kind": "execution_status",
                "fact_state": fact_state,
                "fact_value": mapped_outcome,
            }
        )
        if outcome_issue == "missing":
            uncertainties.append(
                {
                    "topic": "execution_outcome",
                    "state": "missing",
                    "evidence_ids": [evidence_id],
                    "detail": "Gateway did not report an outcome for an execution.",
                }
            )
        elif outcome_issue == "unrecognized":
            uncertainties.append(
                {
                    "topic": "execution_outcome",
                    "state": "unknown",
                    "evidence_ids": [evidence_id],
                    "detail": "Gateway reported an unrecognized execution outcome.",
                }
            )

        if external_session_id is not None:
            session_id = external_session_id
        elif legacy_session_id is not None:
            session_id = legacy_session_id
        else:
            session_id = external_session_ids[0] if external_session_ids else None
        binding: Dict[str, Any] = {
            "binding_id": binding_id,
            "afk_run_id": afk_run_id,
            "execution_id": binding_id,
            "job_id": job_id,
            "session_id": session_id,
            "status": "missing",
            "source": "gateway",
            "source_link": None,
            "evidence_ids": [],
            "stage": mapped_stage,
            "outcome": mapped_outcome,
            "job_template_id": job_template_id,
            "external_session_id": external_session_id,
            "external_session_ids": external_session_ids,
            "started_at": started_at,
            "finished_at": finished_at,
            "failure_reason": failure_reason,
            "failure_summary": failure_summary,
        }
        if job_id is not None or session_id is not None:
            binding.update(
                {
                    "status": "established",
                    "source_link": "{}#binding-{}".format(
                        bindings_link, _encode_segment(binding_id)
                    ),
                    "evidence_ids": [evidence_id],
                }
            )
        else:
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
        execution_bindings.append(binding)

    return evidence, execution_bindings, uncertainties


def _assemble_fetch_result(
    run_evidence: List[Dict[str, Any]],
    run_uncertainties: List[Dict[str, Any]],
    bindings_evidence: List[Dict[str, Any]],
    execution_bindings: List[Dict[str, Any]],
    bindings_uncertainties: List[Dict[str, Any]],
) -> GatewayFetchResult:
    return GatewayFetchResult(
        source_state={"source": "gateway", "status": "answered_with_match"},
        evidence=list(run_evidence) + list(bindings_evidence),
        execution_bindings=list(execution_bindings),
        uncertainties=list(run_uncertainties) + list(bindings_uncertainties),
    )


class _GatewayFetchState:
    """Shared sync/async Gateway fetch sequence and result assembly."""

    def __init__(
        self,
        client: "GatewayClient",
        afk_run_id: str,
        budget: Optional[RequestBudget],
    ) -> None:
        self._client = client
        self._afk_run_id = afk_run_id
        self._budget = budget
        self._base_url: Optional[str] = None
        self._headers: Optional[Mapping[str, str]] = None
        self._evidence: List[Dict[str, Any]] = []
        self._uncertainties: List[Dict[str, Any]] = []
        self._fallback_time = ""

    def begin(
        self,
    ) -> Union[Tuple[str, Mapping[str, str], float], GatewayFetchResult]:
        base_url, headers, failure, timeout_seconds = self._client._preflight(
            self._budget
        )
        if failure is not None:
            return failure
        assert (
            base_url is not None
            and headers is not None
            and timeout_seconds is not None
        )
        self._base_url = base_url
        self._headers = headers
        return (
            build_run_url(base_url, self._afk_run_id),
            headers,
            timeout_seconds,
        )

    def after_run_response(
        self, response: httpx.Response
    ) -> Union[Tuple[str, Mapping[str, str], float], GatewayFetchResult]:
        assert self._base_url is not None
        mapped = self._client._map_run_response(
            response, self._afk_run_id, self._base_url
        )
        if isinstance(mapped, GatewayFetchResult):
            return mapped
        self._evidence, self._uncertainties, self._fallback_time = mapped
        request = self._client._prepare_bindings_request(
            self._base_url,
            self._afk_run_id,
            self._budget,
            self._evidence,
            self._uncertainties,
        )
        if isinstance(request, GatewayFetchResult):
            return request
        assert self._headers is not None
        url, timeout_seconds = request
        return url, self._headers, timeout_seconds

    def after_bindings_response(
        self, response: Union[httpx.Response, GatewayFetchResult]
    ) -> GatewayFetchResult:
        assert self._base_url is not None
        if isinstance(response, GatewayFetchResult):
            return _bindings_failure_with_run_evidence(
                response, self._evidence, self._uncertainties
            )
        mapped = self._client._map_bindings_response(
            response,
            self._afk_run_id,
            self._base_url,
            self._fallback_time,
        )
        if isinstance(mapped, GatewayFetchResult):
            return _bindings_failure_with_run_evidence(
                mapped, self._evidence, self._uncertainties
            )
        bindings_evidence, execution_bindings, bindings_uncertainties = mapped
        return _assemble_fetch_result(
            self._evidence,
            self._uncertainties,
            bindings_evidence,
            execution_bindings,
            bindings_uncertainties,
        )


class GatewayClient:
    """HTTP client for read-only Gateway run and execution-binding lookups."""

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

    def _decode_response(
        self, response: httpx.Response, *, not_found_is_no_match: bool
    ) -> Tuple[Optional[Any], Optional[GatewayFetchResult]]:
        status_code = response.status_code
        if status_code == 404:
            if not_found_is_no_match:
                return None, GatewayFetchResult(
                    source_state={
                        "source": "gateway",
                        "status": "answered_no_match",
                        "detail": "Gateway reported that the AFK run was not found (HTTP 404).",
                    }
                )
            return None, _failure("failed", "Gateway returned HTTP 404.")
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
            return None, _failure("failed", detail)
        if status_code != 200:
            logger.warning("Gateway returned non-success HTTP status %s", status_code)
            return None, _failure("failed", "Gateway returned HTTP {}.".format(status_code))
        try:
            return response.json(), None
        except (ValueError, UnicodeDecodeError):
            return None, _failure(
                "failed", "Gateway returned a response that was not valid JSON."
            )

    def _http_client_kwargs(self, timeout_seconds: float) -> Dict[str, Any]:
        return {
            "transport": self._transport,
            "timeout": httpx.Timeout(float(timeout_seconds)),
            "follow_redirects": False,
            "trust_env": False,
        }

    def _request_sync(
        self, url: str, headers: Mapping[str, str], timeout_seconds: float
    ) -> Union[httpx.Response, GatewayFetchResult]:
        try:
            with httpx.Client(
                **self._http_client_kwargs(timeout_seconds)
            ) as http_client:
                with http_client.stream("GET", url, headers=headers) as response:
                    body = (
                        read_bounded_response_bytes(
                            response, self._max_response_bytes
                        )
                        if response.status_code == 200
                        else b""
                    )
                    return httpx.Response(response.status_code, content=body)
        except Exception as exc:
            return _request_failure_from_exception(exc)

    async def _request_async(
        self, url: str, headers: Mapping[str, str], timeout_seconds: float
    ) -> Union[httpx.Response, GatewayFetchResult]:
        async def _send() -> httpx.Response:
            async with httpx.AsyncClient(
                **self._http_client_kwargs(timeout_seconds)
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
            return await asyncio.wait_for(_send(), timeout=timeout_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _request_failure_from_exception(exc, asyncio_timeout=True)

    def _map_run_response(
        self,
        response: httpx.Response,
        afk_run_id: str,
        base_url: str,
    ) -> Union[
        Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str],
        GatewayFetchResult,
    ]:
        payload, failure = self._decode_response(
            response, not_found_is_no_match=True
        )
        if failure is not None:
            return failure
        fallback_time = _safe_now(self._now)
        try:
            evidence, uncertainties = _map_run_payload(
                afk_run_id, base_url, payload, fallback_time
            )
        except _WireError as exc:
            return _failure("failed", str(exc))
        return evidence, uncertainties, fallback_time

    def _map_bindings_response(
        self,
        response: httpx.Response,
        afk_run_id: str,
        base_url: str,
        fallback_time: str,
    ) -> Union[
        Tuple[
            List[Dict[str, Any]],
            List[Dict[str, Any]],
            List[Dict[str, Any]],
        ],
        GatewayFetchResult,
    ]:
        payload, failure = self._decode_response(
            response, not_found_is_no_match=False
        )
        if failure is not None:
            return failure
        try:
            return _map_bindings_payload(
                afk_run_id, base_url, payload, fallback_time
            )
        except _WireError as exc:
            return _failure("failed", str(exc))

    def _prepare_bindings_request(
        self,
        base_url: str,
        afk_run_id: str,
        budget: Optional[RequestBudget],
        evidence: List[Dict[str, Any]],
        uncertainties: List[Dict[str, Any]],
    ) -> Union[Tuple[str, float], GatewayFetchResult]:
        timeout_seconds = resolve_timeout(self._timeout_seconds, budget)
        if timeout_seconds is None:
            logger.warning("Gateway request skipped: request deadline exceeded")
            return _bindings_failure_with_run_evidence(
                _failure("timed_out", "Gateway request timed out."),
                evidence,
                uncertainties,
            )
        return build_execution_bindings_url(base_url, afk_run_id), timeout_seconds

    def _preflight(
        self, budget: Optional[RequestBudget]
    ) -> Tuple[Optional[str], Optional[Dict[str, str]], Optional[GatewayFetchResult], Optional[float]]:
        base_url = normalize_base_url(self.config.base_url)
        if base_url is None:
            logger.warning(
                "Gateway request skipped: base URL is not configured or invalid"
            )
            return (
                None,
                None,
                _failure("failed", "Gateway base URL is not configured or invalid."),
                None,
            )
        if not valid_token(self.config.token):
            logger.warning("Gateway request skipped: credentials are not configured")
            return (
                None,
                None,
                _failure("failed", "Gateway credentials are not configured."),
                None,
            )
        timeout_seconds = resolve_timeout(self._timeout_seconds, budget)
        if timeout_seconds is None:
            logger.warning("Gateway request skipped: request deadline exceeded")
            return (
                None,
                None,
                _failure("timed_out", "Gateway request timed out."),
                None,
            )
        headers = {
            "Authorization": "Bearer {}".format(self.config.token),
            "Accept": "application/json",
        }
        return base_url, headers, None, timeout_seconds

    def fetch_run(
        self, afk_run_id: str, *, budget: Optional[RequestBudget] = None
    ) -> GatewayFetchResult:
        state = _GatewayFetchState(self, afk_run_id, budget)
        request = state.begin()
        if isinstance(request, GatewayFetchResult):
            return request
        url, headers, timeout_seconds = request
        response = self._request_sync(url, headers, timeout_seconds)
        if isinstance(response, GatewayFetchResult):
            return response
        request = state.after_run_response(response)
        if isinstance(request, GatewayFetchResult):
            return request
        url, headers, timeout_seconds = request
        response = self._request_sync(url, headers, timeout_seconds)
        return state.after_bindings_response(response)

    async def fetch_run_async(
        self, afk_run_id: str, *, budget: Optional[RequestBudget] = None
    ) -> GatewayFetchResult:
        state = _GatewayFetchState(self, afk_run_id, budget)
        request = state.begin()
        if isinstance(request, GatewayFetchResult):
            return request
        url, headers, timeout_seconds = request
        response = await self._request_async(url, headers, timeout_seconds)
        if isinstance(response, GatewayFetchResult):
            return response
        request = state.after_run_response(response)
        if isinstance(request, GatewayFetchResult):
            return request
        url, headers, timeout_seconds = request
        response = await self._request_async(url, headers, timeout_seconds)
        return state.after_bindings_response(response)
