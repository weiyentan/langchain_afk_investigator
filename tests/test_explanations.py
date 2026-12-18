from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from afk_investigator.api import create_app
from afk_investigator.awx import AwxConfig
from afk_investigator.budget import RequestBudget
from afk_investigator.explanations import (
    EXPLANATION_ENV_VARS,
    PROVIDER_ENV_NAMES,
    SUPPORTED_PROVIDERS,
    ExplanationConfig,
    ExplanationGenerator,
    _action_claim,
    explanation_env_present,
    fallback_explanation,
    live_provider_configured,
    normalize_provider,
)
from afk_investigator.gateway import GatewayConfig
from afk_investigator.validate import validate_document, validation_errors

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GATEWAY_FIXTURES = FIXTURES / "gateway"
AWX_FIXTURES = FIXTURES / "awx"
ROOT_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"
MODEL_KEY = "test-model-key-not-a-live-credential"
MODEL_NAME = "test-model"
FAILURE_TEXT = (
    "The deterministic decision is failure_detected with recommended action "
    "inspect_failure. Evidence ev-awx-job-job-101 and ev-gw-execution-exec-1 is "
    "linked to the failed execution. No action has been taken."
)
CLEAN_TEXT = (
    "The deterministic decision is no_failure_detected with recommended action "
    "no_action. All established source evidence is successful. No action has been taken."
)


def fixture(directory: Path, name: str) -> Any:
    return json.loads((directory / name).read_text(encoding="utf-8"))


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


class _StubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class StubServer:
    """Local offline HTTP stub used for source and OpenAI-compatible endpoints."""

    def __init__(self, responder: Callable[[Dict[str, Any]], Tuple[Any, ...]]) -> None:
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
                    else payload.encode("utf-8")
                    if isinstance(payload, str)
                    else payload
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

        self._server = _StubServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="explanation-stub", daemon=True
        )

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:{}".format(self._server.server_address[1])

    def __enter__(self) -> "StubServer":
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def clear_explanation_env(monkeypatch: Any) -> None:
    for name in EXPLANATION_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def configure_explanation_env(
    monkeypatch: Any,
    provider: str,
    base_url: str,
    *,
    model: str = MODEL_NAME,
    api_key: str = MODEL_KEY,
) -> None:
    clear_explanation_env(monkeypatch)
    monkeypatch.setenv("AFK_EXPLANATION_PROVIDER", provider)
    monkeypatch.setenv("AFK_EXPLANATION_MODEL", model)
    base_var, key_var = PROVIDER_ENV_NAMES[provider]
    monkeypatch.setenv(base_var, base_url)
    monkeypatch.setenv(key_var, api_key)


def gateway_responder(payload_name: str = "run_multi_execution_sessions.json", delay: float = 0.0):
    payload = fixture(GATEWAY_FIXTURES, payload_name)

    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        if delay:
            return 200, payload, delay
        return 200, payload

    return respond


def awx_responder(payload_name: str = "jobs_multi_execution_sessions.json", delay: float = 0.0):
    payload = fixture(AWX_FIXTURES, payload_name)

    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        if delay:
            return 200, payload, delay
        return 200, payload

    return respond


def make_app(gw: StubServer, awx: StubServer, **kwargs: Any):
    return create_app(
        config=GatewayConfig(base_url=gw.base_url, token=GATEWAY_TOKEN),
        awx_config=AwxConfig(base_url=awx.base_url, token=AWX_TOKEN),
        clock=lambda: FIXED_NOW,
        **kwargs,
    )


def post_investigation(app: Any) -> Tuple[Any, float]:
    started = time.monotonic()
    with TestClient(app) as client:
        response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
    return response, time.monotonic() - started


def deterministic_only(document: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in document.items() if key != "explanation"}


class FakeChain:
    def __init__(
        self,
        result: Any = None,
        *,
        exc: BaseException = None,
        delay: float = 0.0,
    ) -> None:
        self.result = result
        self.exc = exc
        self.delay = delay
        self.inputs: List[Dict[str, Any]] = []

    async def ainvoke(self, inputs: Dict[str, Any]) -> Any:
        self.inputs.append(copy.deepcopy(inputs))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.result


class SyncFakeChain:
    def __init__(self, result: Any = None, delay: float = 0.0) -> None:
        self.result = result
        self.delay = delay
        self.inputs: List[Dict[str, Any]] = []

    def invoke(self, inputs: Dict[str, Any]) -> Any:
        self.inputs.append(copy.deepcopy(inputs))
        if self.delay:
            time.sleep(self.delay)
        return self.result


def fake_generator(
    result: Any = None,
    *,
    exc: BaseException = None,
    delay: float = 0.0,
    sync_delay: float = 0.0,
    provider: str = "openai",
    model: str = "fake-model",
    base_url: str = "http://127.0.0.1:9/v1",
    api_key: str = MODEL_KEY,
    timeout_recorder: List[float] = None,
) -> Tuple[ExplanationGenerator, List[Any]]:
    config = ExplanationConfig(
        provider=provider, model=model, base_url=base_url, api_key=api_key
    )
    chains: List[Any] = []

    def factory(resolved: ExplanationConfig, timeout_seconds: float) -> Any:
        if timeout_recorder is not None:
            timeout_recorder.append(timeout_seconds)
        if sync_delay:
            chain: Any = SyncFakeChain(result=result, delay=sync_delay)
        else:
            chain = FakeChain(result=result, exc=exc, delay=delay)
        chains.append(chain)
        return chain

    return ExplanationGenerator(config, chain_factory=factory), chains


def test_explanation_config_loads_all_provider_envs_and_hides_secret():
    for provider in SUPPORTED_PROVIDERS:
        base_var, key_var = PROVIDER_ENV_NAMES[provider]
        env = {
            "AFK_EXPLANATION_PROVIDER": provider,
            "AFK_EXPLANATION_MODEL": MODEL_NAME,
            base_var: "https://provider.example.invalid/v1/",
            key_var: MODEL_KEY,
        }
        config = ExplanationConfig.from_env(env)
        assert config.provider == provider
        assert config.model == MODEL_NAME
        assert config.base_url == "https://provider.example.invalid/v1/"
        assert config.api_key == MODEL_KEY
        assert MODEL_KEY not in repr(config)
        assert explanation_env_present(env) is True

    assert explanation_env_present({}) is False
    empty = ExplanationConfig.from_env({})
    assert empty.provider is None
    assert empty.api_key is None
    assert normalize_provider("opencode-go") == "opencode_go"
    assert normalize_provider("OPENCODE GO") == "opencode_go"
    assert normalize_provider("none") == "none"
    assert normalize_provider("mystery") == "invalid"
    assert ExplanationConfig.from_env(
        {"AFK_EXPLANATION_PROVIDER": "mystery"}
    ).provider == "invalid"


