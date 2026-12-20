"""Shared provider-aware request transport helpers for model adapters.

OpenCode Go requires chat completion requests to carry a conversation-scoped
``x-opencode-session`` header and an application-specific ``User-Agent`` while
authenticating with the configured API key as a Bearer token.  The helpers in
this module are shared so the explanation path and the LangGraph summary path
(adopted in issue #39) use one implementation.  OpenAI and OpenRouter receive
no extra headers from here.
"""
from __future__ import annotations

import uuid
from typing import Dict, Optional

from . import __version__

PROVIDER_OPENCODE_GO = "opencode_go"
OPENCODE_GO_CANONICAL_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
OPENCODE_GO_SESSION_HEADER = "x-opencode-session"
_APPLICATION_USER_AGENT_PREFIX = "langchain-afk-investigator"
_PACKAGE_NAME = "afk-investigator"


def package_version() -> str:
    """Return the installed package version, falling back to the source tree."""
    try:
        from importlib import metadata

        version = metadata.version(_PACKAGE_NAME)
        if isinstance(version, str) and version.strip():
            return version.strip()
    except Exception:
        pass
    return __version__


def application_user_agent() -> str:
    """Return the fixed application-specific User-Agent value."""
    return "{}/{}".format(_APPLICATION_USER_AGENT_PREFIX, package_version())


def new_conversation_session_id() -> str:
    """Return a fresh opaque session identifier with no personal data."""
    return uuid.uuid4().hex


def _normalize_provider_name(provider: Optional[str]) -> Optional[str]:
    if not isinstance(provider, str):
        return None
    normalized = provider.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized == "opencode":
        return PROVIDER_OPENCODE_GO
    return normalized or None


def resolve_provider_base_url(
    provider: Optional[str], base_url: Optional[str]
) -> Optional[str]:
    """Apply a provider's canonical default base URL when none is configured.

    An explicitly configured base URL (including an empty or invalid value) is
    left untouched so override semantics and validation behavior are preserved.
    """
    if (
        _normalize_provider_name(provider) == PROVIDER_OPENCODE_GO
        and base_url is None
    ):
        return OPENCODE_GO_CANONICAL_BASE_URL
    return base_url


def provider_request_headers(
    provider: Optional[str], *, session_id: Optional[str] = None
) -> Dict[str, str]:
    """Return provider-specific request headers (only OpenCode Go adds any)."""
    if _normalize_provider_name(provider) != PROVIDER_OPENCODE_GO:
        return {}
    if (
        not isinstance(session_id, str)
        or not session_id
        or any(ord(ch) < 33 or ord(ch) > 126 for ch in session_id)
    ):
        session_id = new_conversation_session_id()
    return {
        OPENCODE_GO_SESSION_HEADER: session_id,
        "User-Agent": application_user_agent(),
    }
