"""Allowlisted, bounded, read-only supplemental AWX inspection.

This slice ships exactly one fixed inspection: the Kubernetes
``cluster_overview`` query through the approved read-only AWX job template
#500 against an explicitly configured public-cluster context.  The model may
name the tool and optionally repeat the fixed query name; templates, URLs,
targets, contexts, namespaces, commands and write operations never come from
model input.  AWX job-event JSON is deterministically normalized into the
existing evidence contract, and raw event payloads, logs, credentials and
exception text never leave the adapter.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import math
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .awx import AwxInspectionError, build_job_url
from .budget import RequestBudget
from .gateway import _is_valid_timestamp, normalize_base_url, utc_now_iso

logger = logging.getLogger(__name__)

KUBERNETES_TEMPLATE_ID = 500
KUBERNETES_CLUSTER_OVERVIEW_QUERY = "cluster_overview"
CLUSTER_OVERVIEW_TOOL_NAME = "cluster_overview"
MAX_SUPPLEMENTAL_CALLS = 3
MAX_INSPECTION_EVIDENCE = 50
MAX_ENVELOPE_WARNINGS = 20
MAX_JOB_POLLS = 600
MAX_EVENT_ROWS = 200
DEFAULT_POLL_INTERVAL_SECONDS = 0.1
MAX_FACT_VALUE_CHARS = 512
MAX_CLUSTER_CONTEXT_CHARS = 128
INSPECTION_STATUSES = ("ok", "partial", "unavailable", "error")

_CLUSTER_CONTEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_FACT_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}$")
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

CLUSTER_OVERVIEW_FACT_NAMES = frozenset(
    (
        "nodes_total",
        "nodes_ready",
        "nodes_not_ready",
        "namespaces_total",
        "pods_total",
        "pods_running",
        "pods_pending",
        "pods_failed",
        "pods_succeeded",
        "services_total",
        "deployments_total",
        "deployments_unavailable",
        "daemonsets_total",
        "statefulsets_total",
        "kubernetes_version",
    )
)


@dataclass(frozen=True)
class InspectionAllowlistEntry:
    family: str
    tool_name: str
    template_id: int
    query: str


KUBERNETES_CLUSTER_OVERVIEW_ENTRY = InspectionAllowlistEntry(
    family="kubernetes",
    tool_name=CLUSTER_OVERVIEW_TOOL_NAME,
    template_id=KUBERNETES_TEMPLATE_ID,
    query=KUBERNETES_CLUSTER_OVERVIEW_QUERY,
)
INSPECTION_ALLOWLIST: Dict[str, InspectionAllowlistEntry] = {
    KUBERNETES_CLUSTER_OVERVIEW_ENTRY.tool_name: KUBERNETES_CLUSTER_OVERVIEW_ENTRY
}


def available_tool_specs() -> List[Dict[str, Any]]:
    """Return model-facing metadata for the single approved tool."""
    return [
        {
            "name": CLUSTER_OVERVIEW_TOOL_NAME,
            "description": (
                "Run the fixed read-only Kubernetes cluster_overview inspection "
                "through approved AWX job template #500 against the configured "
                "public-cluster context. No target, template, context, command, "
                "namespace or write options are accepted."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "query": {
                        "type": "string",
                        "enum": [KUBERNETES_CLUSTER_OVERVIEW_QUERY],
                    }
                },
            },
        }
    ]


def validate_tool_arguments(tool_name: Any, arguments: Any) -> bool:
    """Accept only the fixed tool name with no args or the fixed query name."""
    entry = INSPECTION_ALLOWLIST.get(tool_name) if isinstance(tool_name, str) else None
    if entry is None or not isinstance(arguments, Mapping):
        return False
    if not arguments:
        return True
    if set(arguments.keys()) != {"query"}:
        return False
    return arguments.get("query") == entry.query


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


@dataclass
class InspectionEnvelope:
    status: str
    target: str
    observed_at: str
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        status = self.status if self.status in INSPECTION_STATUSES else "error"
        return {
            "status": status,
            "target": self.target,
            "observed_at": self.observed_at,
            "evidence": copy.deepcopy(self.evidence),
            "warnings": _finalize_warnings(self.warnings),
        }


def _finalize_warnings(warnings: List[Any]) -> List[str]:
    result: List[str] = []
    for warning in warnings:
        if (
            isinstance(warning, str)
            and warning
            and len(warning) <= 256
            and "Traceback" not in warning
            and "Authorization:" not in warning
            and warning not in result
        ):
            result.append(warning)
            if len(result) >= MAX_ENVELOPE_WARNINGS:
                break
    return result


def _safe_now(now: Callable[[], str]) -> str:
    try:
        value = now()
    except Exception:
        value = None
    return value if _is_valid_timestamp(value) else utc_now_iso()


def _timestamp_key(value: Any) -> Optional[float]:
    if not _is_valid_timestamp(value):
        return None
    normalized = value[:-1] + "+00:00" if value[-1] in ("Z", "z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed.timestamp()


def _normalize_job_id(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str) and _JOB_ID_RE.match(value):
        return value
    return None


def _coerce_fact_value(name: str, value: Any) -> Optional[str]:
    if name not in CLUSTER_OVERVIEW_FACT_NAMES:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
        return text if len(text) <= 32 else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        text = format(value, ".6g")
        return text if len(text) <= 32 else None
    if isinstance(value, str):
        if _FACT_VALUE_RE.match(value):
            return value
        return None
    return None


def _event_time(item: Mapping[str, Any]) -> Optional[str]:
    for field_name in ("finished", "started"):
        value = item.get(field_name)
        if _is_valid_timestamp(value):
            return value
    return None


def normalize_cluster_overview_events(
    afk_run_id: str,
    cluster_context: str,
    job_id: str,
    base_url: str,
    payload: Any,
    now: Callable[[], str],
) -> Tuple[List[Dict[str, Any]], str, List[str], bool, bool]:
    """Normalize AWX job-event JSON into bounded contract evidence.

    Returns ``(evidence, observed_at, warnings, partial_or_malformed, matched)``.
    Raw event bodies and stdout are never copied into outputs or warnings.
    """
    warnings: List[str] = []
    fallback_time = _safe_now(now)
    if not isinstance(payload, Mapping) or not isinstance(
        payload.get("results"), list
    ):
        return [], fallback_time, ["AWX job-event data was malformed."], True, False

    results = list(payload["results"])
    malformed = False
    if len(results) > MAX_EVENT_ROWS:
        results = results[:MAX_EVENT_ROWS]
        malformed = True
        warnings.append("AWX job-event data was truncated.")

    matched = False
    latest_time: Optional[str] = None
    latest_key: Optional[float] = None
    records: List[Tuple[str, str, str]] = []
    seen_pairs = set()
    facts_by_name: Dict[str, str] = {}
    conflicting = False
    unsupported = False

    for item in results:
        if not isinstance(item, Mapping):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
            continue
        if item.get("event") != "runner_on_ok":
            continue
        event_data = item.get("event_data")
        if not isinstance(event_data, Mapping):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
            continue
        if event_data.get("task") != KUBERNETES_CLUSTER_OVERVIEW_QUERY:
            continue
        result = event_data.get("res")
        if not isinstance(result, Mapping):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
            continue
        if (
            result.get("query") != KUBERNETES_CLUSTER_OVERVIEW_QUERY
            or result.get("cluster_context") != cluster_context
        ):
            malformed = True
            warnings.append("Ignored AWX event for a different inspection scope.")
            continue
        facts = result.get("facts")
        if not isinstance(facts, Mapping):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
            continue
        matched = True
        observed_at = _event_time(item) or fallback_time
        observed_key = _timestamp_key(observed_at)
        if observed_key is not None and (
            latest_key is None or observed_key > latest_key
        ):
            latest_key = observed_key
            latest_time = observed_at
        for name in sorted(facts.keys(), key=str):
            if not isinstance(name, str):
                unsupported = True
                continue
            value = _coerce_fact_value(name, facts[name])
            if value is None:
                unsupported = True
                continue
            if name in facts_by_name and facts_by_name[name] != value:
                conflicting = True
            facts_by_name[name] = value
            pair = (name, value, observed_at)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            records.append((name, value, observed_at))

    if unsupported:
        malformed = True
        warnings.append("Ignored unsupported cluster_overview fact records.")
    if conflicting:
        malformed = True
        warnings.append("Conflicting cluster_overview fact observations were retained.")
    if len(records) > MAX_INSPECTION_EVIDENCE:
        records = records[:MAX_INSPECTION_EVIDENCE]
        malformed = True
        warnings.append("Cluster overview output was truncated to 50 records.")

    if not records and not malformed:
        if matched:
            warnings.append("AWX job events contained no cluster_overview facts.")
        else:
            warnings.append("AWX job events contained no cluster_overview result.")

    evidence: List[Dict[str, Any]] = []
    assumed_now = latest_time or fallback_time
    for index, (name, value, observed_at) in enumerate(records):
        evidence_id = "ev-awx-inspection-{}-{}-{:02d}-{}".format(
            KUBERNETES_TEMPLATE_ID, job_id, index, name
        )
        fact_value = "cluster_overview[{}].{}={}".format(
            cluster_context, name, value
        )
        if len(fact_value) > MAX_FACT_VALUE_CHARS:
            fact_value = fact_value[:MAX_FACT_VALUE_CHARS]
        evidence.append(
            {
                "evidence_id": evidence_id,
                "source": "awx",
                "source_link": build_job_url(base_url, job_id),
                "identity": {"afk_run_id": afk_run_id, "execution_id": None},
                "observed_at": observed_at,
                "fact_kind": "inspection_result",
                "fact_state": "established",
                "fact_value": fact_value,
            }
        )
    return evidence, assumed_now, _finalize_warnings(warnings), malformed, matched


def _accepts_keyword(func: Any, name: str) -> bool:
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    if name in signature.parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )


async def _run_sync_in_daemon_thread(func: Callable[[], Any]) -> Any:
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def _set_result(value: Any) -> None:
        if not future.done():
            future.set_result(value)

    def _set_exception(exc: BaseException) -> None:
        if not future.done():
            future.set_exception(exc)

    def _runner() -> None:
        try:
            result = func()
        except BaseException as exc:
            try:
                loop.call_soon_threadsafe(_set_exception, exc)
            except RuntimeError:
                return
        else:
            try:
                loop.call_soon_threadsafe(_set_result, result)
            except RuntimeError:
                return

    threading.Thread(
        target=_runner, name="afk-investigator-inspection-sync", daemon=True
    ).start()
    return await future


class AwxInspectionAdapter:
    """Bounded adapter around the AWX supplemental-inspection client methods."""

    def __init__(
        self,
        awx_client: Optional[Any] = None,
        *,
        cluster_context: Optional[str] = None,
        now: Optional[Callable[[], str]] = None,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        sleep: Optional[Callable[[float], Any]] = None,
    ) -> None:
        self._client = awx_client
        config = getattr(awx_client, "config", None) if awx_client is not None else None
        raw_context = (
            cluster_context
            if cluster_context is not None
            else getattr(config, "cluster_context", "")
        )
        self._cluster_context = validate_cluster_context(raw_context)
        base_url = getattr(config, "base_url", "") if config is not None else ""
        self._base_url = normalize_base_url(base_url)
        self._now = now if now is not None else utc_now_iso
        self._poll_interval = (
            float(poll_interval_seconds)
            if isinstance(poll_interval_seconds, (int, float))
            and poll_interval_seconds > 0
            else DEFAULT_POLL_INTERVAL_SECONDS
        )
        self._sleep = sleep if sleep is not None else asyncio.sleep

    @property
    def available(self) -> bool:
        return bool(
            self._client is not None
            and self._cluster_context is not None
            and self._base_url is not None
        )

    @property
    def cluster_context(self) -> Optional[str]:
        return self._cluster_context

    def _target(self) -> str:
        return self._cluster_context or "unconfigured"

    def _remaining(self, budget: Optional[RequestBudget], deadline_at: Optional[float]) -> float:
        if budget is None:
            return 0.0
        remaining = budget.remaining_seconds()
        if deadline_at is not None:
            graph_remaining = float(deadline_at) - budget.now()
            remaining = min(remaining, graph_remaining)
        return remaining if remaining > 0.0 else 0.0

    async def _call(
        self,
        method_name: str,
        args: Tuple[Any, ...],
        budget: RequestBudget,
        deadline_at: Optional[float],
    ) -> Any:
        method = getattr(self._client, method_name, None)
        if not callable(method):
            raise AwxInspectionError("failed")
        remaining = self._remaining(budget, deadline_at)
        if remaining <= 0.0:
            raise asyncio.TimeoutError()
        kwargs: Dict[str, Any] = {}
        if _accepts_keyword(method, "budget"):
            kwargs["budget"] = budget
        if inspect.iscoroutinefunction(method):
            return await asyncio.wait_for(
                method(*args, **kwargs), timeout=remaining
            )
        result = await asyncio.wait_for(
            _run_sync_in_daemon_thread(lambda: method(*args, **kwargs)),
            timeout=remaining,
        )
        if inspect.isawaitable(result):
            remaining = self._remaining(budget, deadline_at)
            if remaining <= 0.0:
                raise asyncio.TimeoutError()
            return await asyncio.wait_for(result, timeout=remaining)
        return result

    def _error_envelope(
        self, code: str, now: Callable[[], str]
    ) -> InspectionEnvelope:
        observed_at = _safe_now(now)
        if code == "missing_template":
            status = "unavailable"
            warning = "AWX job template 500 is unavailable."
        elif code == "timed_out":
            status = "unavailable"
            warning = "AWX supplemental inspection timed out."
        elif code == "unauthorized":
            status = "unavailable"
            warning = "AWX supplemental inspection was unavailable."
        elif code == "unavailable":
            status = "unavailable"
            warning = "AWX supplemental inspection was unavailable."
        elif code == "not_found":
            status = "unavailable"
            warning = "AWX job-event data was unavailable."
        elif code == "malformed_response":
            status = "error"
            warning = "AWX job-event data was malformed."
        elif code == "unapproved_template":
            status = "error"
            warning = "AWX supplemental inspection request was rejected."
        else:
            status = "error"
            warning = "AWX supplemental inspection failed."
        return InspectionEnvelope(
            status=status,
            target=self._target(),
            observed_at=observed_at,
            evidence=[],
            warnings=[warning],
        )

    def _code_for_exception(self, exc: BaseException) -> str:
        if isinstance(exc, asyncio.TimeoutError):
            return "timed_out"
        if isinstance(exc, AwxInspectionError):
            return exc.code
        return "failed"

    async def inspect_cluster_overview(
        self,
        afk_run_id: str,
        *,
        budget: Optional[RequestBudget] = None,
        deadline_at: Optional[float] = None,
    ) -> InspectionEnvelope:
        now = lambda: _safe_now(self._now)
        if not self.available or budget is None:
            return InspectionEnvelope(
                status="unavailable",
                target=self._target(),
                observed_at=now(),
                evidence=[],
                warnings=["Kubernetes inspection is not configured."],
            )
        entry = INSPECTION_ALLOWLIST[CLUSTER_OVERVIEW_TOOL_NAME]
        extra_vars = {
            "query": entry.query,
            "cluster_context": self._cluster_context,
        }
        if self._remaining(budget, deadline_at) <= 0.0:
            return self._error_envelope("timed_out", now)
        try:
            launch = await self._call(
                "launch_approved_inspection_job",
                (entry.template_id, extra_vars),
                budget,
                deadline_at,
            )
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            logger.warning("AWX supplemental inspection launch failed")
            return self._error_envelope(self._code_for_exception(exc), now)
        if not isinstance(launch, Mapping):
            return self._error_envelope("malformed_response", now)
        job_id = _normalize_job_id(launch.get("id"))
        if job_id is None:
            return self._error_envelope("malformed_response", now)
        status_value = launch.get("status")
        if status_value is not None and not isinstance(status_value, str):
            return self._error_envelope("malformed_response", now)

        terminal_success = ("successful", "succeeded")
        terminal_failure = (
            "failed",
            "error",
            "canceled",
            "cancelled",
            "timed_out",
        )
        terminal = set(terminal_success) | set(terminal_failure)
        polls = 0
        while status_value not in terminal:
            if polls >= MAX_JOB_POLLS:
                return self._error_envelope("timed_out", now)
            remaining = self._remaining(budget, deadline_at)
            if remaining <= 0.0:
                return self._error_envelope("timed_out", now)
            await self._sleep(min(self._poll_interval, remaining))
            try:
                status_payload = await self._call(
                    "fetch_job_status", (job_id,), budget, deadline_at
                )
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                logger.warning("AWX supplemental inspection status lookup failed")
                return self._error_envelope(self._code_for_exception(exc), now)
            if not isinstance(status_payload, Mapping):
                return self._error_envelope("malformed_response", now)
            status_value = status_payload.get("status")
            if status_value is not None and not isinstance(status_value, str):
                return self._error_envelope("malformed_response", now)
            polls += 1

        try:
            events_payload = await self._call(
                "fetch_job_events", (job_id,), budget, deadline_at
            )
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            logger.warning("AWX supplemental inspection event lookup failed")
            code = self._code_for_exception(exc)
            if code == "not_found":
                envelope = self._error_envelope("not_found", now)
                if status_value in terminal_failure:
                    envelope.warnings.append(
                        "AWX inspection job did not complete successfully."
                    )
                return envelope
            return self._error_envelope(code, now)

        evidence, observed_at, warnings, malformed, _matched = (
            normalize_cluster_overview_events(
                afk_run_id=afk_run_id,
                cluster_context=self._cluster_context,
                job_id=job_id,
                base_url=self._base_url,
                payload=events_payload,
                now=lambda: _safe_now(self._now),
            )
        )
        if evidence:
            status = "partial" if malformed else "ok"
        else:
            status = "error" if malformed else "unavailable"
        if status_value in terminal_failure:
            warnings.append("AWX inspection job did not complete successfully.")
            status = "partial" if evidence else "error"
        return InspectionEnvelope(
            status=status,
            target=self._target(),
            observed_at=observed_at,
            evidence=evidence,
            warnings=warnings,
        )