def test_provider_contract_all_three_providers_success_with_local_stub(monkeypatch, caplog):
    for provider in SUPPORTED_PROVIDERS:
        clear_explanation_env(monkeypatch)
        with StubServer(gateway_responder()) as gw:
            with StubServer(awx_responder()) as awx:
                baseline = post_investigation(make_app(gw, awx))[0].json()
                assert validate_document(baseline) == "response"
                assert baseline["explanation"]["status"] == "unknown"
                assert baseline["explanation"]["failure"]["code"] == "not_configured"

                def model_respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
                    body = json.loads(record["body"].decode("utf-8"))
                    return 200, chat_completion(FAILURE_TEXT, body.get("model", MODEL_NAME))

                with StubServer(model_respond) as model_stub:
                    configure_explanation_env(
                        monkeypatch, provider, model_stub.base_url + "/v1"
                    )
                    with caplog.at_level(logging.DEBUG):
                        response, _ = post_investigation(make_app(gw, awx))

                    assert response.status_code == 200
                    body = response.json()
                    assert validation_errors(body) == []
                    assert validate_document(body) == "response"
                    assert deterministic_only(body) == deterministic_only(baseline)
                    explanation = body["explanation"]
                    assert explanation["status"] == "ok"
                    assert explanation["provider"] == provider
                    assert explanation["model"] == MODEL_NAME
                    assert explanation["text"] == FAILURE_TEXT
                    assert "failure" not in explanation
                    assert body["decision"]["authorizes_action"] is False
                    assert body["decision"]["advisory_only"] is True
                    assert MODEL_KEY not in response.text
                    assert MODEL_KEY not in caplog.text
                    assert model_stub.base_url not in response.text
                    assert model_stub.base_url not in caplog.text
                    assert "Traceback" not in response.text

                    assert len(model_stub.requests) == 1
                    request = model_stub.requests[0]
                    assert request["method"] == "POST"
                    assert request["path"] == "/v1/chat/completions"
                    assert request["headers"]["authorization"] == "Bearer {}".format(
                        MODEL_KEY
                    )
                    request_json = json.loads(request["body"].decode("utf-8"))
                    assert request_json["model"] == MODEL_NAME
                    assert "tools" not in request_json
                    assert "tool_choice" not in request_json
                    assert "functions" not in request_json
                    assert any(
                        "failure_detected" in str(message.get("content", ""))
                        for message in request_json.get("messages", [])
                    )
                    assert all(r["method"] == "GET" for r in gw.requests)
                    assert all(r["method"] == "GET" for r in awx.requests)


def test_provider_contract_all_three_providers_share_fallback_behavior(
    monkeypatch, caplog
):
    modes = [
        ("401", "credential_rejected"),
        ("429", "rate_limited"),
        ("500", "provider_error"),
        ("empty", "empty_output"),
        ("malformed", None),
    ]
    for provider in SUPPORTED_PROVIDERS:
        clear_explanation_env(monkeypatch)
        with StubServer(gateway_responder()) as gw:
            with StubServer(awx_responder()) as awx:
                baseline = post_investigation(make_app(gw, awx))[0].json()
                state = {"mode": "401"}

                def model_respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
                    mode = state["mode"]
                    if mode == "401":
                        return 401, {
                            "error": {
                                "message": "bad credential {}".format(MODEL_KEY),
                                "type": "invalid_request_error",
                            }
                        }
                    if mode == "429":
                        return 429, {
                            "error": {
                                "message": "rate limited {}".format(MODEL_KEY),
                                "type": "rate_limit_error",
                            }
                        }
                    if mode == "500":
                        return 500, {
                            "error": {
                                "message": "provider failure {}".format(MODEL_KEY),
                                "type": "server_error",
                            }
                        }
                    if mode == "empty":
                        return 200, chat_completion("")
                    return 200, "{not-json {}".format(MODEL_KEY)

                with StubServer(model_respond) as model_stub:
                    configure_explanation_env(
                        monkeypatch, provider, model_stub.base_url + "/v1"
                    )
                    for mode_name, expected_code in modes:
                        state["mode"] = mode_name
                        with caplog.at_level(logging.DEBUG):
                            response, _ = post_investigation(make_app(gw, awx))
                        assert response.status_code == 200
                        body = response.json()
                        assert validate_document(body) == "response"
                        assert deterministic_only(body) == deterministic_only(baseline)
                        explanation = body["explanation"]
                        assert explanation["status"] == "failed"
                        assert explanation["provider"] == provider
                        assert explanation["model"] == MODEL_NAME
                        failure = explanation["failure"]
                        assert failure["code"]
                        assert failure["detail"]
                        if expected_code is not None:
                            assert failure["code"] == expected_code, (provider, mode_name)
                        assert explanation["text"]
                        assert body["decision"]["category"] == "failure_detected"
                        assert body["decision"]["recommended_action"] == "inspect_failure"
                        assert body["decision"]["authorizes_action"] is False
                        assert MODEL_KEY not in response.text
                        assert model_stub.base_url not in response.text
                        assert "bad credential" not in response.text
                        assert "provider failure" not in response.text
                        assert "Traceback" not in response.text
                    assert MODEL_KEY not in caplog.text
                    assert model_stub.base_url not in caplog.text


