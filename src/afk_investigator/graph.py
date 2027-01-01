"""Bounded, read-only LangGraph evidence-gathering loop.

Each investigation creates its own in-memory graph state; no checkpointer or
persistent store is used.  A deterministic required baseline collection runs
first (Gateway and, when configured, AWX evidence).  The model may then call
only the allowlisted read-only supplemental AWX inspection tools (OpenCode
activity, OpenCode runner, Kubernetes cluster overview and FastAPI Gateway) or
finalize a versioned structured summary.  Deterministic rules remain
authoritative for decisions and failure stages.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph

from .awx import AwxFetchResult, bound_job_cap_failure
from .budget import (
    DEFAULT_GRAPH_DEADLINE_SECONDS,
    RequestBudget,
    normalize_deadline_seconds,
)
from .diagnostics import (
    canonical_provider,
    emit_provider_diagnostic,
    ensure_correlation_id,
    extract_http_status,
)
from .explanations import (
    PROVIDER_ENV_NAMES,
    SUPPORTED_PROVIDERS,
    ExplanationConfig,
    _action_claim,
    _map_provider_exception,
    _suppress_provider_transport_logs,
    normalize_provider,
    resolve_provider_config,
)
from .gateway import GatewayFetchResult, utc_now_iso
from .inspection import (
    MAX_ENVELOPE_WARNINGS,
    AwxInspectionAdapter,
    InspectionEnvelope,
    validate_tool_arguments,
)
from .tool_constants import (
    ALLOWED_TOOL_NAMES,
    CLUSTER_OVERVIEW_TOOL_NAME,
    FASTAPI_GATEWAY_TOOL_NAME,
    MAX_DIAGNOSTIC_TOOL_CALL_COUNT,
    MAX_SUPPLEMENTAL_CALLS,
    OPENCODE_ACTIVITY_TOOL_NAME,
    OPENCODE_RUNNER_TOOL_NAME,
    TOOL_CALL_REJECTION_REASONS,
    safe_tool_name,
)
from .transport import (
    PROVIDER_OPENCODE_GO,
    build_chat_openai_client,
    new_conversation_session_id,
)

logger = logging.getLogger(__name__)

MAX_TOOL_CALLS = MAX_SUPPLEMENTAL_CALLS
MAX_EVIDENCE_ITEMS = 50
MAX_SUMMARY_ITEMS = 20
MAX_SUMMARY_TEXT_CHARS = 2000
SUMMARY_VERSION = "1"
# Required baseline collection runs before model-directed work; the only
# model-selectable tools are the fixed, allowlisted inspection families.
INVESTIGATION_PROVIDER_ENV = "AFK_INVESTIGATION_PROVIDER"
INVESTIGATION_MODEL_ENV = "AFK_INVESTIGATION_MODEL"

SUMMARY_FAILURE_DETAILS: Dict[str, str] = {
    "not_configured": "The investigation model is not configured.",
    "invalid_configuration": "The investigation model configuration is missing or invalid.",
    "credential_rejected": "The investigation model provider rejected the configured credentials.",
    "rate_limited": "The investigation model provider rate limit was exceeded.",
    "provider_error": "The investigation model provider returned an error response.",
    "unavailable": "The investigation model provider could not be reached.",
    "timed_out": "The investigation model call timed out within the shared request budget.",
    "deadline_exceeded": "The shared request deadline was exhausted before the investigation summary could be generated.",
    "empty_output": "The investigation model returned an empty summary.",
    "malformed_output": "The investigation model returned malformed summary output.",
    "policy_violation": "The investigation model output violated the read-only summary contract.",
    "decision_mismatch": "The investigation model output contradicted deterministic fields.",
    "action_claim": "The investigation model output claimed an action was taken or authorized.",
    "tool_call_rejected": "The investigation model requested a disallowed or excessive tool call.",
    "ungrounded_output": "The investigation summary referenced an evidence identifier not present in the response.",
    "unexpected_error": "Investigation summary generation failed unexpectedly.",
}

INVESTIGATION_SYSTEM_PROMPT = (
    "You are a read-only AFK investigation assistant running inside a bounded "
    "LangGraph loop. Deterministic Python rules remain authoritative for the "
    "decision category, recommended action and failure stage. Required baseline "
    "evidence is collected deterministically before you act. You may call only "
    "the explicitly available allowlisted read-only supplemental AWX inspection "
    "tools (OpenCode activity, OpenCode runner, Kubernetes cluster overview and "
    "FastAPI Gateway); never claim to have performed, authorized or scheduled "
    "any AFK, AWX or Kubernetes mutation, launch, restart, recovery or "
    "deployment. Use only the supplied sanitized evidence, source links and "
    "source states; never expect or invent credentials, raw source bodies or "
    "exception text. When you are done, return only a raw JSON object (no "
    "markdown fences, no extra prose and no extra keys) with separate "
    "'findings' (each with 'text' and 'evidence_ids' citing evidence IDs "
    "present in the supplied evidence), 'hypotheses' (each with 'text' and "
    "\"confirmed\": false), and 'next_checks' (each with 'text', read-only "
    "inspection only)."
)

SYSTEM_PROMPT = INVESTIGATION_SYSTEM_PROMPT

STRUCTURED_OUTPUT_JSON_SCHEMA = "json_schema"
STRUCTURED_OUTPUT_JSON_OBJECT = "json_object"
STRUCTURED_OUTPUT_PROMPT_ONLY = "prompt_only"
STRUCTURED_OUTPUT_PROVIDER_UNSUPPORTED = "provider_unsupported"
STRUCTURED_OUTPUT_JSON_SCHEMA_PROVIDER_UNSUPPORTED = (
    "json_schema_provider_unsupported"
)
STRUCTURED_OUTPUT_JSON_SCHEMA_MODEL_UNSUPPORTED = "json_schema_model_unsupported"
STRUCTURED_OUTPUT_TOOLS_BOUND = "tools_bound"

# Strict OpenAI-compatible schema for the advisory summary.  Only constructs
# supported by strict structured-output modes are used; the bounded server-side
# validator in _parse_summary remains authoritative for lengths, counts,
# duplicate/unavailable evidence references and content policy.
SUMMARY_RESPONSE_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["findings", "hypotheses", "next_checks"],
    "properties": {
        "findings": {
            "type": "array",
            "description": "Advisory findings citing supplied evidence IDs.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "evidence_ids"],
                "properties": {
                    "text": {"type": "string", "description": "Bounded summary text."},
                    "evidence_ids": {
                        "type": "array",
                        "description": "Evidence IDs present in the supplied evidence.",
                        "items": {"type": "string"},
                    },
                },
            },
        },
        "hypotheses": {
            "type": "array",
            "description": "Unconfirmed advisory hypotheses.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "confirmed"],
                "properties": {
                    "text": {"type": "string", "description": "Bounded summary text."},
                    "confirmed": {
                        "type": "boolean",
                        "enum": [False],
                        "description": "Must be false; hypotheses stay unconfirmed.",
                    },
                },
            },
        },
        "next_checks": {
            "type": "array",
            "description": "Read-only next inspection suggestions.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text"],
                "properties": {
                    "text": {"type": "string", "description": "Bounded summary text."}
                },
            },
        },
    },
}


def summary_structured_output_capability(
    provider: Optional[str], model: Optional[str]
) -> Tuple[str, Optional[str]]:
    """Return the best-effort summary response-format mode and fallback reason.

    OpenAI supports strict ``json_schema`` response formats for modern models
    (legacy ``gpt-3``/``gpt-4`` families fall back to ``json_object``).
    OpenRouter exposes OpenAI-compatible structured outputs, including for the
    deployed Gemini Flash Lite integration.  OpenCode Go uses JSON object mode
    because strict schema support is unverified there; unrecognized providers
    fall back to prompt-only guidance.  The fallback reason is a fixed bounded
    code that can be recorded in diagnostics without exposing model names or
    provider payloads.
    """
    normalized = normalize_provider(provider) if provider is not None else None
    slug = (
        model.strip().lower().split("/", 1)[-1]
        if isinstance(model, str)
        else ""
    )
    legacy_openai = (
        slug.startswith("gpt-3")
        or slug.startswith("gpt-4-")
        or slug == "gpt-4"
    )
    if normalized == "openai":
        if legacy_openai:
            return (
                STRUCTURED_OUTPUT_JSON_OBJECT,
                STRUCTURED_OUTPUT_JSON_SCHEMA_MODEL_UNSUPPORTED,
            )
        return STRUCTURED_OUTPUT_JSON_SCHEMA, None
    if normalized == "openrouter":
        if legacy_openai:
            return (
                STRUCTURED_OUTPUT_JSON_OBJECT,
                STRUCTURED_OUTPUT_JSON_SCHEMA_MODEL_UNSUPPORTED,
            )
        return STRUCTURED_OUTPUT_JSON_SCHEMA, None
    if normalized == PROVIDER_OPENCODE_GO:
        return (
            STRUCTURED_OUTPUT_JSON_OBJECT,
            STRUCTURED_OUTPUT_JSON_SCHEMA_PROVIDER_UNSUPPORTED,
        )
    return STRUCTURED_OUTPUT_PROMPT_ONLY, STRUCTURED_OUTPUT_PROVIDER_UNSUPPORTED


def summary_response_format(mode: str) -> Optional[Dict[str, Any]]:
    """Build the OpenAI-compatible ``response_format`` for a capability mode."""
    if mode == STRUCTURED_OUTPUT_JSON_SCHEMA:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "investigation_summary",
                "strict": True,
                "schema": copy.deepcopy(SUMMARY_RESPONSE_JSON_SCHEMA),
            },
        }
    if mode == STRUCTURED_OUTPUT_JSON_OBJECT:
        return {"type": "json_object"}
    return None


class InvestigationModelError(Exception):
    """Fixed-code configuration failure for the investigation model."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code if code in SUMMARY_FAILURE_DETAILS else "unexpected_error"


