"""Bounded, read-only LangGraph evidence-gathering loop.

Each investigation creates its own in-memory graph state; no checkpointer or
persistent store is used.  Gateway evidence is always gathered first.  The
model may then choose whether to call the narrowly scoped read-only AWX jobs
tool, or finalize a versioned structured summary.  Deterministic rules remain
authoritative for decisions and failure stages.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph

from .awx import AwxFetchResult
from .budget import (
    DEFAULT_GRAPH_DEADLINE_SECONDS,
    RequestBudget,
    normalize_deadline_seconds,
)
from .explanations import (
    PROVIDER_ENV_NAMES,
    SUPPORTED_PROVIDERS,
    ExplanationConfig,
    _action_claim,
    _map_provider_exception,
    _resolve_config,
    _suppress_provider_transport_logs,
    normalize_provider,
)
from .gateway import GatewayFetchResult

logger = logging.getLogger(__name__)

MAX_TOOL_CALLS = 3
MAX_EVIDENCE_ITEMS = 50
MAX_SUMMARY_ITEMS = 20
MAX_SUMMARY_TEXT_CHARS = 2000
SUMMARY_VERSION = "1"
TOOL_FETCH_AWX_JOBS = "fetch_awx_jobs"
ALLOWED_TOOL_NAMES = frozenset((TOOL_FETCH_AWX_JOBS,))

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
    "decision category, recommended action and failure stage. You may call only "
    "the explicitly available read-only evidence tool(s); never claim to have "
    "performed, authorized or scheduled any AFK, AWX or Kubernetes mutation, "
    "launch, restart, recovery or deployment. Use only the supplied sanitized "
    "evidence, source links and source states; never expect or invent "
    "credentials, raw source bodies or exception text. When you are done, "
    "return a JSON object with separate 'findings' (each with 'text' and "
    "'evidence_ids' citing evidence IDs present in the supplied evidence), "
    "'hypotheses' (each with 'text' and \"confirmed\": false), and "
    "'next_checks' (each with 'text', read-only inspection only)."
)

SYSTEM_PROMPT = INVESTIGATION_SYSTEM_PROMPT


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


def _investigation_config_from_env(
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
        resolved, provider, model, failure = _resolve_config(config)
        self._resolved = resolved
        self._provider = provider
        self._model = model
        self._failure = failure

    async def ainvoke(
        self, payload: Mapping[str, Any], *, timeout_seconds: Optional[float] = None
    ) -> Any:
        if self._failure is not None:
            _, code, _ = self._failure
            raise InvestigationModelError(code)
        resolved = self._resolved
        if resolved is None:
            raise InvestigationModelError("invalid_configuration")
        timeout = float(timeout_seconds) if timeout_seconds and timeout_seconds > 0 else 1.0
        llm = ChatOpenAI(
            model=resolved.model,
            api_key=resolved.api_key,
            base_url=resolved.base_url,
            temperature=0,
            max_retries=0,
            timeout=timeout,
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
        bound = llm.bind_tools(tool_specs) if tool_specs else llm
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
    return LangChainInvestigationModel(_investigation_config_from_env(environ))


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


def bound_evidence(
    evidence: List[Dict[str, Any]],
    execution_bindings: List[Dict[str, Any]],
    uncertainties: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Dedupe/cap evidence to 50 items and drop references to dropped IDs.

    When over the cap, slots are distributed round-robin across evidence sources
    (in first-appearance order) so no present source is dropped solely because
    another source was gathered first.  Selected items are emitted in their
    original order; a single source keeps the first ``MAX_EVIDENCE_ITEMS``.
    """
    unique: List[Dict[str, Any]] = []
    seen_evidence: Set[Any] = set()
    for item in evidence:
        if not isinstance(item, dict):
            continue
        evidence_id = item.get("evidence_id")
        if evidence_id in seen_evidence:
            continue
        seen_evidence.add(evidence_id)
        unique.append(copy.deepcopy(item))
    if len(unique) <= MAX_EVIDENCE_ITEMS:
        kept = unique
    else:
        groups: Dict[str, List[int]] = {}
        for index, item in enumerate(unique):
            source = item.get("source")
            key = source if isinstance(source, str) and source else "__unknown__"
            groups.setdefault(key, []).append(index)
        selected: List[int] = []
        cursors = {key: 0 for key in groups}
        keys = list(groups)
        while len(selected) < MAX_EVIDENCE_ITEMS:
            progressed = False
            for key in keys:
                position = cursors[key]
                bucket = groups[key]
                if position >= len(bucket):
                    continue
                selected.append(bucket[position])
                cursors[key] = position + 1
                progressed = True
                if len(selected) >= MAX_EVIDENCE_ITEMS:
                    break
            if not progressed:
                break
        kept = [unique[index] for index in sorted(selected)]
    kept_ids = {item.get("evidence_id") for item in kept}

    filtered_bindings: List[Dict[str, Any]] = []
    seen_bindings: Set[Any] = set()
    for item in execution_bindings:
        if not isinstance(item, dict):
            continue
        binding_id = item.get("binding_id")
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
    for item in uncertainties:
        if not isinstance(item, dict):
            continue
        uncertainty = copy.deepcopy(item)
        uncertainty["evidence_ids"] = [
            ref
            for ref in uncertainty.get("evidence_ids", []) or []
            if ref in kept_ids
        ]
        filtered_uncertainties.append(uncertainty)
    return kept, filtered_bindings, filtered_uncertainties