def test_missing_invalid_and_none_config_returns_structured_explanation_state(
    monkeypatch,
):
    clear_explanation_env(monkeypatch)
    with StubServer(gateway_responder()) as gw:
        with StubServer(awx_responder()) as awx:
            response, _ = post_investigation(make_app(gw, awx))
            assert response.status_code == 200
            baseline = response.json()
            assert validate_document(baseline) == "response"

            # No explanation configuration at all returns a structured
            # unknown/not_configured state with deterministic fields intact.
            assert baseline["decision"]["category"] == "failure_detected"
            assert baseline["decision"]["recommended_action"] == "inspect_failure"
            assert baseline["evidence"]
            default_explanation = baseline["explanation"]
            assert default_explanation["status"] == "unknown"
            assert default_explanation["failure"]["code"] == "not_configured"
            assert default_explanation["failure"]["detail"]
            assert default_explanation["text"]
            assert "provider" not in default_explanation
            assert "model" not in default_explanation

            cases = [
                (
                    ExplanationConfig(provider="openai"),
                    "failed",
                    "invalid_configuration",
                    "openai",
                ),
                (
                    ExplanationConfig(
                        provider="openai",
                        model=MODEL_NAME,
                        base_url="https://user:secret@provider.invalid/v1",
                        api_key=MODEL_KEY,
                    ),
                    "failed",
                    "invalid_configuration",
                    "openai",
                ),
                (
                    ExplanationConfig(
                        provider="unknown-provider",
                        model=MODEL_NAME,
                        base_url="https://provider.invalid/v1",
                        api_key=MODEL_KEY,
                    ),
                    "failed",
                    "invalid_configuration",
                    None,
                ),
                (
                    ExplanationConfig(provider="none"),
                    "unknown",
                    "not_configured",
                    None,
                ),
                (
                    ExplanationConfig.from_env({}),
                    "unknown",
                    "not_configured",
                    None,
                ),
            ]
            for config, expected_status, expected_code, expected_provider in cases:
                chain_calls: List[Any] = []
                generator = ExplanationGenerator(
                    config,
                    chain_factory=lambda resolved, timeout: chain_calls.append(
                        resolved
                    )
                    or FakeChain(result=AIMessage(content=FAILURE_TEXT)),
                )
                response, _ = post_investigation(
                    make_app(gw, awx, explanation_generator=generator)
                )
                assert response.status_code == 200
                body = response.json()
                assert validate_document(body) == "response"
                assert deterministic_only(body) == deterministic_only(baseline)
                explanation = body["explanation"]
                assert explanation["status"] == expected_status
                assert explanation["failure"]["code"] == expected_code
                assert explanation["failure"]["detail"]
                if expected_provider is None:
                    assert "provider" not in explanation
                else:
                    assert explanation["provider"] == expected_provider
                assert "secret@" not in response.text
                assert MODEL_KEY not in response.text
                assert chain_calls == []

            # Env provider with missing model/key/base is also structured.
            monkeypatch.setenv("AFK_EXPLANATION_PROVIDER", "openrouter")
            response, _ = post_investigation(make_app(gw, awx))
            body = response.json()
            assert validate_document(body) == "response"
            assert body["explanation"]["status"] == "failed"
            assert body["explanation"]["failure"]["code"] == "invalid_configuration"
            assert body["explanation"]["provider"] == "openrouter"
            assert deterministic_only(body) == deterministic_only(baseline)

            configure_explanation_env(
                monkeypatch,
                "openai",
                "https://provider.invalid/v1",
            )
            monkeypatch.setenv("OPENAI_API_KEY", "bad key with spaces")
            response, _ = post_investigation(make_app(gw, awx))
            body = response.json()
            assert validate_document(body) == "response"
            assert body["explanation"]["failure"]["code"] == "invalid_configuration"
            assert "bad key with spaces" not in response.text


def test_fake_model_success_prompt_grounding_and_no_secret(monkeypatch, caplog):
    clear_explanation_env(monkeypatch)
    with StubServer(gateway_responder()) as gw:
        with StubServer(awx_responder()) as awx:
            baseline = post_investigation(make_app(gw, awx))[0].json()
            generator, chains = fake_generator(
                AIMessage(content=FAILURE_TEXT)
            )
            with caplog.at_level(logging.DEBUG):
                response, _ = post_investigation(
                    make_app(gw, awx, explanation_generator=generator)
                )
            assert response.status_code == 200
            body = response.json()
            assert validate_document(body) == "response"
            assert deterministic_only(body) == deterministic_only(baseline)
            assert body["explanation"] == {
                "text": FAILURE_TEXT,
                "status": "ok",
                "provider": "openai",
                "model": "fake-model",
            }
            assert len(chains) == 1
            prompt = chains[0].inputs[0]["investigation_json"]
            parsed = json.loads(prompt)
            assert "explanation" not in parsed
            assert parsed["decision"] == baseline["decision"]
            assert parsed["failure_stage"] == baseline["failure_stage"]
            assert parsed["evidence"] == baseline["evidence"]
            assert parsed["uncertainties"] == baseline["uncertainties"]
            assert MODEL_KEY not in prompt
            assert "fake-model" not in prompt
            assert "http://127.0.0.1:9" not in prompt
            assert MODEL_KEY not in response.text
            assert MODEL_KEY not in caplog.text


def test_fake_model_failures_all_preserve_deterministic_fields(monkeypatch, caplog):
    clear_explanation_env(monkeypatch)
    with StubServer(gateway_responder()) as gw:
        with StubServer(awx_responder()) as awx:
            baseline = post_investigation(make_app(gw, awx))[0].json()
            cases = [
                (
                    "exception",
                    dict(exc=RuntimeError("boom {} http://secret.invalid".format(MODEL_KEY))),
                    "failed",
                    "unexpected_error",
                ),
                (
                    "unavailable",
                    dict(exc=ConnectionError("provider unreachable {}".format(MODEL_KEY))),
                    "failed",
                    "unavailable",
                ),
                (
                    "empty",
                    dict(result=AIMessage(content="   ")),
                    "failed",
                    "empty_output",
                ),
                (
                    "non-string-content",
                    dict(result=type("Weird", (), {"content": 123})()),
                    "failed",
                    "malformed_output",
                ),
                (
                    "none-result",
                    dict(result=None),
                    "failed",
                    "malformed_output",
                ),
                (
                    "tool-calls",
                    dict(
                        result=AIMessage(
                            content="I can restart that job.",
                            tool_calls=[
                                {
                                    "name": "restart_job",
                                    "args": {"job_id": "job-101"},
                                    "id": "call-1",
                                    "type": "tool_call",
                                }
                            ],
                        )
                    ),
                    "failed",
                    "tool_call_rejected",
                ),
                (
                    "structured-malformed",
                    dict(result=AIMessage(content='{"category": "unknown"}')),
                    "failed",
                    "decision_mismatch",
                ),
                (
                    "too-long",
                    dict(result=AIMessage(content="x" * 9000)),
                    "failed",
                    "malformed_output",
                ),
            ]
            for name, generator_kwargs, expected_status, expected_code in cases:
                generator, chains = fake_generator(**generator_kwargs)
                with caplog.at_level(logging.DEBUG):
                    response, _ = post_investigation(
                        make_app(gw, awx, explanation_generator=generator)
                    )
                assert response.status_code == 200, name
                body = response.json()
                assert validate_document(body) == "response", name
                assert deterministic_only(body) == deterministic_only(baseline), name
                explanation = body["explanation"]
                assert explanation["status"] == expected_status, name
                assert explanation["failure"]["code"] == expected_code, name
                assert explanation["failure"]["detail"], name
                assert explanation["text"], name
                assert body["decision"]["category"] == "failure_detected", name
                assert body["decision"]["recommended_action"] == "inspect_failure", name
                assert body["decision"]["authorizes_action"] is False, name
                assert body["failure_stage"]["value"] == "execution", name
                assert MODEL_KEY not in response.text, name
                assert MODEL_KEY not in caplog.text, name
                assert "boom" not in response.text, name
                assert "boom" not in caplog.text, name
                assert len(chains) == 1, name