def investigation_env_present(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return any(
        name in env
        for name in (INVESTIGATION_PROVIDER_ENV, INVESTIGATION_MODEL_ENV)
    )


def investigation_config_from_env(
    environ: Optional[Mapping[str, str]] = None,
) -> ExplanationConfig:
    env = os.environ if environ is None else environ
    raw_provider = env.get(INVESTIGATION_PROVIDER_ENV)
    provider = normalize_provider(raw_provider) if raw_provider is not None else None
    model = env.get(INVESTIGATION_MODEL_ENV)
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    if provider in SUPPORTED_PROVIDERS:
        base_url_env, api_key_env = PROVIDER_ENV_NAMES[provider]
        base_url = env.get(base_url_env)
        api_key = env.get(api_key_env)
    return ExplanationConfig(
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
    )


class LangChainInvestigationModel:
    """LangChain ChatOpenAI adapter for the bounded investigation model."""

    def __init__(self, config: ExplanationConfig) -> None:
        self.config = config
        resolved, provider, model, failure = resolve_provider_config(config)
        self._resolved = resolved
        self._provider = provider
        self._model = model
        self._failure = failure
        (
            self._structured_output_mode,
            self._structured_output_reason,
        ) = summary_structured_output_capability(provider, model)

    @property
    def provider(self) -> Optional[str]:
        """Return the normalized provider selected for this model."""
        return self._provider

    @property
    def structured_output_mode(self) -> str:
        """Return the best-effort response-format mode for summary requests."""
        return self._structured_output_mode

    @property
    def structured_output_reason(self) -> Optional[str]:
        """Return the fixed fallback reason for the selected mode, if any."""
        return self._structured_output_reason

    def structured_output_details(
        self, *, tools_bound: bool
    ) -> Tuple[str, Optional[str]]:
        """Return the effective response-format mode and fallback reason.

        ChatOpenAI routes any ``response_format`` request through the OpenAI
        SDK strict auto-parsing path, which rejects non-strict function tools.
        The allowlisted inspection tools keep optional arguments, so schema
        constrained output is only bound on tool-free summary requests; when
        tools are bound the path falls back to prompt-only guidance explicitly.
        """
        if tools_bound:
            return STRUCTURED_OUTPUT_PROMPT_ONLY, STRUCTURED_OUTPUT_TOOLS_BOUND
        return self._structured_output_mode, self._structured_output_reason

    @property
    def uses_opencode_go_transport(self) -> bool:
        """Whether this model has a valid OpenCode Go request configuration."""
        return (
            self._provider == PROVIDER_OPENCODE_GO
            and self._resolved is not None
            and self._failure is None
        )

    async def ainvoke(
        self,
        payload: Mapping[str, Any],
        *,
        timeout_seconds: Optional[float] = None,
        session_id: Optional[str] = None,
    ) -> Any:
        if self._failure is not None:
            _, code, _ = self._failure
            raise InvestigationModelError(code)
        resolved = self._resolved
        if resolved is None:
            raise InvestigationModelError("invalid_configuration")
        timeout = float(timeout_seconds) if timeout_seconds and timeout_seconds > 0 else 1.0
        # Only OpenCode Go adds provider-specific headers; OpenAI and
        # OpenRouter keep their existing request headers and behavior.
        llm = build_chat_openai_client(
            ChatOpenAI,
            provider=self._provider,
            model=resolved.model,
            api_key=resolved.api_key,
            base_url=resolved.base_url,
            timeout_seconds=timeout,
            session_id=session_id,
        )
        tool_specs = []
        for item in payload.get("available_tools", []) or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            tool_specs.append(
                {
                    "name": item["name"],
                    "description": item.get("description", ""),
                    "parameters": item.get(
                        "parameters", {"type": "object", "properties": {}}
                    ),
                }
            )
        if tool_specs:
            # Keep tool binding free of response_format: ChatOpenAI's strict
            # auto-parsing path rejects non-strict function tools, and the
            # allowlisted inspection tools intentionally keep optional args.
            bound = llm.bind_tools(tool_specs)
        else:
            response_format = summary_response_format(
                self._structured_output_mode
            )
            bound = (
                llm.bind(response_format=response_format)
                if response_format is not None
                else llm
            )
        prompt_payload = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        messages = [
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=prompt_payload),
        ]
        with _suppress_provider_transport_logs():
            return await bound.ainvoke(messages)


