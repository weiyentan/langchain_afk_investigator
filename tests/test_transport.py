"""Direct unit tests for shared provider transport helpers."""
from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path

import pytest

from afk_investigator import __version__, transport
from afk_investigator.api import app

ROOT = Path(__file__).resolve().parents[1]


def test_provider_request_headers_go_uses_valid_session_without_minting(
    monkeypatch, caplog
):
    session = transport.new_conversation_session_id()

    def unexpected_mint() -> str:
        raise AssertionError("valid session must not be replaced")

    monkeypatch.setattr(
        transport, "new_conversation_session_id", unexpected_mint
    )
    with caplog.at_level(
        logging.DEBUG, logger="afk_investigator.transport"
    ):
        headers = transport.provider_request_headers(
            "opencode", session_id=session
        )
    assert headers == {
        transport.OPENCODE_GO_SESSION_HEADER: session,
        "User-Agent": transport.application_user_agent(),
    }
    assert "missing or invalid" not in caplog.text
    assert session not in caplog.text


@pytest.mark.parametrize(
    "invalid_session",
    [None, "", "contains space", "line\nbreak", "control\x00char", 123],
)
def test_provider_request_headers_go_mints_and_logs_invalid_session(
    monkeypatch, caplog, invalid_session
):
    minted = "0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(
        transport, "new_conversation_session_id", lambda: minted
    )
    with caplog.at_level(
        logging.DEBUG, logger="afk_investigator.transport"
    ):
        headers = transport.provider_request_headers(
            "opencode_go", session_id=invalid_session
        )
    assert headers[transport.OPENCODE_GO_SESSION_HEADER] == minted
    assert headers["User-Agent"] == transport.application_user_agent()
    log_records = [
        record
        for record in caplog.records
        if record.name == "afk_investigator.transport"
    ]
    assert len(log_records) == 1
    assert log_records[0].levelno == logging.DEBUG
    assert log_records[0].getMessage() == (
        "OpenCode Go session_id missing or invalid; minting a fresh session"
    )
    if invalid_session is not None:
        rendered = str(invalid_session)
        if rendered:
            assert rendered not in caplog.text
    assert minted not in caplog.text


def test_new_conversation_session_id_is_opaque_uuid4_and_unique(monkeypatch):
    credential = "sk-test-credential-not-in-session"
    monkeypatch.setenv("OPENCODE_GO_API_KEY", credential)
    sessions = [transport.new_conversation_session_id() for _ in range(16)]
    for session in sessions:
        assert isinstance(session, str)
        assert re.fullmatch(r"[0-9a-f]{32}", session) is not None
        parsed = uuid.UUID(session)
        assert parsed.hex == session
        assert parsed.version == 4
        assert parsed.variant == uuid.RFC_4122
        assert credential not in session
        assert "@" not in session
        assert transport.application_user_agent() not in session
    assert len(set(sessions)) == len(sessions)

    valid_session = sessions[0]

    def unexpected_mint() -> str:
        raise AssertionError("valid session must not be replaced")

    monkeypatch.setattr(
        transport, "new_conversation_session_id", unexpected_mint
    )
    headers = transport.provider_request_headers(
        "opencode_go", session_id=valid_session
    )
    assert headers == {
        transport.OPENCODE_GO_SESSION_HEADER: valid_session,
        "User-Agent": transport.application_user_agent(),
    }


@pytest.mark.parametrize(
    "provider", ["openai", "openrouter", None, "none", "mystery", 123]
)
def test_provider_request_headers_non_go_returns_empty_without_minting(
    monkeypatch, provider
):
    def unexpected_mint() -> str:
        raise AssertionError("non-Go providers must not mint sessions")

    monkeypatch.setattr(
        transport, "new_conversation_session_id", unexpected_mint
    )
    assert (
        transport.provider_request_headers(provider, session_id="stable")
        == {}
    )


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, None),
        (123, None),
        ("", None),
        ("   ", None),
        ("opencode", "opencode_go"),
        (" OpenCode-Go ", "opencode_go"),
        ("OPENCODE GO", "opencode_go"),
        ("OpenAI", "openai"),
        ("mystery", "mystery"),
    ],
)
def test_normalize_provider_name(value, expected):
    assert transport.normalize_provider_name(value) == expected


def test_build_chat_openai_kwargs_and_client_shared_contract(monkeypatch):
    def unexpected_mint() -> str:
        raise AssertionError("explicit session must not be replaced")

    monkeypatch.setattr(
        transport, "new_conversation_session_id", unexpected_mint
    )
    go_kwargs = transport.build_chat_openai_kwargs(
        provider="opencode_go",
        model="test-model",
        api_key="test-key",
        base_url="https://base.example.invalid/v1",
        timeout_seconds=2.5,
        session_id="session-1",
    )
    assert go_kwargs == {
        "model": "test-model",
        "api_key": "test-key",
        "base_url": "https://base.example.invalid/v1",
        "temperature": 0,
        "max_retries": 0,
        "timeout": 2.5,
        "default_headers": {
            transport.OPENCODE_GO_SESSION_HEADER: "session-1",
            "User-Agent": transport.application_user_agent(),
        },
    }

    calls = []

    class FakeLlm:
        def __init__(self, **kwargs):
            calls.append(kwargs)

    client = transport.build_chat_openai_client(
        FakeLlm,
        provider="opencode",
        model="test-model",
        api_key="test-key",
        base_url="https://base.example.invalid/v1",
        timeout_seconds=2.5,
        session_id="session-1",
    )
    assert isinstance(client, FakeLlm)
    assert calls == [go_kwargs]

    for provider in ("openai", "openrouter", None):
        kwargs = transport.build_chat_openai_kwargs(
            provider=provider,
            model="test-model",
            api_key="test-key",
            base_url="https://base.example.invalid/v1",
            timeout_seconds=1.0,
        )
        assert "default_headers" not in kwargs
        assert kwargs == {
            "model": "test-model",
            "api_key": "test-key",
            "base_url": "https://base.example.invalid/v1",
            "temperature": 0,
            "max_retries": 0,
            "timeout": 1.0,
        }


def test_api_version_matches_single_package_version_source():
    assert app.version == __version__
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'(?m)^version\s*=\s*"', pyproject) is None
    assert re.search(r'(?m)^dynamic\s*=\s*\[\s*"version"\s*\]', pyproject)
    assert re.search(
        r'(?m)^version\s*=\s*\{\s*attr\s*=\s*"afk_investigator\.__version__"\s*\}',
        pyproject,
    )