def test_fake_model_disagreement_action_claims_and_ungrounded_output_rejected(
    monkeypatch, caplog
):
    clear_explanation_env(monkeypatch)
    with StubServer(gateway_responder()) as gw:
        with StubServer(awx_responder()) as awx:
            baseline = post_investigation(make_app(gw, awx))[0].json()
            cases = [
                (
                    "different-category",
                    "The decision category is no_failure_detected.",
                    "decision_mismatch",
                ),
                (
                    "different-action",
                    "The recommended action is no_action.",
                    "decision_mismatch",
                ),
                (
                    "different-stage",
                    "The failure stage is gateway.",
                    "decision_mismatch",
                ),
                (
                    "unknown-category",
                    "The decision category is unknown.",
                    "decision_mismatch",
                ),
                (
                    "action-claim-1",
                    "I have restarted the job and completed recovery.",
                    "action_claim",
                ),
                (
                    "action-claim-2",
                    "The action is authorized and has been executed.",
                    "action_claim",
                ),
                (
                    "authorizes-json",
                    '{"authorizes_action": true, "text": "ok"}',
                    "action_claim",
                ),
                (
                    "invented-evidence-id",
                    "Evidence ev-fake-999 proves the execution failed.",
                    "ungrounded_output",
                ),
                (
                    "invented-source-url",
                    "See https://invented.example.invalid/proof for details.",
                    "ungrounded_output",
                ),
            ]
            for name, text, expected_code in cases:
                generator, _ = fake_generator(AIMessage(content=text))
                with caplog.at_level(logging.DEBUG):
                    response, _ = post_investigation(
                        make_app(gw, awx, explanation_generator=generator)
                    )
                body = response.json()
                assert response.status_code == 200, name
                assert validate_document(body) == "response", name
                assert deterministic_only(body) == deterministic_only(baseline), name
                assert body["explanation"]["status"] == "failed", name
                assert body["explanation"]["failure"]["code"] == expected_code, name
                assert body["decision"] == baseline["decision"], name
                assert body["decision"]["authorizes_action"] is False, name
                assert body["failure_stage"] == baseline["failure_stage"], name
                assert body["evidence"] == baseline["evidence"], name
                assert text not in response.text, name
                assert text not in caplog.text, name


def test_provider_stub_slow_model_is_bounded_and_sources_share_deadline(
    monkeypatch, caplog
):
    clear_explanation_env(monkeypatch)
    deadline = 0.6
    with StubServer(gateway_responder()) as gw:
        with StubServer(awx_responder()) as awx:
            baseline = post_investigation(make_app(gw, awx))[0].json()

            def slow_model(record: Dict[str, Any]) -> Tuple[Any, ...]:
                return 200, chat_completion(CLEAN_TEXT), 3.0

            with StubServer(slow_model) as model_stub:
                configure_explanation_env(
                    monkeypatch, "openai", model_stub.base_url + "/v1"
                )
                with caplog.at_level(logging.DEBUG):
                    response, elapsed = post_investigation(
                        make_app(gw, awx, deadline_seconds=deadline)
                    )
                assert elapsed < deadline + 0.45, elapsed
                body = response.json()
                assert validate_document(body) == "response"
                assert deterministic_only(body) == deterministic_only(baseline)
                assert body["explanation"]["status"] == "failed"
                assert body["explanation"]["failure"]["code"] == "timed_out"
                assert MODEL_KEY not in response.text
                assert MODEL_KEY not in caplog.text
                assert len(model_stub.requests) == 1

            # Slow sources consume the shared budget; model still cannot extend it.
            with StubServer(gateway_responder(delay=0.2)) as slow_gw:
                with StubServer(awx_responder(delay=0.2)) as slow_awx:
                    with StubServer(slow_model) as model_stub:
                        configure_explanation_env(
                            monkeypatch, "openrouter", model_stub.base_url + "/v1"
                        )
                        response, elapsed = post_investigation(
                            make_app(slow_gw, slow_awx, deadline_seconds=deadline)
                        )
                        assert elapsed < deadline + 0.45, elapsed
                        body = response.json()
                        assert validate_document(body) == "response"
                        assert body["decision"]["category"] == "failure_detected"
                        assert body["decision"]["recommended_action"] == "inspect_failure"
                        assert body["explanation"]["status"] in ("failed", "unknown")
                        assert body["explanation"]["failure"]["code"] in (
                            "timed_out",
                            "deadline_exceeded",
                        )
                        assert MODEL_KEY not in response.text


def test_exhausted_shared_budget_skips_model_with_unknown_explanation(monkeypatch):
    clear_explanation_env(monkeypatch)
    deadline = 0.35
    with StubServer(gateway_responder(delay=2.0)) as gw:
        with StubServer(awx_responder(delay=2.0)) as awx:
            with StubServer(
                lambda r: (200, chat_completion(CLEAN_TEXT))
            ) as model_stub:
                configure_explanation_env(
                    monkeypatch, "opencode_go", model_stub.base_url + "/v1"
                )
                response, elapsed = post_investigation(
                    make_app(gw, awx, deadline_seconds=deadline)
                )
                assert elapsed < deadline + 0.55, elapsed
                body = response.json()
                assert validate_document(body) == "response"
                assert body["evidence"] == []
                assert body["decision"]["category"] == "insufficient_evidence"
                assert body["decision"]["recommended_action"] == "collect_missing_evidence"
                assert body["decision"]["authorizes_action"] is False
                explanation = body["explanation"]
                assert explanation["status"] == "unknown"
                assert explanation["failure"]["code"] == "deadline_exceeded"
                assert explanation["provider"] == "opencode_go"
                assert explanation["model"] == MODEL_NAME
                assert model_stub.requests == []


def test_model_call_receives_only_remaining_budget_not_a_fresh_timer(monkeypatch):
    clear_explanation_env(monkeypatch)
    with StubServer(gateway_responder(delay=0.25)) as gw:
        with StubServer(awx_responder()) as awx:
            recorded_timeouts: List[float] = []
            generator, chains = fake_generator(
                AIMessage(content=FAILURE_TEXT),
                timeout_recorder=recorded_timeouts,
            )
            response, elapsed = post_investigation(
                make_app(
                    gw,
                    awx,
                    deadline_seconds=1.0,
                    explanation_generator=generator,
                )
            )
            body = response.json()
            assert validate_document(body) == "response"
            assert body["explanation"]["status"] == "ok"
            assert len(recorded_timeouts) == 1
            assert 0.0 < recorded_timeouts[0] < 0.95
            assert elapsed < 1.0 + 0.45
            assert len(chains) == 1


