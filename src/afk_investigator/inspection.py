"""Allowlisted, bounded, read-only supplemental AWX inspection.

Four fixed inspections are approved: the Kubernetes ``cluster_overview`` query
through read-only AWX job template configured template against an explicitly configured
public-cluster context, the OpenCode session-activity inspection through
read-only AWX job template configured template using a trusted configured database path and a
proven session binding for the requested AFK run, the OpenCode runner
tmux/process inspection through read-only AWX job template configured template using the same
proven session binding, and the FastAPI Gateway inspection through read-only
AWX job template configured template using configured trusted target URL, namespace and pod
values (probing `/health` and `/ready`, bounded redacted pod logs and
allowlisted numeric `/metrics` summaries).  The model may name an
allowlisted tool and optionally repeat its fixed query name; templates, URLs,
targets, contexts, database paths, sessions, namespaces, commands and write
operations never come from model input.  AWX job-event JSON is deterministically
normalized into the existing evidence contract, and raw event payloads, logs,
sensitive command arguments, credentials and exception text never leave the
adapter.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import math
import re
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Tuple

from .awx import (
    AwxInspectionError,
    FASTAPI_GATEWAY_APPROVED_TEMPLATE_IDS,
    FASTAPI_GATEWAY_QUERY,
    FASTAPI_GATEWAY_TEMPLATE_ID,
    KUBERNETES_CLUSTER_OVERVIEW_QUERY,
    KUBERNETES_TEMPLATE_ID,
    MAX_CLUSTER_CONTEXT_CHARS,
    OPENCODE_ACTIVITY_QUERY,
    OPENCODE_ACTIVITY_TEMPLATE_ID,
    OPENCODE_RUNNER_QUERY,
    OPENCODE_RUNNER_TEMPLATE_ID,
    build_job_url,
    validate_cluster_context,
    validate_fastapi_gateway_namespace,
    validate_fastapi_gateway_pod,
    validate_fastapi_gateway_template_id,
    validate_fastapi_gateway_url,
    validate_inspection_database_path,
    validate_inspection_session_id,
)
from .budget import RequestBudget
from .gateway import _is_valid_timestamp, normalize_base_url, utc_now_iso
from .tool_constants import (
    CLUSTER_OVERVIEW_TOOL_NAME,
    FASTAPI_GATEWAY_TOOL_NAME,
    MAX_SUPPLEMENTAL_CALLS,
    OPENCODE_ACTIVITY_TOOL_NAME,
    OPENCODE_RUNNER_TOOL_NAME,
)

logger = logging.getLogger(__name__)

OPENCODE_TEMPLATE_ID = OPENCODE_ACTIVITY_TEMPLATE_ID
FASTAPI_GATEWAY_METRIC_ALLOWLIST = frozenset(
    (
        "http_requests_total",
        "http_request_duration_seconds",
        "http_request_duration_seconds_sum",
        "http_request_duration_seconds_count",
        "process_resident_memory_bytes",
        "process_cpu_seconds_total",
        "asgi_requests_total",
    )
)
MAX_ACTIVITY_RECORDS = 50
MAX_RUNNER_RECORDS = 50
MAX_GATEWAY_LOG_LINES = 50
MAX_GATEWAY_LOG_LINE_CHARS = 256
MAX_INSPECTION_EVIDENCE = 50
MAX_ENVELOPE_WARNINGS = 20
MAX_JOB_POLLS = 600
MAX_EVENT_ROWS = 200
DEFAULT_POLL_INTERVAL_SECONDS = 0.1
MAX_FACT_VALUE_CHARS = 512
MAX_CLUSTER_CONTEXT_CHARS = 128
INSPECTION_STATUSES = ("ok", "partial", "unavailable", "error")

_FACT_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}$")
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_ACTIVITY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}$")
_GATEWAY_LOG_SECRET_RE = re.compile(
    r"(?i)(password|passwd|secret|token|authorization|bearer|api[_-]?key|credential|private[ _-]?key)"
)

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
OPENCODE_ACTIVITY_STRING_FIELDS = ("kind", "role", "tool", "status", "model")
OPENCODE_ACTIVITY_NUMBER_FIELDS = (
    "tokens",
    "input_tokens",
    "output_tokens",
    "duration_ms",
    "cost_usd",
)
OPENCODE_COST_SUMMARY_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "total_cost_usd",
)
OPENCODE_RUNNER_SESSION_STRING_FIELDS = ("name", "status", "state")
OPENCODE_RUNNER_SESSION_NUMBER_FIELDS = ("windows", "panes", "clients")
OPENCODE_RUNNER_SESSION_BOOLEAN_FIELDS = ("attached",)
OPENCODE_RUNNER_PROCESS_STRING_FIELDS = ("name", "status", "state")
OPENCODE_RUNNER_PROCESS_NUMBER_FIELDS = (
    "cpu_percent",
    "memory_percent",
    "memory_mb",
    "rss_kb",
    "ppid",
    "threads",
    "elapsed_seconds",
)


@dataclass(frozen=True)
class InspectionAllowlistEntry:
    family: str
    tool_name: str
    template_id: int
    query: str
    playbook: str = ""


KUBERNETES_CLUSTER_OVERVIEW_ENTRY = InspectionAllowlistEntry(
    family="kubernetes",
    tool_name=CLUSTER_OVERVIEW_TOOL_NAME,
    template_id=KUBERNETES_TEMPLATE_ID,
    query=KUBERNETES_CLUSTER_OVERVIEW_QUERY,
    playbook="cluster_overview.yml",
)
OPENCODE_ACTIVITY_ENTRY = InspectionAllowlistEntry(
    family="opencode_activity",
    tool_name=OPENCODE_ACTIVITY_TOOL_NAME,
    template_id=OPENCODE_TEMPLATE_ID,
    query=OPENCODE_ACTIVITY_QUERY,
    playbook="session_activity.yml",
)
OPENCODE_RUNNER_ENTRY = InspectionAllowlistEntry(
    family="opencode_runner",
    tool_name=OPENCODE_RUNNER_TOOL_NAME,
    template_id=OPENCODE_RUNNER_TEMPLATE_ID,
    query=OPENCODE_RUNNER_QUERY,
    playbook="runner_inspection.yml",
)
FASTAPI_GATEWAY_ENTRY = InspectionAllowlistEntry(
    family="fastapi_gateway",
    tool_name=FASTAPI_GATEWAY_TOOL_NAME,
    template_id=FASTAPI_GATEWAY_TEMPLATE_ID,
    query=FASTAPI_GATEWAY_QUERY,
    playbook="fastapi_gateway_inspection.yml",
)
INSPECTION_ALLOWLIST: Dict[str, InspectionAllowlistEntry] = {
    KUBERNETES_CLUSTER_OVERVIEW_ENTRY.tool_name: KUBERNETES_CLUSTER_OVERVIEW_ENTRY,
    OPENCODE_ACTIVITY_ENTRY.tool_name: OPENCODE_ACTIVITY_ENTRY,
    OPENCODE_RUNNER_ENTRY.tool_name: OPENCODE_RUNNER_ENTRY,
    FASTAPI_GATEWAY_ENTRY.tool_name: FASTAPI_GATEWAY_ENTRY,
}


def available_tool_specs(
    include_cluster: bool = True,
    include_opencode: bool = False,
    include_opencode_runner: bool = False,
    include_fastapi_gateway: bool = False,
) -> List[Dict[str, Any]]:
    """Return model-facing metadata for configured approved tools."""
    specs: List[Dict[str, Any]] = []
    if include_cluster:
        specs.append(
            {
                "name": CLUSTER_OVERVIEW_TOOL_NAME,
                "description": (
                    "Run the fixed read-only Kubernetes cluster_overview inspection "
                    "through approved AWX job template configured template against the configured "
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
        )
    if include_opencode:
        specs.append(
            {
                "name": OPENCODE_ACTIVITY_TOOL_NAME,
                "description": (
                    "Run the fixed read-only OpenCode session-activity inspection "
                    "through approved AWX job template configured template using the configured "
                    "database path and the proven session binding for the requested "
                    "AFK run. No target, template, database path, session, command or "
                    "write options are accepted."
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "query": {
                            "type": "string",
                            "enum": [OPENCODE_ACTIVITY_QUERY],
                        }
                    },
                },
            }
        )
    if include_opencode_runner:
        specs.append(
            {
                "name": OPENCODE_RUNNER_TOOL_NAME,
                "description": (
                    "Run the fixed read-only OpenCode runner tmux/process inspection "
                    "through approved AWX job template configured template using the proven session "
                    "binding for the requested AFK run. No target, template, session, "
                    "command, flag or write options are accepted."
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "query": {
                            "type": "string",
                            "enum": [OPENCODE_RUNNER_QUERY],
                        }
                    },
                },
            }
        )
    if include_fastapi_gateway:
        specs.append(
            {
                "name": FASTAPI_GATEWAY_TOOL_NAME,
                "description": (
                    "Run the fixed read-only FastAPI Gateway inspection through "
                    "approved AWX job template configured template against the configured target "
                    "URL, namespace and pod. Probes /health and /ready, returns "
                    "up to 50 redacted pod-log lines and numeric summaries for "
                    "allowlisted /metrics names only. No target, template, URL, "
                    "namespace, pod, command, metric or write options are accepted."
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "query": {
                            "type": "string",
                            "enum": [FASTAPI_GATEWAY_QUERY],
                        }
                    },
                },
            }
        )
    return specs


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
        text = value.strip()
        if _FACT_VALUE_RE.fullmatch(text):
            return text
        return None
    return None


_CLUSTER_OVERVIEW_PAYLOAD_KEYS = ("query", "cluster_context", "facts")
_CLUSTER_OVERVIEW_WRAPPERS = (
    "ansible_facts",
    "msg",
    KUBERNETES_CLUSTER_OVERVIEW_QUERY,
    "cluster_overview_result",
)


def _looks_like_cluster_overview_payload(value: Any) -> bool:
    return isinstance(value, Mapping) and any(
        key in value for key in _CLUSTER_OVERVIEW_PAYLOAD_KEYS
    )


def _cluster_overview_result_payload(result: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the cluster_overview result object from an AWX event result.

    AWX ``runner_on_ok`` events can expose the task result directly or wrap
    it in the standard Ansible ``set_fact`` (``ansible_facts``) or ``debug``
    (``msg`` / named variable) result keys.  Only the known contract keys are
    later copied from the extracted object; unrelated event data is ignored.
    """
    if _looks_like_cluster_overview_payload(result):
        return result
    for wrapper_key in _CLUSTER_OVERVIEW_WRAPPERS:
        wrapped = result.get(wrapper_key)
        if _looks_like_cluster_overview_payload(wrapped):
            return wrapped
        if isinstance(wrapped, Mapping):
            for inner_key in (
                KUBERNETES_CLUSTER_OVERVIEW_QUERY,
                "cluster_overview_result",
                "result",
            ):
                inner = wrapped.get(inner_key)
                if _looks_like_cluster_overview_payload(inner):
                    return inner
    for value in result.values():
        if _looks_like_cluster_overview_payload(value):
            return value
    return result


