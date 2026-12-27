"""Deterministic, pure-Python decision rules for AFK run investigations.

The rule table only transforms evidence, execution bindings, source states and
uncertainties into an advisory decision and failure stage. It performs no
network calls, model calls, clock reads, random choices or writes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

SCHEMA_VERSION = "1.0"
# Response documents gained the versioned structured summary in contract 1.1;
# requests and error documents remain on contract 1.0.
RESPONSE_SCHEMA_VERSION = "1.1"

DECISION_CATEGORIES: Tuple[str, ...] = (
    "no_failure_detected",
    "failure_detected",
    "execution_timed_out",
    "execution_in_progress",
    "insufficient_evidence",
    "conflicting_evidence",
    "unknown",
)
RECOMMENDED_ACTIONS: Tuple[str, ...] = (
    "no_action",
    "inspect_failure",
    "inspect_timeout",
    "monitor_execution",
    "collect_missing_evidence",
    "manual_review",
)
CATEGORY_ACTIONS: Dict[str, str] = {
    "no_failure_detected": "no_action",
    "failure_detected": "inspect_failure",
    "execution_timed_out": "inspect_timeout",
    "execution_in_progress": "monitor_execution",
    "insufficient_evidence": "collect_missing_evidence",
    "conflicting_evidence": "manual_review",
    "unknown": "manual_review",
}
FAILURE_STAGES: Tuple[str, ...] = ("gateway", "awx", "afk_run", "execution", "none")

KNOWN_SOURCES = frozenset(("gateway", "awx"))
SUPPLEMENTAL_FACT_KINDS = frozenset(("inspection_result",))
KNOWN_FACT_KINDS = frozenset(
    ("run_status", "run_outcome", "execution_status", "failure_stage")
) | SUPPLEMENTAL_FACT_KINDS
KNOWN_FACT_STATES = frozenset(
    ("established", "unknown", "not_established", "conflicting", "ambiguous")
)
ALLOWED_FACT_VALUES = {
    "run_status": frozenset(("succeeded", "failed", "running", "pending", "cancelled")),
    "run_outcome": frozenset(("merged", "closed", "abandoned", "open")),
    "execution_status": frozenset(
        ("succeeded", "failed", "running", "pending", "cancelled", "timed_out")
    ),
    "failure_stage": frozenset(("gateway", "awx", "afk_run", "execution", "none")),
}
SUCCESS_STATUS_VALUES = frozenset(("succeeded", "merged"))
IN_PROGRESS_STATUS_VALUES = frozenset(("running", "pending", "open"))
# Gateway exposes coarse execution outcomes while AWX exposes detailed job
# statuses for the same execution. Compatible execution_status values share a
# conflict-grouping class so cross-source observations do not fail closed.
COMPATIBLE_EXECUTION_STATUS_CLASSES: Dict[str, str] = {
    "running": "in_progress",
    "pending": "in_progress",
    "failed": "terminal_failure",
    "timed_out": "terminal_failure",
}
KNOWN_BINDING_STATUSES = frozenset(
    ("established", "missing", "unknown", "conflicting", "ambiguous")
)
KNOWN_SOURCE_STATUSES = frozenset(
    ("answered_with_match", "answered_no_match", "unavailable", "failed", "timed_out")
)
KNOWN_UNCERTAINTY_STATES = frozenset(
    ("unknown", "not_established", "missing", "conflicting", "ambiguous")
)
KNOWN_UNCERTAINTY_TOPICS = frozenset(
    ("evidence", "failure_stage", "decision_category", "execution_binding", "execution_outcome")
)


def _as_list(value: Any) -> List[Any]:
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _sorted_ids(values: Iterable[Any]) -> List[str]:
    ids: Set[str] = set()
    for value in values:
        if _non_empty_str(value):
            ids.add(value)
    return sorted(ids)


def _compatible_fact_group_value(fact_kind: Any, fact_value: Any) -> Any:
    if fact_kind == "execution_status" and isinstance(fact_value, str):
        return COMPATIBLE_EXECUTION_STATUS_CLASSES.get(fact_value, fact_value)
    return fact_value


@dataclass
class _Context:
    has_conflict: bool = False
    conflict_ids: Set[str] = field(default_factory=set)
    has_unsupported: bool = False
    unsupported_ids: Set[str] = field(default_factory=set)
    has_unresolved: bool = False
    unresolved_ids: Set[str] = field(default_factory=set)
    has_source_failure: bool = False
    has_source_no_match: bool = False
    all_sources_answered_with_match: bool = False
    all_evidence_ids: Set[str] = field(default_factory=set)
    established_ids: Set[str] = field(default_factory=set)
    failed_execution_ids: Set[str] = field(default_factory=set)
    failed_run_ids: Set[str] = field(default_factory=set)
    timed_out_ids: Set[str] = field(default_factory=set)
    in_progress_ids: Set[str] = field(default_factory=set)
    success_status_ids: Set[str] = field(default_factory=set)
    status_values: Set[str] = field(default_factory=set)
    failure_stage_values: Dict[str, Set[str]] = field(default_factory=dict)

    @property
    def failure_ids(self) -> Set[str]:
        ids: Set[str] = set(self.failed_execution_ids) | set(self.failed_run_ids)
        for value, value_ids in self.failure_stage_values.items():
            if value != "none":
                ids.update(value_ids)
        return ids


def _build_context(
    evidence: Iterable[Any],
    execution_bindings: Iterable[Any],
    source_states: Iterable[Any],
    uncertainties: Iterable[Any],
) -> _Context:
    ctx = _Context()
    fact_groups: Dict[Tuple[str, Optional[str], str], Dict[str, Set[str]]] = {}
    seen_binding_ids: Dict[str, Tuple[Any, ...]] = {}
    established_bindings: Dict[Tuple[str, str], Set[Tuple[Optional[str], Optional[str]]]] = {}
    established_binding_evidence: Dict[Tuple[str, str], Set[str]] = {}

    for item in _as_list(evidence):
        if not isinstance(item, dict):
            ctx.has_unsupported = True
            continue
        evidence_id = item.get("evidence_id")
        if _non_empty_str(evidence_id):
            ctx.all_evidence_ids.add(evidence_id)
        unsupported = False
        source = item.get("source")
        fact_kind = item.get("fact_kind")
        is_supplemental = fact_kind in SUPPLEMENTAL_FACT_KINDS
        fact_state = item.get("fact_state")
        fact_value = item.get("fact_value")
        identity = item.get("identity")
        run_id: Optional[str] = None
        execution_id: Optional[str] = None

        if not _non_empty_str(evidence_id):
            unsupported = True
        if source not in KNOWN_SOURCES:
            unsupported = True
        if fact_kind not in KNOWN_FACT_KINDS:
            unsupported = True
        if fact_state not in KNOWN_FACT_STATES:
            unsupported = True
        if not isinstance(identity, dict):
            unsupported = True
        else:
            run_id = identity.get("afk_run_id")
            execution_id = identity.get("execution_id")
            if not _non_empty_str(run_id):
                unsupported = True
            if fact_kind == "execution_status":
                if not _non_empty_str(execution_id):
                    unsupported = True
            elif fact_kind in ("run_status", "run_outcome"):
                if execution_id is not None:
                    unsupported = True
            elif execution_id is not None and not _non_empty_str(execution_id):
                unsupported = True

        if fact_state == "established":
            if is_supplemental:
                if not (
                    _non_empty_str(fact_value)
                    and isinstance(fact_value, str)
                    and len(fact_value) <= 512
                ):
                    unsupported = True
            else:
                allowed = ALLOWED_FACT_VALUES.get(fact_kind) if isinstance(fact_kind, str) else None
                if allowed is None or fact_value not in allowed:
                    unsupported = True
        elif fact_state in KNOWN_FACT_STATES and fact_value is not None:
            unsupported = True

        if unsupported:
            ctx.has_unsupported = True
            if _non_empty_str(evidence_id):
                ctx.unsupported_ids.add(evidence_id)
            continue

        if is_supplemental:
            # Supplemental inspection evidence is informational only and never
            # participates in deterministic decisions or failure stages.
            continue

        ctx.established_ids.add(evidence_id) if fact_state == "established" else None
        if fact_state in ("conflicting", "ambiguous"):
            ctx.has_conflict = True
            ctx.conflict_ids.add(evidence_id)
            continue
        if fact_state in ("unknown", "not_established"):
            ctx.has_unresolved = True
            ctx.unresolved_ids.add(evidence_id)
            continue

        # Established fact.
        fact_groups.setdefault((run_id or "", execution_id, fact_kind), {}).setdefault(
            _compatible_fact_group_value(fact_kind, fact_value), set()
        ).add(evidence_id)
        if fact_kind in ("run_status", "run_outcome", "execution_status"):
            ctx.status_values.add(fact_value)
            if fact_value in SUCCESS_STATUS_VALUES:
                ctx.success_status_ids.add(evidence_id)
            elif fact_value == "failed":
                if fact_kind == "execution_status":
                    ctx.failed_execution_ids.add(evidence_id)
                else:
                    ctx.failed_run_ids.add(evidence_id)
            elif fact_value == "abandoned" and fact_kind == "run_outcome":
                ctx.failed_run_ids.add(evidence_id)
            elif fact_value == "timed_out" and fact_kind == "execution_status":
                ctx.timed_out_ids.add(evidence_id)
            elif fact_value in IN_PROGRESS_STATUS_VALUES:
                ctx.in_progress_ids.add(evidence_id)
        elif fact_kind == "failure_stage":
            ctx.failure_stage_values.setdefault(fact_value, set()).add(evidence_id)

    for (_, _, fact_kind), group in fact_groups.items():
        if len(group) > 1:
            ctx.has_conflict = True
            for ids in group.values():
                ctx.conflict_ids.update(ids)
            continue
        if fact_kind == "execution_status":
            terminal_failure_ids = group.get(
                COMPATIBLE_EXECUTION_STATUS_CLASSES["timed_out"]
            )
            if terminal_failure_ids and terminal_failure_ids & ctx.timed_out_ids:
                # Gateway's coarse `failed` outcome and AWX's specific
                # `timed_out` job status are compatible terminal-failure
                # observations of the same execution; the timeout
                # classification applies to the whole compatible group.
                ctx.failed_execution_ids.difference_update(terminal_failure_ids)
                ctx.timed_out_ids.update(terminal_failure_ids)

    distinct_non_none_stages = [
        value for value in ctx.failure_stage_values.keys() if value != "none"
    ]
    if len(distinct_non_none_stages) > 1:
        ctx.has_conflict = True
        for value in distinct_non_none_stages:
            ctx.conflict_ids.update(ctx.failure_stage_values[value])
    if "none" in ctx.failure_stage_values and (
        ctx.failed_execution_ids or ctx.failed_run_ids or ctx.timed_out_ids
    ):
        ctx.has_conflict = True
        ctx.conflict_ids.update(ctx.failure_stage_values["none"])
        ctx.conflict_ids.update(ctx.failed_execution_ids)
        ctx.conflict_ids.update(ctx.failed_run_ids)
        ctx.conflict_ids.update(ctx.timed_out_ids)

    for item in _as_list(execution_bindings):
        if not isinstance(item, dict):
            ctx.has_unsupported = True
            continue
        binding_id = item.get("binding_id")
        evidence_ids = [
            ref for ref in _as_list(item.get("evidence_ids")) if _non_empty_str(ref)
        ]
        status = item.get("status")
        source = item.get("source")
        run_id = item.get("afk_run_id")
        execution_id = item.get("execution_id")
        job_id = item.get("job_id")
        session_id = item.get("session_id")
        source_link = item.get("source_link")
        unsupported = (
            not _non_empty_str(binding_id)
            or status not in KNOWN_BINDING_STATUSES
            or source not in KNOWN_SOURCES
            or not _non_empty_str(run_id)
            or not _non_empty_str(execution_id)
            or (job_id is not None and not _non_empty_str(job_id))
            or (session_id is not None and not _non_empty_str(session_id))
            or (source_link is not None and not _non_empty_str(source_link))
        )
        if status == "established":
            if (job_id is None and session_id is None) or source_link is None or not evidence_ids:
                unsupported = True
        elif status in KNOWN_BINDING_STATUSES:
            if job_id is not None or session_id is not None or source_link is not None:
                unsupported = True
        if unsupported:
            ctx.has_unsupported = True
            ctx.unsupported_ids.update(evidence_ids)
            continue

        fingerprint = (
            run_id,
            execution_id,
            job_id,
            session_id,
            status,
            source,
            source_link,
            tuple(sorted(evidence_ids)),
        )
        if binding_id in seen_binding_ids and seen_binding_ids[binding_id] != fingerprint:
            ctx.has_conflict = True
            ctx.conflict_ids.update(evidence_ids)
        else:
            seen_binding_ids[binding_id] = fingerprint

        if status in ("conflicting", "ambiguous"):
            ctx.has_conflict = True
            ctx.conflict_ids.update(evidence_ids)
        elif status in ("missing", "unknown"):
            ctx.has_unresolved = True
            ctx.unresolved_ids.update(evidence_ids)
        elif status == "established":
            key = (run_id, execution_id)
            established_bindings.setdefault(key, set()).add((job_id, session_id))
            established_binding_evidence.setdefault(key, set()).update(evidence_ids)

    for key, candidates in established_bindings.items():
        if len(candidates) > 1:
            ctx.has_conflict = True
            ctx.conflict_ids.update(established_binding_evidence.get(key, set()))

    for item in _as_list(uncertainties):
        if not isinstance(item, dict):
            ctx.has_unsupported = True
            continue
        evidence_ids = [
            ref for ref in _as_list(item.get("evidence_ids")) if _non_empty_str(ref)
        ]
        state = item.get("state")
        topic = item.get("topic")
        detail = item.get("detail")
        unsupported = (
            state not in KNOWN_UNCERTAINTY_STATES
            or topic not in KNOWN_UNCERTAINTY_TOPICS
            or (detail is not None and not _non_empty_str(detail))
        )
        if unsupported:
            ctx.has_unsupported = True
            ctx.unsupported_ids.update(evidence_ids)
            continue
        if state in ("conflicting", "ambiguous"):
            ctx.has_conflict = True
            ctx.conflict_ids.update(evidence_ids)
        else:
            ctx.has_unresolved = True
            ctx.unresolved_ids.update(evidence_ids)

    seen_source_statuses: Dict[str, str] = {}
    for item in _as_list(source_states):
        if not isinstance(item, dict):
            ctx.has_unsupported = True
            continue
        source = item.get("source")
        status = item.get("status")
        detail = item.get("detail")
        if (
            source not in KNOWN_SOURCES
            or status not in KNOWN_SOURCE_STATUSES
            or (detail is not None and not _non_empty_str(detail))
        ):
            ctx.has_unsupported = True
            continue
        if source in seen_source_statuses and seen_source_statuses[source] != status:
            ctx.has_conflict = True
        seen_source_statuses[source] = status
        if status in ("unavailable", "failed", "timed_out"):
            ctx.has_source_failure = True
        elif status == "answered_no_match":
            ctx.has_source_no_match = True

    ctx.all_sources_answered_with_match = bool(seen_source_statuses) and all(
        status == "answered_with_match"
        for status in seen_source_statuses.values()
    )
    return ctx


def _match_conflict(ctx: _Context) -> Optional[List[str]]:
    return _sorted_ids(ctx.conflict_ids) if ctx.has_conflict else None


def _match_unsupported(ctx: _Context) -> Optional[List[str]]:
    return _sorted_ids(ctx.unsupported_ids) if ctx.has_unsupported else None


def _match_failure(ctx: _Context) -> Optional[List[str]]:
    ids = ctx.failure_ids
    return _sorted_ids(ids) if ids else None


def _match_timeout(ctx: _Context) -> Optional[List[str]]:
    return _sorted_ids(ctx.timed_out_ids) if ctx.timed_out_ids else None


def _match_source_failure(ctx: _Context) -> Optional[List[str]]:
    return [] if ctx.has_source_failure else None


def _match_unresolved(ctx: _Context) -> Optional[List[str]]:
    return _sorted_ids(ctx.unresolved_ids) if ctx.has_unresolved else None


def _match_no_match(ctx: _Context) -> Optional[List[str]]:
    return [] if ctx.has_source_no_match else None


def _match_in_progress(ctx: _Context) -> Optional[List[str]]:
    if not ctx.in_progress_ids or not ctx.all_sources_answered_with_match:
        return None
    return _sorted_ids(ctx.in_progress_ids)


def _match_no_failure(ctx: _Context) -> Optional[List[str]]:
    if not ctx.all_sources_answered_with_match:
        return None
    if not ctx.status_values or not ctx.status_values.issubset(SUCCESS_STATUS_VALUES):
        return None
    if ctx.has_unresolved:
        return None
    return _sorted_ids(ctx.established_ids)


def _match_unknown(ctx: _Context) -> List[str]:
    return _sorted_ids(ctx.all_evidence_ids | ctx.unresolved_ids | ctx.unsupported_ids)


@dataclass(frozen=True)
class Rule:
    rule_id: str
    category: str
    recommended_action: str
    description: str
    matcher: Callable[[_Context], Optional[List[str]]]


RULE_TABLE: Tuple[Rule, ...] = (
    Rule(
        "conflict.fail_closed",
        "conflicting_evidence",
        "manual_review",
        "Conflicting or ambiguous facts, bindings or source states fail closed.",
        _match_conflict,
    ),
    Rule(
        "unsupported.fail_closed",
        "unknown",
        "manual_review",
        "Malformed or unsupported evidence fails closed to unknown.",
        _match_unsupported,
    ),
    Rule(
        "failure.detected",
        "failure_detected",
        "inspect_failure",
        "Established failed execution, failed run or non-none failure stage.",
        _match_failure,
    ),
    Rule(
        "execution.timed_out",
        "execution_timed_out",
        "inspect_timeout",
        "Established timed-out execution.",
        _match_timeout,
    ),
    Rule(
        "source.unavailable",
        "insufficient_evidence",
        "collect_missing_evidence",
        "A source was unavailable, failed or timed out.",
        _match_source_failure,
    ),
    Rule(
        "evidence.unresolved",
        "unknown",
        "manual_review",
        "Evidence is explicitly unknown, not established or unbound.",
        _match_unresolved,
    ),
    Rule(
        "source.no_match",
        "insufficient_evidence",
        "collect_missing_evidence",
        "A source answered with no matching evidence.",
        _match_no_match,
    ),
    Rule(
        "execution.in_progress",
        "execution_in_progress",
        "monitor_execution",
        "Established running or pending execution with complete source answers.",
        _match_in_progress,
    ),
    Rule(
        "no_failure.clean",
        "no_failure_detected",
        "no_action",
        "All answers matched and established status facts are successful.",
        _match_no_failure,
    ),
    Rule(
        "unknown.fail_closed",
        "unknown",
        "manual_review",
        "Unsupported or insufficient combination fails closed to unknown.",
        _match_unknown,
    ),
)
RULE_IDS: Tuple[str, ...] = tuple(rule.rule_id for rule in RULE_TABLE)


def evaluate(
    evidence: Iterable[Any],
    execution_bindings: Iterable[Any],
    source_states: Iterable[Any],
    uncertainties: Iterable[Any],
) -> Dict[str, Any]:
    """Return the advisory deterministic decision for one investigation."""
    ctx = _build_context(evidence, execution_bindings, source_states, uncertainties)
    for rule in RULE_TABLE:
        basis = rule.matcher(ctx)
        if basis is not None:
            return {
                "category": rule.category,
                "recommended_action": rule.recommended_action,
                "advisory_only": True,
                "authorizes_action": False,
                "rule_id": rule.rule_id,
                "basis_evidence_ids": _sorted_ids(basis),
            }
    # RULE_TABLE ends with unknown.fail_closed; this is a defensive fail-closed path.
    return {
        "category": "unknown",
        "recommended_action": "manual_review",
        "advisory_only": True,
        "authorizes_action": False,
        "rule_id": "unknown.fail_closed",
        "basis_evidence_ids": [],
    }


def derive_failure_stage(
    evidence: Iterable[Any],
    execution_bindings: Iterable[Any],
    source_states: Iterable[Any],
    uncertainties: Iterable[Any],
) -> Dict[str, Any]:
    """Derive the run-level failure stage, or mark it explicitly unknown."""
    ctx = _build_context(evidence, execution_bindings, source_states, uncertainties)
    if ctx.has_conflict or ctx.has_unsupported:
        return {"status": "unknown", "value": None, "evidence_ids": []}

    non_none_stages = {
        value: ids
        for value, ids in ctx.failure_stage_values.items()
        if value != "none"
    }
    if non_none_stages:
        if len(non_none_stages) != 1:
            return {"status": "unknown", "value": None, "evidence_ids": []}
        value, ids = next(iter(non_none_stages.items()))
        return {"status": "established", "value": value, "evidence_ids": _sorted_ids(ids)}

    none_ids = ctx.failure_stage_values.get("none", set())
    has_failure_status = bool(
        ctx.failed_execution_ids or ctx.failed_run_ids or ctx.timed_out_ids
    )
    if none_ids and not has_failure_status:
        return {"status": "established", "value": "none", "evidence_ids": _sorted_ids(none_ids)}

    execution_failure_ids = ctx.failed_execution_ids | ctx.timed_out_ids
    if execution_failure_ids:
        return {
            "status": "established",
            "value": "execution",
            "evidence_ids": _sorted_ids(execution_failure_ids),
        }
    if ctx.failed_run_ids:
        return {
            "status": "established",
            "value": "afk_run",
            "evidence_ids": _sorted_ids(ctx.failed_run_ids),
        }
    if (
        ctx.status_values
        and ctx.status_values.issubset(SUCCESS_STATUS_VALUES)
        and ctx.all_sources_answered_with_match
        and not ctx.has_unresolved
    ):
        return {
            "status": "established",
            "value": "none",
            "evidence_ids": _sorted_ids(ctx.established_ids),
        }
    return {"status": "unknown", "value": None, "evidence_ids": []}