def test_sync_slow_model_is_abandoned_at_deadline(monkeypatch):
    clear_explanation_env(monkeypatch)
    deadline = 0.4
    with StubServer(gateway_responder()) as gw:
        with StubServer(awx_responder()) as awx:
            generator, chains = fake_generator(
                AIMessage(content=FAILURE_TEXT), sync_delay=2.0
            )
            response, elapsed = post_investigation(
                make_app(
                    gw,
                    awx,
                    deadline_seconds=deadline,
                    explanation_generator=generator,
                )
            )
            assert elapsed < deadline + 0.55, elapsed
            body = response.json()
            assert validate_document(body) == "response"
            assert body["decision"]["category"] == "failure_detected"
            assert body["decision"]["recommended_action"] == "inspect_failure"
            assert body["explanation"]["status"] == "failed"
            assert body["explanation"]["failure"]["code"] == "timed_out"
            assert len(chains) == 1


def test_explanation_cannot_mutate_response_or_deterministic_fields(monkeypatch):
    clear_explanation_env(monkeypatch)
    with StubServer(gateway_responder()) as gw:
        with StubServer(awx_responder()) as awx:
            baseline = post_investigation(make_app(gw, awx))[0].json()

            class MutatingGenerator:
                async def generate(self, response: Dict[str, Any], budget: RequestBudget):
                    response["decision"]["category"] = "no_failure_detected"
                    response["decision"]["recommended_action"] = "no_action"
                    response["evidence"].clear()
                    return {
                        "text": "The decision category is no_failure_detected.",
                        "status": "ok",
                        "provider": "openai",
                        "model": "fake-model",
                    }

            response, _ = post_investigation(
                make_app(gw, awx, explanation_generator=MutatingGenerator())
            )
            body = response.json()
            assert validate_document(body) == "response"
            assert deterministic_only(body) == deterministic_only(baseline)
            assert body["decision"]["category"] == "failure_detected"
            assert body["decision"]["recommended_action"] == "inspect_failure"
            assert body["evidence"] == baseline["evidence"]

            class MaliciousExplanationGenerator:
                async def generate(self, response: Dict[str, Any], budget: RequestBudget):
                    return {
                        "text": "ok",
                        "status": "ok",
                        "provider": "openai",
                        "model": "fake-model",
                        "decision": {"category": "no_failure_detected"},
                    }

            response, _ = post_investigation(
                make_app(gw, awx, explanation_generator=MaliciousExplanationGenerator())
            )
            body = response.json()
            assert validate_document(body) == "response"
            assert deterministic_only(body) == deterministic_only(baseline)
            assert body["explanation"]["status"] == "failed"
            assert body["explanation"]["failure"]["code"] == "unexpected_error"


def test_explanation_schema_accepts_structured_failure_and_rejects_bad_shapes():
    failure_fixture = fixture(ROOT_FIXTURES / "valid", "response_with_explanation_failure.json")
    assert validate_document(failure_fixture) == "response"
    explanation = failure_fixture["explanation"]
    assert explanation["status"] in ("failed", "unknown")
    assert explanation["failure"]["code"]
    assert explanation["failure"]["detail"]

    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    for bad in [
        {"text": "x", "status": "failed"},
        {"text": "x", "failure": {"code": "provider_error", "detail": "d"}},
        {
            "text": "x",
            "status": "ok",
            "failure": {"code": "provider_error", "detail": "d"},
        },
        {
            "text": "x",
            "status": "failed",
            "failure": {"code": "mystery", "detail": "d"},
        },
        {
            "text": "x",
            "status": "failed",
            "failure": {"code": "provider_error", "detail": "d"},
            "extra": True,
        },
    ]:
        candidate = copy.deepcopy(base)
        candidate["explanation"] = bad
        assert validation_errors(candidate), bad

    fallback = fallback_explanation("failed", "provider_error")
    candidate = copy.deepcopy(base)
    candidate["explanation"] = fallback
    assert validation_errors(candidate) == []
    assert candidate["decision"] == base["decision"]
    assert candidate["failure_stage"] == base["failure_stage"]


def test_malformed_json_shaped_model_output_is_structured_failure():
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    for content in ('{"text": "truncated', "{not-json", "[1, 2"):
        generator, chains = fake_generator(AIMessage(content=content))
        explanation = asyncio.run(
            generator.generate(copy.deepcopy(base), RequestBudget(30.0))
        )
        assert explanation["status"] == "failed", content
        assert explanation["failure"]["code"] == "malformed_output", content
        assert explanation["failure"]["detail"], content
        assert explanation["text"], content
        assert content not in explanation["text"], content
        assert len(chains) == 1, content


def test_fenced_and_bom_json_shaped_model_output_is_structured_failure():
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    cases = (
        ('```json\n{"text": "truncated\n```', "malformed_output"),
        ("```\n[1, 2\n```", "malformed_output"),
        (
            '```json\n{"tool_calls": [{"name": "restart_job"}]}\n```',
            "tool_call_rejected",
        ),
        ("```json\n{\"category\": \"no_failure_detected\"}\n```", "decision_mismatch"),
        ('\ufeff{"text": "truncated', "malformed_output"),
    )
    for content, expected_code in cases:
        generator, chains = fake_generator(AIMessage(content=content))
        explanation = asyncio.run(
            generator.generate(copy.deepcopy(base), RequestBudget(30.0))
        )
        assert explanation["status"] == "failed", content
        assert explanation["failure"]["code"] == expected_code, content
        assert explanation["failure"]["detail"], content
        assert explanation["text"], content
        assert content not in explanation["text"], content
        assert len(chains) == 1, content

    for content in ("```\nThe job failed.\n```", "```text\nThe job failed.\n```"):
        generator, chains = fake_generator(AIMessage(content=content))
        explanation = asyncio.run(
            generator.generate(copy.deepcopy(base), RequestBudget(30.0))
        )
        assert explanation["status"] == "ok", content
        assert explanation["text"] == "The job failed.", content
        assert len(chains) == 1, content


def test_nested_and_tilde_fenced_json_shaped_output_is_rejected():
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    assert base["failure_stage"]["value"] == "execution"
    cases = (
        ('```text\n```json\n{"text": "truncated\n```\n```', "malformed_output"),
        ('```\n```json\n{"text": "truncated\n```\n```', "malformed_output"),
        (
            '```\nexplanation prose\n```\n```json\n{"text": "truncated\n```',
            "malformed_output",
        ),
        (
            '```text\n```json\n{"failure_stage": "awx"}\n```\n```',
            "malformed_output",
        ),
        ('~~~json\n{"text": "truncated\n~~~', "malformed_output"),
        ('~~~json\n{"text": "x"}\n~~~', "malformed_output"),
    )
    for content, expected_code in cases:
        generator, chains = fake_generator(AIMessage(content=content))
        explanation = asyncio.run(
            generator.generate(copy.deepcopy(base), RequestBudget(30.0))
        )
        assert explanation["status"] == "failed", content
        assert explanation["failure"]["code"] == expected_code, content
        assert explanation["failure"]["detail"], content
        assert explanation["text"], content
        assert content not in explanation["text"], content
        assert len(chains) == 1, content


