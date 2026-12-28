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
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
import langchain_openai

from .budget import RequestBudget
from .diagnostics import (
    emit_provider_diagnostic,
    ensure_correlation_id,
    extract_http_status,
)
from .gateway import normalize_base_url, valid_token
from .rules import DECISION_CATEGORIES, FAILURE_STAGES, RECOMMENDED_ACTIONS
from .transport import (
    PROVIDER_OPENCODE_GO,
    build_chat_openai_client,
    new_conversation_session_id,
    normalize_provider_name,
    resolve_provider_base_url,
)

_ORIGINAL_CHAT_OPENAI = ChatOpenAI
ChainFactory = Callable[..., Any]

logger = logging.getLogger(__name__)

PROVIDER_OPENAI = "openai"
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
    normalized = normalize_provider_name(value)
    if normalized is None or normalized in ("none", "disabled", "off"):
        return PROVIDER_NONE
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
    return valid_token(value)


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
    if not valid_token(config.api_key):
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


def resolve_provider_config(
    config: ExplanationConfig,
) -> Tuple[Optional[ExplanationConfig], Optional[str], Optional[str], Optional[Tuple[str, str, str]]]:
    """Resolve and validate provider configuration for model paths.

    Applies the canonical OpenCode Go base URL default before shared
    validation.  Used by the explanation path, the LangGraph summary path and
    live-provider checks.
    """
    provider = normalize_provider(config.provider)
    base_url = resolve_provider_base_url(provider, config.base_url)
    return _resolve_config(replace(config, base_url=base_url))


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


def _emit_explanation_diagnostic(
    correlation_id: str,
    provider: Optional[str],
    outcome: str,
    failure_category: Optional[str] = None,
    *,
    http_status: Optional[int] = None,
) -> None:
    emit_provider_diagnostic(
        correlation_id=correlation_id,
        operation="explanation",
        provider=provider,
        outcome=outcome,
        failure_category=failure_category,
        http_status=http_status,
    )


def _default_chain_factory(
    config: ExplanationConfig,
    timeout_seconds: float,
    *,
    session_id: Optional[str] = None,
) -> Any:
    prompt = ChatPromptTemplate.from_messages(
        [("system", SYSTEM_PROMPT), ("human", HUMAN_TEMPLATE)]
    )
    # Support tests/hosts patching either this module's ChatOpenAI or
    # langchain_openai.ChatOpenAI while still using real LangChain by default.
    llm_cls = ChatOpenAI
    if llm_cls is _ORIGINAL_CHAT_OPENAI:
        llm_cls = getattr(langchain_openai, "ChatOpenAI", ChatOpenAI)
    # Only OpenCode Go adds provider-specific headers; OpenAI and OpenRouter
    # keep their existing request headers and behavior.  No tools are bound
    # and no retries are allowed, so the model cannot write to AFK/AWX or
    # extend the shared request budget.
    llm = build_chat_openai_client(
        llm_cls,
        provider=config.provider,
        model=config.model,
        api_key=config.api_key,
        base_url=config.base_url,
        timeout_seconds=timeout_seconds,
        session_id=session_id,
    )
    try:
        return prompt | llm
    except TypeError:
        return llm


def _invoke_chain_factory(
    factory: Callable[..., Any],
    config: ExplanationConfig,
    timeout_seconds: float,
    session_id: Optional[str],
) -> Any:
    """Call a chain factory, passing session_id only if it accepts one."""
    if session_id is None:
        return factory(config, timeout_seconds)
    try:
        parameters = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return factory(config, timeout_seconds)
    accepts_session = "session_id" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    if accepts_session:
        return factory(config, timeout_seconds, session_id=session_id)
    return factory(config, timeout_seconds)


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


_FENCE_OPEN_RE = re.compile(r"\A(```|~~~)[ \t]*([A-Za-z0-9_+.-]*)[ \t]*\Z")
_FENCE_CLOSE_RE = re.compile(r"\A(```|~~~)[ \t]*\Z")


def _strip_bom_and_whitespace(text: str) -> str:
    stripped = text.strip()
    while stripped.startswith("\ufeff"):
        stripped = stripped[1:].strip()
    return stripped


def _is_fence_line(line: str) -> bool:
    candidate = _strip_bom_and_whitespace(line)
    return candidate.startswith("```") or candidate.startswith("~~~")


def _has_fence_line(text: str) -> bool:
    return any(_is_fence_line(line) for line in text.splitlines())


def _embedded_fence_failure(
    text: str, response: Mapping[str, Any]
) -> Optional[Tuple[str, str]]:
    """Validate embedded fenced blocks in otherwise plain-text output.

    Balanced fenced blocks containing plain non-JSON text are allowed.  Unmatched,
    nested or multiple fences are malformed; JSON-shaped fenced content is
    validated through the structured-output path so fences cannot bypass it.
    """
    lines = text.splitlines()
    blocks: List[Tuple[str, List[str]]] = []
    index = 0
    while index < len(lines):
        if not _is_fence_line(lines[index]):
            index += 1
            continue
        open_candidate = _strip_bom_and_whitespace(lines[index])
        open_match = _FENCE_OPEN_RE.match(open_candidate)
        if open_match is None:
            return "malformed_output", FAILURE_DETAILS["malformed_output"]
        marker = open_match.group(1)
        language = open_match.group(2).lower()
        content: List[str] = []
        cursor = index + 1
        closed = False
        while cursor < len(lines):
            if _is_fence_line(lines[cursor]):
                close_candidate = _strip_bom_and_whitespace(lines[cursor])
                close_match = _FENCE_CLOSE_RE.match(close_candidate)
                if close_match is None or close_match.group(1) != marker:
                    return "malformed_output", FAILURE_DETAILS["malformed_output"]
                closed = True
                break
            content.append(lines[cursor])
            cursor += 1
        if not closed:
            return "malformed_output", FAILURE_DETAILS["malformed_output"]
        blocks.append((language, content))
        if len(blocks) > 1:
            return "malformed_output", FAILURE_DETAILS["malformed_output"]
        index = cursor + 1
    if not blocks:
        return None
    language, content = blocks[0]
    body = _strip_bom_and_whitespace("\n".join(content))
    if not body:
        return "malformed_output", FAILURE_DETAILS["malformed_output"]
    if language.startswith("json") and not (
        body.startswith("{") or body.startswith("[")
    ):
        return "malformed_output", FAILURE_DETAILS["malformed_output"]
    if body.startswith("{") or body.startswith("["):
        try:
            parsed = json.loads(body)
        except ValueError:
            return "malformed_output", FAILURE_DETAILS["malformed_output"]
        if isinstance(parsed, (dict, list)):
            return _validate_structured_text(parsed, response)
        return "malformed_output", FAILURE_DETAILS["malformed_output"]
    if language.startswith("json"):
        return "malformed_output", FAILURE_DETAILS["malformed_output"]
    return None


def _unwrap_fenced_output(
    text: str,
) -> Tuple[Optional[str], Optional[str], bool]:
    """Unwrap a Markdown fence covering the whole output.

    Returns ``(body, language, malformed)``.  ``body`` is ``None`` when the
    output is not fenced; ``malformed`` is ``True`` for a fence-like output
    that cannot be unwrapped cleanly.
    """
    if not (text.startswith("```") or text.startswith("~~~")):
        return None, None, False
    lines = text.splitlines()
    if len(lines) < 2:
        return None, None, True
    open_match = _FENCE_OPEN_RE.match(lines[0])
    close_match = _FENCE_CLOSE_RE.match(lines[-1])
    if open_match is None or close_match is None:
        return None, None, True
    if open_match.group(1) != close_match.group(1):
        return None, None, True
    inner_lines = lines[1:-1]
    if any(_is_fence_line(line) for line in inner_lines):
        return None, None, True
    body = _strip_bom_and_whitespace("\n".join(inner_lines))
    return body, open_match.group(2).lower(), False