def _event_time(item: Mapping[str, Any]) -> Optional[str]:
    for field_name in ("finished", "started"):
        value = item.get(field_name)
        if _is_valid_timestamp(value):
            return value
    return None


def _job_event_results(payload: Any) -> Optional[List[Any]]:
    """Return the bounded row list from an AWX job-events payload."""
    if isinstance(payload, Mapping):
        results = payload.get("results")
        if isinstance(results, list):
            return list(results)
        return None
    if isinstance(payload, list):
        return list(payload)
    return None


def _job_event_payload_incomplete(payload: Any, results: List[Any]) -> bool:
    if not isinstance(payload, Mapping):
        return False
    if payload.get("next") is not None or payload.get("truncated") is True:
        return True
    count = payload.get("count")
    return (
        isinstance(count, int)
        and not isinstance(count, bool)
        and count > len(results)
    )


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
    results = _job_event_results(payload)
    if results is None:
        return [], fallback_time, ["AWX job-event data was malformed."], True, False

    malformed = _job_event_payload_incomplete(payload, results)
    if malformed:
        warnings.append("AWX job-event data was truncated.")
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
        result = _cluster_overview_result_payload(result)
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


def _coerce_activity_string(value: Any) -> Optional[str]:
    if isinstance(value, str) and _FACT_VALUE_RE.match(value):
        return value
    return None