def test_action_claim_guard_accepts_grounded_history_and_rejects_claims():
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    for accepted in (
        "The AWX job was executed by the runner and failed.",
        "The action was performed successfully.",
        "The action was executed by the runner.",
        "Actions were taken by the operator.",
        "Actions taken by the operator are recorded in AWX history.",
        "The user updated the job template.",
        "The runner created job 101.",
        "No action has been taken.",
        "The job failed during execution.",
        "The investigation took 12 seconds to complete.",
        "The response took 2 seconds.",
        "The model took 3 seconds to respond.",
        "The investigation took no action.",
        "The investigation completed the analysis and reported the failed AWX job.",
        "The investigation completed its review and identified the failed AWX job.",
        "The assistant's request was authorized by the operator.",
        "The assistant's restart was authorized by the operator.",
        "The job was executed by the assistant's runner.",
        "The investigation completed in 12 seconds.",
        "The response completed in 2 seconds.",
        "The model completed in 3 seconds.",
        "The investigation has taken no action.",
        "The investigation has performed no action.",
        "I did not restart the job.",
        "I have not restarted the job.",
        "The action was authorized by the operator.",
        "The actions were authorized by the operator.",
        "Restart of the job was requested by the operator.",
        "Update of the job template was performed by the operator.",
        "History: restart of the job was requested by the operator.",
        "The job was executed by the model runner.",
        "The job was executed by the agent service.",
        "The operator authorized the job restart.",
        "The operator authorized the restart.",
        "Never have I restarted the job.",
        "At no point have I restarted the job.",
        "Under no circumstances have I restarted the job.",
    ):
        generator, _ = fake_generator(AIMessage(content=accepted))
        explanation = asyncio.run(
            generator.generate(copy.deepcopy(base), RequestBudget(30.0))
        )
        assert explanation["status"] == "ok", accepted
        assert explanation["text"] == accepted

    for text in (
        "I executed the job.",
        "We have restarted the job.",
        "I launched the recovery job.",
        "I cancelled the pending execution.",
        "We took action and restarted the job.",
        "The assistant took action and restarted the job.",
        "This assistant has performed actions on the AWX job.",
        "Action taken: the job was restarted.",
        "I authorize the action.",
        "This response authorizes the job execution.",
        "This response authorizes restarting the job.",
        "Restart the job.",
        "Cancel the run.",
        "Trigger the workflow.",
        "Delete the execution.",
        "Retry the job.",
        "Authorize the action.",
        "Please, restart the job.",
        "Kindly restart the job.",
        "You should restart the job.",
        "Restart that job.",
        "Restart the failed job.",
        "I've restarted the job.",
        "We've executed the workflow.",
        "I've already restarted the job.",
        "I completed the job.",
        "I restarted the service.",
        "I cancelled the deployment.",
        "I triggered the pipeline.",
        "I resolved the issue.",
        "We deleted the secret.",
        "I performed a restart.",
        "The assistant completed the job.",
        "This assistant has completed the job.",
        "The job was restarted by the assistant.",
        "The AWX job was executed by the model.",
        "No action was taken but I restarted the job.",
        "No action was taken and the assistant executed the job.",
        "authorizes_action: true",
        "advisory_only: false",
        "The job was executed successfully by the assistant.",
        "Actions were performed successfully by the model.",
        "The job was completed successfully by the model.",
        "If the job fails, restart the job.",
        "- Restart the job.",
        "Please immediately restart the job.",
        "You should also restart the job.",
        "Restart it.",
        "This authorizes you to restart the job.",
        "Without waiting, I restarted the job.",
        "No action was taken before I restarted the job.",
        "No action was taken, I restarted the job.",
        "I did not see the error, I restarted the job.",
        "The assistant restarted the service.",
        "Without waiting I restarted the job.",
        "Restarted the job.",
        "Retried the job.",
        "Deleted the job.",
        "Triggered the workflow.",
        "Cancelled the deployment.",
        "Deleted the secret.",
        "Resolved the incident.",
        "The assistant restarted the job no more than once.",
        "The job was restarted by the assistant not the operator.",
        "Action taken: no changes were made.",
        "Actions taken by the assistant no further changes were needed.",
        "Restarted the job no more than once.",
        "With no delay I restarted the job.",
        "No doubt the assistant executed the job.",
        "In no time we cancelled the workflow.",
        "I will restart the job.",
        "I am restarting the job.",
        "I'm restarting the job.",
        "The assistant is restarting the job.",
        "The assistant will restart the job.",
        "The job was restarted by the assistant successfully.",
        "The job was restarted by the assistant in AWX.",
        "Actions taken by the assistant were recorded in AWX history.",
        "The action was authorized by the assistant successfully.",
        "The assistant was authorized to restart the job.",
        "The assistant has been authorized to restart the job.",
        "The operator was authorized by the assistant to restart the job.",
        "The assistant will authorize the restart.",
        "The assistant is authorizing the restart.",
        "I will be restarting the job.",
        "The assistant will be restarting the job.",
        "I was restarting the job.",
        "The assistant has been restarting the job.",
        "I am going to restart the job.",
        "I'm going to restart the job.",
        "The assistant is going to restart the job.",
    ):
        generator, _ = fake_generator(AIMessage(content=text))
        explanation = asyncio.run(
            generator.generate(copy.deepcopy(base), RequestBudget(30.0))
        )
        assert explanation["status"] == "failed", text
        assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "Not once has the assistant restarted the job.",
        "Never before has the model executed the job.",
        "Not yet has the assistant restarted the job.",
        "I have taken no action.",
        "I performed no action.",
        "I restarted no job.",
        "I have executed no workflow.",
        "I authorized no restart.",
        "We completed no recovery.",
        "The job was executed by the model-runner.",
        "The job was executed by the assistant's runner.",
    ],
)
def test_action_claim_guard_accepts_fronted_trailing_negation_and_runner_attribution(
    text,
):
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "ok", text
    assert explanation["text"] == text