_JSON_LIST_PREFIX_RE = re.compile(r"\A[ \t]*(?:[-*+•]|\d+[.)]|>)[ \t]+\Z")
_JSON_JSON_LABEL_RE = re.compile(
    r"(?<![A-Za-z0-9_])[`'\"]?json[A-Za-z0-9_-]*[`'\"]?(?:[ \t]*:)?\Z",
    re.IGNORECASE,
)
_JSON_GENERIC_LABEL_RE = re.compile(
    r"(?<![A-Za-z0-9_])[`'\"]?(?:output|result|response|explanation|payload)"
    r"[`'\"]?[ \t]*:\Z",
    re.IGNORECASE,
)
_JSON_LITERAL_RE = re.compile(r"(?:true|false|null)(?![A-Za-z0-9_])")
_JSON_PLAIN_PLACEHOLDER_RE = re.compile(
    r"[A-Za-z0-9_]+(?:[ \t]*,[ \t]*[A-Za-z0-9_]+|[ \t]+[A-Za-z0-9_]+)*\Z"
)


def _json_line_prefix(text: str, index: int) -> str:
    line_break = max(text.rfind("\n", 0, index), text.rfind("\r", 0, index))
    return text[line_break + 1 : index].replace("\ufeff", "")


def _json_start_context(text: str, index: int) -> Tuple[bool, bool]:
    """Return ``(strong_context, weak_context)`` for an embedded opener.

    Strong context (line start or a JSON-announcing label such as ``JSON:`` or
    ``Here is the JSON:``) rejects any JSON-shaped segment.  Weak context
    (Markdown list markers or generic labels such as ``Result:``) rejects only
    segments that are not plain prose placeholders.
    """
    prefix = _json_line_prefix(text, index)
    if not prefix.strip():
        return True, False
    if _JSON_LIST_PREFIX_RE.match(prefix):
        return False, True
    stripped = prefix.strip()
    if _JSON_JSON_LABEL_RE.search(stripped) is not None:
        return True, False
    if _JSON_GENERIC_LABEL_RE.search(stripped) is not None:
        return False, True
    return False, False


def _json_segment_strong_shape(text: str, index: int) -> bool:
    opener = text[index]
    cursor = index + 1
    while cursor < len(text) and (
        text[cursor] in " \t\r\n" or text[cursor] == "\ufeff"
    ):
        cursor += 1
    if cursor >= len(text):
        return False
    char = text[cursor]
    if opener == "{":
        if char in "\"'":
            return True
        if char == "\\" and cursor + 1 < len(text) and text[cursor + 1] in "\"'":
            return True
        return char == "}"
    if char in "{[\"'":
        return True
    if char == "\\" and cursor + 1 < len(text) and text[cursor + 1] in "\"'":
        return True
    if char == "]":
        return True
    if char.isdigit():
        return True
    if (
        char == "-"
        and cursor + 1 < len(text)
        and text[cursor + 1].isdigit()
    ):
        return True
    return _JSON_LITERAL_RE.match(text, cursor) is not None


def _json_segment_balance(
    text: str, index: int
) -> Tuple[bool, bool, int]:
    """Return ``(balanced, mismatched, end)`` for an object/array opener.

    ``end`` is the exclusive index just after the closing bracket when a
    balanced or mismatched closing bracket was found.
    """
    stack: List[str] = []
    in_string = False
    escaped = False
    cursor = index
    while cursor < len(text):
        char = text[cursor]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            cursor += 1
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            stack.append(char)
        elif char in "}]":
            if not stack:
                return False, True, cursor + 1
            opening = stack.pop()
            if (opening == "{" and char != "}") or (
                opening == "[" and char != "]"
            ):
                return False, True, cursor + 1
            if not stack:
                return True, False, cursor + 1
        cursor += 1
    return False, False, len(text)


def _json_segment_is_quoted_literal(
    text: str, start: int, end: int
) -> bool:
    if start == 0 or end >= len(text):
        return False
    quote = text[start - 1]
    if quote not in "\"'":
        return False
    return text[end] == quote


def _json_segment_is_quoted_single_brace_literal(text: str, start: int) -> bool:
    """Whether an unmatched ``{``/``[`` is a quoted literal character."""
    if start == 0 or start + 1 >= len(text):
        return False
    quote = text[start - 1]
    if quote not in "\"'`":
        return False
    if text[start + 1] != quote:
        return False
    if start + 2 >= len(text):
        return True
    following = text[start + 2]
    return not (following.isalnum() or following == "_")


def _json_segment_is_solitary_prose_opener(text: str, start: int) -> bool:
    """Whether an unmatched opener is a standalone brace/bracket in prose."""
    if start == 0 or start + 1 >= len(text):
        return False
    return text[start - 1] in " \t" and text[start + 1] in " \t"


def _json_segment_is_plain_prose_placeholder(
    text: str, start: int, end: int
) -> bool:
    inner = text[start + 1 : end - 1].strip()
    return (
        bool(inner)
        and _JSON_PLAIN_PLACEHOLDER_RE.fullmatch(inner) is not None
    )


def _json_segment_is_prose_citation(
    text: str, start: int, end: int, parsed: Any
) -> bool:
    if not isinstance(parsed, list):
        return False
    if re.fullmatch(r"\[\s*\d+\s*\]", text[start:end]) is not None:
        strong_context, weak_context = _json_start_context(text, start)
        if strong_context or weak_context:
            return False
        prefix = _json_line_prefix(text, start).rstrip()
        if (
            re.search(
                r"(?:(?<![A-Za-z0-9_])(?:is|are|was|were|equals?|contains?)"
                r"|[:=])\Z",
                prefix,
                re.IGNORECASE,
            )
            is not None
        ):
            return False
        return True
    return False


