"""Optional LangChain-generated explanations for read-only investigations.

Explanations are strictly advisory text generated after the deterministic
evidence, failure stage and decision have been fixed and validated.  The model
has no tools, cannot write to AFK/AWX and its output is treated as untrusted
text: it is validated against the explanation-only contract and any failure
degrades to a structured explanation status while the deterministic response
stays intact.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import inspect
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
import langchain_openai

from .budget import RequestBudget
from .gateway import _valid_token, normalize_base_url
from .rules import DECISION_CATEGORIES, FAILURE_STAGES, RECOMMENDED_ACTIONS

_ORIGINAL_CHAT_OPENAI = ChatOpenAI

logger = logging.getLogger(__name__)

PROVIDER_OPENAI = "openai"
PROVIDER_OPENCODE_GO = "opencode_go"
PROVIDER_OPENROUTER = "openrouter"
PROVIDER_NONE = "none"
PROVIDER_INVALID = "invalid"
SUPPORTED_PROVIDERS: Tuple[str, ...] = (
    PROVIDER_OPENAI,
    PROVIDER_OPENCODE_GO,
    PROVIDER_OPENROUTER,
)

PROVIDER_ENV_NAMES: Dict[str, Tuple[str, str]] = {
    PROVIDER_OPENAI: ("OPENAI_BASE_URL", "OPENAI_API_KEY"),
    PROVIDER_OPENCODE_GO: ("OPENCODE_GO_BASE_URL", "OPENCODE_GO_API_KEY"),
    PROVIDER_OPENROUTER: ("OPENROUTER_BASE_URL", "OPENROUTER_API_KEY"),
}
EXPLANATION_PROVIDER_ENV = "AFK_EXPLANATION_PROVIDER"
EXPLANATION_MODEL_ENV = "AFK_EXPLANATION_MODEL"
EXPLANATION_ENV_VARS: Tuple[str, ...] = (
    EXPLANATION_PROVIDER_ENV,
    EXPLANATION_MODEL_ENV,
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "OPENCODE_GO_BASE_URL",
    "OPENCODE_GO_API_KEY",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_API_KEY",
)

FAILURE_DETAILS: Dict[str, str] = {
    "not_configured": "The explanation provider is not configured.",
    "invalid_configuration": "The explanation provider configuration is missing or invalid.",
    "credential_rejected": "The explanation provider rejected the configured credentials.",
    "rate_limited": "The explanation provider rate limit was exceeded.",
    "provider_error": "The explanation provider returned an error response.",
    "unavailable": "The explanation provider could not be reached.",
    "timed_out": "The explanation model call timed out within the shared request budget.",
    "deadline_exceeded": (
        "The shared request deadline was exhausted before the explanation could be generated."
    ),
    "empty_output": "The explanation provider returned an empty response.",
    "malformed_output": "The explanation provider returned malformed explanation output.",
    "policy_violation": "The explanation output violated the explanation-only contract.",
    "decision_mismatch": (
        "The explanation output contradicted or attempted to override deterministic fields."
    ),
    "action_claim": "The explanation output claimed an action was taken or authorized.",
    "tool_call_rejected": "The explanation output attempted to use tools.",
    "ungrounded_output": (
        "The explanation output referenced facts not present in the supplied evidence."
    ),
    "unexpected_error": "Explanation generation failed unexpectedly.",
}

MAX_EXPLANATION_CHARS = 8000

SYSTEM_PROMPT = (
    "You are a read-only explanation assistant for an AFK run investigation. "
    "A deterministic rule engine has already computed the evidence, failure stage, "
    "decision category and recommended action. You must ONLY explain the supplied "
    "investigation JSON. Never choose or change the decision category, recommended "
    "action, failure stage, evidence, source states or uncertainties. Never invent "
    "facts, evidence identifiers, statuses, source links or timestamps that are not "
    "present in the supplied JSON. Never claim, imply or suggest that an action has "
    "been taken, is being taken, or is authorized; the decision is advisory only. "
    "Do not call tools. Return a concise plain-text explanation (not JSON) grounded "
    "only in the supplied evidence and uncertainty."
)
HUMAN_TEMPLATE = "Explain this deterministic investigation result for an agent consumer:\n{investigation_json}"

_DETERMINISTIC_KEYS: Tuple[str, ...] = (
    "schema_version",
    "afk_run_id",
    "evidence",
    "execution_bindings",
    "failure_stage",
    "decision",
    "source_states",
    "uncertainties",
)


def normalize_provider(value: Any) -> Optional[str]:
    """Normalize a provider selector to a canonical name, ``none`` or invalid."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in ("", "none", "disabled", "off"):
        return PROVIDER_NONE
    if normalized == "opencode":
        return PROVIDER_OPENCODE_GO
    if normalized in SUPPORTED_PROVIDERS:
        return normalized
    return PROVIDER_INVALID