def _coerce_activity_number(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if value < 0:
            return None
        text = str(value)
        return text if len(text) <= 32 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0.0:
            return None
        text = format(value, ".6g")
        return text if len(text) <= 32 else None
    return None


def normalize_opencode_activity_events(
    afk_run_id: str,
    execution_id: str,
    database_path: str,
    session_id: str,
    job_id: str,
    base_url: str,
    payload: Any,
    now: Callable[[], str],
    *,
    playbook: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], str, List[str], bool, bool]:
    """Normalize bounded AWX job-event JSON for template configured template activity.

    Returns ``(evidence, observed_at, warnings, partial_or_malformed, matched)``.
    Only an allowlisted set of activity and cost summary fields is copied; raw
    event bodies, logs, command arguments and credentials never enter output.
    """
    warnings: List[str] = []
    fallback_time = _safe_now(now)
    results = _job_event_results(payload)
    if results is None:
        return [], fallback_time, ["AWX job-event data was malformed."], True, False

    malformed = _job_event_payload_incomplete(payload, results)
    if malformed:
        warnings.append("AWX job-event data was truncated.")
    if len(results) > MAX_EVENT_ROWS:
        results = results[:MAX_EVENT_ROWS]
        malformed = True
        warnings.append("AWX job-event data was truncated.")

    matched = False
    latest_time: Optional[str] = None
    latest_key: Optional[float] = None
    activity_records: List[Tuple[str, str, str]] = []
    seen_activity = set()
    total_activity_records = 0
    cost_seen = False
    cost_fields: Dict[str, str] = {}
    unsupported = False
    conflicting = False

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
        if event_data.get("task") != OPENCODE_ACTIVITY_QUERY:
            continue
        if playbook is not None and event_data.get("playbook") != playbook:
            malformed = True
            warnings.append("Ignored AWX event for a different inspection scope.")
            continue
        result = event_data.get("res")
        if not isinstance(result, Mapping):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
            continue
        if (
            result.get("query") != OPENCODE_ACTIVITY_QUERY
            or result.get("database_path") != database_path
            or result.get("session_id") != session_id
        ):
            malformed = True
            warnings.append("Ignored AWX event for a different inspection scope.")
            continue
        matched = True
        observed_at = _event_time(item) or fallback_time
        observed_key = _timestamp_key(observed_at)
        if observed_key is not None and (
            latest_key is None or observed_key > latest_key
        ):
            latest_key = observed_key
            latest_time = observed_at

        raw_activity = result.get("activity")
        if not isinstance(raw_activity, list):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
            raw_activity = []
        else:
            total_activity_records += len(raw_activity)
            if len(raw_activity) > MAX_EVENT_ROWS:
                malformed = True
                raw_activity = raw_activity[:MAX_EVENT_ROWS]
        for offset, record in enumerate(raw_activity):
            if len(activity_records) >= MAX_ACTIVITY_RECORDS:
                total_activity_records = max(
                    total_activity_records, MAX_ACTIVITY_RECORDS + 1
                )
                malformed = True
                break
            if not isinstance(record, Mapping):
                malformed = True
                warnings.append("AWX job-event data was malformed.")
                continue
            record_id = None
            for key in ("id", "record_id"):
                candidate = record.get(key)
                if isinstance(candidate, str) and _ACTIVITY_ID_RE.match(candidate):
                    record_id = candidate
                    break
            if record_id is None:
                record_id = "record-{:02d}".format(offset)
            fields: Dict[str, str] = {}
            for name in OPENCODE_ACTIVITY_STRING_FIELDS:
                if name in record:
                    value = _coerce_activity_string(record.get(name))
                    if value is None:
                        unsupported = True
                    else:
                        fields[name] = value
            for name in OPENCODE_ACTIVITY_NUMBER_FIELDS:
                if name in record:
                    value = _coerce_activity_number(record.get(name))
                    if value is None:
                        unsupported = True
                    else:
                        fields[name] = value
            record_observed_at = observed_at
            raw_timestamp = record.get("timestamp", record.get("observed_at"))
            if raw_timestamp is not None:
                if _is_valid_timestamp(raw_timestamp):
                    record_observed_at = raw_timestamp
                else:
                    unsupported = True
            if not fields:
                malformed = True
                warnings.append("Ignored unsupported OpenCode activity records.")
                continue
            fields_text = "; ".join(
                "{}={}".format(name, fields[name]) for name in sorted(fields)
            )
            signature = (record_id, fields_text, record_observed_at)
            if signature in seen_activity:
                continue
            seen_activity.add(signature)
            activity_records.append(signature)

        if "cost_summary" in result:
            cost_seen = True
            raw_cost = result.get("cost_summary")
            if not isinstance(raw_cost, Mapping):
                malformed = True
                warnings.append("AWX job-event data was malformed.")
            else:
                parsed_any = False
                for name in OPENCODE_COST_SUMMARY_FIELDS:
                    if name not in raw_cost:
                        continue
                    value = _coerce_activity_number(raw_cost.get(name))
                    if value is None:
                        unsupported = True
                        continue
                    parsed_any = True
                    if name in cost_fields and cost_fields[name] != value:
                        conflicting = True
                    cost_fields[name] = value
                if not parsed_any:
                    unsupported = True

    if unsupported:
        malformed = True
        warnings.append("Ignored unsupported OpenCode activity records.")
    if conflicting:
        malformed = True
        warnings.append("Conflicting OpenCode cost summary observations were retained.")
    if total_activity_records > MAX_ACTIVITY_RECORDS:
        malformed = True
        warnings.append("OpenCode activity output was truncated to 50 records.")
    if len(activity_records) > MAX_ACTIVITY_RECORDS:
        activity_records = activity_records[:MAX_ACTIVITY_RECORDS]
        malformed = True
        warnings.append("OpenCode activity output was truncated to 50 records.")

    assumed_now = latest_time or fallback_time
    job_link = build_job_url(base_url, job_id)

    def _evidence(
        evidence_id: str, observed_at: str, fact_value: str
    ) -> Dict[str, Any]:
        if len(fact_value) > MAX_FACT_VALUE_CHARS:
            fact_value = fact_value[:MAX_FACT_VALUE_CHARS]
        return {
            "evidence_id": evidence_id,
            "source": "awx",
            "source_link": job_link,
            "identity": {
                "afk_run_id": afk_run_id,
                "execution_id": execution_id,
            },
            "observed_at": observed_at,
            "fact_kind": "inspection_result",
            "fact_state": "established",
            "fact_value": fact_value,
        }

    summary_items: List[Dict[str, Any]] = []
    if matched and (activity_records or total_activity_records or cost_seen):
        if activity_records or total_activity_records:
            summary_items.append(
                _evidence(
                    "ev-awx-inspection-{}-{}-activity-summary".format(
                        OPENCODE_TEMPLATE_ID, job_id
                    ),
                    assumed_now,
                    "opencode_activity[{}].activity_summary: records={}; total={}".format(
                        session_id, len(activity_records), total_activity_records
                    ),
                )
            )
        if cost_fields:
            summary_items.append(
                _evidence(
                    "ev-awx-inspection-{}-{}-cost-summary".format(
                        OPENCODE_TEMPLATE_ID, job_id
                    ),
                    assumed_now,
                    "opencode_activity[{}].cost_summary: {}".format(
                        session_id,
                        "; ".join(
                            "{}={}".format(name, cost_fields[name])
                            for name in sorted(cost_fields)
                        ),
                    ),
                )
            )

    activity_items: List[Dict[str, Any]] = []
    for index, (record_id, fields_text, record_observed_at) in enumerate(
        activity_records
    ):
        activity_items.append(
            _evidence(
                "ev-awx-inspection-{}-{}-{:02d}-activity".format(
                    OPENCODE_TEMPLATE_ID, job_id, index
                ),
                record_observed_at,
                "opencode_activity[{}].record[{}]: {}".format(
                    session_id, record_id, fields_text
                ),
            )
        )

    evidence = summary_items + activity_items
    if len(evidence) > MAX_INSPECTION_EVIDENCE:
        evidence = evidence[:MAX_INSPECTION_EVIDENCE]
        malformed = True
        warnings.append(
            "OpenCode activity evidence was truncated to the shared 50-record cap."
        )
    if not evidence and not malformed:
        if matched:
            warnings.append("AWX job events contained no opencode_activity records.")
        else:
            warnings.append("AWX job events contained no opencode_activity result.")
    return evidence, assumed_now, _finalize_warnings(warnings), malformed, matched


