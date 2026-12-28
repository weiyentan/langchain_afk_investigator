"""Offline diagnosis tests for the investigator's effective LLM provider.

These tests make no live network calls and use no real credentials. They run
against local loopback OpenAI-compatible stubs and injected fakes, verifying
provider selection precedence, missing/invalid configuration behaviour and the
sanitized rate-limit/failure categories for both the bounded LangGraph summary
path and the optional explanation path.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest
from fastapi.testclient import TestClient

from afk_investigator.api import create_app
from afk_investigator.awx import AwxConfig, AwxFetchResult
from afk_investigator.explanations import (
    EXPLANATION_ENV_VARS,
    PROVIDER_ENV_NAMES,
    SUPPORTED_PROVIDERS,
    ExplanationConfig,
    ExplanationGenerator,
    explanation_env_present,
    live_provider_configured,
    normalize_provider,
    resolve_provider_config,
)
from afk_investigator.gateway import GatewayConfig, GatewayFetchResult
from afk_investigator.graph import (
    LangChainInvestigationModel,
    investigation_config_from_env,
    investigation_env_present,
    investigation_model_from_env,
)
from afk_investigator.transport import (
    OPENCODE_GO_CANONICAL_BASE_URL,
    OPENCODE_GO_SESSION_HEADER,
    application_user_agent,
)
from afk_investigator.validate import validate_document

ROOT = Path(__file__).resolve().parent.parent
DIAGNOSIS_DOC = ROOT / "docs" / "provider-diagnosis.md"
DIAGNOSIS_SCRIPT = ROOT / "scripts" / "diagnose_provider.py"

RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"
MODEL_KEY = "test-model-key-not-a-live-credential"
MODEL_NAME = "test-model"
RAW_PROVIDER_ERROR_MARKER = "raw-provider-body-must-not-escape"

EXPLANATION_PROVIDER_ENV = "AFK_EXPLANATION_PROVIDER"
EXPLANATION_MODEL_ENV = "AFK_EXPLANATION_MODEL"
INVESTIGATION_PROVIDER_ENV = "AFK_INVESTIGATION_PROVIDER"
INVESTIGATION_MODEL_ENV = "AFK_INVESTIGATION_MODEL"
ALL_PROVIDER_ENV_VARS = (
    EXPLANATION_ENV_VARS
    + (INVESTIGATION_PROVIDER_ENV, INVESTIGATION_MODEL_ENV)
)
GATED_LIVE_ENV_VARS = (
    "AFK_EXPLANATION_LIVE_TEST",
    "AFK_OPENCODE_GO_LIVE_TEST",
)

SUMMARY_OK_CONTENT = json.dumps(
    {
        "findings": [
            {
                "text": "The AWX job for execution exec-1 failed.",
                "evidence_ids": ["ev-awx-job-101"],
            }
        ],
        "hypotheses": [],
        "next_checks": [],
    }
)
EXPLANATION_OK_TEXT = (
    "The deterministic decision is failure_detected with recommended action "
    "inspect_failure. Evidence ev-awx-job-101 is linked to the failed "
    "execution. No action has been taken."
)


def make_evidence(
    evidence_id: str,
    source: str,
    fact_kind: str,
    fact_value: Any,
    execution_id: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "evidence_id": evidence_id,
        "source": source,
        "source_link": "https://{}.example.invalid/evidence/{}".format(
            source, evidence_id
        ),
        "identity": {"afk_run_id": RUN_ID, "execution_id": execution_id},
        "observed_at": FIXED_NOW,
        "fact_kind": fact_kind,
        "fact_state": "established",
        "fact_value": fact_value,
    }


class FakeGateway:
    def __init__(self) -> None:
        self.config = GatewayConfig(
            base_url="https://gateway.example.invalid", token=GATEWAY_TOKEN
        )
        self.calls = 0
        self.result = GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=[
                make_evidence("ev-gw-run", "gateway", "run_status", "succeeded")
            ],
        )

    def fetch_run(self, afk_run_id: str) -> GatewayFetchResult:
        self.calls += 1
        result = copy.deepcopy(self.result)
        result.raw_body = RAW_PROVIDER_ERROR_MARKER
        return result


class FakeAwx:
    def __init__(self) -> None:
        self.config = AwxConfig(
            base_url="https://awx.example.invalid", token=AWX_TOKEN
        )
        self.calls = 0
        self.result = AwxFetchResult(
            source_state={"source": "awx", "status": "answered_with_match"},
            evidence=[
                make_evidence(
                    "ev-awx-job-101",
                    "awx",
                    "execution_status",
                    "failed",
                    execution_id="exec-1",
                )
            ],
            execution_bindings=[
                {
                    "binding_id": "awx-binding-101",
                    "afk_run_id": RUN_ID,
                    "execution_id": "exec-1",
                    "job_id": "101",
                    "session_id": None,
                    "status": "established",
                    "source": "awx",
                    "source_link": "https://awx.example.invalid/api/v2/jobs/101/",
                    "evidence_ids": ["ev-awx-job-101"],
                }
            ],
        )

    def fetch_run(self, afk_run_id: str) -> AwxFetchResult:
        self.calls += 1
        result = copy.deepcopy(self.result)
        result.raw_body = RAW_PROVIDER_ERROR_MARKER
        return result


class _StubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ModelStubServer:
    """Local loopback OpenAI-compatible endpoint that records all requests."""

    def __init__(
        self, responder: Callable[[Dict[str, Any]], Tuple[Any, ...]]
    ) -> None:
        self.responder = responder
        self.requests: List[Dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                record = {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                outer.requests.append(record)
                response = outer.responder(record)
                status, payload = response[0], response[1]
                delay = response[2] if len(response) > 2 else 0.0
                if delay:
                    time.sleep(float(delay))
                encoded = (
                    json.dumps(payload).encode("utf-8")
                    if isinstance(payload, (dict, list))
                    else str(payload).encode("utf-8")
                )
                try:
                    self.send_response(int(status))
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_PATCH = _handle
            do_DELETE = _handle

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = _StubHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="provider-stub", daemon=True
        )

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:{}".format(self._server.server_address[1])

    def __enter__(self) -> "ModelStubServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def chat_completion(content: Any, model: str = MODEL_NAME) -> Dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1766000000,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def clear_provider_env(monkeypatch: Any) -> None:
    for name in ALL_PROVIDER_ENV_VARS + GATED_LIVE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def configure_path_env(
    monkeypatch: Any,
    path: str,
    provider: str,
    base_url: Optional[str],
    *,
    model: Optional[str] = MODEL_NAME,
    api_key: Optional[str] = MODEL_KEY,
) -> None:
    prefix = "AFK_EXPLANATION" if path == "explanation" else "AFK_INVESTIGATION"
    monkeypatch.setenv(prefix + "_PROVIDER", provider)
    if model is not None:
        monkeypatch.setenv(prefix + "_MODEL", model)
    if provider not in PROVIDER_ENV_NAMES:
        return
    base_var, key_var = PROVIDER_ENV_NAMES[provider]
    if base_url is not None:
        monkeypatch.setenv(base_var, base_url)
    if api_key is not None:
        monkeypatch.setenv(key_var, api_key)


def configure_stray_provider_pairs(
    monkeypatch: Any, selected_provider: str, decoy_base_url: str
) -> None:
    for provider in SUPPORTED_PROVIDERS:
        if provider == selected_provider:
            continue
        base_var, key_var = PROVIDER_ENV_NAMES[provider]
        monkeypatch.setenv(base_var, decoy_base_url + "/v1")
        monkeypatch.setenv(key_var, "decoy-key-" + provider)


def make_app(**kwargs: Any) -> Any:
    return create_app(
        client=FakeGateway(),
        awx_client=FakeAwx(),
        clock=lambda: FIXED_NOW,
        **kwargs,
    )


def post_investigation(app: Any) -> Any:
    with TestClient(app) as client:
        return client.post("/v1/investigations", json={"afk_run_id": RUN_ID})


def deterministic_only(document: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in document.items() if key != "explanation"}


def deterministic_core(document: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: value
        for key, value in document.items()
        if key not in ("explanation", "summary")
    }


def assert_opaque_session(session: Any) -> None:
    assert isinstance(session, str)
    assert re.fullmatch(r"[0-9a-f]{32}", session) is not None


def test_summary_provider_selection_uses_only_selected_provider_pair(monkeypatch):
    clear_provider_env(monkeypatch)
    for provider in SUPPORTED_PROVIDERS:
        clear_provider_env(monkeypatch)

        def selected_respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
            return 200, chat_completion(SUMMARY_OK_CONTENT)

        with ModelStubServer(selected_respond) as selected:
            with ModelStubServer(
                lambda record: (200, chat_completion(SUMMARY_OK_CONTENT))
            ) as decoy:
                configure_path_env(
                    monkeypatch,
                    "investigation",
                    provider,
                    selected.base_url + "/v1",
                )
                configure_stray_provider_pairs(
                    monkeypatch, provider, decoy.base_url
                )
                response = post_investigation(make_app())
                body = response.json()
                assert response.status_code == 200
                assert validate_document(body) == "response"
                assert body["summary"]["status"] == "ok"
                assert body["summary"]["findings"] == [
                    {
                        "text": "The AWX job for execution exec-1 failed.",
                        "evidence_ids": ["ev-awx-job-101"],
                    }
                ]
                assert body["decision"]["category"] == "failure_detected"
                assert body["decision"]["advisory_only"] is True
                assert body["decision"]["authorizes_action"] is False
                assert len(selected.requests) == 1
                assert decoy.requests == []
                request = selected.requests[0]
                assert request["method"] == "POST"
                assert request["path"] == "/v1/chat/completions"
                assert request["headers"]["authorization"] == "Bearer {}".format(
                    MODEL_KEY
                )
                payload = json.loads(request["body"].decode("utf-8"))
                assert payload["model"] == MODEL_NAME
                if provider == "opencode_go":
                    assert_opaque_session(
                        request["headers"].get(OPENCODE_GO_SESSION_HEADER)
                    )
                    assert request["headers"].get("user-agent") == (
                        application_user_agent()
                    )
                else:
                    assert OPENCODE_GO_SESSION_HEADER not in request["headers"]
                assert MODEL_KEY not in response.text
                assert selected.base_url not in response.text
                assert decoy.base_url not in response.text


def test_summary_and_explanation_paths_are_independent_and_unconfigured_makes_no_calls(
    monkeypatch,
):
    clear_provider_env(monkeypatch)
    assert explanation_env_present({}) is False
    assert investigation_env_present({}) is False
    assert live_provider_configured({}) is False

    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        if is_explanation_request(record):
            return 200, chat_completion(EXPLANATION_OK_TEXT)
        return 200, chat_completion(SUMMARY_OK_CONTENT)

    # No provider configuration: neither path calls a model.
    with ModelStubServer(respond) as stub:
        clear_provider_env(monkeypatch)
        response = post_investigation(make_app())
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        assert body["explanation"]["status"] == "unknown"
        assert body["explanation"]["failure"]["code"] == "not_configured"
        assert "provider" not in body["explanation"]
        assert "model" not in body["explanation"]
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] == "not_configured"
        assert stub.requests == []

    # Only explanation variables present: summary model is not constructed.
    with ModelStubServer(respond) as stub:
        clear_provider_env(monkeypatch)
        configure_path_env(
            monkeypatch, "explanation", "openai", stub.base_url + "/v1"
        )
        assert explanation_env_present() is True
        assert investigation_env_present() is False
        assert investigation_model_from_env() is None
        response = post_investigation(make_app())
        body = response.json()
        assert validate_document(body) == "response"
        assert body["explanation"]["status"] == "ok"
        assert body["explanation"]["provider"] == "openai"
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] == "not_configured"
        assert len(stub.requests) == 1
        assert is_explanation_request(stub.requests[0]) is True

    # Only investigation variables present: no explanation model is called.
    # Shared provider pair variables also belong to EXPLANATION_ENV_VARS, so an
    # inert explanation generator may be constructed, but without
    # AFK_EXPLANATION_PROVIDER it resolves to not_configured and makes no call.
    with ModelStubServer(respond) as stub:
        clear_provider_env(monkeypatch)
        configure_path_env(
            monkeypatch, "investigation", "openai", stub.base_url + "/v1"
        )
        assert investigation_env_present() is True
        assert investigation_model_from_env() is not None
        assert live_provider_configured() is False
        response = post_investigation(make_app())
        body = response.json()
        assert validate_document(body) == "response"
        assert body["summary"]["status"] == "ok"
        assert body["explanation"]["status"] == "unknown"
        assert body["explanation"]["failure"]["code"] == "not_configured"
        assert "provider" not in body["explanation"]
        assert len(stub.requests) == 1
        assert is_explanation_request(stub.requests[0]) is False

    # Only AFK_INVESTIGATION_MODEL present: neither path can select a provider.
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv(INVESTIGATION_PROVIDER_ENV, raising=False)
    monkeypatch.setenv(INVESTIGATION_MODEL_ENV, MODEL_NAME)
    assert investigation_env_present() is True
    assert explanation_env_present() is False
    assert investigation_model_from_env() is not None


def test_opencode_aliases_default_to_canonical_base_url_and_never_fall_back_to_another_provider():
    for prefix in ("AFK_EXPLANATION", "AFK_INVESTIGATION"):

        def config_from_env(env: Dict[str, str]) -> ExplanationConfig:
            if prefix == "AFK_EXPLANATION":
                return ExplanationConfig.from_env(env)
            return investigation_config_from_env(env)

        for alias in ("opencode", "OpenCode-Go", "OPENCODE GO"):
            config = config_from_env(
                {
                    prefix + "_PROVIDER": alias,
                    prefix + "_MODEL": MODEL_NAME,
                    "OPENCODE_GO_API_KEY": MODEL_KEY,
                }
            )
            assert config.provider == "opencode_go"
            resolved, provider, model, failure = resolve_provider_config(config)
            assert failure is None
            assert provider == "opencode_go"
            assert model == MODEL_NAME
            assert resolved is not None
            assert resolved.base_url == OPENCODE_GO_CANONICAL_BASE_URL
            assert resolved.api_key == MODEL_KEY

        override = "http://127.0.0.1:9/v1"
        overridden = config_from_env(
            {
                prefix + "_PROVIDER": "opencode",
                prefix + "_MODEL": MODEL_NAME,
                "OPENCODE_GO_BASE_URL": override,
                "OPENCODE_GO_API_KEY": MODEL_KEY,
            }
        )
        assert overridden.base_url == override
        resolved_override, _, _, failure_override = resolve_provider_config(
            overridden
        )
        assert failure_override is None
        assert resolved_override is not None
        assert resolved_override.base_url == override

        # Selecting openai never falls back to an OpenCode Go key or base URL.
        openai_without_key = config_from_env(
            {
                prefix + "_PROVIDER": "openai",
                prefix + "_MODEL": MODEL_NAME,
                "OPENAI_BASE_URL": override,
                "OPENCODE_GO_API_KEY": MODEL_KEY,
                "OPENCODE_GO_BASE_URL": override,
            }
        )
        resolved_missing_key, provider_info, model_info, failure = (
            resolve_provider_config(openai_without_key)
        )
        assert resolved_missing_key is None
        assert provider_info == "openai"
        assert model_info == MODEL_NAME
        assert failure == (
            "failed",
            "invalid_configuration",
            "The explanation provider credentials are not configured.",
        )

        # Selecting opencode_go never falls back to an OpenAI key or base URL.
        go_without_key = config_from_env(
            {
                prefix + "_PROVIDER": "opencode_go",
                prefix + "_MODEL": MODEL_NAME,
                "OPENAI_API_KEY": MODEL_KEY,
                "OPENAI_BASE_URL": override,
            }
        )
        resolved_missing_go_key, provider_info, model_info, failure = (
            resolve_provider_config(go_without_key)
        )
        assert resolved_missing_go_key is None
        assert provider_info == "opencode_go"
        assert model_info == MODEL_NAME
        assert failure is not None
        assert failure[0] == "failed"
        assert failure[1] == "invalid_configuration"

        # Selecting a provider never falls back to a different provider's model.
        for selector in ("openai", "opencode_go", "openrouter"):
            illegal_model = config_from_env(
                {
                    prefix + "_PROVIDER": selector,
                    prefix + "_MODEL": "bad model with spaces",
                    PROVIDER_ENV_NAMES[selector][0]: override,
                    PROVIDER_ENV_NAMES[selector][1]: MODEL_KEY,
                }
            )
            resolved_bad_model, provider_info, model_info, failure = (
                resolve_provider_config(illegal_model)
            )
            assert resolved_bad_model is None
            assert provider_info == selector
            assert model_info is None
            assert failure is not None
            assert failure[1] == "invalid_configuration"

    summary_model = LangChainInvestigationModel(
        investigation_config_from_env(
            {
                "AFK_INVESTIGATION_PROVIDER": "opencode",
                "AFK_INVESTIGATION_MODEL": MODEL_NAME,
                "OPENCODE_GO_API_KEY": MODEL_KEY,
            }
        )
    )
    assert summary_model.provider == "opencode_go"
    assert summary_model.uses_opencode_go_transport is True



def is_explanation_request(record: Dict[str, Any]) -> bool:
    payload = json.loads(record["body"].decode("utf-8"))
    messages = payload.get("messages", [])
    text = "\n".join(
        str(item.get("content", "")) for item in messages if isinstance(item, dict)
    )
    return "deterministic investigation result" in text


def test_explanation_provider_selection_uses_only_selected_provider_pair(
    monkeypatch,
):
    clear_provider_env(monkeypatch)
    for provider in SUPPORTED_PROVIDERS:
        clear_provider_env(monkeypatch)

        def selected_respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
            body = json.loads(record["body"].decode("utf-8"))
            return 200, chat_completion(
                EXPLANATION_OK_TEXT, body.get("model", MODEL_NAME)
            )

        with ModelStubServer(selected_respond) as selected:
            with ModelStubServer(
                lambda record: (200, chat_completion(EXPLANATION_OK_TEXT))
            ) as decoy:
                configure_path_env(
                    monkeypatch,
                    "explanation",
                    provider,
                    selected.base_url + "/v1",
                )
                configure_stray_provider_pairs(
                    monkeypatch, provider, decoy.base_url
                )
                response = post_investigation(make_app())
                body = response.json()
                assert response.status_code == 200
                assert validate_document(body) == "response"
                assert body["summary"]["status"] == "unavailable"
                assert body["summary"]["failure"]["code"] == "not_configured"
                explanation = body["explanation"]
                assert explanation["status"] == "ok"
                assert explanation["provider"] == provider
                assert explanation["model"] == MODEL_NAME
                assert explanation["text"] == EXPLANATION_OK_TEXT
                assert body["decision"]["category"] == "failure_detected"
                assert body["decision"]["advisory_only"] is True
                assert body["decision"]["authorizes_action"] is False
                assert len(selected.requests) == 1
                assert decoy.requests == []
                request = selected.requests[0]
                assert request["method"] == "POST"
                assert request["path"] == "/v1/chat/completions"
                assert request["headers"]["authorization"] == "Bearer {}".format(
                    MODEL_KEY
                )
                payload = json.loads(request["body"].decode("utf-8"))
                assert payload["model"] == MODEL_NAME
                assert "tools" not in payload
                assert "tool_choice" not in payload
                if provider == "opencode_go":
                    assert_opaque_session(
                        request["headers"].get(OPENCODE_GO_SESSION_HEADER)
                    )
                    assert request["headers"].get("user-agent") == (
                        application_user_agent()
                    )
                else:
                    assert OPENCODE_GO_SESSION_HEADER not in request["headers"]
                assert MODEL_KEY not in response.text
                assert selected.base_url not in response.text
                assert decoy.base_url not in response.text


def test_unconfigured_none_and_unrecognized_provider_are_structured_for_both_paths(
    monkeypatch, caplog
):
    clear_provider_env(monkeypatch)
    baseline = post_investigation(make_app()).json()
    assert validate_document(baseline) == "response"

    with ModelStubServer(
        lambda record: (200, chat_completion(SUMMARY_OK_CONTENT))
    ) as stub:
        # No provider variables at all.
        clear_provider_env(monkeypatch)
        response = post_investigation(make_app())
        body = response.json()
        assert validate_document(body) == "response"
        assert deterministic_core(body) == deterministic_core(baseline)
        assert body["explanation"]["status"] == "unknown"
        assert body["explanation"]["failure"]["code"] == "not_configured"
        assert "provider" not in body["explanation"]
        assert "model" not in body["explanation"]
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] == "not_configured"
        assert stub.requests == []

        # Explicitly disabled selectors stay not_configured even when other
        # provider variables and a valid-looking configuration are present.
        for value in ("none", "disabled", "off", ""):
            clear_provider_env(monkeypatch)
            for prefix in ("AFK_EXPLANATION", "AFK_INVESTIGATION"):
                monkeypatch.setenv(prefix + "_PROVIDER", value)
                monkeypatch.setenv(prefix + "_MODEL", MODEL_NAME)
            monkeypatch.setenv("OPENAI_BASE_URL", stub.base_url + "/v1")
            monkeypatch.setenv("OPENAI_API_KEY", MODEL_KEY)
            response = post_investigation(make_app())
            body = response.json()
            assert validate_document(body) == "response"
            assert deterministic_core(body) == deterministic_core(baseline)
            assert body["explanation"]["status"] == "unknown"
            assert body["explanation"]["failure"]["code"] == "not_configured"
            assert "provider" not in body["explanation"]
            assert body["summary"]["status"] == "unavailable"
            assert body["summary"]["failure"]["code"] == "not_configured"
            assert stub.requests == []

        # Unrecognized provider is invalid_configuration, never silently
        # ignored and never echoed back raw.
        clear_provider_env(monkeypatch)
        for prefix in ("AFK_EXPLANATION", "AFK_INVESTIGATION"):
            monkeypatch.setenv(prefix + "_PROVIDER", "mystery-provider")
            monkeypatch.setenv(prefix + "_MODEL", MODEL_NAME)
        monkeypatch.setenv("OPENAI_BASE_URL", stub.base_url + "/v1")
        monkeypatch.setenv("OPENAI_API_KEY", MODEL_KEY)
        with caplog.at_level(logging.DEBUG):
            response = post_investigation(make_app())
        body = response.json()
        assert validate_document(body) == "response"
        assert deterministic_core(body) == deterministic_core(baseline)
        assert body["explanation"]["status"] == "failed"
        assert body["explanation"]["failure"]["code"] == "invalid_configuration"
        assert "provider" not in body["explanation"]
        assert "model" not in body["explanation"]
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] == "invalid_configuration"
        assert stub.requests == []
        assert "mystery-provider" not in response.text
        assert "mystery-provider" not in caplog.text
        assert MODEL_KEY not in response.text
        assert MODEL_KEY not in caplog.text


def test_missing_or_invalid_provider_fields_are_structured_for_both_paths(
    monkeypatch, caplog
):
    clear_provider_env(monkeypatch)
    baseline = post_investigation(make_app()).json()
    with ModelStubServer(
        lambda record: (200, chat_completion(SUMMARY_OK_CONTENT))
    ) as stub:
        valid_base = stub.base_url + "/v1"
        secret_url = valid_base.replace(
            "http://", "http://user:secret@"
        ) + "?token=query-secret"
        cases = [
            {
                "name": "missing_model",
                "base_url": valid_base,
                "model": None,
                "api_key": MODEL_KEY,
                "expect_model": None,
                "raw": [],
            },
            {
                "name": "missing_base_url",
                "base_url": None,
                "model": MODEL_NAME,
                "api_key": MODEL_KEY,
                "expect_model": MODEL_NAME,
                "raw": [],
            },
            {
                "name": "missing_api_key",
                "base_url": valid_base,
                "model": MODEL_NAME,
                "api_key": None,
                "expect_model": MODEL_NAME,
                "raw": [],
            },
            {
                "name": "invalid_model",
                "base_url": valid_base,
                "model": "invalid model with spaces",
                "api_key": MODEL_KEY,
                "expect_model": None,
                "raw": ["invalid model with spaces"],
            },
            {
                "name": "invalid_base_url",
                "base_url": secret_url,
                "model": MODEL_NAME,
                "api_key": MODEL_KEY,
                "expect_model": MODEL_NAME,
                "raw": [secret_url, "query-secret", "secret@"],
            },
            {
                "name": "invalid_api_key",
                "base_url": valid_base,
                "model": MODEL_NAME,
                "api_key": "bad key with spaces",
                "expect_model": MODEL_NAME,
                "raw": ["bad key with spaces"],
            },
        ]
        for case in cases:
            clear_provider_env(monkeypatch)
            caplog.clear()
            configure_path_env(
                monkeypatch,
                "explanation",
                "openai",
                case["base_url"],
                model=case["model"],
                api_key=case["api_key"],
            )
            configure_path_env(
                monkeypatch,
                "investigation",
                "openai",
                case["base_url"],
                model=case["model"],
                api_key=case["api_key"],
            )
            with caplog.at_level(logging.DEBUG):
                response = post_investigation(make_app())
            body = response.json()
            assert response.status_code == 200, case["name"]
            assert validate_document(body) == "response", case["name"]
            assert deterministic_core(body) == deterministic_core(
                baseline
            ), case["name"]
            explanation = body["explanation"]
            assert explanation["status"] == "failed", case["name"]
            assert (
                explanation["failure"]["code"] == "invalid_configuration"
            ), case["name"]
            assert explanation["provider"] == "openai", case["name"]
            if case["expect_model"] is None:
                assert "model" not in explanation, case["name"]
            else:
                assert explanation["model"] == case["expect_model"], case[
                    "name"
                ]
            assert body["summary"]["status"] == "unavailable", case["name"]
            assert (
                body["summary"]["failure"]["code"] == "invalid_configuration"
            ), case["name"]
            assert stub.requests == [], case["name"]
            assert MODEL_KEY not in response.text, case["name"]
            assert MODEL_KEY not in caplog.text, case["name"]
            for raw in case["raw"]:
                assert raw not in response.text, case["name"]
                assert raw not in caplog.text, case["name"]


def test_offline_http_status_mapping_for_summary_and_explanation(
    monkeypatch, caplog
):
    clear_provider_env(monkeypatch)
    baseline = post_investigation(make_app()).json()
    statuses = [
        (401, "credential_rejected"),
        (403, "credential_rejected"),
        (429, "rate_limited"),
        (400, "provider_error"),
        (500, "provider_error"),
        (501, "provider_error"),
        (503, "provider_error"),
    ]
    state = {"status": 401, "payload": {}}

    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        return state["status"], state["payload"]

    with ModelStubServer(respond) as stub:
        with ModelStubServer(
            lambda record: (200, chat_completion(SUMMARY_OK_CONTENT))
        ) as decoy:
            for status, expected_code in statuses:
                clear_provider_env(monkeypatch)
                caplog.clear()
                state["status"] = status
                state["payload"] = {
                    "error": {
                        "message": "{} {} {} {}".format(
                            RAW_PROVIDER_ERROR_MARKER,
                            MODEL_KEY,
                            stub.base_url,
                            "raw upstream body",
                        ),
                        "type": "provider_error",
                    }
                }
                configure_path_env(
                    monkeypatch,
                    "explanation",
                    "openai",
                    stub.base_url + "/v1",
                )
                configure_path_env(
                    monkeypatch,
                    "investigation",
                    "openai",
                    stub.base_url + "/v1",
                )
                configure_stray_provider_pairs(
                    monkeypatch, "openai", decoy.base_url
                )
                stub.requests.clear()
                with caplog.at_level(logging.DEBUG):
                    response = post_investigation(make_app())
                body = response.json()
                label = "HTTP {}".format(status)
                assert response.status_code == 200, label
                assert validate_document(body) == "response", label
                assert deterministic_core(body) == deterministic_core(
                    baseline
                ), label
                explanation = body["explanation"]
                assert explanation["status"] == "failed", label
                assert explanation["provider"] == "openai", label
                assert explanation["model"] == MODEL_NAME, label
                assert (
                    explanation["failure"]["code"] == expected_code
                ), label
                assert (
                    "HTTP {}".format(status) in explanation["failure"]["detail"]
                ), label
                summary = body["summary"]
                assert summary["status"] == "unavailable", label
                assert summary["failure"]["code"] == expected_code, label
                assert summary["failure"]["detail"], label
                assert "HTTP " not in summary["failure"]["detail"], label
                assert summary["findings"] == [], label
                assert summary["hypotheses"] == [], label
                assert summary["next_checks"] == [], label
                assert body["decision"]["advisory_only"] is True, label
                assert body["decision"]["authorizes_action"] is False, label
                assert len(stub.requests) == 2, label
                assert decoy.requests == [], label
                explanation_requests = [
                    request
                    for request in stub.requests
                    if is_explanation_request(request)
                ]
                summary_requests = [
                    request
                    for request in stub.requests
                    if not is_explanation_request(request)
                ]
                assert len(explanation_requests) == 1, label
                assert len(summary_requests) == 1, label
                assert "tools" not in json.loads(
                    explanation_requests[0]["body"].decode("utf-8")
                ), label
                for request in stub.requests:
                    assert request["method"] == "POST", label
                    assert request["path"] == "/v1/chat/completions", label
                    assert request["headers"][
                        "authorization"
                    ] == "Bearer {}".format(MODEL_KEY), label
                    assert (
                        OPENCODE_GO_SESSION_HEADER not in request["headers"]
                    ), label
                for forbidden in (
                    MODEL_KEY,
                    RAW_PROVIDER_ERROR_MARKER,
                    stub.base_url,
                    "raw upstream body",
                    "Traceback",
                ):
                    assert forbidden not in response.text, (label, forbidden)
                    assert forbidden not in caplog.text, (label, forbidden)
                assert expected_code in caplog.text, label
                assert "HTTP {}".format(status) not in caplog.text, label


def test_rate_limit_429_all_providers_no_retry_and_no_automatic_switch(
    monkeypatch, caplog
):
    clear_provider_env(monkeypatch)
    baseline = post_investigation(make_app()).json()
    for provider in SUPPORTED_PROVIDERS:
        clear_provider_env(monkeypatch)
        caplog.clear()

        def rate_limited(record: Dict[str, Any]) -> Tuple[Any, ...]:
            return 429, {
                "error": {
                    "message": "{} {} {}".format(
                        RAW_PROVIDER_ERROR_MARKER, MODEL_KEY, record["path"]
                    ),
                    "type": "rate_limit_error",
                }
            }

        with ModelStubServer(rate_limited) as selected:
            with ModelStubServer(
                lambda record: (200, chat_completion(SUMMARY_OK_CONTENT))
            ) as decoy:
                configure_path_env(
                    monkeypatch,
                    "explanation",
                    provider,
                    selected.base_url + "/v1",
                )
                configure_path_env(
                    monkeypatch,
                    "investigation",
                    provider,
                    selected.base_url + "/v1",
                )
                configure_stray_provider_pairs(
                    monkeypatch, provider, decoy.base_url
                )
                with caplog.at_level(logging.DEBUG):
                    response = post_investigation(make_app())
                body = response.json()
                assert response.status_code == 200, provider
                assert validate_document(body) == "response", provider
                assert deterministic_core(body) == deterministic_core(
                    baseline
                ), provider
                assert body["summary"]["status"] == "unavailable", provider
                assert (
                    body["summary"]["failure"]["code"] == "rate_limited"
                ), provider
                explanation = body["explanation"]
                assert explanation["status"] == "failed", provider
                assert (
                    explanation["failure"]["code"] == "rate_limited"
                ), provider
                assert explanation["provider"] == provider, provider
                assert explanation["model"] == MODEL_NAME, provider
                assert "HTTP 429" in explanation["failure"]["detail"], provider
                assert len(selected.requests) == 2, provider
                assert decoy.requests == [], provider
                for request in selected.requests:
                    assert request["method"] == "POST", provider
                    assert request["path"] == "/v1/chat/completions", provider
                    assert request["headers"][
                        "authorization"
                    ] == "Bearer {}".format(MODEL_KEY), provider
                    if provider == "opencode_go":
                        assert_opaque_session(
                            request["headers"].get(OPENCODE_GO_SESSION_HEADER)
                        )
                        assert request["headers"].get("user-agent") == (
                            application_user_agent()
                        )
                    else:
                        assert (
                            OPENCODE_GO_SESSION_HEADER not in request["headers"]
                        ), provider
                for forbidden in (
                    MODEL_KEY,
                    RAW_PROVIDER_ERROR_MARKER,
                    selected.base_url,
                    decoy.base_url,
                    "Traceback",
                ):
                    assert forbidden not in response.text, (provider, forbidden)
                    assert forbidden not in caplog.text, (provider, forbidden)


def closed_local_base_url() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return "http://127.0.0.1:{}/v1".format(port)


def test_timeout_maps_to_timed_out_and_respects_shared_budget(
    monkeypatch, caplog
):
    clear_provider_env(monkeypatch)
    baseline = post_investigation(make_app()).json()

    def slow_respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        return 200, chat_completion(SUMMARY_OK_CONTENT), 1.5

    # Summary-only timeout.
    with ModelStubServer(slow_respond) as stub:
        clear_provider_env(monkeypatch)
        caplog.clear()
        configure_path_env(
            monkeypatch, "investigation", "openai", stub.base_url + "/v1"
        )
        started = time.monotonic()
        with caplog.at_level(logging.DEBUG):
            response = post_investigation(make_app(deadline_seconds=0.3))
        elapsed = time.monotonic() - started
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        assert elapsed < 1.0, elapsed
        assert deterministic_core(body) == deterministic_core(baseline)
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] == "timed_out"
        assert body["explanation"]["status"] == "unknown"
        assert body["explanation"]["failure"]["code"] == "not_configured"
        assert len(stub.requests) == 1
        assert MODEL_KEY not in response.text
        assert stub.base_url not in response.text
        assert MODEL_KEY not in caplog.text
        assert stub.base_url not in caplog.text

    # Explanation-only timeout.
    with ModelStubServer(
        lambda record: (
            200,
            chat_completion(EXPLANATION_OK_TEXT),
            1.5,
        )
    ) as stub:
        clear_provider_env(monkeypatch)
        caplog.clear()
        configure_path_env(
            monkeypatch, "explanation", "openai", stub.base_url + "/v1"
        )
        started = time.monotonic()
        with caplog.at_level(logging.DEBUG):
            response = post_investigation(make_app(deadline_seconds=0.3))
        elapsed = time.monotonic() - started
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        assert elapsed < 1.0, elapsed
        assert deterministic_core(body) == deterministic_core(baseline)
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] == "not_configured"
        assert body["explanation"]["status"] == "failed"
        assert body["explanation"]["failure"]["code"] == "timed_out"
        assert body["explanation"]["provider"] == "openai"
        assert body["explanation"]["model"] == MODEL_NAME
        assert len(stub.requests) == 1
        assert MODEL_KEY not in response.text
        assert stub.base_url not in response.text
        assert MODEL_KEY not in caplog.text
        assert stub.base_url not in caplog.text

    # Both paths share one deadline; a slow summary consumes the budget so the
    # explanation cannot reset it or issue unbounded additional calls.
    with ModelStubServer(slow_respond) as stub:
        clear_provider_env(monkeypatch)
        caplog.clear()
        configure_path_env(
            monkeypatch, "explanation", "openai", stub.base_url + "/v1"
        )
        configure_path_env(
            monkeypatch, "investigation", "openai", stub.base_url + "/v1"
        )
        started = time.monotonic()
        with caplog.at_level(logging.DEBUG):
            response = post_investigation(make_app(deadline_seconds=0.3))
        elapsed = time.monotonic() - started
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        assert elapsed < 1.0, elapsed
        assert deterministic_core(body) == deterministic_core(baseline)
        assert body["summary"]["failure"]["code"] == "timed_out"
        assert body["explanation"]["failure"]["code"] in (
            "timed_out",
            "deadline_exceeded",
        )
        assert body["explanation"]["status"] in ("failed", "unknown")
        assert 1 <= len(stub.requests) <= 2
        assert MODEL_KEY not in response.text
        assert stub.base_url not in response.text
        assert MODEL_KEY not in caplog.text
        assert stub.base_url not in caplog.text


def test_unavailable_provider_is_sanitized_for_both_paths(monkeypatch, caplog):
    clear_provider_env(monkeypatch)
    baseline = post_investigation(make_app()).json()
    base_url = closed_local_base_url()
    configure_path_env(monkeypatch, "explanation", "openai", base_url)
    configure_path_env(monkeypatch, "investigation", "openai", base_url)
    with caplog.at_level(logging.DEBUG):
        response = post_investigation(make_app(deadline_seconds=5.0))
    body = response.json()
    assert response.status_code == 200
    assert validate_document(body) == "response"
    assert deterministic_core(body) == deterministic_core(baseline)
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "unavailable"
    assert body["explanation"]["status"] == "failed"
    assert body["explanation"]["failure"]["code"] == "unavailable"
    assert body["explanation"]["provider"] == "openai"
    assert body["decision"]["advisory_only"] is True
    assert body["decision"]["authorizes_action"] is False
    for forbidden in (MODEL_KEY, base_url, "127.0.0.1", "Traceback"):
        assert forbidden not in response.text
        assert forbidden not in caplog.text


def test_unexpected_failure_is_sanitized_for_both_paths(monkeypatch, caplog):
    clear_provider_env(monkeypatch)
    baseline = post_investigation(make_app()).json()

    class FailingModel:
        async def ainvoke(self, payload: Dict[str, Any]) -> Any:
            raise RuntimeError(
                "{} {} raw-unexpected-detail".format(
                    RAW_PROVIDER_ERROR_MARKER, MODEL_KEY
                )
            )

    def failing_factory(
        resolved: ExplanationConfig, timeout_seconds: float
    ) -> Any:
        raise RuntimeError(
            "{} {} raw-unexpected-detail".format(
                RAW_PROVIDER_ERROR_MARKER, MODEL_KEY
            )
        )

    generator = ExplanationGenerator(
        ExplanationConfig(
            provider="openai",
            model=MODEL_NAME,
            base_url=closed_local_base_url(),
            api_key=MODEL_KEY,
        ),
        chain_factory=failing_factory,
    )
    app = create_app(
        client=FakeGateway(),
        awx_client=FakeAwx(),
        investigation_model=FailingModel(),
        explanation_generator=generator,
        clock=lambda: FIXED_NOW,
    )
    with caplog.at_level(logging.DEBUG):
        response = post_investigation(app)
    body = response.json()
    assert response.status_code == 200
    assert validate_document(body) == "response"
    assert deterministic_core(body) == deterministic_core(baseline)
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "unexpected_error"
    assert body["explanation"]["status"] == "failed"
    assert body["explanation"]["failure"]["code"] == "unexpected_error"
    assert body["decision"]["advisory_only"] is True
    assert body["decision"]["authorizes_action"] is False
    serialized = json.dumps(body).lower()
    assert "remediation" not in serialized
    assert "development" not in serialized
    for forbidden in (
        MODEL_KEY,
        RAW_PROVIDER_ERROR_MARKER,
        "raw-unexpected-detail",
        "Traceback",
    ):
        assert forbidden not in response.text
        assert forbidden not in caplog.text


def run_diagnosis_script(overrides: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "UNRELATED_ENV_SECRET": "env-dump-must-not-appear",
    }
    if overrides:
        env.update(overrides)
    return subprocess.run(
        [sys.executable, str(DIAGNOSIS_SCRIPT)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_diagnose_provider_script_reports_sanitized_offline_configuration():
    assert DIAGNOSIS_SCRIPT.exists(), "scripts/diagnose_provider.py is missing"
    explanation_key = "test-explanation-key-not-a-live-credential"
    summary_key = "test-summary-key-not-a-live-credential"
    with ModelStubServer(
        lambda record: (200, chat_completion(SUMMARY_OK_CONTENT))
    ) as stub:
        result = run_diagnosis_script(
            {
                "AFK_EXPLANATION_PROVIDER": "opencode",
                "AFK_EXPLANATION_MODEL": "explanation-model",
                "OPENCODE_GO_API_KEY": explanation_key,
                "AFK_INVESTIGATION_PROVIDER": "openai",
                "AFK_INVESTIGATION_MODEL": "summary-model",
                "OPENAI_BASE_URL": stub.base_url + "/v1",
                "OPENAI_API_KEY": summary_key,
            }
        )
        assert result.returncode == 0, result.stderr
        assert stub.requests == []
    output = json.loads(result.stdout)
    assert output["mode"] == "offline-read-only"
    assert output["network_calls"] is False
    assert set(output["paths"]) == {"explanation", "summary"}

    explanation = output["paths"]["explanation"]
    assert explanation["env_present"] is True
    assert explanation["selected_provider"] == "opencode_go"
    assert explanation["provider_supported"] is True
    assert explanation["model"] == "explanation-model"
    assert explanation["model_configured"] is True
    assert explanation["model_valid"] is True
    assert explanation["base_url_configured"] is False
    assert explanation["base_url_source"] == "canonical_default"
    assert explanation["base_url_valid"] is True
    assert explanation["api_key_configured"] is True
    assert explanation["api_key_valid"] is True
    assert explanation["resolution"] == "resolved"
    assert explanation["opencode_go_transport"] is True

    summary = output["paths"]["summary"]
    assert summary["env_present"] is True
    assert summary["selected_provider"] == "openai"
    assert summary["provider_supported"] is True
    assert summary["model"] == "summary-model"
    assert summary["model_configured"] is True
    assert summary["model_valid"] is True
    assert summary["base_url_configured"] is True
    assert summary["base_url_source"] == "configured"
    assert summary["base_url_valid"] is True
    assert summary["api_key_configured"] is True
    assert summary["api_key_valid"] is True
    assert summary["resolution"] == "resolved"
    assert summary["opencode_go_transport"] is False

    combined = result.stdout + result.stderr
    for forbidden in (
        explanation_key,
        summary_key,
        stub.base_url,
        "127.0.0.1",
        OPENCODE_GO_CANONICAL_BASE_URL,
        "UNRELATED_ENV_SECRET",
        "env-dump-must-not-appear",
        "AFK_",
        "OPENAI_",
        "OPENCODE_GO_",
        "Traceback",
    ):
        assert forbidden not in combined, forbidden


def test_diagnose_provider_script_reports_missing_none_and_invalid_configuration():
    assert DIAGNOSIS_SCRIPT.exists(), "scripts/diagnose_provider.py is missing"
    result = run_diagnosis_script()
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    for path in ("explanation", "summary"):
        details = output["paths"][path]
        assert details["env_present"] is False
        assert details["selected_provider"] is None
        assert details["provider_supported"] is False
        assert details["model"] is None
        assert details["model_configured"] is False
        assert details["model_valid"] is False
        assert details["base_url_configured"] is False
        assert details["base_url_source"] == "missing"
        assert details["base_url_valid"] is False
        assert details["api_key_configured"] is False
        assert details["api_key_valid"] is False
        assert details["resolution"] == "not_configured"
        assert details["opencode_go_transport"] is False

    result = run_diagnosis_script(
        {
            "AFK_EXPLANATION_PROVIDER": "none",
            "AFK_EXPLANATION_MODEL": "disabled-model",
            "OPENAI_BASE_URL": "not-valid",
            "OPENAI_API_KEY": "disabled-key-not-live",
            "AFK_INVESTIGATION_PROVIDER": "off",
            "AFK_INVESTIGATION_MODEL": "disabled-model",
        }
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    for path in ("explanation", "summary"):
        details = output["paths"][path]
        assert details["selected_provider"] == "none"
        assert details["provider_supported"] is False
        assert details["model"] == "disabled-model"
        assert details["base_url_configured"] is False
        assert details["base_url_source"] == "missing"
        assert details["api_key_configured"] is False
        assert details["resolution"] == "not_configured"
        assert details["opencode_go_transport"] is False
    assert "disabled-key-not-live" not in result.stdout + result.stderr

    raw_base = (
        "http://user:url-secret@127.0.0.1:9/v1?token=query-secret"
    )
    result = run_diagnosis_script(
        {
            "AFK_EXPLANATION_PROVIDER": "openai",
            "AFK_EXPLANATION_MODEL": "invalid model with spaces",
            "OPENAI_BASE_URL": raw_base,
            "OPENAI_API_KEY": "bad key with spaces",
            "AFK_INVESTIGATION_PROVIDER": "mystery-provider",
            "AFK_INVESTIGATION_MODEL": "summary-model",
            "OPENCODE_GO_API_KEY": "wrong-provider-key-not-live",
        }
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    explanation = output["paths"]["explanation"]
    assert explanation["selected_provider"] == "openai"
    assert explanation["provider_supported"] is True
    assert explanation["model"] is None
    assert explanation["model_configured"] is True
    assert explanation["model_valid"] is False
    assert explanation["base_url_configured"] is True
    assert explanation["base_url_source"] == "configured"
    assert explanation["base_url_valid"] is False
    assert explanation["api_key_configured"] is True
    assert explanation["api_key_valid"] is False
    assert explanation["resolution"] == "invalid_configuration"
    assert explanation["opencode_go_transport"] is False
    summary = output["paths"]["summary"]
    assert summary["selected_provider"] == "invalid"
    assert summary["provider_supported"] is False
    assert summary["resolution"] == "invalid_configuration"
    assert summary["base_url_source"] == "missing"
    combined = result.stdout + result.stderr
    for forbidden in (
        raw_base,
        "url-secret",
        "query-secret",
        "bad key with spaces",
        "invalid model with spaces",
        "mystery-provider",
        "wrong-provider-key-not-live",
        "http://",
        "https://",
        "Traceback",
    ):
        assert forbidden not in combined, forbidden


def test_provider_diagnosis_document_records_unavailable_evidence_and_safe_procedure():
    assert DIAGNOSIS_DOC.exists(), "docs/provider-diagnosis.md is missing"
    text = DIAGNOSIS_DOC.read_text(encoding="utf-8")
    lowered = text.lower()

    # Explicit offline evidence status and no fabricated deployment facts.
    assert "deployment evidence unavailable in this offline environment" in lowered
    for phrase in (
        "image identity",
        "deployed pod configuration",
        "live provider/model selection",
        "live http status",
    ):
        assert phrase in lowered, phrase

    # Both model paths, provider pairs, precedence and no fallback/auto-switch.
    for env_name in (
        "AFK_INVESTIGATION_PROVIDER",
        "AFK_INVESTIGATION_MODEL",
        "AFK_EXPLANATION_PROVIDER",
        "AFK_EXPLANATION_MODEL",
    ):
        assert env_name in text, env_name
    for pair in PROVIDER_ENV_NAMES.values():
        for env_name in pair:
            assert env_name in text, env_name
    assert "no automatic provider switch" in lowered
    assert "no automatic provider switch or fallback" in lowered
    assert "not_configured" in text
    assert "invalid_configuration" in text
    for code in (
        "credential_rejected",
        "rate_limited",
        "provider_error",
        "unavailable",
        "timed_out",
        "unexpected_error",
    ):
        assert code in text, code

    # Observed vs hypothesis separation and unavailable evidence.
    assert "hypothesis" in lowered
    assert "observed" in lowered
    assert "quota" in lowered
    assert "entitlement" in lowered
    assert "throttling" in lowered

    # Safe read-only procedure with explicit live enablement and redaction.
    assert "x-opencode-session" in text
    assert "AFK_EXPLANATION_LIVE_TEST" in text
    assert "AFK_OPENCODE_GO_LIVE_TEST" in text
    assert "explicit" in lowered and "enablement" in lowered
    assert "scripts/diagnose_provider.py" in text
    assert "kubectl" in text
    assert "bearer" in lowered
    assert "read-only" in lowered
    assert "docs/opencode-go-runbook.md" in text
    assert "tests/fixtures/gateway/run_live_01MA67RHF2B43E3TCM9EM43WRJ.json" in text

    # Do not embed full URLs, secrets or environment dumps in the document.
    assert "http://" not in text
    assert "https://" not in text
    assert MODEL_KEY not in text
    assert GATEWAY_TOKEN not in text
    assert AWX_TOKEN not in text
    assert "BEGIN PRIVATE KEY" not in text