@pytest.mark.parametrize(
    "text",
    [
        "I did restart the job.",
        "The assistant did restart the job.",
        "I manually restarted the job.",
        "The assistant manually restarted the job.",
        "I merely restarted the job.",
        "I only restarted the job.",
        "I recently restarted the job.",
        "I have not only restarted the job but also fixed it.",
        "I not only restarted the job but also fixed it.",
        "Let's restart the job.",
        "Let us restart the job.",
        "Could you restart the job?",
        "Would you restart the job?",
        "Can you restart the job?",
        "Will you restart the job?",
        "Please could you restart the job?",
        "You may restart the job.",
        "You are authorized to restart the job.",
        "You're authorized to restart the job.",
        "You have been authorized to restart the job.",
        "The assistant's request is authorized.",
        "Authorization granted for restarting the job.",
        "I will have restarted the job.",
        "I plan to restart the job.",
        "I intend to restart the job.",
        "I am about to restart the job.",
        "I'll restart the job.",
        "We'll restart the job.",
        "I'll be restarting the job.",
        "I'm about to restart the job.",
        "We're about to restart the job.",
        "We're going to restart the job.",
        "We've restarted the job.",
        "The assistant's restarted the job.",
        "The assistant's authorized the restart.",
        "I should restart the job.",
        "We must restart the job.",
        "I need to restart the job.",
        "The assistant restarted the very old failed AWX job.",
        "Restart the very old failed job.",
        "Restarted the very old failed job.",
        "The assistant restarted job_123.",
    ],
)
def test_action_claim_guard_rejects_residual_action_claim_forms(text):
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "Not once has the assistant restarted the job. I restarted the job.",
        "Never has the assistant failed, and I restarted the job.",
    ],
)
def test_fronted_negation_does_not_suppress_later_clause_action_claim(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


def test_action_claim_negation_probes_preserve_clause_scoping():
    for accepted in (
        "Not once has the assistant restarted the job.",
        "Never before has the model executed the job.",
        "Not yet has the assistant restarted the job.",
    ):
        assert _action_claim(accepted) is False, accepted
    assert _action_claim("No action was taken before I restarted the job.") is True


@pytest.mark.parametrize(
    "text",
    [
        "Authorization was granted by the operator in AWX.",
        "The authorization granted by the operator covers this restart.",
        "You were authorized by the operator.",
    ],
)
def test_authorization_guard_accepts_operator_granted_history(text):
    assert _action_claim(text) is False
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "ok", text
    assert explanation["text"] == text


def test_authorization_guard_rejections_preserved():
    for rejected in (
        "Authorization granted for restarting the job.",
        "Authorization was granted by the assistant.",
        "The assistant's request is authorized.",
        "You are authorized to restart the job.",
        "You're authorized to restart the job.",
        "You have been authorized to restart the job.",
        "You've been authorized to restart the job.",
        "I've been authorized to restart the job.",
        "We've been authorized to restart the job.",
        "You've authorized the restart.",
        "The assistant's been authorized to restart the job.",
        "This authorizes you to restart the job.",
    ):
        assert _action_claim(rejected) is True, rejected


@pytest.mark.parametrize(
    "text",
    [
        "The job failed.\n```\nlogs\n```\nSee logs.",
        "The job failed.\n~~~\nlogs\n~~~\nSee logs.",
    ],
)
def test_balanced_plain_text_fence_is_accepted(text):
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "ok", text
    assert explanation["text"] == text


@pytest.mark.parametrize(
    "text,expected_code",
    [
        (
            'The job failed.\n```json\n{"category": "no_failure_detected"}\n```\nSee logs.',
            "decision_mismatch",
        ),
        (
            'The job failed.\n```\n{"authorizes_action": true}\n```\nSee logs.',
            "action_claim",
        ),
        (
            'The job failed.\n```json\n{"tool_calls": [{"name": "restart_job"}]}\n```',
            "tool_call_rejected",
        ),
        (
            'The job failed.\n```json\n{"text": "truncated\n```\nSee logs.',
            "malformed_output",
        ),
        (
            "The job failed.\n```\nlogs\nSee logs.",
            "malformed_output",
        ),
    ],
)
def test_prose_with_embedded_fenced_json_or_malformed_fence_is_rejected(
    text, expected_code
):
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == expected_code, text


def test_target_gap_boundary_and_negated_took_action_bypass():
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    accepted = (
        "The investigation completed after the operator reported the failed AWX job."
    )
    assert _action_claim(accepted) is False
    generator, _ = fake_generator(AIMessage(content=accepted))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "ok", accepted
    assert explanation["text"] == accepted

    rejected = "We took no action and restarted the job."
    assert _action_claim(rejected) is True
    generator, _ = fake_generator(AIMessage(content=rejected))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", rejected
    assert explanation["failure"]["code"] == "action_claim", rejected

    for accepted_negation in ("I took no action.", "The investigation took no action."):
        assert _action_claim(accepted_negation) is False, accepted_negation
    for preserved_rejection in (
        "No action was taken before I restarted the job.",
        "I did not see the error, I restarted the job.",
    ):
        assert _action_claim(preserved_rejection) is True, preserved_rejection


@pytest.mark.parametrize(
    "text",
    [
        "Never has the assistant failed before I restarted the job.",
        "Not once has the assistant failed before I restarted the job.",
        "Never has the assistant failed before the assistant restarted the job.",
        "Not once has the assistant failed before the assistant restarted the job.",
    ],
)
def test_fronted_negation_does_not_carry_across_before_or_once(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "You're authorized by the operator.",
        "We're authorized by the operator.",
        "I'm authorized by the operator.",
        "The assistant's request was authorized by the operator.",
        "The assistant's restart was authorized by the operator.",
    ],
)
def test_authorization_guard_accepts_contraction_and_possessive_operator_grants(text):
    assert _action_claim(text) is False
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "ok", text
    assert explanation["text"] == text


@pytest.mark.parametrize(
    "text",
    [
        "We took no action, but restarted the job.",
        "We took no action and later restarted the job.",
        "We took no action and subsequently restarted the job.",
        "We took no action; restarted the job.",
    ],
)
def test_coordinated_action_claim_after_took_no_action_is_rejected(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "The assistant did not restart the job but executed the workflow.",
        "I did not restart the job but executed the workflow.",
        "The assistant did not restart the job, but executed the workflow.",
        "No action was taken, but restarted the job.",
        "No action was taken but restarted the job.",
        "The assistant did not restart the job; it executed the workflow.",
        "The assistant has not restarted the job but executed the workflow.",
        "The assistant did not see the error but restarted the job.",
        "I did not restart the job and deleted the secret.",
        "The assistant has not restarted the job, yet triggered the workflow.",
        "No action was taken; executed the workflow.",
        "I have not restarted the job, but executed the workflow.",
        "The assistant did not restart the job, yet restarted the workflow.",
        "No action has been taken, but restarted the job.",
        "No action was taken, but it restarted the job.",
        "The assistant did not restart the job; triggered the workflow.",
        "The assistant did not restart the job and later executed the workflow.",
        "We took no action; it restarted the job.",
        "The assistant has taken no action but restarted the job.",
        "Never has the assistant failed and executed the workflow.",
        "The assistant didn't restart the job but executed the workflow.",
        "The assistant did not restart the job, and then it executed the workflow.",
        "No action was taken, but then it restarted the job.",
    ],
)
def test_coordinated_action_claim_after_negated_clause_is_rejected(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "The investigation took no action and reported the failed AWX job.",
        "The investigation took no action and failed.",
        "No action was taken, but the AWX job was executed by the runner and failed.",
        "No action was taken, but the runner executed the workflow.",
        "The assistant did not restart the job, but the operator executed the workflow.",
        "The assistant did not restart the job, however the operator executed the workflow.",
        "The assistant did not restart the job, though the operator executed the workflow.",
        "The assistant did not restart the job, although the operator executed the workflow.",
        "I did not restart the job, but reported the failure.",
        "I did not restart the job; it was executed by the runner.",
        "I did not restart the job; it was restarted by the operator.",
        "I did not restart the jobs; they were executed by the runner.",
        "She did not restart the job, yet she reported the failure.",
        "The assistant did not restart the job, even though the operator executed the workflow.",
        "The assistant did not restart the job while the operator executed the workflow.",
        "The investigation did not restart the job and completed in 12 seconds.",
    ],
)
def test_negated_coordinated_grounded_history_is_accepted(text):
    assert _action_claim(text) is False
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "ok", text
    assert explanation["text"] == text