def _coerce_runner_bool(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return "true" if value else "false"
    return None


def _runner_record_id(
    record: Mapping[str, Any], keys: Tuple[str, ...], fallback: str
) -> str:
    """Return a deterministic record identifier for one runner observation."""
    for key in keys:
        candidate = record.get(key)
        if isinstance(candidate, bool):
            continue
        if isinstance(candidate, int):
            if candidate >= 0:
                return str(candidate)
            continue
        if isinstance(candidate, str) and _ACTIVITY_ID_RE.match(candidate):
            return candidate
    return fallback


def normalize_opencode_runner_events(
    afk_run_id: str,
    execution_id: str,
    session_id: str,
    job_id: str,
    base_url: str,
    payload: Any,
    now: Callable[[], str],
    *,
    playbook: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], str, List[str], bool, bool]:
    """Normalize bounded AWX job-event JSON for template configured template tmux/process facts.

    Returns ``(evidence, observed_at, warnings, partial_or_malformed, matched)``.
    Only an allowlisted set of bounded session and process scalar fields is
    copied; sensitive command arguments, command lines, environments, working
    directories, raw event bodies, logs and credentials never enter output.
    """
    warnings: List[str] = []
    fallback_time = _safe_now(now)
    results = _job_event_results(payload)
    if results is None:
        return [], fallback_time, ["AWX job-event data was malformed."], True, False

    malformed = _job_event_payload_incomplete(payload, results)
    if malformed:
        warnings.append("AWX job-event data was truncated.")
    if len(results) > MAX_EVENT_ROWS:
        results = results[:MAX_EVENT_ROWS]
        malformed = True
        warnings.append("AWX job-event data was truncated.")

    matched = False
    latest_time: Optional[str] = None
    latest_key: Optional[float] = None
    runner_records: List[Tuple[str, str, str, str]] = []
    seen_runner = set()
    total_runner_records = 0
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
        if event_data.get("task") != OPENCODE_RUNNER_QUERY:
            continue
        if playbook is not None and event_data.get("playbook") != playbook:
            malformed = True
            warnings.append("Ignored AWX event for a different inspection scope.")
            continue
        result = event_data.get("res")
        if not isinstance(result, Mapping):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
            continue
        if (
            result.get("query") != OPENCODE_RUNNER_QUERY
            or result.get("session_id") != session_id
        ):
            malformed = True
            warnings.append("Ignored AWX event for a different inspection scope.")
            continue
        matched = True
        observed_at = _event_time(item) or fallback_time
        observed_key = _timestamp_key(observed_at)
        if observed_key is not None and (
            latest_key is None or observed_key > latest_key
        ):
            latest_key = observed_key
            latest_time = observed_at

        record_groups = (
            (
                "session",
                "sessions",
                ("id", "session_id", "name"),
                OPENCODE_RUNNER_SESSION_STRING_FIELDS,
                OPENCODE_RUNNER_SESSION_NUMBER_FIELDS,
                OPENCODE_RUNNER_SESSION_BOOLEAN_FIELDS,
            ),
            (
                "process",
                "processes",
                ("pid", "id"),
                OPENCODE_RUNNER_PROCESS_STRING_FIELDS,
                OPENCODE_RUNNER_PROCESS_NUMBER_FIELDS,
                (),
            ),
        )
        for (
            kind,
            records_key,
            id_keys,
            string_fields,
            number_fields,
            boolean_fields,
        ) in record_groups:
            if records_key not in result:
                raw_records: List[Any] = []
            else:
                raw_records = result.get(records_key)
                if not isinstance(raw_records, list):
                    malformed = True
                    warnings.append("AWX job-event data was malformed.")
                    raw_records = []
                else:
                    total_runner_records += len(raw_records)
            for offset, record in enumerate(raw_records):
                if not isinstance(record, Mapping):
                    malformed = True
                    warnings.append("AWX job-event data was malformed.")
                    continue
                record_id = _runner_record_id(
                    record, id_keys, "{}-{:02d}".format(kind, offset)
                )
                fields: Dict[str, str] = {}
                for name in string_fields:
                    if name in record:
                        value = _coerce_activity_string(record.get(name))
                        if value is None:
                            unsupported = True
                        else:
                            fields[name] = value
                for name in number_fields:
                    if name in record:
                        value = _coerce_activity_number(record.get(name))
                        if value is None:
                            unsupported = True
                        else:
                            fields[name] = value
                for name in boolean_fields:
                    if name in record:
                        value = _coerce_runner_bool(record.get(name))
                        if value is None:
                            unsupported = True
                        else:
                            fields[name] = value
                record_observed_at = observed_at
                raw_timestamp = record.get("timestamp", record.get("observed_at"))
                if raw_timestamp is not None:
                    if _is_valid_timestamp(raw_timestamp):
                        record_observed_at = raw_timestamp
                    else:
                        unsupported = True
                if not fields:
                    malformed = True
                    warnings.append("Ignored unsupported OpenCode runner records.")
                    continue
                fields_text = "; ".join(
                    "{}={}".format(name, fields[name]) for name in sorted(fields)
                )
                signature = (kind, record_id, fields_text, record_observed_at)
                if signature in seen_runner:
                    continue
                seen_runner.add(signature)
                runner_records.append(signature)

    if unsupported:
        malformed = True
        warnings.append("Ignored unsupported OpenCode runner records.")
    if total_runner_records > MAX_RUNNER_RECORDS:
        malformed = True
        warnings.append("OpenCode runner output was truncated to 50 records.")
    if len(runner_records) > MAX_RUNNER_RECORDS:
        runner_records = runner_records[:MAX_RUNNER_RECORDS]
        malformed = True
        warnings.append("OpenCode runner output was truncated to 50 records.")

    assumed_now = latest_time or fallback_time
    job_link = build_job_url(base_url, job_id)

    def _evidence(
        evidence_id: str, observed_at: str, fact_value: str
    ) -> Dict[str, Any]:
        if len(fact_value) > MAX_FACT_VALUE_CHARS:
            fact_value = fact_value[:MAX_FACT_VALUE_CHARS]
        return {
            "evidence_id": evidence_id,
            "source": "awx",
            "source_link": job_link,
            "identity": {
                "afk_run_id": afk_run_id,
                "execution_id": execution_id,
            },
            "observed_at": observed_at,
            "fact_kind": "inspection_result",
            "fact_state": "established",
            "fact_value": fact_value,
        }

    summary_items: List[Dict[str, Any]] = []
    if matched and runner_records:
        session_count = sum(
            1 for kind, _id, _fields, _ts in runner_records if kind == "session"
        )
        process_count = sum(
            1 for kind, _id, _fields, _ts in runner_records if kind == "process"
        )
        summary_items.append(
            _evidence(
                "ev-awx-inspection-{}-{}-runner-summary".format(
                    OPENCODE_RUNNER_TEMPLATE_ID, job_id
                ),
                assumed_now,
                "opencode_runner[{}].runner_summary: sessions={}; processes={}".format(
                    session_id, session_count, process_count
                ),
            )
        )

    record_items: List[Dict[str, Any]] = []
    for index, (kind, record_id, fields_text, record_observed_at) in enumerate(
        runner_records
    ):
        record_items.append(
            _evidence(
                "ev-awx-inspection-{}-{}-{:02d}-{}".format(
                    OPENCODE_RUNNER_TEMPLATE_ID, job_id, index, kind
                ),
                record_observed_at,
                "opencode_runner[{}].{}[{}]: {}".format(
                    session_id, kind, record_id, fields_text
                ),
            )
        )

    evidence = summary_items + record_items
    if len(evidence) > MAX_INSPECTION_EVIDENCE:
        evidence = evidence[:MAX_INSPECTION_EVIDENCE]
        malformed = True
        warnings.append(
            "OpenCode runner evidence was truncated to the shared 50-record cap."
        )
    if not evidence and not malformed:
        if matched:
            warnings.append("AWX job events contained no opencode_runner records.")
        else:
            warnings.append("AWX job events contained no opencode_runner result.")
    return evidence, assumed_now, _finalize_warnings(warnings), malformed, matched


_GATEWAY_NUMBER_RE = re.compile(
    r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
)
_GATEWAY_STATUS_CODE_RE = re.compile(r"^[1-5][0-9]{2}$")