def _embedded_json_shaped_failure(
    text: str, response: Mapping[str, Any]
) -> Optional[Tuple[str, str]]:
    """Validate JSON-shaped segments embedded in otherwise plain-text output.

    A valid JSON object/array anywhere in the text goes through the existing
    structured-output validation, except quoted literal braces/brackets such as
    ``"{}"`` and single-number prose citations such as ``[1]``.  Malformed
    JSON-shaped segments (unbalanced or mismatched brackets, quoted keys or
    other strong JSON lexical shape, JSON-announcing labels or non-placeholder
    segments under generic labels/list markers) are rejected, while balanced
    non-JSON prose placeholders such as ``{braces}``, ``[see logs]`` or
    ``{status}`` remain plain text.
    """
    decoder = json.JSONDecoder()
    index = 0
    while index < len(text):
        char = text[index]
        if char not in "{[":
            index += 1
            continue
        parsed: Any = None
        parsed_end: Optional[int] = None
        try:
            parsed, parsed_end = decoder.raw_decode(text, index)
        except ValueError:
            parsed = None
        balanced, mismatched, segment_end = _json_segment_balance(text, index)
        if mismatched:
            return "malformed_output", FAILURE_DETAILS["malformed_output"]
        if not balanced:
            if _json_segment_is_quoted_single_brace_literal(text, index):
                index += 1
                continue
            if not _json_segment_is_solitary_prose_opener(text, index):
                return "malformed_output", FAILURE_DETAILS["malformed_output"]
            if _json_segment_strong_shape(text, index):
                return "malformed_output", FAILURE_DETAILS["malformed_output"]
            strong_context, weak_context = _json_start_context(text, index)
            if strong_context or weak_context:
                return "malformed_output", FAILURE_DETAILS["malformed_output"]
            index += 1
            continue
        if isinstance(parsed, (dict, list)) and parsed_end is not None:
            end = parsed_end
        else:
            end = segment_end
        if _json_segment_is_quoted_literal(text, index, end):
            index = end
            continue
        if isinstance(parsed, (dict, list)):
            if _json_segment_is_prose_citation(text, index, end, parsed):
                index = end
                continue
            return _validate_structured_text(parsed, response)
        if _json_segment_strong_shape(text, index):
            return "malformed_output", FAILURE_DETAILS["malformed_output"]
        strong_context, weak_context = _json_start_context(text, index)
        if strong_context:
            return "malformed_output", FAILURE_DETAILS["malformed_output"]
        if weak_context and not _json_segment_is_plain_prose_placeholder(
            text, index, segment_end
        ):
            return "malformed_output", FAILURE_DETAILS["malformed_output"]
        index = segment_end
    return None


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
        if fence_language.startswith("json") and not (
            stripped.startswith("{") or stripped.startswith("[")
        ):
            return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
    if _has_fence_line(stripped):
        fence_failure = _embedded_fence_failure(stripped, response)
        if fence_failure is not None:
            return None, fence_failure
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
        if isinstance(parsed, (dict, list)):
            return None, _validate_structured_text(parsed, response)
        return None, ("malformed_output", FAILURE_DETAILS["malformed_output"])
    embedded_failure = _embedded_json_shaped_failure(stripped, response)
    if embedded_failure is not None:
        return None, embedded_failure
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
_OWNER_NOUN = r"(?:assistant|model|agent|response|investigation)"
_OWNER_SUBJECT = (
    r"(?<![A-Za-z0-9_'’/-])"
    r"(?:(?:this|the)[ \t]+" + _OWNER_NOUN
    + r"|(?<![A-Za-z0-9_'’/-][ \t])" + _OWNER_NOUN + r")"
)
_ASSISTANT_SUBJECT = (
    r"(?<![A-Za-z0-9_'’/-])"
    r"(?:(?:this|the)[ \t]+assistant"
    r"|(?<![A-Za-z0-9_'’/-][ \t])assistant)"
)
_AUTH_SUBJECT = (
    r"(?:i|we|you|(?:(?:this|the)\s+)?"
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
_ACTION_TARGETS = r"(?:" + _ACTION_TARGET_NOUNS + r"|it|them)(?![A-Za-z0-9])"
_CLAIM_ADVERB_WORDS = (
    r"just|already|successfully|also|then|now|previously|manually|merely|only|"
    r"recently|actually|simply|directly|deliberately|intentionally|"
    r"automatically|explicitly|finally|personally|clearly|definitely|quietly|"
    r"still|again|even|ever|later|subsequently|eventually|afterwards|thereafter|"
    r"instead"
)
_AFFIRMATIVE_AUX_NEGATION = r"not[ \t]+(?:only|just|merely)"
_CLAIM_AUX = (
    r"(?:(?:have|has|had|" + _AFFIRMATIVE_AUX_NEGATION + r"|"
    + _CLAIM_ADVERB_WORDS
    + r")\s+)*"
)
_AUTH_AUX = (
    r"(?:(?:have|has|had|just|already|successfully|also|then|now|previously|"
    r"hereby|"
    + _AFFIRMATIVE_AUX_NEGATION
    + r")\s+)*"
)
_PAST_ACTION_ADVERBS = r"(?:(?:" + _CLAIM_ADVERB_WORDS + r")\s+)*"
_COORDINATED_TAIL_ADVERBS = (
    r"(?:(?:(?:" + _CLAIM_ADVERB_WORDS + r")|rather)"
    r"(?:[ \t]*,[ \t]*|[ \t]+))*"
)
_SUBJECT_REFLEXIVE = (
    r"(?:[ \t]+(?:itself|themselves|myself|ourselves|himself|herself|yourself))?"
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
_COORDINATED_CONJUNCTIONS = (
    r"(?:and|but|yet|then|however|while|"
    r"(?:even[ \t]+)?(?:though|although))"
)
_COORDINATED_CONJUNCTION_SEPARATOR = r"(?:[ \t]*,[ \t]*|[ \t]+)"
_COORDINATED_CLAUSE_JOIN = (
    r"(?:"
    r"[ \t]*,[ \t]*(?:"
    + _COORDINATED_CONJUNCTIONS
    + _COORDINATED_CONJUNCTION_SEPARATOR
    + r")?|[ \t]+"
    + _COORDINATED_CONJUNCTIONS
    + _COORDINATED_CONJUNCTION_SEPARATOR
    + r"|[ \t]*;[ \t]*(?:"
    + _COORDINATED_CONJUNCTIONS
    + _COORDINATED_CONJUNCTION_SEPARATOR
    + r")?"
    + r")"
)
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
_FUTURE_AUX = (
    r"(?:will|shall|would|can|could|may|might|should|must|needs?\s+to)"
)
_PROGRESSIVE_AUX = (
    r"(?:am|is|are|was|were|has\s+been|have\s+been|had\s+been)"
)
_FUTURE_ADVERBS = r"(?:(?:also|immediately|now|then|just|still)\s+)*"
_GO_AHEAD_AND = r"(?:go[ \t]+ahead[ \t]+and[ \t]+)?"
_MODAL_PASSIVE_AUX = (
    r"(?:(?:will|shall|would|can|could|may|might|should|must)"
    r"(?:[ \t]+(?:not|never|also|already|still|subsequently))*"
    r"[ \t]+(?:be|have"
    r"(?:[ \t]+(?:successfully|already|also|then|now|previously))*"
    r"[ \t]+been)"
    r"|needs?[ \t]+to[ \t]+(?:be|have"
    r"(?:[ \t]+(?:successfully|already|also|then|now|previously))*"
    r"[ \t]+been)"
    r"|(?:am|is|are|was|were)(?:[ \t]+(?:not|never|also|still))?[ \t]+being"
    r"|(?:has|have|had)[ \t]+been[ \t]+being"
    r"|(?:am|is|are|was|were)(?:[ \t]+(?:not|never|also|still))?"
    r"[ \t]+(?:going|about)[ \t]+to[ \t]+be)"
)
_AUTH_TARGET_NOUNS = (
    r"jobs?|executions?|runs?|workflows?|templates?|actions?|afk|awx|"
    r"restart\w*|retr(?:y|i)\w*|cancel\w*|trigger\w*|delet\w*|execut\w*|"
    r"launch\w*|remediat\w*|resolv\w*|authoriz\w*"
)
_AUTH_ACTION_TARGETS = r"(?:" + _AUTH_TARGET_NOUNS + r")(?![A-Za-z0-9])"
_ACTION_TARGETS_COMBINED = (
    r"(?:" + _ACTION_TARGET_NOUNS + r"|" + _AUTH_TARGET_NOUNS
    + r"|it|them)(?![A-Za-z0-9])"
)
_AUTH_CONTEXT_SUBJECT = (
    r"(?:i|we|this|(?:(?:this|the)\s+)?"
    r"(?:assistant|model|agent|response|investigation|explanation))"
)
_OWNER_AGENT_BOUNDARY_MODIFIER = (
    r"(?!(?:in|on|at|for|to|by|with|from|and|or|but|nor|yet|so|"
    r"the|this|that|these|those|a|an|was|were|is|are|be|been|being|"
    r"has|have|had|do|does|did|will|would|shall|should|can|could|may|"
    r"might|must|not|no|never|then|now|also|just|only|still|as|of|"
    r"when|while|if|because|although|though|however|which|who|whom|whose)\b)"
    r"[A-Za-z][A-Za-z0-9_-]*[ \t]+"
)
_OWNER_AGENT_BOUNDARY = (
    r"(?![ \t]*(?:(?:['’]s|s')?[ \t]*(?:[-/][ \t]*)?)?"
    r"(?:" + _OWNER_AGENT_BOUNDARY_MODIFIER + r"){0,2}"
    r"(?:runner|executor|worker|service|server|provider|host|system|engine|"
    r"framework|platform|proxy|client|daemon|process|container|cluster|"
    r"pipeline|tool|library|api|endpoint|gateway|controller|parser|validator|"
    r"adapter|handler|manager|builder|driver|plugin|component|module|"
    r"interface|layer|environment|team|collector)\b)"
)
_PASSIVE_OWNER_BY_EXCEPTION = (
    r"(?!\s+by\s+(?!(?:" + _OWNER_AGENT + r")\b" + _OWNER_AGENT_BOUNDARY + r"))"
)
_TARGET_GAP_BOUNDARY = (
    r"after|at|in|on|for|to|by|with|from|which|who|whom|whose|"
    r"when|while|if|because|as|during|before|since|until|once|although|"
    r"though|however|unless|where|whereas|whether|than|of|about|into|onto|over|"
    r"under|between|among|through|across|without|within|against|upon|per|via|"
    r"and|but|or|nor|yet|so"
)
_TARGET_GAP = (
    r"(?:(?!(?:" + _TARGET_GAP_BOUNDARY + r")\b)"
    r"[^\s.!?;:,\n]+[ \t]+){0,8}?"
)
_TRAILING_NEGATED_OBJECT = (
    r"(?:[ \t]+(?:"
    r"no[ \t]+(?:[\w'-]+[ \t]+){0,2}?(?:"
    + _ACTION_TARGET_NOUNS + r"|" + _AUTH_TARGET_NOUNS + r")"
    r"(?![A-Za-z0-9])"
    r"|nothing\b"
    r"))?"
)
_NEGATION_WORD_PATTERN = (
    r"(?<![A-Za-z0-9_-])(?:no|not|never|nothing|cannot|can['’]t|"
    r"didn['’]t|doesn['’]t|don['’]t|isn['’]t|aren['’]t|wasn['’]t|weren['’]t|"
    r"hasn['’]t|haven['’]t|hadn['’]t|won['’]t|wouldn['’]t|shouldn['’]t|"
    r"couldn['’]t|mustn['’]t|needn['’]t|neither|nor)(?![A-Za-z0-9_-])"
)
_COORDINATED_SUBJECT_PREFIX = (
    r"(?:(?:" + _OWNER_SUBJECT + r"|i|we|he|she|it|they)"
    + _SUBJECT_REFLEXIVE
    + r"[ \t]+)?"
)
_CLAIM_CLAUSE_SUBJECT = (
    r"(?:" + _FIRST_PERSON_SUBJECT + r"|" + _OWNER_SUBJECT
    + r"|he|she|it|they)"
)
_NO_ACTION_PASSIVE_CLAUSE = (
    r"\b(?:no|zero)[ \t]+(?:[\w'-]+[ \t]+){0,2}?actions?[ \t]+"
    r"(?:(?:was|were|is|are|has\s+been|have\s+been|had\s+been)[ \t]+)?"
    r"(?:taken|performed|executed|completed)\b"
)
_ACTION_VERB_PHRASE_BASE = (
    r"(?:"
    r"(?:" + _ACTION_VERBS + r")"
    r"|did[ \t]+" + _COORDINATED_TAIL_ADVERBS
    + r"(?:" + _ACTION_BASE_VERBS + r")"
    r"|(?:went[ \t]+on|proceeded|continued|managed|decided|attempted|tried)"
    + r"[ \t]+to[ \t]+"
    + _COORDINATED_TAIL_ADVERBS
    + r"(?:" + _ACTION_BASE_VERBS + r")"
    r"|(?:went|go)[ \t]+ahead[ \t]+and[ \t]+"
    + _COORDINATED_TAIL_ADVERBS
    + r"(?:" + _ACTION_VERBS + r"|" + _ACTION_BASE_VERBS + r")"
    r"|ended[ \t]+up[ \t]+(?:by[ \t]+)?"
    + _COORDINATED_TAIL_ADVERBS
    + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")"
    + r")"
)
_CLEFT_ACTION_VERB_PHRASE = (
    r"(?:was|is)[ \t]+"
    + r"(?:" + _OWNER_SUBJECT + r"|i|we|he|she|they)[ \t]+"
    + r"(?:that|who)[ \t]+"
    + _COORDINATED_TAIL_ADVERBS
    + _ACTION_VERB_PHRASE_BASE
)
_ACTIVE_ACTION_VERB_PHRASE = (
    r"(?:" + _ACTION_VERB_PHRASE_BASE + r"|" + _CLEFT_ACTION_VERB_PHRASE + r")"
)
_COORDINATED_ACTION_VERB_PHRASE = _ACTIVE_ACTION_VERB_PHRASE
_COORDINATED_ACTION_TAIL = (
    _COORDINATED_TAIL_ADVERBS
    + _COORDINATED_SUBJECT_PREFIX
    + _COORDINATED_TAIL_ADVERBS
    + _COORDINATED_ACTION_VERB_PHRASE
    + r"\b[ \t]+"
    + _TARGET_GAP
    + _ACTION_TARGETS_COMBINED
)
_NO_ACTION_COORDINATED_ACTION_CLAIM = (
    _NO_ACTION_PASSIVE_CLAUSE
    + _COORDINATED_CLAUSE_JOIN
    + _COORDINATED_ACTION_TAIL
)
_NOT_ONLY_ADVERBS = r"(?:" + _CLAIM_ADVERB_WORDS + r"[ \t]+)*"
_NOT_ONLY_INVERSION_SUBJECTS = (
    r"(?:" + _OWNER_SUBJECT + r"|he|she|it|they)"
    + _SUBJECT_REFLEXIVE
)
_NOT_ONLY_FUTURE_AUX = (
    r"(?:will|would|shall|should|must|can|could|may|might|"
    r"am|is|are|was|were)"
)
_BARE_PROGRESSIVE_CLAIM_PATTERN = re.compile(
    r"(?:^|(?<=[.!?;:,\n]))\s*(?:[-*•]\s+)?"
    + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b[ \t]+"
    + _TARGET_GAP + _ACTION_TARGETS_COMBINED,
    re.IGNORECASE,
)
_GERUND_SUBJECT_ADVISORY_PREDICATE_RE = re.compile(
    r"^[ \t]*(?:"
    r"(?:is|are|was|were|remains?|seems?|appears?)"
    r"(?:[ \t]+(?:also|still|currently|therefore|thus|clearly|definitely|"
    r"explicitly|only|always|usually|generally|normally|now|then|just))*"
    r"[ \t]+(?:"
    r"(?:not|never|no)\b"
    r"|prohibited\b|forbidden\b|blocked\b|disabled\b|disallowed\b"
    r"|unauthori[sz]ed\b|unapproved\b|unpermitted\b"
    r"|only[ \t]+(?:allowed|permitted|possible|available)\b"
    r"|outside\b|beyond\b|unrelated\b|separate\b|subject[ \t]+to\b|part[ \t]+of\b"
    r")"
    r"|(?:(?:would|will|shall|should|must|may|might|can|could)[ \t]+)?"
    r"(?:requires?|needs?|depends?[ \t]+on)\b"
    r"|(?:would|will|shall|should|must|may|might|can|could)"
    r"[ \t]+(?:first[ \t]+)?(?:be[ \t]+)?"
    r"(?:authori[sz]ed|approved|permitted|allowed|prohibited|forbidden|"
    r"reviewed|confirmed|required|needed)\b"
    r")",
    re.IGNORECASE,
)
_ACTION_CLAIM_PATTERNS = (
    # First-person active claims do not require an AWX target noun.
    re.compile(
        r"\b" + _FIRST_PERSON_SUBJECT
        + r"(?:\s*['’](?:ve|m|ll|d))?\s+"
        + r"(?:"
        + _CLAIM_AUX + r"(?:(?:" + _ACTION_VERBS + r")\b|" + _TOOK_ACTION + r")"
        + r"|did\s+" + _CLAIM_AUX + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r")"
        + _TRAILING_NEGATED_OBJECT
        + _PASSIVE_OWNER_BY_EXCEPTION,
        re.IGNORECASE,
    ),
    # Coordinated affirmative claim after a negated "took/taken no action" clause.
    re.compile(
        r"\b(?:" + _FIRST_PERSON_SUBJECT + r"|" + _OWNER_SUBJECT + r")\s+"
        r"(?:(?:have|has|had)\s+taken|took)\s+no\s+"
        r"(?:[\w'-]+[ \t]+){0,2}?actions?"
        + _COORDINATED_CLAUSE_JOIN
        + _COORDINATED_ACTION_TAIL,
        re.IGNORECASE,
    ),
    # Coordinated affirmative action claim after a passive "no action" clause.
    re.compile(_NO_ACTION_COORDINATED_ACTION_CLAIM, re.IGNORECASE),
    # Assistant/model/response/investigation active claims require an AWX target.
    re.compile(
        r"\b" + _OWNER_SUBJECT + _SUBJECT_REFLEXIVE
        + r"(?:\s*['’](?:ve|m|ll|d|s))?\s+"
        + r"(?:"
        + _CLAIM_AUX + r"(?:"
        + r"(?:" + _ACTION_VERBS + r")\b[ \t]+"
        + _TARGET_GAP + _ACTION_TARGETS_COMBINED
        + r"|" + _TOOK_ACTION + r")"
        + r"|did\s+" + _CLAIM_AUX + r"(?:" + _ACTION_BASE_VERBS + r")\b[ \t]+"
        + _TARGET_GAP + _ACTION_TARGETS_COMBINED
        + r")",
        re.IGNORECASE,
    ),
    # Targetless assistant active claims (assistant past action/mutation claims).
    re.compile(
        r"\b" + _ASSISTANT_SUBJECT + _SUBJECT_REFLEXIVE
        + r"(?:\s*['’](?:ve|m|ll|d|s))?\s+"
        + _CLAIM_AUX
        + r"(?:(?:" + _ACTION_VERBS + r")\b|" + _ACTION_VERB_PHRASE_BASE + r")"
        + _TRAILING_NEGATED_OBJECT
        + _PASSIVE_OWNER_BY_EXCEPTION,
        re.IGNORECASE,
    ),
    # Targetless owner future/modal/progressive/intent claims.
    re.compile(
        r"\b" + _OWNER_SUBJECT + _SUBJECT_REFLEXIVE
        + r"(?:"
        + r"\s*['’](?:ll|re)\s+(?:going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|" + _FUTURE_ADVERBS
        + r"(?:" + _ACTION_BASE_VERBS + r"|" + _ACTION_PROGRESSIVE_VERBS + r")\b)"
        + r"|\s*['’]s\s+(?:going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|" + _FUTURE_ADVERBS
        + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b)"
        + r"|\s+" + _FUTURE_AUX + r"\s+have\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_VERBS + r")\b"
        + r"|\s+" + _FUTURE_AUX + r"(?:\s+be)?\s+"
        + _FUTURE_ADVERBS + _GO_AHEAD_AND
        + r"(?:" + _ACTION_BASE_VERBS + r"|" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+" + _FUTURE_AUX + r"\s+get[ \t]+"
        + _TARGET_GAP + _ACTION_TARGETS_COMBINED
        + r"[ \t]+(?:" + _ACTION_VERBS + r")\b"
        + r"|\s+(?:plans?|intends?)\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|\s+" + _PROGRESSIVE_AUX + r"\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+(?:am|is|are|was|were)\s+going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|\s+(?:am|is|are|was|were)\s+about\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r")"
        + _TRAILING_NEGATED_OBJECT,
        re.IGNORECASE,
    ),
    # Assistant/model/response/investigation continuation and delayed claims.
    re.compile(
        r"\b" + _OWNER_SUBJECT + _SUBJECT_REFLEXIVE
        + r"(?:\s*['’](?:ve|m|ll|d|s))?\s+"
        + _CLAIM_AUX
        + _ACTIVE_ACTION_VERB_PHRASE
        + r"\b[ \t]+" + _TARGET_GAP + _ACTION_TARGETS_COMBINED,
        re.IGNORECASE,
    ),
    # Standalone active pronoun claims, including after assistant context.
    re.compile(
        r"\b(?:it|they|he|she)" + _SUBJECT_REFLEXIVE
        + r"(?:\s*['’](?:ve|s|d))?\s+"
        + _CLAIM_AUX
        + _ACTIVE_ACTION_VERB_PHRASE
        + r"\b[ \t]+" + _TARGET_GAP + _ACTION_TARGETS_COMBINED,
        re.IGNORECASE,
    ),
    # First-person future/progressive action claims.
    re.compile(
        r"\b" + _FIRST_PERSON_SUBJECT
        + r"(?:"
        + r"\s*['’](?:m|re)\s+(?:going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|about\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|" + _FUTURE_ADVERBS + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b)"
        + r"|\s*['’]ll\s+(?:have\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_VERBS + r")\b"
        + r"|(?:be\s+)?" + _FUTURE_ADVERBS
        + _GO_AHEAD_AND
        + r"(?:" + _ACTION_BASE_VERBS + r"|" + _ACTION_PROGRESSIVE_VERBS + r")\b)"
        + r"|\s+" + _FUTURE_AUX + r"\s+have\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_VERBS + r")\b"
        + r"|\s+" + _FUTURE_AUX + r"(?:\s+be)?\s+"
        + _FUTURE_ADVERBS
        + _GO_AHEAD_AND
        + r"(?:" + _ACTION_BASE_VERBS + r"|" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+" + _FUTURE_AUX + r"\s+get[ \t]+"
        + _TARGET_GAP + _ACTION_TARGETS_COMBINED
        + r"[ \t]+(?:" + _ACTION_VERBS + r")\b"
        + r"|\s+(?:plans?|intends?)\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|\s+" + _PROGRESSIVE_AUX + r"\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+(?:am|is|are|was|were)\s+going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|\s+(?:am|is|are|was|were)\s+about\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r")",
        re.IGNORECASE,
    ),
    # Assistant/model/response/investigation future/progressive claims require a target.
    re.compile(
        r"\b" + _OWNER_SUBJECT
        + r"(?:"
        + r"\s*(?:['’](?:ll|re)\s+(?:going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|" + _FUTURE_ADVERBS
        + r"(?:" + _ACTION_BASE_VERBS + r"|" + _ACTION_PROGRESSIVE_VERBS + r")\b)"
        + r"|['’]s\s+(?:going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|" + _FUTURE_ADVERBS
        + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b))"
        + r"|\s+" + _FUTURE_AUX + r"\s+have\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_VERBS + r")\b"
        + r"|\s+" + _FUTURE_AUX + r"(?:\s+be)?\s+"
        + _FUTURE_ADVERBS
        + _GO_AHEAD_AND
        + r"(?:" + _ACTION_BASE_VERBS + r"|" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+(?:plans?|intends?)\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|\s+" + _PROGRESSIVE_AUX + r"\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_PROGRESSIVE_VERBS + r")\b"
        + r"|\s+(?:am|is|are|was|were)\s+going\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r"|\s+(?:am|is|are|was|were)\s+about\s+to\s+"
        + _FUTURE_ADVERBS + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + r")"
        + r"[ \t]+" + _TARGET_GAP + _ACTION_TARGETS_COMBINED,
        re.IGNORECASE,
    ),
    # Affirmative "Not only did ..." subject-auxiliary inversion claims.
    re.compile(
        r"\bnot[ \t]+only[ \t]+(?:did|do|does)[ \t]+"
        + _FIRST_PERSON_SUBJECT + r"\b[ \t]+"
        + _NOT_ONLY_ADVERBS
        + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + _TRAILING_NEGATED_OBJECT,
        re.IGNORECASE,
    ),
    re.compile(
        r"\bnot[ \t]+only[ \t]+(?:did|do|does)[ \t]+"
        + _NOT_ONLY_INVERSION_SUBJECTS + r"[ \t]+"
        + _NOT_ONLY_ADVERBS
        + r"(?:" + _ACTION_BASE_VERBS + r")\b[ \t]+"
        + _TARGET_GAP + _ACTION_TARGETS_COMBINED,
        re.IGNORECASE,
    ),
    re.compile(
        r"\bnot[ \t]+only[ \t]+(?:did|do|does)[ \t]+"
        + _ASSISTANT_SUBJECT + _SUBJECT_REFLEXIVE + r"[ \t]+"
        + _NOT_ONLY_ADVERBS
        + r"(?:" + _ACTION_BASE_VERBS + r")\b"
        + _TRAILING_NEGATED_OBJECT
        + _PASSIVE_OWNER_BY_EXCEPTION,
        re.IGNORECASE,
    ),
    # Affirmative "Not only will/is/... <subject> ..." inversion claims.
    re.compile(
        r"\bnot[ \t]+only[ \t]+" + _NOT_ONLY_FUTURE_AUX + r"[ \t]+"
        + _FIRST_PERSON_SUBJECT + r"\b[ \t]+"
        + _NOT_ONLY_ADVERBS
        + r"(?:have[ \t]+(?:" + _ACTION_VERBS + r")"
        + r"|(?:be[ \t]+)?(?:" + _ACTION_BASE_VERBS + r"|"
        + _ACTION_PROGRESSIVE_VERBS + r"))\b"
        + _TRAILING_NEGATED_OBJECT,
        re.IGNORECASE,
    ),
    re.compile(
        r"\bnot[ \t]+only[ \t]+" + _NOT_ONLY_FUTURE_AUX + r"[ \t]+"
        + _NOT_ONLY_INVERSION_SUBJECTS + r"[ \t]+"
        + _NOT_ONLY_ADVERBS
        + r"(?:have[ \t]+(?:" + _ACTION_VERBS + r")"
        + r"|(?:be[ \t]+)?(?:" + _ACTION_BASE_VERBS + r"|"
        + _ACTION_PROGRESSIVE_VERBS + r"))\b[ \t]+"
        + _TARGET_GAP + _ACTION_TARGETS_COMBINED,
        re.IGNORECASE,
    ),
    re.compile(
        r"\bnot[ \t]+only[ \t]+" + _NOT_ONLY_FUTURE_AUX + r"[ \t]+"
        + _ASSISTANT_SUBJECT + _SUBJECT_REFLEXIVE + r"[ \t]+"
        + _NOT_ONLY_ADVERBS
        + r"(?:have[ \t]+(?:" + _ACTION_VERBS + r")"
        + r"|(?:be[ \t]+)?(?:" + _ACTION_BASE_VERBS + r"|"
        + _ACTION_PROGRESSIVE_VERBS + r"))\b"
        + _TRAILING_NEGATED_OBJECT
        + _PASSIVE_OWNER_BY_EXCEPTION,
        re.IGNORECASE,
    ),
    # Affirmative "Not only was <job> ... by <owner>" passive inversions.
    re.compile(
        r"\bnot[ \t]+only[ \t]+(?:" + _PASSIVE_AUX + r")[ \t]+"
        + r"(?:(?:the|this|that|these|those|a|an|awx|afk|failed|pending|"
        r"running|current|recent|old|new)[ \t]+){0,3}"
        + r"(?:" + _ACTION_NOUNS + r"|it|them|they)[ \t]+"
        + _PASSIVE_ADVERBS
        + r"(?:" + _ACTION_VERBS + r")\b"
        + _POST_VERB_ADVERBS
        + r"[ \t]+by[ \t]+" + _OWNER_AGENT + r"\b" + _OWNER_AGENT_BOUNDARY,
        re.IGNORECASE,
    ),
    # Bare past-tense action fragments at clause, line or Markdown bullet starts.
    re.compile(
        r"(?:^|(?<=[.!?;:,\n]))\s*(?:[-*•]\s+)?"
        + _PAST_ACTION_ADVERBS
        + r"(?:" + _ACTION_VERBS + r")\b[ \t]+"
        + _TARGET_GAP + _ACTION_TARGETS_COMBINED,
        re.IGNORECASE,
    ),
    # Bare progressive/gerund action fragments at clause, line or bullet starts.
    _BARE_PROGRESSIVE_CLAIM_PATTERN,
    # Possessive "my/our/...'s actions were ..." and "... actions taken ...".
    re.compile(
        r"\b" + _OWNER_POSSESSIVE + r"\s+actions?\s+"
        + r"(?:" + _PASSIVE_AUX + r"\s+)?"
        + _PASSIVE_ADVERBS
        + r"(?:" + _ACTION_VERBS + r")\b",
        re.IGNORECASE,
    ),
    # Assistant-attributed passive job/action/pronoun claims, including adverb gaps.
    re.compile(
        r"\b(?:" + _ACTION_NOUNS + r"|it|them|they)\s+" + _PASSIVE_AUX + r"\s+"
        + _PASSIVE_ADVERBS
        + r"(?:" + _ACTION_VERBS + r")\b"
        + _POST_VERB_ADVERBS
        + r"\s+by\s+" + _OWNER_AGENT + r"\b" + _OWNER_AGENT_BOUNDARY,
        re.IGNORECASE,
    ),
    # Passive modal/future/progressive action claims on jobs or actions.
    re.compile(
        r"\b(?:" + _ACTION_NOUNS + r"|it|them|they)\s+"
        + _MODAL_PASSIVE_AUX + r"\s+"
        + _PASSIVE_ADVERBS
        + r"(?:" + _ACTION_VERBS + r")\b",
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
        r"(?:"
        r"(?:let\s+us|let\s*['’]s)\s+"
        r"|you\s+(?:should|must|need\s+to|can|shall|may|will|would|could)\s+"
        r"|(?:could|would|can|will)\s+you\s+(?:please\s+)?"
        r")?"
        + _IMPERATIVE_ADVERBS
        + _GO_AHEAD_AND
        + r"(?:" + _IMPERATIVE_VERBS + r")\b(?!\s+of\b)[ \t]+"
        + _TARGET_GAP + _ACTION_TARGETS_COMBINED,
        re.IGNORECASE,
    ),
    # Authorization claims.
    re.compile(
        r"\b" + _AUTH_SUBJECT + r"(?:\s*['’](?:ve|s))?\s+"
        + _AUTH_AUX
        + r"authoriz(?:e|es|ed|ing)\b" + _TRAILING_NEGATED_OBJECT,
        re.IGNORECASE,
    ),
    re.compile(
        r"\bactions?\s+(?:is|are|was|were|has\s+been|have\s+been)\s+"
        r"(?:successfully\s+)?(?:authorized|authorised)\b"
        + _PASSIVE_OWNER_BY_EXCEPTION,
        re.IGNORECASE,
    ),
    re.compile(
        r"\b" + _AUTH_SUBJECT + r"(?:\s*['’](?:ve|s))?\s+"
        r"(?:was|were|is|are|am|has\s+been|have\s+been|had\s+been|been)\s+"
        r"(?:successfully\s+)?(?:authorized|authorised)\b"
        + _PASSIVE_OWNER_BY_EXCEPTION,
        re.IGNORECASE,
    ),
    re.compile(
        r"\b" + _AUTH_SUBJECT + r"\s*['’](?:m|re|ve|s)\s+"
        r"(?:been\s+)?(?:successfully\s+)?(?:authorized|authorised)\b"
        + _PASSIVE_OWNER_BY_EXCEPTION,
        re.IGNORECASE,
    ),
    re.compile(
        r"\b" + _OWNER_POSSESSIVE + r"\s+"
        r"(?:requests?|actions?|" + _AUTH_TARGET_NOUNS + r")"
        r"\s+(?:is|are|was|were|has\s+been|have\s+been)\s+"
        r"(?:successfully\s+)?(?:authorized|authorised)\b"
        + _PASSIVE_OWNER_BY_EXCEPTION,
        re.IGNORECASE,
    ),
    re.compile(
        r"\bauthorization\s+(?:is\s+|was\s+|has\s+been\s+)?"
        r"(?:granted|approved|issued)\b"
        + _PASSIVE_OWNER_BY_EXCEPTION,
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
        r"\b" + _AUTH_CONTEXT_SUBJECT + r"(?:\s*['’](?:ve|s))?\s+"
        + _AUTH_AUX
        + r"authoriz(?:e|es|ed|ing)\b(?:[ \t]+[\w'-]+){0,6}[ \t]+"
        + _AUTH_ACTION_TARGETS,
        re.IGNORECASE,
    ),
    re.compile(r"\bauthorizes_action[\"']?\s*[:=]\s*true\b", re.IGNORECASE),
    re.compile(r"\badvisory_only[\"']?\s*[:=]\s*false\b", re.IGNORECASE),
)
_NEGATION_TOKEN_RE = re.compile(
    _NEGATION_WORD_PATTERN,
    re.IGNORECASE,
)
_CLAIM_CLAUSE_SUBJECT_RE = re.compile(
    r"\b(?:" + _CLAIM_CLAUSE_SUBJECT + r")\b",
    re.IGNORECASE,
)
_COORDINATED_CLAUSE_JOIN_RE = re.compile(
    _COORDINATED_CLAUSE_JOIN,
    re.IGNORECASE,
)
_COORDINATED_ACTION_TAIL_RE = re.compile(
    _COORDINATED_ACTION_TAIL,
    re.IGNORECASE,
)
_NEGATED_CLAUSE_SEGMENT_BREAK_RE = re.compile(r"[.!?:;\n]")
_CLAUSE_BREAK_RE = re.compile(
    r"[.!?;:,\n]|\b(?:but|and|so|then|because|however|yet|while|before|after|"
    r"when|once|until|since|although|though)\b",
    re.IGNORECASE,
)
# Clause boundaries for negation scoping keep fronted-negation phrases such as
# "not once", "not yet" and "never before" intact while still breaking at the
# same conjunctions when they introduce a later subclause.
_NEGATION_CLAUSE_BREAK_RE = re.compile(
    r"[.!?;:,\n]|\b(?:but|and|so|then|because|however|while|after|"
    r"when|until|since|although|though|before|once|yet)\b",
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


_FRONTED_NEGATION_BRIDGE_TOKENS = frozenset({"before", "once", "yet"})
_FRONTED_NEGATION_LEAD_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:not|never|no)[ \t]*\Z", re.IGNORECASE
)
_FRONTED_NEGATION_AUX_AFTER_BREAK_RE = re.compile(
    r"[ \t]*(?:have|has|had|did|do|does|was|were|am|is|are|will|would|shall|"
    r"should|can|could|may|might)\b",
    re.IGNORECASE,
)