def _merge_source_state(
    source_states: List[Dict[str, Any]], new_state: Dict[str, Any]
) -> List[Dict[str, Any]]:
    merged: List[Dict[str, Any]] = []
    replaced = False
    for state in source_states:
        if state.get("source") == new_state.get("source"):
            merged.append(copy.deepcopy(new_state))
            replaced = True
        else:
            merged.append(copy.deepcopy(state))
    if not replaced:
        merged.append(copy.deepcopy(new_state))
    return merged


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


def _strip_summary_fences(text: str) -> str:
    stripped = text.strip()
    lines = stripped.splitlines()
    if len(lines) >= 2 and _FENCE_OPEN_RE.match(lines[0].strip()):
        if lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
    return stripped


def _parse_summary(
    content: Any,
    known_evidence_ids: Set[str],
    secrets: List[str],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if isinstance(content, dict):
        parsed: Any = content
    elif isinstance(content, str):
        text = _strip_summary_fences(content)
        if not text:
            return None, "empty_output"
        try:
            parsed = json.loads(text)
        except ValueError:
            return None, "malformed_output"
    else:
        return None, "malformed_output"
    if not isinstance(parsed, dict):
        return None, "malformed_output"
    allowed_top = {"version", "findings", "hypotheses", "next_checks"}
    if any(key not in allowed_top for key in parsed):
        return None, "malformed_output"
    if "version" in parsed and parsed.get("version") != SUMMARY_VERSION:
        return None, "policy_violation"
    findings_raw = parsed.get("findings", [])
    hypotheses_raw = parsed.get("hypotheses", [])
    next_checks_raw = parsed.get("next_checks", [])
    if not isinstance(findings_raw, list) or not isinstance(hypotheses_raw, list):
        return None, "malformed_output"
    if not isinstance(next_checks_raw, list):
        return None, "malformed_output"
    if (
        len(findings_raw) > MAX_SUMMARY_ITEMS
        or len(hypotheses_raw) > MAX_SUMMARY_ITEMS
        or len(next_checks_raw) > MAX_SUMMARY_ITEMS
    ):
        return None, "policy_violation"

    def _clean_text(value: Any) -> Optional[str]:
        if not isinstance(value, str) or not value.strip():
            return None
        if len(value) > MAX_SUMMARY_TEXT_CHARS:
            return None
        return value.strip()

    findings: List[Dict[str, Any]] = []
    for item in findings_raw:
        if not isinstance(item, dict) or set(item) - {"text", "evidence_ids"}:
            return None, "malformed_output"
        text = _clean_text(item.get("text"))
        evidence_ids = item.get("evidence_ids")
        if text is None or not isinstance(evidence_ids, list) or not evidence_ids:
            return None, "malformed_output"
        if any(not isinstance(ref, str) or not ref for ref in evidence_ids):
            return None, "malformed_output"
        if len(set(evidence_ids)) != len(evidence_ids):
            return None, "malformed_output"
        if any(ref not in known_evidence_ids for ref in evidence_ids):
            return None, "ungrounded_output"
        findings.append({"text": text, "evidence_ids": list(evidence_ids)})

    hypotheses: List[Dict[str, Any]] = []
    for item in hypotheses_raw:
        if isinstance(item, str):
            text = _clean_text(item)
            confirmed = False
        elif isinstance(item, dict):
            if set(item) - {"text", "confirmed"}:
                return None, "malformed_output"
            text = _clean_text(item.get("text"))
            confirmed = item.get("confirmed", False)
        else:
            return None, "malformed_output"
        if text is None:
            return None, "malformed_output"
        if confirmed is not False:
            return None, "policy_violation"
        hypotheses.append({"text": text, "confirmed": False})

    next_checks: List[Dict[str, Any]] = []
    for item in next_checks_raw:
        if isinstance(item, str):
            text = _clean_text(item)
        elif isinstance(item, dict):
            if set(item) - {"text"}:
                return None, "malformed_output"
            text = _clean_text(item.get("text"))
        else:
            return None, "malformed_output"
        if text is None:
            return None, "malformed_output"
        next_checks.append({"text": text})

    all_texts = [item["text"] for item in findings]
    all_texts.extend(item["text"] for item in hypotheses)
    all_texts.extend(item["text"] for item in next_checks)
    combined = "\n".join(all_texts)
    if any(secret and secret in combined for secret in secrets):
        return None, "policy_violation"
    if "Traceback" in combined or "Authorization: Bearer" in combined:
        return None, "policy_violation"
    if any(_action_claim(text) for text in all_texts):
        return None, "policy_violation"
    return ok_summary(findings, hypotheses, next_checks), None


class InvestigationState(TypedDict, total=False):
    afk_run_id: str
    budget: RequestBudget
    graph_deadline_at: float
    evidence: List[Dict[str, Any]]
    execution_bindings: List[Dict[str, Any]]
    source_states: List[Dict[str, Any]]
    uncertainties: List[Dict[str, Any]]
    tool_calls: int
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
    tool_calls: int = 0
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
    ) -> None:
        self._gateway_client = gateway_client
        self._awx_client = awx_client
        self._model = model
        self._graph_deadline_seconds = (
            normalize_deadline_seconds(
                graph_deadline_seconds, default=DEFAULT_GRAPH_DEADLINE_SECONDS
            )
            if graph_deadline_seconds is not None
            else DEFAULT_GRAPH_DEADLINE_SECONDS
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

    def _remaining(self, state: Mapping[str, Any]) -> float:
        budget = state["budget"]
        remaining = budget.remaining_seconds()
        deadline_at = float(state.get("graph_deadline_at", 0.0))
        graph_remaining = deadline_at - budget.now()
        if graph_remaining <= 0.0:
            return 0.0
        return min(remaining, graph_remaining)

    async def _invoke_client(
        self, client: Any, afk_run_id: str, budget: RequestBudget
    ) -> Any:
        async_method = getattr(client, "fetch_run_async", None)
        if callable(async_method) and inspect.iscoroutinefunction(async_method):
            if _accepts_keyword(async_method, "budget"):
                return await async_method(afk_run_id, budget=budget)
            return await async_method(afk_run_id)
        fetch = getattr(client, "fetch_run", None)
        if not callable(fetch):
            raise TypeError("Investigation client has no fetch_run method")
        if inspect.iscoroutinefunction(fetch):
            if _accepts_keyword(fetch, "budget"):
                return await fetch(afk_run_id, budget=budget)
            return await fetch(afk_run_id)
        if _accepts_keyword(fetch, "budget"):
            return await _run_sync_in_daemon_thread(
                lambda: fetch(afk_run_id, budget=budget)
            )
        return await _run_sync_in_daemon_thread(lambda: fetch(afk_run_id))

    async def _fetch_source(
        self, source: str, client: Any, state: Mapping[str, Any]
    ) -> Any:
        remaining = self._remaining(state)
        if remaining <= 0.0:
            return _timeout_result(source)
        try:
            return await asyncio.wait_for(
                self._invoke_client(client, state["afk_run_id"], state["budget"]),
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

    def _merge_result(
        self, state: Mapping[str, Any], result: Any
    ) -> Dict[str, Any]:
        evidence = list(state.get("evidence", []))
        evidence.extend(copy.deepcopy(item) for item in getattr(result, "evidence", []))
        bindings = list(state.get("execution_bindings", []))
        bindings.extend(
            copy.deepcopy(item) for item in getattr(result, "execution_bindings", [])
        )
        uncertainties = list(state.get("uncertainties", []))
        uncertainties.extend(
            copy.deepcopy(item) for item in getattr(result, "uncertainties", [])
        )
        evidence, bindings, uncertainties = bound_evidence(
            evidence, bindings, uncertainties
        )
        source_states = _merge_source_state(
            list(state.get("source_states", [])),
            getattr(result, "source_state", {}),
        )
        return {
            "evidence": evidence,
            "execution_bindings": bindings,
            "source_states": source_states,
            "uncertainties": uncertainties,
        }

    async def _node_gather_gateway(
        self, state: InvestigationState
    ) -> Dict[str, Any]:
        result = await self._fetch_source(
            "gateway", self._gateway_client, state
        )
        return self._merge_result(state, result)

    def _available_tools(self, state: Mapping[str, Any]) -> List[Dict[str, Any]]:
        if self._awx_client is None:
            return []
        if int(state.get("tool_calls", 0)) >= MAX_TOOL_CALLS:
            return []
        return [
            {
                "name": TOOL_FETCH_AWX_JOBS,
                "description": (
                    "Read-only GET of AWX job evidence for this AFK run. "
                    "Narrowly scoped to the requested afk_run_id; no mutations."
                ),
                "read_only": True,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "afk_run_id": {
                            "type": "string",
                            "description": "Must match the requested AFK run.",
                        }
                    },
                    "additionalProperties": False,
                },
            }
        ]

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
            "summary_contract": {
                "version": SUMMARY_VERSION,
                "findings": "list of {text, evidence_ids} citing supplied evidence IDs",
                "hypotheses": "list of {text, confirmed: false}",
                "next_checks": "list of {text}; read-only checks only",
            },
        }

    async def _invoke_model(self, payload: Mapping[str, Any], timeout: float) -> Any:
        model = self._model
        if model is None:
            raise InvestigationModelError("not_configured")
        if isinstance(model, LangChainInvestigationModel):
            return await asyncio.wait_for(
                model.ainvoke(payload, timeout_seconds=timeout), timeout=timeout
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

    def _model_failure(
        self, state: Mapping[str, Any], code: str
    ) -> Dict[str, Any]:
        selected = code if code in SUMMARY_FAILURE_DETAILS else "unexpected_error"
        logger.warning("Investigation summary generation failed (%s)", selected)
        return {
            "summary": unavailable_summary(selected),
            "model_failed": True,
            "failure_code": selected,
            "pending_tool_calls": [],
            "model_calls": int(state.get("model_calls", 0)) + 1,
        }

    async def _node_model_decide(
        self, state: InvestigationState
    ) -> Dict[str, Any]:
        remaining = self._remaining(state)
        if remaining <= 0.0:
            return self._model_failure(state, "deadline_exceeded")
        payload = self._model_payload(state)
        try:
            result = await self._invoke_model(payload, remaining)
        except asyncio.TimeoutError:
            return self._model_failure(state, "timed_out")
        except InvestigationModelError as exc:
            return self._model_failure(state, exc.code)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _, code, _ = _map_provider_exception(exc)
            return self._model_failure(state, code)

        content, raw_tool_calls = _extract_result_parts(result)
        if raw_tool_calls:
            if self._remaining(state) <= 0.0:
                return self._model_failure(state, "deadline_exceeded")
            tools = self._available_tools(state)
            allowed_names = {item["name"] for item in tools}
            normalized: List[Dict[str, Any]] = []
            for raw_call in raw_tool_calls:
                call = _normalize_tool_call(raw_call)
                if call is None:
                    return self._model_failure(state, "tool_call_rejected")
                if call["name"] not in ALLOWED_TOOL_NAMES:
                    return self._model_failure(state, "tool_call_rejected")
                if call["name"] not in allowed_names:
                    return self._model_failure(state, "tool_call_rejected")
                args = call["args"]
                if set(args) - {"afk_run_id"}:
                    return self._model_failure(state, "tool_call_rejected")
                requested_run = args.get("afk_run_id")
                if requested_run is not None and requested_run != state["afk_run_id"]:
                    return self._model_failure(state, "tool_call_rejected")
                normalized.append(call)
            if int(state.get("tool_calls", 0)) + len(normalized) > MAX_TOOL_CALLS:
                return self._model_failure(state, "tool_call_rejected")
            return {
                "pending_tool_calls": normalized,
                "model_calls": int(state.get("model_calls", 0)) + 1,
            }

        known_ids = {
            item.get("evidence_id")
            for item in state.get("evidence", [])
            if isinstance(item, dict) and isinstance(item.get("evidence_id"), str)
        }
        summary, failure_code = _parse_summary(content, known_ids, self._secrets)
        if failure_code is not None or summary is None:
            return self._model_failure(state, failure_code or "malformed_output")
        return {
            "summary": summary,
            "model_failed": False,
            "failure_code": None,
            "pending_tool_calls": [],
            "model_calls": int(state.get("model_calls", 0)) + 1,
        }

    async def _node_run_tools(self, state: InvestigationState) -> Dict[str, Any]:
        pending = list(state.get("pending_tool_calls", []))
        tool_calls = int(state.get("tool_calls", 0))
        awx_fetched = bool(state.get("awx_fetched", False))
        failure_code: Optional[str] = None
        updates = dict(state)
        for _call in pending:
            if tool_calls >= MAX_TOOL_CALLS:
                failure_code = "tool_call_rejected"
                break
            if self._remaining(state) <= 0.0:
                failure_code = "deadline_exceeded"
                break
            tool_calls += 1
            result = await self._fetch_source(
                "awx", self._awx_client, state
            )
            merged = self._merge_result(updates, result)
            updates.update(merged)
            awx_fetched = True
            if self._remaining(state) <= 0.0:
                failure_code = "deadline_exceeded"
                break
        update: Dict[str, Any] = {
            "evidence": updates.get("evidence", []),
            "execution_bindings": updates.get("execution_bindings", []),
            "source_states": updates.get("source_states", []),
            "uncertainties": updates.get("uncertainties", []),
            "tool_calls": tool_calls,
            "awx_fetched": awx_fetched,
            "pending_tool_calls": [],
        }
        if failure_code is not None:
            selected = failure_code
            logger.warning("Investigation summary generation failed (%s)", selected)
            update.update(
                {
                    "summary": unavailable_summary(selected),
                    "model_failed": True,
                    "failure_code": selected,
                }
            )
        return update

    def _route_after_model(self, state: InvestigationState) -> str:
        if state.get("model_failed"):
            return "finalize"
        if state.get("pending_tool_calls"):
            return "tools"
        return "finalize"

    def _route_after_tools(self, state: InvestigationState) -> str:
        if state.get("model_failed"):
            return "finalize"
        return "model"

    async def _node_finalize(self, state: InvestigationState) -> Dict[str, Any]:
        updates = dict(state)
        model_failed = bool(state.get("model_failed", False))
        summary = state.get("summary")
        failure_code = state.get("failure_code")
        if not isinstance(summary, dict):
            selected = failure_code or "unexpected_error"
            failure_code = selected
            summary = unavailable_summary(selected)
        if model_failed and self._awx_client is not None and not state.get(
            "awx_fetched", False
        ):
            result = await self._fetch_source(
                "awx", self._awx_client, state
            )
            updates.update(self._merge_result(updates, result))
            updates["awx_fetched"] = True
            updates["tool_calls"] = min(
                MAX_TOOL_CALLS, int(state.get("tool_calls", 0)) + 1
            )
        evidence, bindings, uncertainties = bound_evidence(
            list(updates.get("evidence", [])),
            list(updates.get("execution_bindings", [])),
            list(updates.get("uncertainties", [])),
        )
        if summary.get("status") == "ok":
            known_ids = {
                item.get("evidence_id")
                for item in evidence
                if isinstance(item, dict)
            }
            ungrounded = False
            for finding in summary.get("findings", []):
                if any(
                    ref not in known_ids
                    for ref in finding.get("evidence_ids", [])
                ):
                    ungrounded = True
                    break
            if ungrounded:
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
            "model_failed": model_failed,
            "failure_code": failure_code,
            "tool_calls": int(updates.get("tool_calls", 0)),
            "awx_fetched": bool(updates.get("awx_fetched", False)),
        }

    def _build_graph(self) -> Any:
        builder = StateGraph(InvestigationState)
        builder.add_node("gather_gateway", self._node_gather_gateway)
        builder.add_node("model_decide", self._node_model_decide)
        builder.add_node("run_tools", self._node_run_tools)
        builder.add_node("finalize", self._node_finalize)
        builder.set_entry_point("gather_gateway")
        builder.add_edge("gather_gateway", "model_decide")
        builder.add_conditional_edges(
            "model_decide",
            self._route_after_model,
            {"tools": "run_tools", "finalize": "finalize"},
        )
        builder.add_conditional_edges(
            "run_tools",
            self._route_after_tools,
            {"model": "model_decide", "finalize": "finalize"},
        )
        builder.add_edge("finalize", END)
        # No checkpointer: state lives only for this request invocation.
        return builder.compile()

    async def investigate(
        self, afk_run_id: str, budget: RequestBudget
    ) -> GraphInvestigationResult:
        graph = self._build_graph()
        initial: InvestigationState = {
            "afk_run_id": afk_run_id,
            "budget": budget,
            "graph_deadline_at": budget.now() + self._graph_deadline_seconds,
            "evidence": [],
            "execution_bindings": [],
            "source_states": [],
            "uncertainties": [],
            "tool_calls": 0,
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
            tool_calls=int(final_state.get("tool_calls", 0)),
            model_failed=bool(final_state.get("model_failed", False)),
            failure_code=final_state.get("failure_code"),
        )