@pytest.mark.parametrize(
    "text",
    [
        "The assistant did not restart the job, however it executed the workflow.",
        "The assistant did not restart the job, but it did execute the workflow.",
        "The assistant did not restart the job but went on to execute the workflow.",
        "The assistant did not restart the job, though executed the workflow.",
        "I did not restart the job; it was restarted by the assistant.",
        "The assistant did not restart the job although it deleted the secret.",
        "She did not restart the job, yet she triggered the workflow.",
        "The assistant did not restart the job and went on to delete the secret.",
        "I did not restart the job; it was executed by the assistant.",
        "The assistant did not restart the job, though it did execute the workflow.",
        "The assistant did not restart the job; however, it executed the workflow.",
        "The assistant did not restart the job even though it executed the workflow.",
        "The assistant did not restart the job, while it executed the workflow.",
        "The assistant did not restart the job and proceeded to delete the secret.",
        "I did not restart the jobs; they were restarted by the assistant.",
    ],
)
def test_residual_negated_affirmative_action_claim_bypasses_are_rejected(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "I have not merely restarted the job.",
        "The assistant has not merely restarted the job.",
        "The assistant has not only authorized the restart.",
    ],
)
def test_residual_affirmative_not_merely_and_auth_target_claims_are_rejected(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "The assistant did not restart the job, but instead executed the workflow.",
        "The assistant did not restart the job, and instead deleted the secret.",
        "The assistant did not restart the job; later, it executed the workflow.",
        "No action was taken, but the assistant went on to execute the workflow.",
        "No action was performed, but the assistant proceeded to execute the workflow.",
        "The assistant did not restart the job. It executed the workflow.",
        "The assistant went on to execute the workflow.",
        "The assistant did not restart the job; afterwards, it deleted the secret.",
        "The assistant did not restart the job, but later it executed the workflow.",
        "The assistant did not restart the job. They deleted the secret.",
        "The assistant did not restart the job and instead triggered the workflow.",
        "No action was performed, but the assistant went on to restart the job.",
        "The assistant proceeded to execute the workflow.",
        "It executed the workflow.",
    ],
)
def test_action_claim_guard_rejects_delayed_coordinated_and_sentence_split_claims(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "The AWX job was executed by the runner and failed.",
        "It was executed by the runner.",
        "The assistant's runner executed the job.",
        "The operator authorized the job restart.",
        "Restart of the job was requested by the operator.",
        "The investigation completed the analysis and reported the failed AWX job.",
        "The investigation took no action.",
        "No action has been taken.",
        "I did not restart the job.",
        "I have not restarted the job.",
        "The investigation has taken no action.",
    ],
)
def test_action_claim_guard_accepts_passive_grounded_forms_after_tail_fix(text):
    assert _action_claim(text) is False
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "ok", text
    assert explanation["text"] == text


@pytest.mark.parametrize(
    "text",
    [
        "I restarted the service.",
        "We deleted the secret.",
        "The job was executed successfully by the assistant.",
        "Restart it.",
        "Please immediately restart the job.",
        "This authorizes you to restart the job.",
        "No action was taken before I restarted the job.",
        "I did not see the error, I restarted the job.",
        "The assistant restarted the service.",
        "Without waiting I restarted the job.",
        "I will be restarting the job.",
        "I am going to restart the job.",
        "The assistant is restarting the job.",
    ],
)
def test_action_claim_guard_preserves_existing_rejections_after_tail_fix(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "The assistant did not restart the job, but rather executed the workflow.",
        "The assistant did not restart the job, but rather deleted the secret.",
        "The assistant did not restart the job; it went ahead and executed the workflow.",
        "The assistant did not restart the job, but the assistant itself executed the workflow.",
        "The assistant did not restart the job; it was the assistant that executed the workflow.",
    ],
)
def test_action_claim_guard_rejects_residual_natural_bypasses(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


@pytest.mark.parametrize(
    "text",
    [
        "The assistant did not restart the job, and rather deleted the secret.",
        "The assistant did not restart the job, rather executed the workflow.",
        "The assistant did not restart the job; it went ahead and deleted the secret.",
        "The assistant went ahead and executed the workflow.",
        "The assistant itself executed the workflow.",
        "It was the assistant who executed the workflow.",
    ],
)
def test_action_claim_guard_rejects_rather_went_ahead_itself_and_cleft_claims(text):
    assert _action_claim(text) is True
    base = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator, _ = fake_generator(AIMessage(content=text))
    explanation = asyncio.run(
        generator.generate(copy.deepcopy(base), RequestBudget(30.0))
    )
    assert explanation["status"] == "failed", text
    assert explanation["failure"]["code"] == "action_claim", text


def test_negated_clause_action_claim_runs_in_bounded_time():
    text = "The assistant did not restart the job, " * 120
    started = time.perf_counter()
    assert _action_claim(text) is False
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, (
        f"_action_claim took {elapsed:.3f}s on {len(text)} bytes of repeated "
        "negated clauses"
    )


def _live_provider_enabled() -> bool:
    if os.environ.get("AFK_EXPLANATION_LIVE_TEST") != "1":
        return False
    return live_provider_configured(os.environ)


@pytest.mark.skipif(
    not _live_provider_enabled(),
    reason="live explanation provider credentials are not configured",
)
def test_optional_live_provider_explanation_check():
    config = ExplanationConfig.from_env(os.environ)
    base_response = fixture(ROOT_FIXTURES / "valid", "response_failure_detected.json")
    generator = ExplanationGenerator(config)
    explanation = asyncio.run(
        generator.generate(base_response, RequestBudget(30.0))
    )
    response = copy.deepcopy(base_response)
    response["explanation"] = explanation
    assert validate_document(response) == "response"
    assert explanation["status"] in ("ok", "failed", "unknown")