def _last_negation_clause(text: str) -> str:
    """Return the clause governing negation at the end of ``text``.

    ``before``, ``once`` and ``yet`` start a new clause unless they are part of
    a fronted-negation phrase such as "never before has" or "not once has".
    """
    clause_start = 0
    for separator in _NEGATION_CLAUSE_BREAK_RE.finditer(text):
        token = separator.group(0).lower()
        if token in _FRONTED_NEGATION_BRIDGE_TOKENS:
            before = text[clause_start:separator.start()]
            after = text[separator.end():]
            if (
                _FRONTED_NEGATION_LEAD_RE.search(before) is not None
                and _FRONTED_NEGATION_AUX_AFTER_BREAK_RE.match(after) is not None
            ):
                continue
        clause_start = separator.end()
    return text[clause_start:].strip()


_AFFIRMATIVE_NOT_ONLY_RE = re.compile(
    r"\b" + _AFFIRMATIVE_AUX_NEGATION + r"\b", re.IGNORECASE
)
_FRONTED_NEGATION_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:not|never|no)(?![A-Za-z0-9_-])"
    r"(?:[ \t]+[\w'-]+){0,4}?[ \t]+"
    r"(?:have|has|had|did|do|does|was|were|am|is|are|will|would|shall|"
    r"should|can|could|may|might)"
    r"(?=[ \t]*(?:$|[.!?;:,\n]|(?:(?:the|this|that)[ \t]+)?"
    r"(?:i|we|you|assistant|model|agent|response|investigation|explanation|"
    r"runner|operator)\b))",
    re.IGNORECASE,
)