def investigation_model_from_env(
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[Any]:
    if not investigation_env_present(environ):
        return None
    return LangChainInvestigationModel(investigation_config_from_env(environ))


def unavailable_summary(
    code: str = "unexpected_error", detail: Optional[str] = None
) -> Dict[str, Any]:
    selected = code if code in SUMMARY_FAILURE_DETAILS else "unexpected_error"
    fixed_detail = detail or SUMMARY_FAILURE_DETAILS[selected]
    return {
        "version": SUMMARY_VERSION,
        "status": "unavailable",
        "findings": [],
        "hypotheses": [],
        "next_checks": [],
        "failure": {"code": selected, "detail": fixed_detail},
    }


def ok_summary(
    findings: List[Dict[str, Any]],
    hypotheses: List[Dict[str, Any]],
    next_checks: List[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "version": SUMMARY_VERSION,
        "status": "ok",
        "findings": findings,
        "hypotheses": hypotheses,
        "next_checks": next_checks,
    }


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
    except (TypeError, ValueError):
        return repr(value)


def _observed_freshness(value: Any) -> Tuple[int, float, str]:
    if isinstance(value, str):
        normalized = (
            value[:-1] + "+00:00"
            if value and value[-1] in ("Z", "z")
            else value
        )
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return (0, 0.0, value)
        if parsed.tzinfo is None:
            return (0, 0.0, value)
        return (1, parsed.timestamp(), value)
    return (0, 0.0, "")


def _observation_key(item: Mapping[str, Any]) -> Optional[Tuple[Any, ...]]:
    source = item.get("source")
    identity = item.get("identity")
    fact_kind = item.get("fact_kind")
    if not isinstance(identity, dict) or not isinstance(fact_kind, str):
        return None
    return (
        source,
        _canonical_json(item.get("source_link")),
        identity.get("afk_run_id"),
        identity.get("execution_id"),
        fact_kind,
        item.get("fact_state"),
        _canonical_json(item.get("fact_value")),
    )


def _freshness_key(item: Mapping[str, Any]) -> Tuple[Any, ...]:
    return (_observed_freshness(item.get("observed_at")), _canonical_json(item))


def _normalize_evidence(
    evidence: List[Any], uncertainties: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    seen_observations: Dict[Tuple[Any, ...], int] = {}
    for raw in evidence:
        if not isinstance(raw, dict):
            continue
        item = copy.deepcopy(raw)
        observation_key = _observation_key(item)
        if observation_key is not None and observation_key in seen_observations:
            index = seen_observations[observation_key]
            if _freshness_key(item) > _freshness_key(entries[index]):
                entries[index] = item
            continue
        if observation_key is not None:
            seen_observations[observation_key] = len(entries)
        entries.append(item)

    used_ids: Set[str] = set()
    id_groups: Dict[str, List[int]] = {}
    for index, item in enumerate(entries):
        evidence_id = item.get("evidence_id")
        if isinstance(evidence_id, str):
            used_ids.add(evidence_id)
            id_groups.setdefault(evidence_id, []).append(index)
    for evidence_id, indices in id_groups.items():
        if len(indices) < 2:
            continue
        ordered = sorted(
            indices,
            key=lambda index: (
                _freshness_key(entries[index]),
                _canonical_json(entries[index]),
            ),
            reverse=True,
        )
        collision_ids = [evidence_id]
        for duplicate_index in ordered[1:]:
            digest = hashlib.sha256(
                _canonical_json(entries[duplicate_index]).encode("utf-8")
            ).hexdigest()[:10]
            candidate = "{}~{}".format(evidence_id, digest)
            counter = 1
            while candidate in used_ids:
                counter += 1
                candidate = "{}~{}-{}".format(evidence_id, digest, counter)
            used_ids.add(candidate)
            entries[duplicate_index]["evidence_id"] = candidate
            collision_ids.append(candidate)
        uncertainties.append(
            {
                "topic": "evidence",
                "state": "conflicting",
                "evidence_ids": sorted(collision_ids),
                "detail": (
                    "Evidence collection returned duplicate evidence_id values "
                    "with different observation content."
                ),
            }
        )
    return entries


def _normalize_bindings(
    execution_bindings: List[Any], uncertainties: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    groups: Dict[str, List[int]] = {}
    for raw in execution_bindings:
        if not isinstance(raw, dict):
            continue
        item = copy.deepcopy(raw)
        binding_id = item.get("binding_id")
        if isinstance(binding_id, str):
            canonical = _canonical_json(item)
            existing = groups.get(binding_id, [])
            if any(
                _canonical_json(entries[index]) == canonical for index in existing
            ):
                continue
            index = len(entries)
            entries.append(item)
            groups.setdefault(binding_id, []).append(index)
        else:
            entries.append(item)

    used_ids = {
        item.get("binding_id")
        for item in entries
        if isinstance(item.get("binding_id"), str)
    }
    for binding_id, indices in groups.items():
        if len(indices) < 2:
            continue
        ordered = sorted(
            indices, key=lambda index: _canonical_json(entries[index])
        )
        evidence_refs: Set[str] = set()
        for index in ordered:
            for ref in entries[index].get("evidence_ids", []) or []:
                if isinstance(ref, str) and ref:
                    evidence_refs.add(ref)
        for duplicate_index in ordered[1:]:
            digest = hashlib.sha256(
                _canonical_json(entries[duplicate_index]).encode("utf-8")
            ).hexdigest()[:10]
            candidate = "{}~{}".format(binding_id, digest)
            counter = 1
            while candidate in used_ids:
                counter += 1
                candidate = "{}~{}-{}".format(binding_id, digest, counter)
            used_ids.add(candidate)
            entries[duplicate_index]["binding_id"] = candidate
        uncertainties.append(
            {
                "topic": "execution_binding",
                "state": "conflicting",
                "evidence_ids": sorted(evidence_refs),
                "detail": (
                    "Evidence collection returned duplicate binding_id values "
                    "with different binding content."
                ),
            }
        )
    return entries


def _conflicting_established_binding_evidence_ids(
    bindings: List[Mapping[str, Any]],
) -> Set[str]:
    candidates: Dict[Tuple[str, str], Set[Tuple[Any, Any]]] = {}
    refs_by_execution: Dict[Tuple[str, str], Set[str]] = {}
    for item in bindings:
        if item.get("status") != "established":
            continue
        run_id = item.get("afk_run_id")
        execution_id = item.get("execution_id")
        job_id = item.get("job_id")
        session_id = item.get("session_id")
        if not isinstance(run_id, str) or not run_id:
            continue
        if not isinstance(execution_id, str) or not execution_id:
            continue
        if job_id is not None and (not isinstance(job_id, str) or not job_id):
            continue
        if session_id is not None and (
            not isinstance(session_id, str) or not session_id
        ):
            continue
        key = (run_id, execution_id)
        candidates.setdefault(key, set()).add((job_id, session_id))
        for ref in item.get("evidence_ids", []) or []:
            if isinstance(ref, str) and ref:
                refs_by_execution.setdefault(key, set()).add(ref)
    conflicting_refs: Set[str] = set()
    for key, distinct_candidates in candidates.items():
        if len(distinct_candidates) > 1:
            conflicting_refs.update(refs_by_execution.get(key, set()))
    return conflicting_refs


def _reconcile_inspections(
    inspections: List[Any], evidence: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    kept_ids = {
        item.get("evidence_id")
        for item in evidence
        if isinstance(item, dict) and isinstance(item.get("evidence_id"), str)
    }
    reconciled: List[Dict[str, Any]] = []
    for raw in inspections:
        if not isinstance(raw, dict):
            continue
        envelope = copy.deepcopy(raw)
        original = envelope.get("evidence", [])
        kept_evidence: List[Dict[str, Any]] = []
        dropped = False
        if isinstance(original, list):
            for item in original:
                if (
                    isinstance(item, dict)
                    and item.get("evidence_id") in kept_ids
                ):
                    kept_evidence.append(item)
                else:
                    dropped = True
        else:
            dropped = True
        envelope["evidence"] = kept_evidence
        warnings = list(envelope.get("warnings", []) or [])
        if dropped:
            warning = (
                "Some supplemental inspection evidence was omitted by the "
                "response evidence cap."
            )
            if warning not in warnings:
                warnings.append(warning)
            if envelope.get("status") in ("ok", "partial"):
                envelope["status"] = "partial"
        envelope["warnings"] = warnings[:MAX_ENVELOPE_WARNINGS]
        reconciled.append(envelope)
    return reconciled


def _is_decision_critical(
    item: Mapping[str, Any], critical_ids: Set[str]
) -> bool:
    evidence_id = item.get("evidence_id")
    if isinstance(evidence_id, str) and evidence_id in critical_ids:
        return True
    if not isinstance(evidence_id, str) or not evidence_id:
        return True
    if item.get("source") not in ("gateway", "awx"):
        return True
    identity = item.get("identity")
    if not isinstance(identity, dict):
        return True
    if not isinstance(identity.get("afk_run_id"), str) or not identity.get("afk_run_id"):
        return True
    if not isinstance(item.get("source_link"), str) or not item.get("source_link"):
        return True
    if not isinstance(item.get("observed_at"), str) or not item.get("observed_at"):
        return True
    fact_kind = item.get("fact_kind")
    fact_state = item.get("fact_state")
    fact_value = item.get("fact_value")
    if fact_kind == "inspection_result":
        return False
    if fact_kind not in (
        "run_status",
        "run_outcome",
        "execution_status",
        "failure_stage",
    ):
        return True
    if fact_state != "established":
        return True
    if fact_kind == "failure_stage":
        return True
    if fact_kind == "run_outcome":
        allowed = ("merged", "closed", "abandoned", "open")
        if identity.get("execution_id") is not None:
            return True
        if fact_value not in allowed:
            return True
        return fact_value in ("closed", "abandoned", "open")
    if fact_kind == "run_status":
        allowed = ("succeeded", "failed", "running", "pending", "cancelled")
        if identity.get("execution_id") is not None:
            return True
    else:
        allowed = (
            "succeeded",
            "failed",
            "running",
            "pending",
            "cancelled",
            "timed_out",
        )
        execution_id = identity.get("execution_id")
        if not isinstance(execution_id, str) or not execution_id:
            return True
    if fact_value not in allowed:
        return True
    return fact_value in ("failed", "timed_out", "running", "pending", "cancelled")


def _round_robin_select(
    entries: List[Dict[str, Any]], candidate_indices: List[int], limit: int
) -> List[int]:
    if limit <= 0:
        return []
    groups: Dict[str, List[int]] = {}
    for index in candidate_indices:
        source = entries[index].get("source")
        key = source if isinstance(source, str) and source else "__unknown__"
        groups.setdefault(key, []).append(index)
    selected: List[int] = []
    cursors = {key: 0 for key in groups}
    keys = list(groups)
    while len(selected) < limit:
        progressed = False
        for key in keys:
            position = cursors[key]
            bucket = groups[key]
            if position >= len(bucket):
                continue
            selected.append(bucket[position])
            cursors[key] = position + 1
            progressed = True
            if len(selected) >= limit:
                break
        if not progressed:
            break
    return selected


def bound_evidence(
    evidence: List[Dict[str, Any]],
    execution_bindings: List[Dict[str, Any]],
    uncertainties: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Normalize, dedupe and cap evidence to 50 items losslessly.

    Identical repeated observations collapse to the freshest observation, while
    conflicting content with a repeated evidence ID is kept under a
    deterministic disambiguated ID and reported as an explicit conflict.
    Decision-critical evidence is selected first when over the cap; if more
    than 50 critical records exist the result fails closed with an explicit
    uncertainty. Remaining slots prioritize non-critical baseline evidence
    ahead of supplemental inspection results, distributed round-robin across
    sources within each group.
    """
    normalized_uncertainties: List[Dict[str, Any]] = [
        copy.deepcopy(item) for item in uncertainties if isinstance(item, dict)
    ]
    unique = _normalize_evidence(list(evidence), normalized_uncertainties)
    normalized_bindings = _normalize_bindings(
        list(execution_bindings), normalized_uncertainties
    )
    critical_ids: Set[str] = set()
    for uncertainty in normalized_uncertainties:
        for ref in uncertainty.get("evidence_ids", []) or []:
            if isinstance(ref, str) and ref:
                critical_ids.add(ref)
    for binding in normalized_bindings:
        if binding.get("status") != "established":
            for ref in binding.get("evidence_ids", []) or []:
                if isinstance(ref, str) and ref:
                    critical_ids.add(ref)
    critical_ids.update(
        _conflicting_established_binding_evidence_ids(normalized_bindings)
    )

    if len(unique) <= MAX_EVIDENCE_ITEMS:
        kept = unique
    else:
        critical_indices = [
            index
            for index, item in enumerate(unique)
            if _is_decision_critical(item, critical_ids)
        ]
        critical_set = set(critical_indices)
        noncritical_indices = [
            index for index in range(len(unique)) if index not in critical_set
        ]
        noncritical_baseline_indices = [
            index
            for index in noncritical_indices
            if unique[index].get("fact_kind") != "inspection_result"
        ]
        noncritical_supplemental_indices = [
            index
            for index in noncritical_indices
            if unique[index].get("fact_kind") == "inspection_result"
        ]
        if len(critical_indices) > MAX_EVIDENCE_ITEMS:
            selected = _round_robin_select(
                unique, critical_indices, MAX_EVIDENCE_ITEMS
            )
            normalized_uncertainties.append(
                {
                    "topic": "evidence",
                    "state": "conflicting",
                    "evidence_ids": [],
                    "detail": (
                        "Decision-critical baseline evidence exceeded the "
                        "{}-item response cap; the result fails closed.".format(
                            MAX_EVIDENCE_ITEMS
                        )
                    ),
                }
            )
        else:
            selected = list(critical_indices)
            remaining_slots = MAX_EVIDENCE_ITEMS - len(selected)
            baseline_selected = _round_robin_select(
                unique, noncritical_baseline_indices, remaining_slots
            )
            selected.extend(baseline_selected)
            remaining_slots -= len(baseline_selected)
            if remaining_slots > 0:
                selected.extend(
                    _round_robin_select(
                        unique,
                        noncritical_supplemental_indices,
                        remaining_slots,
                    )
                )
        kept = [unique[index] for index in sorted(selected)]
    kept_ids = {item.get("evidence_id") for item in kept}

    filtered_bindings: List[Dict[str, Any]] = []
    seen_bindings: Set[str] = set()
    for item in normalized_bindings:
        binding_id = item.get("binding_id")
        if isinstance(binding_id, str) and binding_id:
            if binding_id in seen_bindings:
                continue
            seen_bindings.add(binding_id)
        binding = copy.deepcopy(item)
        refs = [
            ref
            for ref in binding.get("evidence_ids", []) or []
            if ref in kept_ids
        ]
        if binding.get("status") == "established" and not refs:
            continue
        binding["evidence_ids"] = refs
        filtered_bindings.append(binding)

    filtered_uncertainties: List[Dict[str, Any]] = []
    for item in normalized_uncertainties:
        uncertainty = copy.deepcopy(item)
        uncertainty["evidence_ids"] = [
            ref
            for ref in uncertainty.get("evidence_ids", []) or []
            if ref in kept_ids
        ]
        filtered_uncertainties.append(uncertainty)
    return kept, filtered_bindings, filtered_uncertainties


def _source_label(source: str) -> str:
    return "Gateway" if source == "gateway" else "AWX"


def _timeout_result(source: str) -> Any:
    source_state = {
        "source": source,
        "status": "timed_out",
        "detail": "{} request timed out.".format(_source_label(source)),
    }
    if source == "gateway":
        return GatewayFetchResult(source_state=source_state)
    return AwxFetchResult(source_state=source_state)


def _unexpected_failure_result(source: str) -> Any:
    source_state = {
        "source": source,
        "status": "failed",
        "detail": "{} lookup failed unexpectedly.".format(_source_label(source)),
    }
    if source == "gateway":
        return GatewayFetchResult(source_state=source_state)
    return AwxFetchResult(source_state=source_state)


_GATEWAY_PREREQUISITE_FAILURE_REASONS = {
    "failed": "failed",
    "unavailable": "was unavailable",
    "timed_out": "timed out",
}


def _gateway_prerequisite_failure_awx_result(status: str) -> AwxFetchResult:
    normalized = (
        status if status in _GATEWAY_PREREQUISITE_FAILURE_REASONS else "failed"
    )
    return AwxFetchResult(
        source_state={
            "source": "awx",
            "status": normalized,
            "detail": (
                "AWX lookup skipped because the Gateway lookup {}."
            ).format(_GATEWAY_PREREQUISITE_FAILURE_REASONS[normalized]),
        }
    )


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
        target=_runner, name="afk-investigator-graph-sync", daemon=True
    ).start()
    return await future


def _normalize_tool_call(call: Any) -> Optional[Dict[str, Any]]:
    if isinstance(call, dict):
        name = call.get("name")
        args = call.get("args")
        function = call.get("function")
        if isinstance(function, dict):
            name = name or function.get("name")
            if args is None:
                args = function.get("arguments")
        if args is None:
            args = call.get("arguments")
    else:
        name = getattr(call, "name", None)
        args = getattr(call, "args", None)
        if args is None:
            args = getattr(call, "arguments", None)
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return None
    if args is None:
        args = {}
    if not isinstance(name, str) or not name or not isinstance(args, dict):
        return None
    return {"name": name, "args": args}


def _tool_call_name(call: Any) -> Any:
    if isinstance(call, dict):
        name = call.get("name")
        function = call.get("function")
        if isinstance(function, dict):
            name = name or function.get("name")
        return name
    return getattr(call, "name", None)


def _bound_diagnostic_tool_call_count(value: int) -> int:
    if value <= 0:
        return 0
    if value >= MAX_DIAGNOSTIC_TOOL_CALL_COUNT:
        return MAX_DIAGNOSTIC_TOOL_CALL_COUNT
    return value


def _tool_call_diagnostic_updates(
    state: Mapping[str, Any],
    *,
    requested_delta: int = 0,
    accepted_delta: int = 0,
    rejected_delta: int = 0,
    tool_names: Optional[List[Any]] = None,
    rejection_reasons: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    safe_names: List[str] = []
    for raw_name in list(state.get("tool_names", []) or []) + list(
        tool_names or []
    ):
        safe = safe_tool_name(raw_name)
        if safe is None or safe in safe_names:
            continue
        safe_names.append(safe)
        if len(safe_names) >= len(ALLOWED_TOOL_NAMES):
            break
    safe_reasons: List[str] = []
    for raw_reason in list(state.get("rejection_reasons", []) or []) + list(
        rejection_reasons or []
    ):
        if (
            not isinstance(raw_reason, str)
            or raw_reason not in TOOL_CALL_REJECTION_REASONS
            or raw_reason in safe_reasons
        ):
            continue
        safe_reasons.append(raw_reason)
        if len(safe_reasons) >= len(TOOL_CALL_REJECTION_REASONS):
            break
    return {
        "tool_calls_requested": _bound_diagnostic_tool_call_count(
            int(state.get("tool_calls_requested", 0) or 0) + requested_delta
        ),
        "tool_calls_accepted": _bound_diagnostic_tool_call_count(
            int(state.get("tool_calls_accepted", 0) or 0) + accepted_delta
        ),
        "tool_calls_rejected": _bound_diagnostic_tool_call_count(
            int(state.get("tool_calls_rejected", 0) or 0) + rejected_delta
        ),
        "awx_inspection_launches_executed": _bound_diagnostic_tool_call_count(
            int(state.get("awx_inspection_launches_executed", 0) or 0)
        ),
        "tool_names": safe_names,
        "rejection_reasons": safe_reasons,
    }


def _extract_result_parts(result: Any) -> Tuple[Any, List[Any]]:
    if isinstance(result, str):
        return result, []
    if isinstance(result, dict):
        if (
            "content" in result
            or "tool_calls" in result
            or "function_call" in result
        ):
            content = result.get("content")
            tool_calls = result.get("tool_calls") or []
            if result.get("function_call"):
                tool_calls = [result["function_call"]]
            return content, list(tool_calls or [])
        # A dict returned directly is treated as structured summary content.
        return result, []
    content = getattr(result, "content", None)
    tool_calls = getattr(result, "tool_calls", None) or []
    if not tool_calls:
        additional = getattr(result, "additional_kwargs", None)
        if isinstance(additional, dict):
            if additional.get("tool_calls"):
                tool_calls = additional["tool_calls"]
            elif additional.get("function_call"):
                tool_calls = [additional["function_call"]]
    return content, list(tool_calls or [])


_FENCE_OPEN_RE = re.compile(r"\A```[A-Za-z0-9_+.-]*[ \t]*\Z")
_FENCED_BLOCK_RE = re.compile(
    r"(?P<fence>```|~~~)[ \t]*[A-Za-z0-9_+.-]*[ \t]*\r?\n"
    r"(?P<body>.*?)\r?\n[ \t]*(?P=fence)[ \t]*(?=\r?\n|\Z)",
    re.DOTALL,
)


def _strip_summary_fences(text: str) -> str:
    stripped = text.strip()
    while stripped.startswith("\ufeff"):
        stripped = stripped[1:].strip()
    if not stripped:
        return ""
    blocks = [
        match.group("body").strip()
        for match in _FENCED_BLOCK_RE.finditer(stripped)
    ]
    if len(blocks) == 1:
        return blocks[0]
    if len(blocks) > 1:
        return stripped
    lines = stripped.splitlines()
    if len(lines) >= 2 and _FENCE_OPEN_RE.match(lines[0].strip()):
        if lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
    return stripped


def _summary_json_candidate(text: str) -> str:
    """Return the best-effort JSON text candidate from model output.

    A single fenced block (optionally surrounded by prose) or one JSON object
    embedded in introductory prose is normalized before strict parsing.  The
    extracted candidate is still parsed and fully validated; multiple objects,
    arrays or other ambiguous shapes are left untouched so they fail closed.
    """
    stripped = _strip_summary_fences(text)
    if not stripped:
        return ""
    try:
        json.loads(stripped)
        return stripped
    except ValueError:
        pass
    start = stripped.find("{")
    if start == -1:
        return stripped
    try:
        parsed, end = json.JSONDecoder().raw_decode(stripped, start)
    except ValueError:
        return stripped
    if not isinstance(parsed, dict):
        return stripped
    prefix = stripped[:start]
    remainder = stripped[end:]
    if any(char in prefix for char in "[]{}") or any(
        char in remainder for char in "[]{}"
    ):
        return stripped
    return stripped[start:end]


def _clean_summary_text(value: Any) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(value, str):
        return None, "must_be_string"
    if not value.strip():
        return None, "must_not_be_empty"
    if len(value) > MAX_SUMMARY_TEXT_CHARS:
        return None, "too_long"
    return value.strip(), None


def _parse_summary(
    content: Any,
    known_evidence_ids: Set[str],
    secrets: List[str],
) -> Tuple[Optional[Dict[str, Any]], Optional[str], List[str]]:
    if isinstance(content, dict):
        parsed: Any = content
    elif isinstance(content, str):
        text = _summary_json_candidate(content)
        if not text:
            return None, "empty_output", ["output:empty"]
        try:
            parsed = json.loads(text)
        except ValueError:
            return None, "malformed_output", ["output:invalid_json"]
    else:
        return None, "malformed_output", ["output:unsupported_type"]
    if not isinstance(parsed, dict):
        return None, "malformed_output", ["output:not_object"]
    allowed_top = {"version", "findings", "hypotheses", "next_checks"}
    if any(key not in allowed_top for key in parsed):
        # Never echo model-supplied keys; report only the safe field path.
        return None, "malformed_output", ["root:unexpected_field"]
    if "version" in parsed and parsed.get("version") != SUMMARY_VERSION:
        return None, "policy_violation", ["version:must_equal_1"]
    findings_raw = parsed.get("findings", [])
    hypotheses_raw = parsed.get("hypotheses", [])
    next_checks_raw = parsed.get("next_checks", [])
    if not isinstance(findings_raw, list):
        return None, "malformed_output", ["findings:must_be_list"]
    if not isinstance(hypotheses_raw, list):
        return None, "malformed_output", ["hypotheses:must_be_list"]
    if not isinstance(next_checks_raw, list):
        return None, "malformed_output", ["next_checks:must_be_list"]
    if len(findings_raw) > MAX_SUMMARY_ITEMS:
        return None, "policy_violation", ["findings:too_many_items"]
    if len(hypotheses_raw) > MAX_SUMMARY_ITEMS:
        return None, "policy_violation", ["hypotheses:too_many_items"]
    if len(next_checks_raw) > MAX_SUMMARY_ITEMS:
        return None, "policy_violation", ["next_checks:too_many_items"]

    findings: List[Dict[str, Any]] = []
    for index, item in enumerate(findings_raw):
        path = "findings[{}]".format(index)
        if not isinstance(item, dict):
            return None, "malformed_output", [path + ":must_be_object"]
        if set(item) - {"text", "evidence_ids"}:
            return None, "malformed_output", [path + ":unexpected_field"]
        text, text_error = _clean_summary_text(item.get("text"))
        if text_error is not None:
            return None, "malformed_output", [path + ".text:" + text_error]
        evidence_ids = item.get("evidence_ids")
        if not isinstance(evidence_ids, list) or not evidence_ids:
            return (
                None,
                "malformed_output",
                [path + ".evidence_ids:must_be_non_empty_list"],
            )
        if any(not isinstance(ref, str) or not ref for ref in evidence_ids):
            return (
                None,
                "malformed_output",
                [path + ".evidence_ids:invalid_reference"],
            )
        if len(set(evidence_ids)) != len(evidence_ids):
            return (
                None,
                "malformed_output",
                [path + ".evidence_ids:duplicate"],
            )
        if any(ref not in known_evidence_ids for ref in evidence_ids):
            return (
                None,
                "ungrounded_output",
                [path + ".evidence_ids:unknown_evidence"],
            )
        assert text is not None
        findings.append({"text": text, "evidence_ids": list(evidence_ids)})

    hypotheses: List[Dict[str, Any]] = []
    for index, item in enumerate(hypotheses_raw):
        path = "hypotheses[{}]".format(index)
        if isinstance(item, str):
            text, text_error = _clean_summary_text(item)
            confirmed: Any = False
        elif isinstance(item, dict):
            if set(item) - {"text", "confirmed"}:
                return None, "malformed_output", [path + ":unexpected_field"]
            text, text_error = _clean_summary_text(item.get("text"))
            confirmed = item.get("confirmed", False)
        else:
            return (
                None,
                "malformed_output",
                [path + ":must_be_string_or_object"],
            )
        if text_error is not None:
            return None, "malformed_output", [path + ".text:" + text_error]
        if confirmed is not False:
            return (
                None,
                "policy_violation",
                [path + ".confirmed:must_be_false"],
            )
        assert text is not None
        hypotheses.append({"text": text, "confirmed": False})

    next_checks: List[Dict[str, Any]] = []
    for index, item in enumerate(next_checks_raw):
        path = "next_checks[{}]".format(index)
        if isinstance(item, str):
            text, text_error = _clean_summary_text(item)
        elif isinstance(item, dict):
            if set(item) - {"text"}:
                return None, "malformed_output", [path + ":unexpected_field"]
            text, text_error = _clean_summary_text(item.get("text"))
        else:
            return (
                None,
                "malformed_output",
                [path + ":must_be_string_or_object"],
            )
        if text_error is not None:
            return None, "malformed_output", [path + ".text:" + text_error]
        assert text is not None
        next_checks.append({"text": text})

    tagged_texts: List[Tuple[str, str]] = []
    for index, item in enumerate(findings):
        tagged_texts.append(("findings[{}].text".format(index), item["text"]))
    for index, item in enumerate(hypotheses):
        tagged_texts.append(("hypotheses[{}].text".format(index), item["text"]))
    for index, item in enumerate(next_checks):
        tagged_texts.append(("next_checks[{}].text".format(index), item["text"]))
    all_texts = [text for _path, text in tagged_texts]
    combined = "\n".join(all_texts)
    if any(secret and secret in combined for secret in secrets):
        path = "summary.text"
        for candidate_path, text in tagged_texts:
            if any(secret and secret in text for secret in secrets):
                path = candidate_path
                break
        return None, "policy_violation", [path + ":secret_echo"]
    if "Traceback" in combined or "Authorization: Bearer" in combined:
        path = "summary.text"
        for candidate_path, text in tagged_texts:
            if "Traceback" in text or "Authorization: Bearer" in text:
                path = candidate_path
                break
        return None, "policy_violation", [path + ":forbidden_marker"]
    for path, text in tagged_texts:
        if _action_claim(text):
            return None, "policy_violation", [path + ":action_claim"]
    return ok_summary(findings, hypotheses, next_checks), None, []


class InvestigationState(TypedDict, total=False):
    afk_run_id: str
    budget: RequestBudget
    graph_deadline_at: float
    correlation_id: Optional[str]
    conversation_session_id: Optional[str]
    evidence: List[Dict[str, Any]]
    execution_bindings: List[Dict[str, Any]]
    source_states: List[Dict[str, Any]]
    uncertainties: List[Dict[str, Any]]
    inspections: List[Dict[str, Any]]
    tool_calls: int
    tool_calls_requested: int
    tool_calls_accepted: int
    tool_calls_rejected: int
    awx_inspection_launches_executed: int
    tool_names: List[str]
    rejection_reasons: List[str]
    model_calls: int
    awx_fetched: bool
    pending_tool_calls: List[Dict[str, Any]]
    model_failed: bool
    failure_code: Optional[str]
    summary: Optional[Dict[str, Any]]


@dataclass
class GraphInvestigationResult:
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    execution_bindings: List[Dict[str, Any]] = field(default_factory=list)
    source_states: List[Dict[str, Any]] = field(default_factory=list)
    uncertainties: List[Dict[str, Any]] = field(default_factory=list)
    summary: Dict[str, Any] = field(default_factory=lambda: unavailable_summary("not_configured"))
    inspections: List[Dict[str, Any]] = field(default_factory=list)
    tool_calls: int = 0
    tool_calls_requested: int = 0
    tool_calls_accepted: int = 0
    tool_calls_rejected: int = 0
    awx_inspection_launches_executed: int = 0
    tool_names: List[str] = field(default_factory=list)
    rejection_reasons: List[str] = field(default_factory=list)
    model_failed: bool = False
    failure_code: Optional[str] = None


class GraphInvestigator:
    """Run one per-request bounded LangGraph investigation."""

    def __init__(
        self,
        gateway_client: Any,
        awx_client: Optional[Any] = None,
        model: Optional[Any] = None,
        *,
        graph_deadline_seconds: Optional[float] = None,
        cluster_context: Optional[str] = None,
        opencode_database_path: Optional[str] = None,
        fastapi_gateway_url: Optional[str] = None,
        fastapi_gateway_namespace: Optional[str] = None,
        fastapi_gateway_pod: Optional[str] = None,
        fastapi_gateway_template_id: Optional[int] = None,
        correlation_id: Optional[str] = None,
    ) -> None:
        self._gateway_client = gateway_client
        self._awx_client = awx_client
        self._model = model
        self._correlation_id = (
            ensure_correlation_id(correlation_id)
            if correlation_id is not None
            else None
        )
        self._graph_deadline_seconds = (
            normalize_deadline_seconds(
                graph_deadline_seconds, default=DEFAULT_GRAPH_DEADLINE_SECONDS
            )
            if graph_deadline_seconds is not None
            else DEFAULT_GRAPH_DEADLINE_SECONDS
        )
        self._inspection_adapter = AwxInspectionAdapter(
            awx_client,
            cluster_context=cluster_context,
            opencode_database_path=opencode_database_path,
            fastapi_gateway_url=fastapi_gateway_url,
            fastapi_gateway_namespace=fastapi_gateway_namespace,
            fastapi_gateway_pod=fastapi_gateway_pod,
            fastapi_gateway_template_id=fastapi_gateway_template_id,
        )
        self._secrets = self._configured_secrets()

    def _configured_secrets(self) -> List[str]:
        secrets: List[str] = []
        for client in (self._gateway_client, self._awx_client):
            if client is None:
                continue
            config = getattr(client, "config", None)
            if config is None:
                continue
            token = getattr(config, "token", None)
            if isinstance(token, str) and token and token not in secrets:
                secrets.append(token)
        model = self._model
        if model is not None:
            for attribute in ("config", "_resolved"):
                config = getattr(model, attribute, None)
                if config is None:
                    continue
                api_key = getattr(config, "api_key", None)
                if (
                    isinstance(api_key, str)
                    and api_key
                    and api_key not in secrets
                ):
                    secrets.append(api_key)
        return secrets

    def _model_provider(self) -> Optional[str]:
        model = self._model
        if model is None:
            return None
        provider = getattr(model, "provider", None)
        if provider is None:
            config = getattr(model, "config", None)
            if config is not None:
                provider = getattr(config, "provider", None)
        return canonical_provider(provider)

    def _structured_output_details(
        self, state: Mapping[str, Any]
    ) -> Tuple[Optional[str], Optional[str]]:
        model = self._model
        if not isinstance(model, LangChainInvestigationModel):
            return None, None
        tools_bound = bool(self._available_tools(state))
        return model.structured_output_details(tools_bound=tools_bound)

    def _remaining(self, state: Mapping[str, Any]) -> float:
        budget = state["budget"]
        remaining = budget.remaining_seconds()
        deadline_at = float(state.get("graph_deadline_at", 0.0))
        graph_remaining = deadline_at - budget.now()
        if graph_remaining <= 0.0:
            return 0.0
        return min(remaining, graph_remaining)

    async def _invoke_client(
        self,
        client: Any,
        afk_run_id: str,
        budget: RequestBudget,
        *,
        bindings: Optional[List[Dict[str, Any]]] = None,
    ) -> Any:
        async_method = getattr(client, "fetch_run_async", None)
        if callable(async_method) and inspect.iscoroutinefunction(async_method):
            kwargs: Dict[str, Any] = {}
            if _accepts_keyword(async_method, "budget"):
                kwargs["budget"] = budget
            if bindings is not None and _accepts_keyword(
                async_method, "bindings"
            ):
                kwargs["bindings"] = bindings
            return await async_method(afk_run_id, **kwargs)
        fetch = getattr(client, "fetch_run", None)
        if not callable(fetch):
            raise TypeError("Investigation client has no fetch_run method")
        if inspect.iscoroutinefunction(fetch):
            kwargs = {}
            if _accepts_keyword(fetch, "budget"):
                kwargs["budget"] = budget
            if bindings is not None and _accepts_keyword(fetch, "bindings"):
                kwargs["bindings"] = bindings
            return await fetch(afk_run_id, **kwargs)
        kwargs = {}
        if _accepts_keyword(fetch, "budget"):
            kwargs["budget"] = budget
        if bindings is not None and _accepts_keyword(fetch, "bindings"):
            kwargs["bindings"] = bindings
        return await _run_sync_in_daemon_thread(
            lambda: fetch(afk_run_id, **kwargs)
        )

    async def _fetch_source(
        self,
        source: str,
        client: Any,
        state: Mapping[str, Any],
        *,
        bindings: Optional[List[Dict[str, Any]]] = None,
    ) -> Any:
        remaining = self._remaining(state)
        if remaining <= 0.0:
            return _timeout_result(source)
        try:
            return await asyncio.wait_for(
                self._invoke_client(
                    client,
                    state["afk_run_id"],
                    state["budget"],
                    bindings=bindings,
                ),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "%s lookup timed out at the graph deadline", _source_label(source)
            )
            return _timeout_result(source)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("%s lookup failed unexpectedly", _source_label(source))
            return _unexpected_failure_result(source)

    def _result_parts(
        self, source: str, result: Any
    ) -> Tuple[
        Dict[str, Any],
        List[Dict[str, Any]],
        List[Dict[str, Any]],
        List[Dict[str, Any]],
    ]:
        label = _source_label(source)
        raw_state = getattr(result, "source_state", None)
        raw_evidence = getattr(result, "evidence", [])
        raw_bindings = getattr(result, "execution_bindings", [])
        raw_uncertainties = getattr(result, "uncertainties", [])
        valid_lists = (
            isinstance(raw_evidence, list)
            and isinstance(raw_bindings, list)
            and isinstance(raw_uncertainties, list)
        )
        if valid_lists:
            evidence = copy.deepcopy(raw_evidence)
            bindings = copy.deepcopy(raw_bindings)
            uncertainties = copy.deepcopy(raw_uncertainties)
        else:
            evidence, bindings, uncertainties = [], [], []
        valid_statuses = (
            "answered_with_match",
            "answered_no_match",
            "unavailable",
            "failed",
            "timed_out",
        )
        if (
            not valid_lists
            or not isinstance(raw_state, dict)
            or raw_state.get("source") != source
            or raw_state.get("status") not in valid_statuses
        ):
            source_state: Dict[str, Any] = {
                "source": source,
                "status": "failed",
                "detail": "{} lookup returned an incomplete result.".format(label),
            }
        else:
            source_state = copy.deepcopy(raw_state)
        if (
            source_state.get("status") == "answered_with_match"
            and not evidence
            and not uncertainties
        ):
            uncertainties.append(
                {
                    "topic": "evidence",
                    "state": "missing",
                    "evidence_ids": [],
                    "detail": "{} reported a match without evidence.".format(label),
                }
            )
        return source_state, evidence, bindings, uncertainties

    async def _node_gather_baseline(
        self, state: InvestigationState
    ) -> Dict[str, Any]:
        sources: List[Tuple[str, Any]] = [
            ("gateway", self._gateway_client)
        ]
        if self._awx_client is not None:
            sources.append(("awx", self._awx_client))
        results: Dict[str, Any] = {}
        remaining = self._remaining(state)
        if remaining <= 0.0:
            results["gateway"] = _timeout_result("gateway")
        else:
            results["gateway"] = await self._fetch_source(
                "gateway", self._gateway_client, state
            )
        if self._awx_client is not None:
            # AWX job IDs are resolved from the canonical Gateway execution
            # bindings, so AWX collection depends on the Gateway result.
            gateway_state = self._result_parts(
                "gateway", results.get("gateway")
            )[0]
            gateway_status = gateway_state.get("status")
            raw_bindings = getattr(results.get("gateway"), "execution_bindings", [])
            gateway_bindings = (
                copy.deepcopy(raw_bindings)
                if isinstance(raw_bindings, list)
                else []
            )
            if gateway_status in ("failed", "unavailable", "timed_out"):
                # AWX was never queried because its Gateway prerequisite
                # failed; do not report an unqueried source as no-match.
                results["awx"] = _gateway_prerequisite_failure_awx_result(
                    gateway_status
                )
            else:
                remaining = self._remaining(state)
                if remaining <= 0.0:
                    results["awx"] = _timeout_result("awx")
                else:
                    cap_failure = bound_job_cap_failure(gateway_bindings)
                    if cap_failure is not None:
                        # Gateway bound more AWX jobs than the AWX lookup
                        # accepts; fail closed before hand-off using the same
                        # MAX_JOB_RECORDS limit.
                        results["awx"] = cap_failure
                    else:
                        results["awx"] = await self._fetch_source(
                            "awx",
                            self._awx_client,
                            state,
                            bindings=gateway_bindings,
                        )

        evidence: List[Dict[str, Any]] = []
        bindings: List[Dict[str, Any]] = []
        uncertainties: List[Dict[str, Any]] = []
        source_states: List[Dict[str, Any]] = []
        for source, _client in sources:
            source_state, parts_evidence, parts_bindings, parts_uncertainties = (
                self._result_parts(source, results.get(source))
            )
            source_states.append(source_state)
            evidence.extend(parts_evidence)
            bindings.extend(parts_bindings)
            uncertainties.extend(parts_uncertainties)
        evidence, bindings, uncertainties = bound_evidence(
            evidence, bindings, uncertainties
        )
        return {
            "evidence": evidence,
            "execution_bindings": bindings,
            "source_states": source_states,
            "uncertainties": uncertainties,
            "awx_fetched": self._awx_client is not None,
        }

    def _available_tools(self, state: Mapping[str, Any]) -> List[Dict[str, Any]]:
        if not self._inspection_adapter.available:
            return []
        return self._inspection_adapter.available_tool_specs()

    def _model_payload(self, state: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "afk_run_id": state["afk_run_id"],
            "evidence": copy.deepcopy(state.get("evidence", [])),
            "execution_bindings": copy.deepcopy(
                state.get("execution_bindings", [])
            ),
            "source_states": copy.deepcopy(state.get("source_states", [])),
            "uncertainties": copy.deepcopy(state.get("uncertainties", [])),
            "tool_calls_used": int(state.get("tool_calls", 0)),
            "tool_call_limit": MAX_TOOL_CALLS,
            "evidence_limit": MAX_EVIDENCE_ITEMS,
            "available_tools": self._available_tools(state),
            "tool_results": copy.deepcopy(state.get("inspections", [])),
            "summary_contract": {
                "version": SUMMARY_VERSION,
                "findings": "list of {text, evidence_ids} citing supplied evidence IDs",
                "hypotheses": "list of {text, confirmed: false}",
                "next_checks": "list of {text}; read-only checks only",
            },
        }

    async def _invoke_model(
        self,
        payload: Mapping[str, Any],
        timeout: float,
        *,
        session_id: Optional[str] = None,
    ) -> Any:
        model = self._model
        if model is None:
            raise InvestigationModelError("not_configured")
        if isinstance(model, LangChainInvestigationModel):
            return await asyncio.wait_for(
                model.ainvoke(
                    payload, timeout_seconds=timeout, session_id=session_id
                ),
                timeout=timeout,
            )
        ainvoke = getattr(model, "ainvoke", None)
        if callable(ainvoke):
            if inspect.iscoroutinefunction(ainvoke):
                return await asyncio.wait_for(ainvoke(payload), timeout=timeout)
            result = await asyncio.wait_for(
                _run_sync_in_daemon_thread(lambda: ainvoke(payload)),
                timeout=timeout,
            )
            if inspect.isawaitable(result):
                return await result
            return result
        invoke = getattr(model, "invoke", None)
        if callable(invoke):
            return await asyncio.wait_for(
                _run_sync_in_daemon_thread(lambda: invoke(payload)),
                timeout=timeout,
            )
        if callable(model):
            if inspect.iscoroutinefunction(model):
                return await asyncio.wait_for(model(payload), timeout=timeout)
            result = await asyncio.wait_for(
                _run_sync_in_daemon_thread(lambda: model(payload)), timeout=timeout
            )
            if inspect.isawaitable(result):
                return await result
            return result
        raise TypeError("Investigation model has no invoke method")

    def _emit_summary_diagnostic(
        self,
        state: Mapping[str, Any],
        *,
        outcome: str,
        failure_category: Optional[str] = None,
        http_status: Optional[int] = None,
        rejection_reason: Optional[str] = None,
        tool_name: Optional[str] = None,
        tool_call_count: Optional[int] = None,
        validation_reasons: Optional[List[str]] = None,
    ) -> None:
        structured_mode, structured_reason = self._structured_output_details(state)
        emit_provider_diagnostic(
            correlation_id=state.get("correlation_id"),
            operation="summary",
            provider=self._model_provider(),
            outcome=outcome,
            failure_category=failure_category,
            http_status=http_status,
            rejection_reason=rejection_reason,
            tool_name=tool_name,
            tool_call_count=tool_call_count,
            tool_calls_requested=state.get("tool_calls_requested", 0),
            tool_calls_accepted=state.get("tool_calls_accepted", 0),
            tool_calls_rejected=state.get("tool_calls_rejected", 0),
            awx_inspection_launches_executed=state.get(
                "awx_inspection_launches_executed", 0
            ),
            tool_names=state.get("tool_names", []),
            rejection_reasons=state.get("rejection_reasons", []),
            validation_reasons=validation_reasons,
            structured_output=structured_mode,
            structured_output_reason=structured_reason,
        )

    def _model_failure(
        self,
        state: Mapping[str, Any],
        code: str,
        *,
        http_status: Optional[int] = None,
        rejection_reason: Optional[str] = None,
        tool_name: Optional[str] = None,
        tool_call_count: Optional[int] = None,
        validation_reasons: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        selected = code if code in SUMMARY_FAILURE_DETAILS else "unexpected_error"
        outcome = (
            "skipped"
            if selected in ("not_configured", "deadline_exceeded")
            else "failed"
        )
        self._emit_summary_diagnostic(
            state,
            outcome=outcome,
            failure_category=selected,
            http_status=http_status,
            rejection_reason=rejection_reason,
            tool_name=tool_name,
            tool_call_count=tool_call_count,
            validation_reasons=validation_reasons,
        )
        logger.warning("Investigation summary generation failed (%s)", selected)
        return {
            "summary": unavailable_summary(selected),
            "model_failed": True,
            "failure_code": selected,
            "pending_tool_calls": [],
            "model_calls": int(state.get("model_calls", 0)) + 1,
            "tool_calls_requested": int(
                state.get("tool_calls_requested", 0) or 0
            ),
            "tool_calls_accepted": int(
                state.get("tool_calls_accepted", 0) or 0
            ),
            "tool_calls_rejected": int(
                state.get("tool_calls_rejected", 0) or 0
            ),
            "awx_inspection_launches_executed": int(
                state.get("awx_inspection_launches_executed", 0) or 0
            ),
            "tool_names": list(state.get("tool_names", []) or []),
            "rejection_reasons": list(state.get("rejection_reasons", []) or []),
        }

    def _reject_tool_call(
        self,
        state: Mapping[str, Any],
        *,
        raw_tool_call_count: int,
        observed_tool_names: List[Any],
        rejection_reason: str,
        tool_name: Optional[str],
        tool_call_count: int,
    ) -> Dict[str, Any]:
        diagnostics = _tool_call_diagnostic_updates(
            state,
            requested_delta=raw_tool_call_count,
            rejected_delta=raw_tool_call_count,
            tool_names=observed_tool_names,
            rejection_reasons=[rejection_reason],
        )
        diagnostic_state = dict(state)
        diagnostic_state.update(diagnostics)
        return self._model_failure(
            diagnostic_state,
            "tool_call_rejected",
            rejection_reason=rejection_reason,
            tool_name=tool_name,
            tool_call_count=tool_call_count,
        )

    def _emit_summary_success(self, state: Mapping[str, Any]) -> None:
        self._emit_summary_diagnostic(state, outcome="success")

    async def _node_model_decide(
        self, state: InvestigationState
    ) -> Dict[str, Any]:
        remaining = self._remaining(state)
        if remaining <= 0.0:
            return self._model_failure(state, "deadline_exceeded")
        payload = self._model_payload(state)
        try:
            result = await self._invoke_model(
                payload,
                remaining,
                session_id=state.get("conversation_session_id"),
            )
        except asyncio.TimeoutError:
            return self._model_failure(state, "timed_out")
        except InvestigationModelError as exc:
            return self._model_failure(state, exc.code)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _, code, _ = _map_provider_exception(exc)
            provider_parse_reasons = (
                ["output:provider_parse_error"]
                if code == "malformed_output"
                else None
            )
            return self._model_failure(
                state,
                code,
                http_status=extract_http_status(exc),
                validation_reasons=provider_parse_reasons,
            )

        content, raw_tool_calls = _extract_result_parts(result)
        if raw_tool_calls:
            observed_tool_names = [
                safe_name
                for raw_call in raw_tool_calls
                for safe_name in (safe_tool_name(_tool_call_name(raw_call)),)
                if safe_name is not None
            ]
            if self._remaining(state) <= 0.0:
                deadline_diagnostics = _tool_call_diagnostic_updates(
                    state,
                    requested_delta=len(raw_tool_calls),
                    tool_names=observed_tool_names,
                )
                diagnostic_state = dict(state)
                diagnostic_state.update(deadline_diagnostics)
                return self._model_failure(
                    diagnostic_state, "deadline_exceeded"
                )
            normalized_calls: List[Dict[str, Any]] = []
            tool_call_count = int(state.get("tool_calls", 0))
            for raw_call in raw_tool_calls:
                call = _normalize_tool_call(raw_call)
                if call is None:
                    return self._reject_tool_call(
                        state,
                        raw_tool_call_count=len(raw_tool_calls),
                        observed_tool_names=observed_tool_names,
                        rejection_reason="malformed",
                        tool_name=safe_tool_name(_tool_call_name(raw_call)),
                        tool_call_count=tool_call_count,
                    )
                if call["name"] not in ALLOWED_TOOL_NAMES:
                    return self._reject_tool_call(
                        state,
                        raw_tool_call_count=len(raw_tool_calls),
                        observed_tool_names=observed_tool_names,
                        rejection_reason="unknown_tool",
                        tool_name=safe_tool_name(call["name"]),
                        tool_call_count=tool_call_count,
                    )
                if not self._inspection_adapter.is_tool_available(call["name"]):
                    return self._reject_tool_call(
                        state,
                        raw_tool_call_count=len(raw_tool_calls),
                        observed_tool_names=observed_tool_names,
                        rejection_reason="unavailable_tool",
                        tool_name=safe_tool_name(call["name"]),
                        tool_call_count=tool_call_count,
                    )
                if not validate_tool_arguments(call["name"], call["args"]):
                    return self._reject_tool_call(
                        state,
                        raw_tool_call_count=len(raw_tool_calls),
                        observed_tool_names=observed_tool_names,
                        rejection_reason="invalid_arguments",
                        tool_name=safe_tool_name(call["name"]),
                        tool_call_count=tool_call_count,
                    )
                normalized_calls.append(call)
            if tool_call_count + len(normalized_calls) > MAX_TOOL_CALLS:
                return self._reject_tool_call(
                    state,
                    raw_tool_call_count=len(raw_tool_calls),
                    observed_tool_names=observed_tool_names,
                    rejection_reason="over_budget",
                    tool_name=safe_tool_name(normalized_calls[0]["name"]),
                    tool_call_count=tool_call_count,
                )
            accepted_diagnostics = _tool_call_diagnostic_updates(
                state,
                requested_delta=len(raw_tool_calls),
                accepted_delta=len(normalized_calls),
                tool_names=observed_tool_names,
            )
            diagnostic_state = dict(state)
            diagnostic_state.update(accepted_diagnostics)
            self._emit_summary_success(diagnostic_state)
            return {
                "summary": None,
                "model_failed": False,
                "failure_code": None,
                "pending_tool_calls": normalized_calls,
                "model_calls": int(state.get("model_calls", 0)) + 1,
                **accepted_diagnostics,
            }

        known_ids = {
            item.get("evidence_id")
            for item in state.get("evidence", [])
            if isinstance(item, dict) and isinstance(item.get("evidence_id"), str)
        }
        secrets = list(self._secrets)
        session_id = state.get("conversation_session_id")
        if (
            isinstance(session_id, str)
            and session_id
            and session_id not in secrets
        ):
            secrets.append(session_id)
        summary, failure_code, validation_reasons = _parse_summary(
            content, known_ids, secrets
        )
        if failure_code is not None or summary is None:
            return self._model_failure(
                state,
                failure_code or "malformed_output",
                validation_reasons=validation_reasons,
            )
        self._emit_summary_success(state)
        return {
            "summary": summary,
            "model_failed": False,
            "failure_code": None,
            "pending_tool_calls": [],
            "model_calls": int(state.get("model_calls", 0)) + 1,
        }

    async def _node_finalize(self, state: InvestigationState) -> Dict[str, Any]:
        updates = dict(state)
        model_failed = bool(state.get("model_failed", False))
        summary = state.get("summary")
        failure_code = state.get("failure_code")
        if not isinstance(summary, dict):
            selected = failure_code or "unexpected_error"
            failure_code = selected
            summary = unavailable_summary(selected)
        evidence, bindings, uncertainties = bound_evidence(
            list(updates.get("evidence", [])),
            list(updates.get("execution_bindings", [])),
            list(updates.get("uncertainties", [])),
        )
        inspections = _reconcile_inspections(
            list(updates.get("inspections", [])), evidence
        )
        if summary.get("status") == "ok":
            known_ids = {
                item.get("evidence_id")
                for item in evidence
                if isinstance(item, dict)
            }
            ungrounded_index: Optional[int] = None
            for index, finding in enumerate(summary.get("findings", [])):
                if any(
                    ref not in known_ids
                    for ref in finding.get("evidence_ids", [])
                ):
                    ungrounded_index = index
                    break
            if ungrounded_index is not None:
                self._emit_summary_diagnostic(
                    state,
                    outcome="failed",
                    failure_category="ungrounded_output",
                    validation_reasons=[
                        "findings[{}].evidence_ids:unknown_evidence".format(
                            ungrounded_index
                        )
                    ],
                )
                summary = unavailable_summary("ungrounded_output")
                model_failed = True
                failure_code = "ungrounded_output"
            else:
                failure_code = None
        else:
            failure = summary.get("failure")
            code = failure.get("code") if isinstance(failure, dict) else None
            if isinstance(code, str) and code:
                failure_code = code
            else:
                selected = failure_code or "unexpected_error"
                failure_code = selected
                summary = unavailable_summary(selected)
        return {
            "evidence": evidence,
            "execution_bindings": bindings,
            "source_states": list(updates.get("source_states", [])),
            "uncertainties": uncertainties,
            "summary": summary,
            "inspections": inspections,
            "pending_tool_calls": [],
            "model_failed": model_failed,
            "failure_code": failure_code,
            "tool_calls": int(updates.get("tool_calls", 0)),
            "tool_calls_requested": int(
                updates.get("tool_calls_requested", 0) or 0
            ),
            "tool_calls_accepted": int(
                updates.get("tool_calls_accepted", 0) or 0
            ),
            "tool_calls_rejected": int(
                updates.get("tool_calls_rejected", 0) or 0
            ),
            "awx_inspection_launches_executed": int(
                updates.get("awx_inspection_launches_executed", 0) or 0
            ),
            "tool_names": list(updates.get("tool_names", []) or []),
            "rejection_reasons": list(
                updates.get("rejection_reasons", []) or []
            ),
            "awx_fetched": bool(updates.get("awx_fetched", False)),
        }

    async def _node_execute_inspections(
        self, state: InvestigationState
    ) -> Dict[str, Any]:
        pending = list(state.get("pending_tool_calls", []) or [])
        evidence = copy.deepcopy(list(state.get("evidence", [])))
        bindings = copy.deepcopy(list(state.get("execution_bindings", [])))
        uncertainties = copy.deepcopy(list(state.get("uncertainties", [])))
        inspections = copy.deepcopy(list(state.get("inspections", [])))
        tool_calls = int(state.get("tool_calls", 0))
        for _call in pending:
            tool_calls += 1
            tool_name = _call.get("name") if isinstance(_call, Mapping) else None
            try:
                if tool_name == OPENCODE_ACTIVITY_TOOL_NAME:
                    envelope = (
                        await self._inspection_adapter.inspect_opencode_activity(
                            state["afk_run_id"],
                            execution_bindings=bindings,
                            evidence=evidence,
                            uncertainties=uncertainties,
                            budget=state["budget"],
                            deadline_at=float(
                                state.get("graph_deadline_at", 0.0)
                            ),
                        )
                    )
                elif tool_name == OPENCODE_RUNNER_TOOL_NAME:
                    envelope = (
                        await self._inspection_adapter.inspect_opencode_runner(
                            state["afk_run_id"],
                            execution_bindings=bindings,
                            evidence=evidence,
                            uncertainties=uncertainties,
                            budget=state["budget"],
                            deadline_at=float(
                                state.get("graph_deadline_at", 0.0)
                            ),
                        )
                    )
                elif tool_name == FASTAPI_GATEWAY_TOOL_NAME:
                    envelope = (
                        await self._inspection_adapter.inspect_fastapi_gateway(
                            state["afk_run_id"],
                            budget=state["budget"],
                            deadline_at=float(
                                state.get("graph_deadline_at", 0.0)
                            ),
                        )
                    )
                elif tool_name == CLUSTER_OVERVIEW_TOOL_NAME:
                    envelope = (
                        await self._inspection_adapter.inspect_cluster_overview(
                            state["afk_run_id"],
                            budget=state["budget"],
                            deadline_at=float(
                                state.get("graph_deadline_at", 0.0)
                            ),
                        )
                    )
                else:
                    envelope = InspectionEnvelope(
                        status="error",
                        target="unproven",
                        observed_at="1970-01-01T00:00:00Z",
                        evidence=[],
                        warnings=["Rejected unapproved inspection tool call."],
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Supplemental inspection dispatch failed unexpectedly"
                )
                envelope = InspectionEnvelope(
                    status="error",
                    target="unproven",
                    observed_at=utc_now_iso(),
                    evidence=[],
                    warnings=["Supplemental inspection failed unexpectedly."],
                )
            envelope_dict = (
                envelope.to_dict()
                if hasattr(envelope, "to_dict")
                else copy.deepcopy(envelope)
            )
            inspections.append(envelope_dict)
            env_evidence = envelope_dict.get("evidence", [])
            if isinstance(env_evidence, list):
                evidence.extend(copy.deepcopy(env_evidence))
            evidence, bindings, uncertainties = bound_evidence(
                evidence, bindings, uncertainties
            )
        inspections = _reconcile_inspections(inspections, evidence)[:MAX_TOOL_CALLS]
        return {
            "evidence": evidence,
            "execution_bindings": bindings,
            "uncertainties": uncertainties,
            "inspections": inspections,
            "tool_calls": tool_calls,
            "awx_inspection_launches_executed": (
                _bound_diagnostic_tool_call_count(
                    self._inspection_adapter.launches_executed
                )
            ),
            "pending_tool_calls": [],
        }

    def _build_graph(self) -> Any:
        builder = StateGraph(InvestigationState)
        builder.add_node("gather_baseline", self._node_gather_baseline)
        builder.add_node("model_decide", self._node_model_decide)
        builder.add_node("execute_inspections", self._node_execute_inspections)
        builder.add_node("finalize", self._node_finalize)
        builder.set_entry_point("gather_baseline")
        builder.add_edge("gather_baseline", "model_decide")

        def _route_after_model(state: Mapping[str, Any]) -> str:
            if state.get("pending_tool_calls"):
                return "execute"
            return "finalize"

        builder.add_conditional_edges(
            "model_decide",
            _route_after_model,
            {"execute": "execute_inspections", "finalize": "finalize"},
        )
        builder.add_edge("execute_inspections", "model_decide")
        builder.add_edge("finalize", END)
        # No checkpointer: state lives only for this request invocation.
        return builder.compile()

    def _summary_uses_opencode_go(self) -> bool:
        model = self._model
        if not isinstance(model, LangChainInvestigationModel):
            return False
        return model.uses_opencode_go_transport

    async def investigate(
        self, afk_run_id: str, budget: RequestBudget
    ) -> GraphInvestigationResult:
        graph = self._build_graph()
        # OpenCode Go summary conversations with a valid Go configuration get
        # one fresh opaque session reused across model turns and retries within
        # this investigation only.  Other providers, invalid configurations and
        # custom/mock models receive no session identifier.
        conversation_session_id = (
            new_conversation_session_id()
            if self._summary_uses_opencode_go()
            else None
        )
        self._inspection_adapter.reset_launches_executed()
        initial: InvestigationState = {
            "afk_run_id": afk_run_id,
            "budget": budget,
            "graph_deadline_at": budget.now() + self._graph_deadline_seconds,
            "correlation_id": ensure_correlation_id(self._correlation_id),
            "conversation_session_id": conversation_session_id,
            "evidence": [],
            "execution_bindings": [],
            "source_states": [],
            "uncertainties": [],
            "inspections": [],
            "tool_calls": 0,
            "tool_calls_requested": 0,
            "tool_calls_accepted": 0,
            "tool_calls_rejected": 0,
            "awx_inspection_launches_executed": 0,
            "tool_names": [],
            "rejection_reasons": [],
            "model_calls": 0,
            "awx_fetched": False,
            "pending_tool_calls": [],
            "model_failed": False,
            "failure_code": None,
            "summary": None,
        }
        final_state = await graph.ainvoke(initial)
        return GraphInvestigationResult(
            evidence=list(final_state.get("evidence", [])),
            execution_bindings=list(final_state.get("execution_bindings", [])),
            source_states=list(final_state.get("source_states", [])),
            uncertainties=list(final_state.get("uncertainties", [])),
            summary=final_state.get("summary")
            or unavailable_summary("unexpected_error"),
            inspections=list(final_state.get("inspections", [])),
            tool_calls=int(final_state.get("tool_calls", 0)),
            tool_calls_requested=int(
                final_state.get("tool_calls_requested", 0)
            ),
            tool_calls_accepted=int(
                final_state.get("tool_calls_accepted", 0)
            ),
            tool_calls_rejected=int(
                final_state.get("tool_calls_rejected", 0)
            ),
            awx_inspection_launches_executed=int(
                final_state.get("awx_inspection_launches_executed", 0)
            ),
            tool_names=list(final_state.get("tool_names", [])),
            rejection_reasons=list(
                final_state.get("rejection_reasons", [])
            ),
            model_failed=bool(final_state.get("model_failed", False)),
            failure_code=final_state.get("failure_code"),
        )