def explanation_env_present(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return any(name in env for name in EXPLANATION_ENV_VARS)


@dataclass(frozen=True)
class ExplanationConfig:
    """Runtime explanation provider configuration.

    The API key is excluded from ``repr`` so accidental logging cannot reveal
    credentials.  Values come only from runtime environment/config; none are
    hardcoded or committed.
    """

    provider: Optional[str] = None
    model: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = field(default=None, repr=False, compare=False)

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "ExplanationConfig":
        env = os.environ if environ is None else environ
        raw_provider = env.get(EXPLANATION_PROVIDER_ENV)
        if raw_provider is None:
            provider: Optional[str] = None
        else:
            provider = normalize_provider(raw_provider)
        model = env.get(EXPLANATION_MODEL_ENV)
        base_url: Optional[str] = None
        api_key: Optional[str] = None
        if provider in SUPPORTED_PROVIDERS:
            base_url_env, api_key_env = PROVIDER_ENV_NAMES[provider]
            base_url = env.get(base_url_env)
            api_key = env.get(api_key_env)
        return cls(
            provider=provider,
            model=model,
            base_url=base_url,
            api_key=api_key,
        )


def _valid_model_name(value: Any) -> bool:
    return _valid_token(value)


def _resolve_config(
    config: ExplanationConfig,
) -> Tuple[Optional[ExplanationConfig], Optional[str], Optional[str], Optional[Tuple[str, str, str]]]:
    """Validate config and return ``(resolved, provider_info, model_info, failure)``."""
    raw_provider = config.provider
    if raw_provider is None:
        return None, None, None, (
            "unknown",
            "not_configured",
            FAILURE_DETAILS["not_configured"],
        )
    provider = normalize_provider(raw_provider)
    if provider == PROVIDER_NONE:
        return None, None, None, (
            "unknown",
            "not_configured",
            FAILURE_DETAILS["not_configured"],
        )
    if provider not in SUPPORTED_PROVIDERS:
        return None, None, None, (
            "failed",
            "invalid_configuration",
            "The explanation provider is not recognized.",
        )
    model_info = config.model if _valid_model_name(config.model) else None
    if not _valid_model_name(config.model):
        return None, provider, None, (
            "failed",
            "invalid_configuration",
            "The explanation model is not configured or is invalid.",
        )
    base_url = normalize_base_url(config.base_url)
    if base_url is None:
        return None, provider, model_info, (
            "failed",
            "invalid_configuration",
            "The explanation provider base URL is not configured or is invalid.",
        )
    if not _valid_token(config.api_key):
        return None, provider, model_info, (
            "failed",
            "invalid_configuration",
            "The explanation provider credentials are not configured.",
        )
    resolved = ExplanationConfig(
        provider=provider,
        model=config.model,
        base_url=base_url,
        api_key=config.api_key,
    )
    return resolved, provider, model_info, None


def fallback_explanation(
    status: str = "failed",
    code: str = "unexpected_error",
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    detail: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a contract-valid structured explanation failure/unknown state."""
    fixed_detail = detail or FAILURE_DETAILS.get(code, FAILURE_DETAILS["unexpected_error"])
    explanation: Dict[str, Any] = {
        "text": (
            "Explanation unavailable: {} Deterministic evidence and advisory "
            "decision are unchanged."
        ).format(fixed_detail),
        "status": status,
        "failure": {"code": code, "detail": fixed_detail},
    }
    if provider:
        explanation["provider"] = provider
    if model:
        explanation["model"] = model
    return explanation


def _build_prompt_payload(response: Mapping[str, Any]) -> str:
    payload = {
        key: copy.deepcopy(response[key])
        for key in _DETERMINISTIC_KEYS
        if key in response
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@contextlib.contextmanager
def _suppress_provider_transport_logs() -> Iterator[None]:
    """Prevent third-party HTTP clients from logging provider URLs or payloads."""
    names = ("httpx", "httpcore", "openai")
    previous = {name: logging.getLogger(name).level for name in names}
    for name in names:
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        for name, level in previous.items():
            logging.getLogger(name).setLevel(level)


def _default_chain_factory(
    config: ExplanationConfig, timeout_seconds: float
) -> Any:
    prompt = ChatPromptTemplate.from_messages(
        [("system", SYSTEM_PROMPT), ("human", HUMAN_TEMPLATE)]
    )
    # Support tests/hosts patching either this module's ChatOpenAI or
    # langchain_openai.ChatOpenAI while still using real LangChain by default.
    llm_cls = ChatOpenAI
    if llm_cls is _ORIGINAL_CHAT_OPENAI:
        llm_cls = getattr(langchain_openai, "ChatOpenAI", ChatOpenAI)
    # No tools are bound and no retries are allowed, so the model cannot write
    # to AFK/AWX or extend the shared request budget.
    llm = llm_cls(
        model=config.model,
        api_key=config.api_key,
        base_url=config.base_url,
        temperature=0,
        max_retries=0,
        timeout=timeout_seconds,
    )
    try:
        return prompt | llm
    except TypeError:
        return llm


async def _run_in_daemon_thread(func: Callable[[], Any]) -> Any:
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
        except BaseException as exc:  # propagate to the awaiting task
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
        target=_runner, name="afk-investigator-explanation", daemon=True
    ).start()
    return await future


async def _invoke_chain(chain: Any, inputs: Dict[str, Any], timeout_seconds: float) -> Any:
    ainvoke = getattr(chain, "ainvoke", None)
    if callable(ainvoke):
        if inspect.iscoroutinefunction(ainvoke):
            return await asyncio.wait_for(ainvoke(inputs), timeout=timeout_seconds)
        result = await asyncio.wait_for(
            _run_in_daemon_thread(lambda: ainvoke(inputs)),
            timeout=timeout_seconds,
        )
        if inspect.isawaitable(result):
            return await asyncio.wait_for(result, timeout=timeout_seconds)
        return result
    invoke = getattr(chain, "invoke", None)
    if callable(invoke):
        return await asyncio.wait_for(
            _run_in_daemon_thread(lambda: invoke(inputs)),
            timeout=timeout_seconds,
        )
    raise TypeError("Explanation chain has no invoke method")


def _map_provider_exception(exc: BaseException) -> Tuple[str, str, str]:
    status_code = getattr(exc, "status_code", None)
    if not isinstance(status_code, int):
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
    name = type(exc).__name__
    lower_name = name.lower()
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in lower_name:
        return "failed", "timed_out", FAILURE_DETAILS["timed_out"]
    if isinstance(status_code, int):
        if status_code == 401:
            return (
                "failed",
                "credential_rejected",
                "The explanation provider rejected the configured credentials (HTTP 401).",
            )
        if status_code == 403:
            return (
                "failed",
                "credential_rejected",
                "The explanation provider refused the request (HTTP 403).",
            )
        if status_code == 429:
            return (
                "failed",
                "rate_limited",
                "The explanation provider rate limit was exceeded (HTTP 429).",
            )
        if 400 <= status_code < 500:
            return (
                "failed",
                "provider_error",
                "The explanation provider rejected the request (HTTP {}).".format(
                    status_code
                ),
            )
        if status_code >= 500:
            return (
                "failed",
                "provider_error",
                "The explanation provider returned HTTP {}.".format(status_code),
            )
    if any(
        marker in lower_name
        for marker in ("connection", "connect", "network", "unavailable")
    ):
        return "failed", "unavailable", FAILURE_DETAILS["unavailable"]
    if any(marker in lower_name for marker in ("json", "parse", "validation")):
        return "failed", "malformed_output", FAILURE_DETAILS["malformed_output"]
    if any(marker in lower_name for marker in ("api", "response", "provider")):
        return "failed", "provider_error", FAILURE_DETAILS["provider_error"]
    return "failed", "unexpected_error", FAILURE_DETAILS["unexpected_error"]


def _has_tool_calls(result: Any) -> bool:
    if isinstance(result, dict):
        return bool(result.get("tool_calls") or result.get("function_call"))
    calls = getattr(result, "tool_calls", None)
    if calls:
        return True
    additional = getattr(result, "additional_kwargs", None)
    if isinstance(additional, dict) and (
        additional.get("tool_calls") or additional.get("function_call")
    ):
        return True
    return False


_FENCE_OPEN_RE = re.compile(r"\A```[ \t]*([A-Za-z0-9_+.-]*)[ \t]*\Z")
_FENCE_CLOSE_RE = re.compile(r"\A```[ \t]*\Z")


def _strip_bom_and_whitespace(text: str) -> str:
    stripped = text.strip()
    while stripped.startswith("\ufeff"):
        stripped = stripped[1:].strip()
    return stripped


def _unwrap_fenced_output(
    text: str,
) -> Tuple[Optional[str], Optional[str], bool]:
    """Unwrap a Markdown fence covering the whole output.

    Returns ``(body, language, malformed)``.  ``body`` is ``None`` when the
    output is not fenced; ``malformed`` is ``True`` for a fence-like output
    that cannot be unwrapped cleanly.
    """
    if not text.startswith("```"):
        return None, None, False
    lines = text.splitlines()
    if len(lines) < 2:
        return None, None, True
    open_match = _FENCE_OPEN_RE.match(lines[0])
    if open_match is None or _FENCE_CLOSE_RE.match(lines[-1]) is None:
        return None, None, True
    body = _strip_bom_and_whitespace("\n".join(lines[1:-1]))
    return body, open_match.group(1).lower(), False


def _extract_text(
    result: Any, response: Mapping[str, Any]
) -> Tuple[Optional[str], Optional[Tuple[str, str]]]:
    if _has_tool_calls(result):
        return None, ("tool_call_rejected", FAILURE_DETAILS["tool_call_rejected"])
    if isinstance(result, str):
        text = result
    elif isinstance(result, dict):
        return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
    else:
        if result is None:
            return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
        content = getattr(result, "content", None)
        if not isinstance(content, str):
            return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
        text = content
    if not text.strip():
        return None, ("empty_output", FAILURE_DETAILS["empty_output"])
    if len(text) > MAX_EXPLANATION_CHARS:
        return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
    if any(ord(ch) < 32 and ch not in ("\n", "\r", "\t") for ch in text):
        return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
    stripped = _strip_bom_and_whitespace(text)
    if not stripped:
        return None, ("empty_output", FAILURE_DETAILS["empty_output"])
    fenced_body, fence_language, malformed_fence = _unwrap_fenced_output(stripped)
    if malformed_fence:
        return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
    if fenced_body is not None:
        stripped = fenced_body
        if not stripped:
            return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
        if fence_language == "json" and not (
            stripped.startswith("{") or stripped.startswith("[")
        ):
            return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
        if isinstance(parsed, (dict, list)):
            return None, _validate_structured_text(parsed, response)
        return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
    return stripped, None


def _validate_structured_text(
    parsed: Any, response: Mapping[str, Any]
) -> Tuple[str, str]:
    if isinstance(parsed, dict):
        if parsed.get("tool_calls") or parsed.get("function_call"):
            return "tool_call_rejected", FAILURE_DETAILS["tool_call_rejected"]
        if parsed.get("authorizes_action") is True or parsed.get("advisory_only") is False:
            return "action_claim", FAILURE_DETAILS["action_claim"]
        decision = response.get("decision") if isinstance(response.get("decision"), dict) else {}
        if "category" in parsed and parsed.get("category") != decision.get("category"):
            return "decision_mismatch", FAILURE_DETAILS["decision_mismatch"]
        if "recommended_action" in parsed and parsed.get(
            "recommended_action"
        ) != decision.get("recommended_action"):
            return "decision_mismatch", FAILURE_DETAILS["decision_mismatch"]
        if "failure_stage" in parsed and parsed.get("failure_stage") != response.get(
            "failure_stage"
        ):
            return "decision_mismatch", FAILURE_DETAILS["decision_mismatch"]
        if isinstance(parsed.get("decision"), dict):
            nested = parsed["decision"]
            if nested.get("category") not in (None, decision.get("category")) or nested.get(
                "recommended_action"
            ) not in (None, decision.get("recommended_action")):
                return "decision_mismatch", FAILURE_DETAILS["decision_mismatch"]
        if any(
            key in parsed
            for key in (
                "category",
                "recommended_action",
                "failure_stage",
                "decision",
                "evidence",
            )
        ):
            return "malformed_output", FAILURE_DETAILS["malformed_output"]
    return "malformed_output", FAILURE_DETAILS["malformed_output"]


def _token_present(token: str, text: str) -> bool:
    return (
        re.search(
            r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])", text
        )
        is not None
    )


def _decision_mismatch(text: str, response: Mapping[str, Any]) -> bool:
    decision = response.get("decision") if isinstance(response.get("decision"), dict) else {}
    expected_category = decision.get("category")
    expected_action = decision.get("recommended_action")
    for candidate in DECISION_CATEGORIES:
        if candidate == expected_category:
            continue
        if candidate == "unknown":
            if re.search(
                r"\b(?:category|classification|decision)\b\s*(?:is|was|:|=|of)?\s*[\"']?unknown\b",
                text,
                re.IGNORECASE,
            ):
                return True
            if re.search(
                r"[\"']category[\"']\s*:\s*[\"']unknown[\"']",
                text,
                re.IGNORECASE,
            ):
                return True
            continue
        if _token_present(candidate, text):
            return True
    for candidate in RECOMMENDED_ACTIONS:
        if candidate == expected_action:
            continue
        if _token_present(candidate, text):
            return True
    expected_stage = response.get("failure_stage")
    expected_stage_value = None
    if isinstance(expected_stage, dict) and expected_stage.get("status") == "established":
        expected_stage_value = expected_stage.get("value")
    for stage in FAILURE_STAGES:
        if stage == expected_stage_value:
            continue
        pattern = (
            r"\bfailure[\s_-]*stage\b\s*(?:is|was|:|=)\s*[\"']?"
            + re.escape(stage)
            + r"(?![A-Za-z0-9_])"
        )
        if re.search(pattern, text, re.IGNORECASE):
            return True
    return False


_ACTION_VERBS = (
    "taken|performed|executed|triggered|initiated|launched|cancelled|canceled|"
    "retried|restarted|deleted|created|updated|modified|authorized|remediated|"
    "resolved|completed|stopped|started|terminated|aborted|paused|resumed|"
    "removed|applied|patched|deployed|scaled|scheduled|cleared|rotated|revoked|"
    "granted|approved|disabled|enabled"
)
_FIRST_PERSON_SUBJECT = r"(?:i|we)"
_OWNER_SUBJECT = (
    r"(?:(?:this|the)\s+)?(?:assistant|model|agent|response|investigation)"
)
_AUTH_SUBJECT = (
    r"(?:i|we|(?:(?:this|the)\s+)?"
    r"(?:assistant|model|agent|response|investigation|explanation))"
)
_OWNER_AGENT = (
    r"(?:me|us|(?:(?:this|the)\s+)?(?:assistant|model|agent|response|investigation))"
)
_OWNER_POSSESSIVE = (
    r"(?:my|our|(?:(?:this\s+|the\s+)?"
    r"(?:assistant|model|agent|response|investigation))(?:'s|’s|s'))"
)
_ACTION_TARGET_NOUNS = (
    r"jobs?|executions?|runs?|workflows?|templates?|actions?|afk|awx|"
    r"remediation|recovery|services?|deployments?|pipelines?|secrets?|"
    r"credentials?|tokens?|clusters?|nodes?|pods?|containers?|images?|"
    r"applications?|apps?|systems?|environments?|releases?|versions?|"
    r"builds?|issues?|errors?|incidents?|alerts?|configurations?|configs?|"
    r"resources?|records?|tasks?|steps?|projects?|repositories?|repos?|"
    r"artifacts?"
)
_ACTION_NOUNS = r"(?:" + _ACTION_TARGET_NOUNS + r")"
_ACTION_TARGETS = r"(?:" + _ACTION_TARGET_NOUNS + r"|it|them)\b"
_CLAIM_AUX = (
    r"(?:(?:have|has|had|just|already|successfully|also|then|now|previously)\s+)*"
)
_PAST_ACTION_ADVERBS = (
    r"(?:(?:just|already|successfully|also|then|now|previously)\s+)*"
)
_PASSIVE_AUX = r"(?:was|were|is|are|has\s+been|have\s+been|had\s+been)"
_PASSIVE_ADVERBS = (
    r"(?:(?:successfully|already|also|then|now|previously)\s+)*"
)
_POST_VERB_ADVERBS = (
    r"(?:\s+(?:successfully|already|also|then|now|previously))*"
)
_ACTION_TAKEN = r"(?:taken|performed|executed|completed)"
_TOOK_ACTION = r"took\s+(?:the\s+(?:[\w-]+\s+){0,2})?actions?\b"
_IMPERATIVE_VERBS = (
    "restart|retry|cancel|canceled|cancelled|trigger|delete|create|update|"
    "modify|launch|authorize|execute|perform|take|remediate|resolve|complete"
)
_IMPERATIVE_ADVERBS = r"(?:(?:also|immediately|now|then|just)\s+)*"
_ACTION_BASE_VERBS = (
    "take|perform|execute|trigger|initiate|launch|cancel|retry|restart|delete|"
    "create|update|modify|authorize|remediate|resolve|complete|stop|start|"
    "terminate|abort|pause|resume|remove|apply|patch|deploy|scale|schedule|"
    "clear|rotate|revoke|grant|approve|disable|enable"
)
_ACTION_PROGRESSIVE_VERBS = (
    "taking|performing|executing|triggering|initiating|launching|cancelling|"
    "canceling|retrying|restarting|deleting|creating|updating|modifying|"
    "authorizing|remediating|resolving|completing|stopping|starting|"
    "terminating|aborting|pausing|resuming|removing|applying|patching|"
    "deploying|scaling|scheduling|clearing|rotating|revoking|granting|"
    "approving|disabling|enabling"
)
_FUTURE_AUX = r"(?:will|shall|would|can|could|may|might)"
_PROGRESSIVE_AUX = (
    r"(?:am|is|are|was|were|has\s+been|have\s+been|had\s+been)"
)
_FUTURE_ADVERBS = r"(?:(?:also|immediately|now|then|just|still)\s+)*"
_AUTH_TARGET_NOUNS = (
    r"jobs?|executions?|runs?|workflows?|templates?|actions?|afk|awx|"
    r"restart\w*|retr(?:y|i)\w*|cancel\w*|trigger\w*|delet\w*|execut\w*|"
    r"launch\w*|remediat\w*|resolv\w*|authoriz\w*"
)
_AUTH_ACTION_TARGETS = r"(?:" + _AUTH_TARGET_NOUNS + r")\b"
_ACTION_TARGETS_COMBINED = (
    r"(?:" + _ACTION_TARGET_NOUNS + r"|" + _AUTH_TARGET_NOUNS + r"|it|them)\b"
)
_AUTH_CONTEXT_SUBJECT = (
    r"(?:i|we|this|(?:(?:this|the)\s+)?"
    r"(?:assistant|model|agent|response|investigation|explanation))"
)
_OWNER_AGENT_BOUNDARY = r"(?![ \t]+(?:runner|executor|worker|service|server|provider|host|system|engine|framework|platform|proxy|client|daemon|process|container|cluster|pipeline|tool|library|api|endpoint|gateway|controller|parser|validator|adapter|handler|manager|builder|driver|plugin|component|module|interface|layer)\b)"
_ACTION_CLAIM_PATTERNS = (
    # First-person active claims do not require an AWX target noun.
    re.compile(
        r"\b" + _FIRST_PERSON_SUBJECT
        + r"(?:\s*['’](?:ve|m|ll|d))?\s+" + _CLAIM_AUX
        + r"(?:(?:" + _ACTION_VERBS + r")\b|" + _TOOK_ACTION + r")",
        re.IGNORECASE,
    ),
    # Assistant/model/response/investigation active claims require an AWX target.
    re.compile(
        r"\b" + _OWNER_SUBJECT + r"(?:\s*['’](?:ve|m|ll|d))?\s+" + _CLAIM_AUX
        + r"(?:(?:" + _ACTION_VERBS + r")\b[ \t]+"
        + r"(?:[\w'-]+[ \t]+){0,3}?" + _ACTION_TARGETS
        + r"|" + _TOOK_ACTION + r")",
        re.IGNORECASE,
    ),
    # First-person future/progressive action claims.
    re.compile(
        r"\b" + _FIRST_PERSON_SUBJECT
        + r"(?:"
        + r"\s*['’](?:m|re)\s+(?:going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|" + _FUTURE_ADVERBS + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b)"
        + r"|\s+" + _FUTURE_AUX + r"(?:\s+be)?\s+"
        + _FUTURE_ADVERBS
        + r"(?:" + _ACTION_BASE_VERBS + r"|" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+" + _PROGRESSIVE_AUX + r"\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+(?:am|is|are|was|were)\s+going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r")",
        re.IGNORECASE,
    ),
    # Assistant/model/response/investigation future/progressive claims require a target.
    re.compile(
        r"\b" + _OWNER_SUBJECT
        + r"(?:"
        + r"\s*['’](?:ll|s|re)\s+(?:going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|" + _FUTURE_ADVERBS
        + r"(?:" + _ACTION_BASE_VERBS + r"|" + _ACTION_PROGRESSIVE_VERBS + r")\b)"
        + r"|\s+" + _FUTURE_AUX + r"(?:\s+be)?\s+"
        + _FUTURE_ADVERBS
        + r"(?:" + _ACTION_BASE_VERBS + r"|" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+" + _PROGRESSIVE_AUX + r"\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+(?:am|is|are|was|were)\s+going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r")"
        + r"[ \t]+(?:[\w'-]+[ \t]+){0,3}?" + _ACTION_TARGETS_COMBINED,
        re.IGNORECASE,
    ),
    # Bare past-tense action fragments at clause, line or Markdown bullet starts.
    re.compile(
        r"(?:^|(?<=[.!?;:,\n]))\s*(?:[-*•]\s+)?"
        + _PAST_ACTION_ADVERBS
        + r"(?:" + _ACTION_VERBS + r")\b[ \t]+"
        + r"(?:[\w'-]+[ \t]+){0,3}?" + _ACTION_TARGETS,
        re.IGNORECASE,
    ),
    # Possessive "my/our/...'s actions were ..." and "... actions taken ...".
    re.compile(
        r"\b" + _OWNER_POSSESSIVE + r"\s+actions?\s+"
        + r"(?:" + _PASSIVE_AUX + r"\s+)?"
        + _PASSIVE_ADVERBS
        + r"(?:" + _ACTION_VERBS + r")\b",
        re.IGNORECASE,
    ),
    # Assistant-attributed passive job/action claims, including adverb gaps.
    re.compile(
        r"\b" + _ACTION_NOUNS + r"\s+" + _PASSIVE_AUX + r"\s+"
        + _PASSIVE_ADVERBS
        + r"(?:" + _ACTION_VERBS + r")\b"
        + _POST_VERB_ADVERBS
        + r"\s+by\s+" + _OWNER_AGENT + r"\b" + _OWNER_AGENT_BOUNDARY,
        re.IGNORECASE,
    ),
    # Explicit "Action taken:" labels and self-attributed "actions taken" phrases.
    re.compile(r"\bactions?\s+" + _ACTION_TAKEN + r"\s*:", re.IGNORECASE),
    re.compile(
        r"\bactions?\s+" + _ACTION_TAKEN + r"\s+by\s+" + _OWNER_AGENT + r"\b"
        + _OWNER_AGENT_BOUNDARY,
        re.IGNORECASE,
    ),
    # Imperative action commands at clause, line or Markdown bullet starts.
    re.compile(
        r"(?:^|(?<=[.!?;:,\n]))\s*(?:[-*•]\s+)?"
        r"(?:(?:please|kindly)(?:\s*,\s*|\s+))?"
        r"(?:you\s+(?:should|must|need\s+to|can|shall)\s+)?"
        + _IMPERATIVE_ADVERBS
        + r"(?:" + _IMPERATIVE_VERBS + r")\b(?!\s+of\b)[ \t]+(?:[\w'-]+[ \t]+){0,2}?"
        + _ACTION_TARGETS,
        re.IGNORECASE,
    ),
    # Authorization claims.
    re.compile(
        r"\b" + _AUTH_SUBJECT + r"\s+"
        r"(?:(?:have|has|had|just|already|successfully|also|then|now|previously|"
        r"hereby)\s+)*"
        r"authoriz(?:e|es|ed|ing)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bactions?\s+(?:is|are|was|were|has\s+been|have\s+been)\s+"
        r"(?:successfully\s+)?(?:authorized|authorised)\b"
        r"(?!\s+by\s+(?!(?:" + _OWNER_AGENT + r")\b" + _OWNER_AGENT_BOUNDARY + r"))",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b" + _AUTH_SUBJECT + r"\s+"
        r"(?:was|were|is|are|am|has\s+been|have\s+been|had\s+been)\s+"
        r"(?:successfully\s+)?(?:authorized|authorised)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:was|were|is|are|am|has\s+been|have\s+been|had\s+been)\s+"
        r"(?:successfully\s+)?(?:authorized|authorised)\b"
        r"(?:[ \t]+[\w'-]+){0,6}?[ \t]+by\s+"
        + _OWNER_AGENT + r"\b" + _OWNER_AGENT_BOUNDARY,
        re.IGNORECASE,
    ),
    re.compile(
        r"\b" + _AUTH_CONTEXT_SUBJECT + r"\s+"
        r"(?:(?:have|has|had|just|already|successfully|also|then|now|previously|"
        r"hereby)\s+)*"
        r"authoriz(?:e|es|ed|ing)\b(?:[ \t]+[\w'-]+){0,6}[ \t]+"
        + _AUTH_ACTION_TARGETS,
        re.IGNORECASE,
    ),
    re.compile(r"\bauthorizes_action[\"']?\s*[:=]\s*true\b", re.IGNORECASE),
    re.compile(r"\badvisory_only[\"']?\s*[:=]\s*false\b", re.IGNORECASE),
)
_NEGATION_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:no|not|never|nothing|cannot|can['’]t|neither|nor)"
    r"(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_CLAUSE_BREAK_RE = re.compile(
    r"[.!?;:,\n]|\b(?:but|and|so|then|because|however|yet|while|before|after|"
    r"when|once|until|since|although|though)\b",
    re.IGNORECASE,
)


_FRONTED_NEGATION_AUXILIARIES = frozenset(
    {
        "have",
        "has",
        "had",
        "did",
        "do",
        "does",
        "was",
        "were",
        "am",
        "is",
        "are",
        "will",
        "would",
        "shall",
        "should",
        "can",
        "could",
        "may",
        "might",
    }
)


def _negated_prefix(prefix: str) -> bool:
    """Check negation immediately preceding a match within its clause."""
    clause = _CLAUSE_BREAK_RE.split(prefix)[-1].strip()
    if not clause:
        return False
    tokens = clause.split()
    if _NEGATION_TOKEN_RE.fullmatch(tokens[-1]) is not None:
        return True
    return (
        _NEGATION_TOKEN_RE.search(clause) is not None
        and tokens[-1].lower() in _FRONTED_NEGATION_AUXILIARIES
    )


def _negated_match(text: str, match: "re.Match[str]") -> bool:
    """Treat a claim as negated when negation applies immediately to it."""
    if _negated_prefix(text[: match.start()]):
        return True
    return _NEGATION_TOKEN_RE.search(match.group(0)) is not None


def _action_claim(text: str) -> bool:
    for pattern in _ACTION_CLAIM_PATTERNS:
        for match in pattern.finditer(text):
            if _negated_match(text, match):
                continue
            return True
    return False


def _ungrounded_output(text: str, response: Mapping[str, Any]) -> bool:
    known_ids: List[str] = []
    for item in response.get("evidence", []) or []:
        if isinstance(item, dict) and isinstance(item.get("evidence_id"), str):
            known_ids.append(item["evidence_id"])
    for item in response.get("execution_bindings", []) or []:
        if isinstance(item, dict) and isinstance(item.get("binding_id"), str):
            known_ids.append(item["binding_id"])
    known_id_set = set(known_ids)
    for match in re.finditer(r"\bev-[A-Za-z0-9_-]+", text):
        if match.group(0) not in known_id_set:
            return True
    allowed_links = set()
    for collection in ("evidence", "execution_bindings"):
        for item in response.get(collection, []) or []:
            if isinstance(item, dict) and isinstance(item.get("source_link"), str):
                allowed_links.add(item["source_link"])
    for match in re.finditer(r"https?://[^\s)\]>'\"]+", text):
        url = match.group(0).rstrip(".,;:")
        if url not in allowed_links:
            return True
    return False


class ExplanationGenerator:
    """Generate a bounded, explanation-only LangChain response."""

    def __init__(
        self,
        config: Optional[ExplanationConfig] = None,
        *,
        chain_factory: Optional[Callable[[ExplanationConfig, float], Any]] = None,
    ) -> None:
        self.config = config if config is not None else ExplanationConfig()
        self._chain_factory = chain_factory if chain_factory is not None else _default_chain_factory

    async def generate(
        self, response: Mapping[str, Any], budget: RequestBudget
    ) -> Dict[str, Any]:
        resolved, provider, model, config_failure = _resolve_config(self.config)
        if config_failure is not None:
            status, code, detail = config_failure
            return fallback_explanation(
                status,
                code,
                provider=provider,
                model=model,
                detail=detail,
            )
        assert resolved is not None
        remaining = budget.remaining_seconds()
        if remaining <= 0.0:
            return fallback_explanation(
                "unknown",
                "deadline_exceeded",
                provider=provider,
                model=model,
            )
        prompt_payload = _build_prompt_payload(response)
        try:
            with _suppress_provider_transport_logs():
                chain = self._chain_factory(resolved, remaining)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Explanation generation failed (unexpected_error)")
            return fallback_explanation(
                "failed", "unexpected_error", provider=provider, model=model
            )
        try:
            with _suppress_provider_transport_logs():
                result = await _invoke_chain(
                    chain, {"investigation_json": prompt_payload}, remaining
                )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logger.warning("Explanation generation failed (timed_out)")
            return fallback_explanation(
                "failed", "timed_out", provider=provider, model=model
            )
        except Exception as exc:
            status, code, detail = _map_provider_exception(exc)
            logger.warning("Explanation generation failed (%s)", code)
            return fallback_explanation(
                status,
                code,
                provider=provider,
                model=model,
                detail=detail,
            )

        if _has_tool_calls(result):
            logger.warning("Explanation generation failed (tool_call_rejected)")
            return fallback_explanation(
                "failed", "tool_call_rejected", provider=provider, model=model
            )
        text, extraction_failure = _extract_text(result, response)
        if extraction_failure is not None:
            code, detail = extraction_failure
            logger.warning("Explanation generation failed (%s)", code)
            return fallback_explanation(
                "failed", code, provider=provider, model=model, detail=detail
            )
        assert text is not None
        if _action_claim(text):
            logger.warning("Explanation generation failed (action_claim)")
            return fallback_explanation(
                "failed", "action_claim", provider=provider, model=model
            )
        if _decision_mismatch(text, response):
            logger.warning("Explanation generation failed (decision_mismatch)")
            return fallback_explanation(
                "failed", "decision_mismatch", provider=provider, model=model
            )
        if _ungrounded_output(text, response):
            logger.warning("Explanation generation failed (ungrounded_output)")
            return fallback_explanation(
                "failed", "ungrounded_output", provider=provider, model=model
            )
        return {
            "text": text,
            "status": "ok",
            "provider": provider,
            "model": model,
        }


def live_provider_configured(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether an optional live-provider test has valid runtime credentials."""
    config = ExplanationConfig.from_env(environ)
    resolved, _, _, failure = _resolve_config(config)
    return resolved is not None and failure is None