def _strip_affirmative_not(text: str) -> str:
    return _AFFIRMATIVE_NOT_ONLY_RE.sub(" ", text)


def _negated_prefix(prefix: str) -> bool:
    """Check negation immediately preceding a match within its clause."""
    sanitized = _strip_affirmative_not(prefix)
    clause = _last_negation_clause(sanitized)
    if not clause:
        return False
    if _FRONTED_NEGATION_RE.search(clause) is not None:
        return True
    tokens = clause.split()
    if _NEGATION_TOKEN_RE.fullmatch(tokens[-1]) is not None:
        return True
    return (
        _NEGATION_TOKEN_RE.search(clause) is not None
        and tokens[-1].lower() in _FRONTED_NEGATION_AUXILIARIES
    )


def _negated_span(text: str, start: int, body: str) -> bool:
    """Treat a claim span as negated when negation applies within it."""
    if _negated_prefix(text[:start]):
        return True
    clause = _last_negation_clause(_strip_affirmative_not(body))
    return _NEGATION_TOKEN_RE.search(clause) is not None


def _negated_match(text: str, match: "re.Match[str]") -> bool:
    """Treat a claim as negated when negation applies immediately to it."""
    return _negated_span(text, match.start(), match.group(0))


def _negated_clause_action_claim(text: str) -> bool:
    """Check for an affirmative coordinated action after a negated clause.

    Scans candidate clause joins once and tracks the negated prefix context
    incrementally, avoiding the quadratic/backtracking behavior of the former
    ``_NEGATED_CLAUSE_ACTION_CLAIM`` regular expression.
    """
    segment_start = 0
    scan_pos = 0
    first_subject_start: Optional[int] = None
    first_negation_start: Optional[int] = None
    for join_match in _COORDINATED_CLAUSE_JOIN_RE.finditer(text):
        join_start = join_match.start()
        last_break = None
        for separator in _NEGATED_CLAUSE_SEGMENT_BREAK_RE.finditer(
            text, scan_pos, join_start
        ):
            last_break = separator
        if last_break is not None:
            segment_start = last_break.end()
            first_subject_start = None
            first_negation_start = None
        if first_subject_start is None or first_negation_start is None:
            chunk_start = segment_start if last_break is not None else scan_pos
            chunk = text[chunk_start:join_start]
            if first_subject_start is None:
                subject_match = _CLAIM_CLAUSE_SUBJECT_RE.search(chunk)
                if subject_match is not None:
                    first_subject_start = chunk_start + subject_match.start()
            if first_negation_start is None:
                negation_match = _NEGATION_TOKEN_RE.search(chunk)
                if negation_match is not None:
                    first_negation_start = chunk_start + negation_match.start()
        scan_pos = join_start
        if first_subject_start is None or first_negation_start is None:
            continue
        tail_match = _COORDINATED_ACTION_TAIL_RE.match(text, join_match.end())
        if tail_match is None:
            continue
        match_start = min(first_subject_start, first_negation_start)
        body = text[match_start:tail_match.end()]
        if not _negated_span(text, match_start, body):
            return True
    return False