def _coerce_gateway_number(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
        return text if len(text) <= 32 else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        text = format(value, ".12g")
        return text if len(text) <= 32 else None
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 32 or not _GATEWAY_NUMBER_RE.match(text):
            return None
        try:
            parsed = float(text)
        except ValueError:
            return None
        return text if math.isfinite(parsed) else None
    return None


def _coerce_gateway_probe(
    value: Any, endpoint: str
) -> Optional[Dict[str, str]]:
    if not isinstance(value, Mapping):
        return None
    if value.get("endpoint") != endpoint:
        return None
    status_code = value.get("status_code")
    if isinstance(status_code, bool):
        return None
    if isinstance(status_code, int):
        if not 100 <= status_code <= 599:
            return None
        normalized_status = str(status_code)
    elif isinstance(status_code, str):
        text = status_code.strip()
        if not _GATEWAY_STATUS_CODE_RE.match(text):
            return None
        normalized_status = text
    else:
        return None
    ok = value.get("ok")
    if isinstance(ok, bool):
        ok_value = ok
    elif isinstance(ok, str) and ok.strip().lower() in ("true", "false"):
        ok_value = ok.strip().lower() == "true"
    else:
        return None
    fields: Dict[str, str] = {
        "endpoint": endpoint,
        "status_code": normalized_status,
        "ok": "true" if ok_value else "false",
    }
    if "latency_ms" in value:
        raw_latency = value.get("latency_ms")
        latency = _coerce_gateway_number(raw_latency)
        if latency is None:
            return None
        try:
            latency_value = float(latency)
        except ValueError:
            return None
        if not math.isfinite(latency_value) or latency_value < 0:
            return None
        fields["latency_ms"] = latency
    return fields


def _redact_gateway_log_line(line: Any) -> Optional[str]:
    if not isinstance(line, str):
        return None
    cleaned = "".join(
        ch if ch >= " " and ch != "\x7f" else " " for ch in line
    ).strip()
    if not cleaned:
        return None
    if _GATEWAY_LOG_SECRET_RE.search(cleaned) or "-----BEGIN" in cleaned:
        return "[REDACTED]"
    if len(cleaned) > MAX_GATEWAY_LOG_LINE_CHARS:
        cleaned = cleaned[:MAX_GATEWAY_LOG_LINE_CHARS]
    return cleaned


def normalize_fastapi_gateway_events(
    afk_run_id: str,
    gateway_url: str,
    namespace: str,
    pod: str,
    job_id: str,
    base_url: str,
    payload: Any,
    now: Callable[[], str],
) -> Tuple[List[Dict[str, Any]], str, List[str], bool, bool]:
    """Normalize bounded AWX job-event JSON for template configured template gateway facts.

    Returns ``(evidence, observed_at, warnings, partial_or_malformed, matched)``.
    Only health/readiness probes on the configured endpoints, allowlisted
    numeric ``/metrics`` summaries, and bounded redacted pod-log lines for the
    configured target are copied; raw metric payloads, sensitive log lines,
    raw event bodies, stdout and credentials never enter output.
    """
    warnings: List[str] = []
    fallback_time = _safe_now(now)
    results = _job_event_results(payload)
    if results is None:
        return [], fallback_time, ["AWX job-event data was malformed."], True, False

    malformed = _job_event_payload_incomplete(payload, results)
    if malformed:
        warnings.append("AWX job-event data was truncated.")
    if len(results) > MAX_EVENT_ROWS:
        results = results[:MAX_EVENT_ROWS]
        malformed = True
        warnings.append("AWX job-event data was truncated.")

    matched = False
    latest_time: Optional[str] = None
    latest_key: Optional[float] = None
    probes: List[Tuple[str, str, str]] = []
    seen_probes = set()
    log_records: List[Tuple[str, str]] = []
    seen_logs = set()
    log_redacted = 0
    logs_seen = False
    metric_fields: Dict[str, str] = {}
    unsupported = False
    conflicting = False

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
        if event_data.get("task") != FASTAPI_GATEWAY_QUERY:
            continue
        result = event_data.get("res")
        if not isinstance(result, Mapping):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
            continue
        target = result.get("target")
        if (
            result.get("query") != FASTAPI_GATEWAY_QUERY
            or not isinstance(target, Mapping)
            or target.get("url") != gateway_url
            or target.get("namespace") != namespace
            or target.get("pod") != pod
        ):
            malformed = True
            warnings.append("Ignored AWX event for a different inspection scope.")
            continue
        matched = True
        observed_at = _event_time(item) or fallback_time
        observed_key = _timestamp_key(observed_at)
        if observed_key is not None and (
            latest_key is None or observed_key > latest_key
        ):
            latest_key = observed_key
            latest_time = observed_at

        for kind, key, endpoint in (
            ("health", "health", "/health"),
            ("readiness", "readiness", "/ready"),
        ):
            fields = _coerce_gateway_probe(result.get(key), endpoint)
            if fields is None:
                malformed = True
                warnings.append("AWX job-event data was malformed.")
                continue
            fields_text = "; ".join(
                "{}={}".format(name, fields[name]) for name in sorted(fields)
            )
            signature = (kind, fields_text, observed_at)
            if signature in seen_probes:
                continue
            seen_probes.add(signature)
            probes.append(signature)

        raw_logs = result.get("pod_logs")
        if (
            not isinstance(raw_logs, Mapping)
            or raw_logs.get("pod") != pod
            or not isinstance(raw_logs.get("lines"), list)
        ):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
        else:
            logs_seen = True
            raw_lines = list(raw_logs.get("lines"))
            if len(raw_lines) > MAX_GATEWAY_LOG_LINES:
                raw_lines = raw_lines[:MAX_GATEWAY_LOG_LINES]
                malformed = True
                warnings.append(
                    "FastAPI Gateway pod-log output was truncated to 50 lines."
                )
            for raw_line in raw_lines:
                if not isinstance(raw_line, str):
                    malformed = True
                    warnings.append("AWX job-event data was malformed.")
                    continue
                redacted = _redact_gateway_log_line(raw_line)
                if redacted is None:
                    continue
                if redacted == "[REDACTED]":
                    log_redacted += 1
                signature = (redacted, observed_at)
                if signature in seen_logs:
                    continue
                seen_logs.add(signature)
                log_records.append(signature)

        raw_metrics = result.get("metrics")
        if not isinstance(raw_metrics, Mapping):
            malformed = True
            warnings.append("AWX job-event data was malformed.")
        else:
            for name in sorted(raw_metrics.keys(), key=str):
                if (
                    not isinstance(name, str)
                    or name not in FASTAPI_GATEWAY_METRIC_ALLOWLIST
                ):
                    unsupported = True
                    continue
                value = _coerce_gateway_number(raw_metrics.get(name))
                if value is None:
                    unsupported = True
                    continue
                if name in metric_fields and metric_fields[name] != value:
                    conflicting = True
                metric_fields[name] = value

    if unsupported:
        malformed = True
        warnings.append("Ignored non-allowlisted FastAPI Gateway metric values.")
    if conflicting:
        malformed = True
        warnings.append("Conflicting FastAPI Gateway metric observations were retained.")
    if len(log_records) > MAX_GATEWAY_LOG_LINES:
        log_records = log_records[:MAX_GATEWAY_LOG_LINES]
        malformed = True
        warnings.append(
            "FastAPI Gateway pod-log output was truncated to 50 lines."
        )

    assumed_now = latest_time or fallback_time
    job_link = build_job_url(base_url, job_id)
    prefix = "fastapi_gateway[{}]".format(gateway_url)
    specs: List[Tuple[str, str, str]] = []
    for kind, fields_text, observed_at in probes:
        specs.append(
            (kind, observed_at, "{}.{}: {}".format(prefix, kind, fields_text))
        )
    if metric_fields:
        metrics_text = "; ".join(
            "{}={}".format(name, metric_fields[name])
            for name in sorted(metric_fields)
        )
        specs.append(
            ("metrics", assumed_now, "{}.metrics: {}".format(prefix, metrics_text))
        )
    if logs_seen:
        specs.append(
            (
                "pod-logs",
                assumed_now,
                "{}.pod_logs: pod={}/{}; lines={}; redacted={}".format(
                    prefix,
                    namespace,
                    pod,
                    len(log_records),
                    log_redacted,
                ),
            )
        )
        for index, (line, observed_at) in enumerate(log_records):
            specs.append(
                (
                    "pod-log",
                    observed_at,
                    "{}.pod_log[{:02d}]: {}".format(prefix, index, line),
                )
            )

    if len(specs) > MAX_INSPECTION_EVIDENCE:
        specs = specs[:MAX_INSPECTION_EVIDENCE]
        malformed = True
        warnings.append(
            "FastAPI Gateway evidence was truncated to the shared 50-record cap."
        )

    evidence: List[Dict[str, Any]] = []
    for index, (kind, observed_at, fact_value) in enumerate(specs):
        if len(fact_value) > MAX_FACT_VALUE_CHARS:
            fact_value = fact_value[:MAX_FACT_VALUE_CHARS]
        evidence.append(
            {
                "evidence_id": "ev-awx-inspection-{}-{}-{:02d}-{}".format(
                    FASTAPI_GATEWAY_TEMPLATE_ID, job_id, index, kind
                ),
                "source": "awx",
                "source_link": job_link,
                "identity": {"afk_run_id": afk_run_id, "execution_id": None},
                "observed_at": observed_at,
                "fact_kind": "inspection_result",
                "fact_state": "established",
                "fact_value": fact_value,
            }
        )
    if not evidence and not malformed:
        if matched:
            warnings.append("AWX job events contained no fastapi_gateway facts.")
        else:
            warnings.append("AWX job events contained no fastapi_gateway result.")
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
        opencode_database_path: Optional[str] = None,
        fastapi_gateway_url: Optional[str] = None,
        fastapi_gateway_namespace: Optional[str] = None,
        fastapi_gateway_pod: Optional[str] = None,
        fastapi_gateway_template_id: Optional[int] = None,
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
        raw_database_path = (
            opencode_database_path
            if opencode_database_path is not None
            else getattr(config, "opencode_database_path", "")
        )
        self._opencode_database_path = validate_inspection_database_path(
            raw_database_path
        )
        raw_gateway_url = (
            fastapi_gateway_url
            if fastapi_gateway_url is not None
            else getattr(config, "fastapi_gateway_url", "")
        )
        self._fastapi_gateway_url = validate_fastapi_gateway_url(raw_gateway_url)
        raw_gateway_namespace = (
            fastapi_gateway_namespace
            if fastapi_gateway_namespace is not None
            else getattr(config, "fastapi_gateway_namespace", "")
        )
        self._fastapi_gateway_namespace = validate_fastapi_gateway_namespace(
            raw_gateway_namespace
        )
        raw_gateway_pod = (
            fastapi_gateway_pod
            if fastapi_gateway_pod is not None
            else getattr(config, "fastapi_gateway_pod", "")
        )
        self._fastapi_gateway_pod = validate_fastapi_gateway_pod(
            raw_gateway_pod
        )
        raw_gateway_template_id = (
            fastapi_gateway_template_id
            if fastapi_gateway_template_id is not None
            else getattr(
                config,
                "fastapi_gateway_template_id",
                FASTAPI_GATEWAY_TEMPLATE_ID,
            )
        )
        self._fastapi_gateway_template_id = validate_fastapi_gateway_template_id(
            raw_gateway_template_id
        )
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
        self._launches_executed = 0

    @property
    def cluster_overview_available(self) -> bool:
        return bool(
            self._client is not None
            and bool(KUBERNETES_TEMPLATE_ID)
            and self._cluster_context is not None
            and self._base_url is not None
        )

    @property
    def opencode_activity_available(self) -> bool:
        return bool(
            self._client is not None
            and bool(OPENCODE_ACTIVITY_TEMPLATE_ID)
            and self._opencode_database_path is not None
            and self._base_url is not None
        )

    @property
    def opencode_runner_available(self) -> bool:
        return bool(
            self._client is not None
            and self._base_url is not None
            and OPENCODE_RUNNER_TEMPLATE_ID
        )

    @property
    def fastapi_gateway_available(self) -> bool:
        return bool(
            self._client is not None
            and self._base_url is not None
            and self._fastapi_gateway_url is not None
            and self._fastapi_gateway_namespace is not None
            and self._fastapi_gateway_pod is not None
            and self._fastapi_gateway_template_id is not None
        )

    @property
    def available(self) -> bool:
        return (
            self.cluster_overview_available
            or self.opencode_activity_available
            or self.opencode_runner_available
            or self.fastapi_gateway_available
        )

    def is_tool_available(self, tool_name: Any) -> bool:
        if tool_name == CLUSTER_OVERVIEW_TOOL_NAME:
            return self.cluster_overview_available
        if tool_name == OPENCODE_ACTIVITY_TOOL_NAME:
            return self.opencode_activity_available
        if tool_name == OPENCODE_RUNNER_TOOL_NAME:
            return self.opencode_runner_available
        if tool_name == FASTAPI_GATEWAY_TOOL_NAME:
            return self.fastapi_gateway_available
        return False

    def available_tool_specs(self) -> List[Dict[str, Any]]:
        return available_tool_specs(
            include_cluster=self.cluster_overview_available,
            include_opencode=self.opencode_activity_available,
            include_opencode_runner=self.opencode_runner_available,
            include_fastapi_gateway=self.fastapi_gateway_available,
        )

    @property
    def launches_executed(self) -> int:
        return self._launches_executed

    def reset_launches_executed(self) -> None:
        self._launches_executed = 0

    @property
    def cluster_context(self) -> Optional[str]:
        return self._cluster_context

    @property
    def opencode_database_path(self) -> Optional[str]:
        return self._opencode_database_path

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
        *,
        counts_as_inspection_launch: bool = False,
    ) -> Any:
        method = getattr(self._client, method_name, None)
        if not callable(method):
            raise AwxInspectionError("failed")
        remaining = self._remaining(budget, deadline_at)
        if remaining <= 0.0:
            raise asyncio.TimeoutError()
        if counts_as_inspection_launch:
            self._launches_executed += 1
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
        self,
        code: str,
        now: Callable[[], str],
        *,
        template_id: int = KUBERNETES_TEMPLATE_ID,
        target: Optional[str] = None,
        scope: Literal["job", "events"] = "events",
    ) -> InspectionEnvelope:
        observed_at = _safe_now(now)
        if code == "missing_template":
            status = "unavailable"
            warning = "AWX job template {} is unavailable.".format(template_id)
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
            if scope == "job":
                warning = "AWX inspection job was unavailable."
            else:
                warning = "AWX job-event data was unavailable."
        elif code == "malformed_response":
            status = "error"
            if scope == "job":
                warning = "AWX inspection job data was malformed."
            else:
                warning = "AWX job-event data was malformed."
        elif code == "unapproved_template":
            status = "error"
            warning = "AWX supplemental inspection request was rejected."
        else:
            status = "error"
            warning = "AWX supplemental inspection failed."
        return InspectionEnvelope(
            status=status,
            target=target if target is not None else self._target(),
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

    async def _execute_inspection_job(
        self,
        entry: InspectionAllowlistEntry,
        extra_vars: Dict[str, Any],
        now: Callable[[], str],
        budget: RequestBudget,
        deadline_at: Optional[float],
        target: str,
    ) -> Tuple[
        Optional[Tuple[str, Optional[str], Any]], Optional[InspectionEnvelope]
    ]:
        if self._remaining(budget, deadline_at) <= 0.0:
            return None, self._error_envelope(
                "timed_out",
                now,
                template_id=entry.template_id,
                target=target,
            )
        try:
            launch = await self._call(
                "launch_approved_inspection_job",
                (entry.template_id, extra_vars),
                budget,
                deadline_at,
                counts_as_inspection_launch=True,
            )
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            logger.warning("AWX supplemental inspection launch failed")
            return None, self._error_envelope(
                self._code_for_exception(exc),
                now,
                template_id=entry.template_id,
                target=target,
                scope="job",
            )
        if not isinstance(launch, Mapping):
            return None, self._error_envelope(
                "malformed_response",
                now,
                template_id=entry.template_id,
                target=target,
                scope="job",
            )
        job_id = _normalize_job_id(launch.get("id"))
        if job_id is None:
            return None, self._error_envelope(
                "malformed_response",
                now,
                template_id=entry.template_id,
                target=target,
                scope="job",
            )
        status_value = launch.get("status")
        if status_value is not None and not isinstance(status_value, str):
            return None, self._error_envelope(
                "malformed_response",
                now,
                template_id=entry.template_id,
                target=target,
                scope="job",
            )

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
                return None, self._error_envelope(
                    "timed_out",
                    now,
                    template_id=entry.template_id,
                    target=target,
                )
            remaining = self._remaining(budget, deadline_at)
            if remaining <= 0.0:
                return None, self._error_envelope(
                    "timed_out",
                    now,
                    template_id=entry.template_id,
                    target=target,
                )
            await self._sleep(min(self._poll_interval, remaining))
            try:
                status_payload = await self._call(
                    "fetch_job_status", (job_id,), budget, deadline_at
                )
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                logger.warning("AWX supplemental inspection status lookup failed")
                return None, self._error_envelope(
                    self._code_for_exception(exc),
                    now,
                    template_id=entry.template_id,
                    target=target,
                    scope="job",
                )
            if not isinstance(status_payload, Mapping):
                return None, self._error_envelope(
                    "malformed_response",
                    now,
                    template_id=entry.template_id,
                    target=target,
                    scope="job",
                )
            status_value = status_payload.get("status")
            if status_value is not None and not isinstance(status_value, str):
                return None, self._error_envelope(
                    "malformed_response",
                    now,
                    template_id=entry.template_id,
                    target=target,
                    scope="job",
                )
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
            envelope = self._error_envelope(
                code,
                now,
                template_id=entry.template_id,
                target=target,
                scope="events",
            )
            if status_value in terminal_failure:
                envelope.warnings.append(
                    "AWX inspection job did not complete successfully."
                )
                envelope.status = "error"
            return None, envelope
        return (job_id, status_value, events_payload), None

    def _prove_activity_binding(
        self,
        afk_run_id: str,
        execution_bindings: Optional[List[Mapping[str, Any]]],
        evidence: Optional[List[Mapping[str, Any]]],
        *,
        label: str = "OpenCode activity",
        uncertainties: Optional[List[Mapping[str, Any]]] = None,
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        bindings = execution_bindings if isinstance(execution_bindings, list) else []
        matching: List[Mapping[str, Any]] = []
        foreign = False
        for binding in bindings:
            if not isinstance(binding, Mapping):
                continue
            if binding.get("afk_run_id") != afk_run_id:
                foreign = True
                continue
            if binding.get("status") != "established":
                continue
            matching.append(binding)
        if foreign:
            return (
                None,
                None,
                "{} session binding referenced a different AFK run.".format(label),
            )
        if not matching:
            return (
                None,
                None,
                "{} session binding was not established for "
                "the requested AFK run.".format(label),
            )
        if self._bindings_conflict(matching, uncertainties):
            return (
                None,
                None,
                "{} session binding was conflicting and was not proven.".format(
                    label
                ),
            )
        if not isinstance(evidence, list):
            return None, None, "{} session binding was not proven.".format(label)
        evidence_by_id: Dict[str, Mapping[str, Any]] = {}
        for item in evidence:
            if isinstance(item, Mapping) and isinstance(
                item.get("evidence_id"), str
            ):
                evidence_by_id[item["evidence_id"]] = item
        targets = set()
        saw_awx_binding = False
        missing_session = False
        invalid_binding = False
        for binding in matching:
            if binding.get("source") != "awx":
                continue
            saw_awx_binding = True
            execution_id = binding.get("execution_id")
            if not isinstance(execution_id, str) or not execution_id.strip():
                invalid_binding = True
                continue
            session_id = validate_inspection_session_id(binding.get("session_id"))
            if session_id is None:
                missing_session = True
                continue
            evidence_ids = binding.get("evidence_ids")
            if not isinstance(evidence_ids, list) or not evidence_ids:
                invalid_binding = True
                continue
            linked = False
            for evidence_id in evidence_ids:
                item = evidence_by_id.get(evidence_id)
                if not isinstance(item, Mapping):
                    continue
                if item.get("source") != "awx":
                    continue
                identity = item.get("identity")
                if (
                    isinstance(identity, Mapping)
                    and identity.get("afk_run_id") == afk_run_id
                    and identity.get("execution_id") == execution_id
                ):
                    linked = True
                    break
            if not linked:
                invalid_binding = True
                continue
            targets.add((execution_id, session_id))
        if not saw_awx_binding:
            return None, None, "{} session binding was not proven.".format(label)
        if not targets:
            if missing_session:
                return (
                    None,
                    None,
                    "{} session binding was not proven: AWX binding had no "
                    "valid session attribution.".format(label),
                )
            if invalid_binding:
                return (
                    None,
                    None,
                    "{} session binding was not proven: AWX evidence did not "
                    "match the execution.".format(label),
                )
            return None, None, "{} session binding was not proven.".format(label)
        if len(targets) != 1:
            return (
                None,
                None,
                "{} session binding was ambiguous.".format(label),
            )
        execution_id, session_id = next(iter(targets))
        return execution_id, session_id, None

    @staticmethod
    def _bindings_conflict(
        bindings: List[Mapping[str, Any]],
        uncertainties: Optional[List[Mapping[str, Any]]],
    ) -> bool:
        if isinstance(uncertainties, list):
            for item in uncertainties:
                if (
                    isinstance(item, Mapping)
                    and item.get("topic") == "execution_binding"
                    and item.get("state") == "conflicting"
                ):
                    return True
        by_execution: Dict[str, set] = {}
        by_job: Dict[str, set] = {}
        for binding in bindings:
            execution_id = binding.get("execution_id")
            job_id = binding.get("job_id")
            session_id = binding.get("session_id")
            execution_value = (
                execution_id
                if isinstance(execution_id, str) and execution_id.strip()
                else None
            )
            job_value = (
                job_id if isinstance(job_id, str) and job_id.strip() else None
            )
            session_value = (
                session_id
                if isinstance(session_id, str) and session_id.strip()
                else None
            )
            if execution_value is not None:
                by_execution.setdefault(execution_value, set()).add(
                    (job_value, session_value)
                )
            if job_value is not None:
                by_job.setdefault(job_value, set()).add(
                    (execution_value, session_value)
                )
        for groups in (by_execution, by_job):
            for candidates in groups.values():
                items = list(candidates)
                for index, left in enumerate(items):
                    for right in items[index + 1 :]:
                        for left_value, right_value in zip(left, right):
                            if (
                                left_value is not None
                                and right_value is not None
                                and left_value != right_value
                            ):
                                return True
        return False

    async def inspect_opencode_activity(
        self,
        afk_run_id: str,
        *,
        execution_bindings: Optional[List[Mapping[str, Any]]] = None,
        evidence: Optional[List[Mapping[str, Any]]] = None,
        uncertainties: Optional[List[Mapping[str, Any]]] = None,
        budget: Optional[RequestBudget] = None,
        deadline_at: Optional[float] = None,
    ) -> InspectionEnvelope:
        now = lambda: _safe_now(self._now)
        if not self.opencode_activity_available or budget is None:
            return InspectionEnvelope(
                status="unavailable",
                target="unconfigured",
                observed_at=now(),
                evidence=[],
                warnings=["OpenCode activity inspection is not configured."],
            )
        execution_id, session_id, binding_warning = self._prove_activity_binding(
            afk_run_id,
            execution_bindings,
            evidence,
            uncertainties=uncertainties,
        )
        if (
            binding_warning is not None
            or session_id is None
            or execution_id is None
        ):
            warning = binding_warning or (
                "OpenCode activity session binding was not proven."
            )
            return InspectionEnvelope(
                status=(
                    "error"
                    if "ambiguous" in warning or "conflicting" in warning
                    else "unavailable"
                ),
                target="unproven",
                observed_at=now(),
                evidence=[],
                warnings=[warning],
            )
        entry = INSPECTION_ALLOWLIST[OPENCODE_ACTIVITY_TOOL_NAME]
        target = session_id
        extra_vars = {
            "query": entry.query,
            "database_path": self._opencode_database_path,
            "session_id": session_id,
        }
        result, error = await self._execute_inspection_job(
            entry, extra_vars, now, budget, deadline_at, target
        )
        if error is not None:
            return error
        assert result is not None
        job_id, status_value, events_payload = result
        evidence_items, observed_at, warnings, malformed, _matched = (
            normalize_opencode_activity_events(
                afk_run_id=afk_run_id,
                execution_id=execution_id,
                database_path=self._opencode_database_path,
                session_id=session_id,
                job_id=job_id,
                base_url=self._base_url,
                payload=events_payload,
                now=lambda: _safe_now(self._now),
                playbook=entry.playbook,
            )
        )
        if evidence_items:
            status = "partial" if malformed else "ok"
        else:
            status = "error" if malformed else "unavailable"
        terminal_failure = ("failed", "error", "canceled", "cancelled", "timed_out")
        if status_value in terminal_failure:
            warnings.append("AWX inspection job did not complete successfully.")
            status = "partial" if evidence_items else "error"
        return InspectionEnvelope(
            status=status,
            target=target,
            observed_at=observed_at,
            evidence=evidence_items,
            warnings=warnings,
        )

    async def inspect_opencode_runner(
        self,
        afk_run_id: str,
        *,
        execution_bindings: Optional[List[Mapping[str, Any]]] = None,
        evidence: Optional[List[Mapping[str, Any]]] = None,
        uncertainties: Optional[List[Mapping[str, Any]]] = None,
        budget: Optional[RequestBudget] = None,
        deadline_at: Optional[float] = None,
    ) -> InspectionEnvelope:
        now = lambda: _safe_now(self._now)
        if not self.opencode_runner_available or budget is None:
            return InspectionEnvelope(
                status="unavailable",
                target="unconfigured",
                observed_at=now(),
                evidence=[],
                warnings=["OpenCode runner inspection is not configured."],
            )
        execution_id, session_id, binding_warning = self._prove_activity_binding(
            afk_run_id,
            execution_bindings,
            evidence,
            label="OpenCode runner",
            uncertainties=uncertainties,
        )
        if (
            binding_warning is not None
            or session_id is None
            or execution_id is None
        ):
            warning = binding_warning or (
                "OpenCode runner session binding was not proven."
            )
            return InspectionEnvelope(
                status=(
                    "error"
                    if "ambiguous" in warning or "conflicting" in warning
                    else "unavailable"
                ),
                target="unproven",
                observed_at=now(),
                evidence=[],
                warnings=[warning],
            )
        entry = INSPECTION_ALLOWLIST[OPENCODE_RUNNER_TOOL_NAME]
        target = session_id
        extra_vars = {
            "query": entry.query,
            "session_id": session_id,
        }
        result, error = await self._execute_inspection_job(
            entry, extra_vars, now, budget, deadline_at, target
        )
        if error is not None:
            return error
        assert result is not None
        job_id, status_value, events_payload = result
        evidence_items, observed_at, warnings, malformed, _matched = (
            normalize_opencode_runner_events(
                afk_run_id=afk_run_id,
                execution_id=execution_id,
                session_id=session_id,
                job_id=job_id,
                base_url=self._base_url,
                payload=events_payload,
                now=lambda: _safe_now(self._now),
                playbook=entry.playbook,
            )
        )
        if evidence_items:
            status = "partial" if malformed else "ok"
        else:
            status = "error" if malformed else "unavailable"
        terminal_failure = ("failed", "error", "canceled", "cancelled", "timed_out")
        if status_value in terminal_failure:
            warnings.append("AWX inspection job did not complete successfully.")
            status = "partial" if evidence_items else "error"
        return InspectionEnvelope(
            status=status,
            target=target,
            observed_at=observed_at,
            evidence=evidence_items,
            warnings=warnings,
        )

    async def inspect_fastapi_gateway(
        self,
        afk_run_id: str,
        *,
        budget: Optional[RequestBudget] = None,
        deadline_at: Optional[float] = None,
    ) -> InspectionEnvelope:
        now = lambda: _safe_now(self._now)
        if not self.fastapi_gateway_available or budget is None:
            return InspectionEnvelope(
                status="unavailable",
                target=self._fastapi_gateway_url or "unconfigured",
                observed_at=now(),
                evidence=[],
                warnings=["FastAPI Gateway inspection is not configured."],
            )
        template_id = self._fastapi_gateway_template_id
        assert template_id is not None
        entry = replace(FASTAPI_GATEWAY_ENTRY, template_id=template_id)
        target = self._fastapi_gateway_url
        extra_vars = {
            "query": entry.query,
            "gateway_url": self._fastapi_gateway_url,
            "namespace": self._fastapi_gateway_namespace,
            "pod": self._fastapi_gateway_pod,
        }
        result, error = await self._execute_inspection_job(
            entry, extra_vars, now, budget, deadline_at, target
        )
        if error is not None:
            return error
        assert result is not None
        job_id, status_value, events_payload = result
        evidence, observed_at, warnings, malformed, _matched = (
            normalize_fastapi_gateway_events(
                afk_run_id=afk_run_id,
                gateway_url=self._fastapi_gateway_url,
                namespace=self._fastapi_gateway_namespace,
                pod=self._fastapi_gateway_pod,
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
        terminal_failure = ("failed", "error", "canceled", "cancelled", "timed_out")
        if status_value in terminal_failure:
            warnings.append("AWX inspection job did not complete successfully.")
            status = "partial" if evidence else "error"
        return InspectionEnvelope(
            status=status,
            target=target,
            observed_at=observed_at,
            evidence=evidence,
            warnings=warnings,
        )

    async def inspect_cluster_overview(
        self,
        afk_run_id: str,
        *,
        budget: Optional[RequestBudget] = None,
        deadline_at: Optional[float] = None,
    ) -> InspectionEnvelope:
        now = lambda: _safe_now(self._now)
        if not self.cluster_overview_available or budget is None:
            return InspectionEnvelope(
                status="unavailable",
                target=self._target(),
                observed_at=now(),
                evidence=[],
                warnings=["Kubernetes inspection is not configured."],
            )
        entry = INSPECTION_ALLOWLIST[CLUSTER_OVERVIEW_TOOL_NAME]
        target = self._target()
        extra_vars = {
            "query": entry.query,
            "cluster_context": self._cluster_context,
        }
        result, error = await self._execute_inspection_job(
            entry, extra_vars, now, budget, deadline_at, target
        )
        if error is not None:
            return error
        assert result is not None
        job_id, status_value, events_payload = result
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
        terminal_failure = ("failed", "error", "canceled", "cancelled", "timed_out")
        if status_value in terminal_failure:
            warnings.append("AWX inspection job did not complete successfully.")
            status = "partial" if evidence else "error"
        return InspectionEnvelope(
            status=status,
            target=target,
            observed_at=observed_at,
            evidence=evidence,
            warnings=warnings,
        )