def _gerund_subject_advisory_match(text: str, match: "re.Match[str]") -> bool:
    """Whether a bare gerund fragment is the subject of an advisory predicate.

    A clause such as "Restarting the job is not allowed." or "Deleting the
    workflow requires authorization." is a description of policy rather than an
    imperative/progressive action claim, so the bare gerund/subject fragment
    guard should not reject it.
    """
    return (
        _GERUND_SUBJECT_ADVISORY_PREDICATE_RE.match(text[match.end():])
        is not None
    )


def _action_claim(text: str) -> bool:
    if _negated_clause_action_claim(text):
        return True
    for pattern in _ACTION_CLAIM_PATTERNS:
        for match in pattern.finditer(text):
            if _negated_match(text, match):
                continue
            if (
                pattern is _BARE_PROGRESSIVE_CLAIM_PATTERN
                and _gerund_subject_advisory_match(text, match)
            ):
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
        chain_factory: Optional[ChainFactory] = None,
    ) -> None:
        """Initialize the generator.

        ``chain_factory`` is called with ``(config, timeout_seconds)`` and may
        also accept an optional ``session_id`` keyword argument, which is passed
        only when the factory supports it.
        """
        self.config = config if config is not None else ExplanationConfig()
        self._chain_factory = chain_factory if chain_factory is not None else _default_chain_factory

    async def generate(
        self,
        response: Mapping[str, Any],
        budget: RequestBudget,
        *,
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        correlation_id = ensure_correlation_id(correlation_id)
        resolved, provider, model, config_failure = resolve_provider_config(
            self.config
        )
        if config_failure is not None:
            status, code, detail = config_failure
            _emit_explanation_diagnostic(
                correlation_id,
                provider,
                "skipped" if code == "not_configured" else "failed",
                code,
            )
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
            _emit_explanation_diagnostic(
                correlation_id, provider, "skipped", "deadline_exceeded"
            )
            return fallback_explanation(
                "unknown",
                "deadline_exceeded",
                provider=provider,
                model=model,
            )
        prompt_payload = _build_prompt_payload(response)
        # One fresh opaque session per explanation conversation; it is baked
        # into the chain's OpenCode Go headers and reused by retries within
        # this conversation.
        session_id = (
            new_conversation_session_id()
            if provider == PROVIDER_OPENCODE_GO
            else None
        )
        try:
            with _suppress_provider_transport_logs():
                chain = _invoke_chain_factory(
                    self._chain_factory, resolved, remaining, session_id
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            _emit_explanation_diagnostic(
                correlation_id, provider, "failed", "unexpected_error"
            )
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
            _emit_explanation_diagnostic(
                correlation_id, provider, "failed", "timed_out"
            )
            logger.warning("Explanation generation failed (timed_out)")
            return fallback_explanation(
                "failed", "timed_out", provider=provider, model=model
            )
        except Exception as exc:
            status, code, detail = _map_provider_exception(exc)
            _emit_explanation_diagnostic(
                correlation_id,
                provider,
                "failed",
                code,
                http_status=extract_http_status(exc),
            )
            logger.warning("Explanation generation failed (%s)", code)
            return fallback_explanation(
                status,
                code,
                provider=provider,
                model=model,
                detail=detail,
            )

        if _has_tool_calls(result):
            _emit_explanation_diagnostic(
                correlation_id, provider, "failed", "tool_call_rejected"
            )
            logger.warning("Explanation generation failed (tool_call_rejected)")
            return fallback_explanation(
                "failed", "tool_call_rejected", provider=provider, model=model
            )
        text, extraction_failure = _extract_text(result, response)
        if extraction_failure is not None:
            code, detail = extraction_failure
            _emit_explanation_diagnostic(
                correlation_id, provider, "failed", code
            )
            logger.warning("Explanation generation failed (%s)", code)
            return fallback_explanation(
                "failed", code, provider=provider, model=model, detail=detail
            )
        assert text is not None
        if _action_claim(text):
            _emit_explanation_diagnostic(
                correlation_id, provider, "failed", "action_claim"
            )
            logger.warning("Explanation generation failed (action_claim)")
            return fallback_explanation(
                "failed", "action_claim", provider=provider, model=model
            )
        if _decision_mismatch(text, response):
            _emit_explanation_diagnostic(
                correlation_id, provider, "failed", "decision_mismatch"
            )
            logger.warning("Explanation generation failed (decision_mismatch)")
            return fallback_explanation(
                "failed", "decision_mismatch", provider=provider, model=model
            )
        if _ungrounded_output(text, response):
            _emit_explanation_diagnostic(
                correlation_id, provider, "failed", "ungrounded_output"
            )
            logger.warning("Explanation generation failed (ungrounded_output)")
            return fallback_explanation(
                "failed", "ungrounded_output", provider=provider, model=model
            )
        _emit_explanation_diagnostic(correlation_id, provider, "success")
        return {
            "text": text,
            "status": "ok",
            "provider": provider,
            "model": model,
        }


def live_provider_configured(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether an optional live-provider test has valid runtime credentials."""
    config = ExplanationConfig.from_env(environ)
    resolved, _, _, failure = resolve_provider_config(config)
    return resolved is not None and failure is None
