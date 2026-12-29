from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from afk_investigator.api import create_app
from afk_investigator.awx import AwxConfig, AwxFetchResult
from afk_investigator.budget import RequestBudget
from afk_investigator.diagnostics import (
    build_diagnostic_event,
    emit_provider_diagnostic,
    extract_http_status,
)
from afk_investigator.explanations import ExplanationConfig, ExplanationGenerator
from afk_investigator.gateway import GatewayConfig, GatewayFetchResult
from afk_investigator.graph import GraphInvestigator, LangChainInvestigationModel
from afk_investigator.validate import validate_document

RUN_ID = "run-diag-prompt-canary-9f3a"
PROMPT_CANARY = RUN_ID
MODEL_NAME = "test-model"
MODEL_KEY = "test-model-key-not-live-credential"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"
RAW_ERROR_CANARY = "raw-upstream-provider-body-canary"
BEARER_CANARY = "Bearer raw-bearer-token-canary"
ENV_CANARY = "env-dump-canary-secret"
DIAGNOSTIC_LOGGER = "afk_investigator.diagnostics"

FAILURE_TEXT = (
    "The deterministic decision is failure_detected with recommended action "
    "inspect_failure. No action has been taken."
)
SUMMARY_OK_CONTENT = json.dumps(
    {
        "findings": [
            {"text": "The AWX job failed.", "evidence_ids": ["ev-awx-job-101"]}
        ],
        "hypotheses": [
            {"text": "An upstream error may be involved.", "confirmed": False}
        ],
        "next_checks": [{"text": "Inspect the AWX job output."}],
    }
)

ROOT_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
BASE_RESPONSE = json.loads(
    (ROOT_FIXTURES / "valid" / "response_failure_detected.json").read_text(
        encoding="utf-8"
    )
)


@pytest.fixture(autouse=True)
def _environment_canary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AFK_DIAGNOSTICS_TEST_ENV_SECRET", ENV_CANARY)


@pytest.fixture(autouse=True)
def _capture_diagnostics_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)


def explanation_response() -> Dict[str, Any]:
    response = copy.deepcopy(BASE_RESPONSE)
    response["afk_run_id"] = RUN_ID
    return response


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


class _StubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ModelStubServer:
    """Local offline OpenAI-compatible endpoint for provider diagnostics tests."""

    def __init__(self, responder: Any) -> None:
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

            do_POST = _handle

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = _StubHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="provider-diagnostics-stub",
            daemon=True,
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


def success_responder(content: str) -> Any:
    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        body = json.loads(record["body"].decode("utf-8"))
        return 200, chat_completion(content, body.get("model", MODEL_NAME))

    return respond


def dual_success_responder(record: Dict[str, Any]) -> Tuple[Any, ...]:
    body = json.loads(record["body"].decode("utf-8"))
    text = "\n".join(
        str(message.get("content", ""))
        for message in body.get("messages", [])
        if isinstance(message, dict)
    )
    content = (
        FAILURE_TEXT if "deterministic investigation result" in text else SUMMARY_OK_CONTENT
    )
    return 200, chat_completion(content, body.get("model", MODEL_NAME))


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
        "observed_at": "2026-12-18T03:37:00Z",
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

    def fetch_run(self, afk_run_id: str) -> GatewayFetchResult:
        del afk_run_id
        self.calls += 1
        return GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=[make_evidence("ev-gw-run", "gateway", "run_status", "succeeded")],
        )


class FakeAwx:
    def __init__(self) -> None:
        self.config = AwxConfig(
            base_url="https://awx.example.invalid", token=AWX_TOKEN
        )
        self.calls = 0

    def fetch_run(self, afk_run_id: str) -> AwxFetchResult:
        del afk_run_id
        self.calls += 1
        return AwxFetchResult(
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


class FakeChain:
    def __init__(
        self, result: Any = None, *, exc: Optional[BaseException] = None
    ) -> None:
        self.result = result
        self.exc = exc
        self.calls = 0

    async def ainvoke(self, inputs: Dict[str, Any]) -> Any:
        del inputs
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result


class ScriptedModel:
    def __init__(self, outcomes: List[Any], *, provider: Optional[str] = None) -> None:
        self.outcomes = list(outcomes)
        self.provider = provider
        self.calls = 0

    async def ainvoke(self, payload: Dict[str, Any]) -> Any:
        del payload
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def fake_generator(
    chain: FakeChain,
    *,
    provider: Optional[str] = "openai",
    model: Optional[str] = MODEL_NAME,
    base_url: Optional[str] = "http://127.0.0.1:9/v1",
    api_key: Optional[str] = MODEL_KEY,
) -> Tuple[ExplanationGenerator, List[Any]]:
    config = ExplanationConfig(
        provider=provider, model=model, base_url=base_url, api_key=api_key
    )
    factory_calls: List[Any] = []

    def factory(resolved: ExplanationConfig, timeout_seconds: float) -> Any:
        factory_calls.append((resolved, timeout_seconds))
        return chain

    return ExplanationGenerator(config, chain_factory=factory), factory_calls


def diagnostic_events(caplog: pytest.LogCaptureFixture) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for record in caplog.records:
        if record.name != DIAGNOSTIC_LOGGER:
            continue
        try:
            parsed = json.loads(record.getMessage())
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict) and parsed.get("event") == "provider_diagnostic":
            events.append(parsed)
    return events


def only_event(caplog: pytest.LogCaptureFixture) -> Dict[str, Any]:
    events = diagnostic_events(caplog)
    assert len(events) == 1, events
    return events[0]


def assert_redacted(text: str, *extra: str) -> None:
    forbidden = [
        MODEL_KEY,
        GATEWAY_TOKEN,
        AWX_TOKEN,
        RAW_ERROR_CANARY,
        BEARER_CANARY,
        ENV_CANARY,
        PROMPT_CANARY,
    ]
    forbidden.extend(value for value in extra if value)
    for value in forbidden:
        assert value not in text


def assert_correlation_id(event: Dict[str, Any]) -> str:
    correlation_id = event["correlation_id"]
    assert isinstance(correlation_id, str)
    assert re.fullmatch(r"[0-9a-f]{32}", correlation_id)
    assert correlation_id != MODEL_KEY
    return correlation_id


def run_summary(model: Any) -> Any:
    investigator = GraphInvestigator(
        FakeGateway(), FakeAwx(), model, graph_deadline_seconds=10.0
    )
    return asyncio.run(investigator.investigate(RUN_ID, RequestBudget(30.0)))


def test_diagnostic_event_validation_reasons_and_structured_output_are_sanitized():
    reasons = [
        "findings[0].evidence_ids:unknown_evidence",
        "findings[0].evidence_ids:unknown_evidence",
        RAW_ERROR_CANARY,
        "hypotheses[1].confirmed:must_be_false",
        "output:invalid_json",
        "findings:too_many_items",
        "next_checks[0].text:too_long",
        "findings[1].text:secret_echo",
        "findings[0].text:unknown evidence",
        "x" * 200,
        123,
    ]
    event = build_diagnostic_event(
        correlation_id="d" * 32,
        operation="summary",
        provider="openrouter",
        outcome="failed",
        failure_category="malformed_output",
        validation_reasons=reasons,
        structured_output="json_schema",
        structured_output_reason=None,
    )
    assert event is not None
    assert event["validation_reasons"] == [
        "findings[0].evidence_ids:unknown_evidence",
        "hypotheses[1].confirmed:must_be_false",
        "output:invalid_json",
        "findings:too_many_items",
        "next_checks[0].text:too_long",
    ]
    assert event["structured_output"] == "json_schema"
    assert event["structured_output_reason"] is None
    assert_redacted(json.dumps(event))
    assert RAW_ERROR_CANARY not in json.dumps(event)

    only_unsafe_reasons = build_diagnostic_event(
        correlation_id="e" * 32,
        operation="summary",
        provider="openrouter",
        outcome="failed",
        failure_category="ungrounded_output",
        validation_reasons=[
            RAW_ERROR_CANARY,
            "findings[0].text:" + ("y" * 200),
            "findings[0].text:",
            ":missing_field",
            "findings[0].text:UPPER",
            None,
        ],
        structured_output=MODEL_KEY,
        structured_output_reason=MODEL_KEY,
    )
    assert only_unsafe_reasons is not None
    assert only_unsafe_reasons["validation_reasons"] is None
    assert only_unsafe_reasons["structured_output"] is None
    assert only_unsafe_reasons["structured_output_reason"] is None
    assert_redacted(json.dumps(only_unsafe_reasons))

    for kwargs in (
        {
            "operation": "explanation",
            "outcome": "failed",
            "failure_category": "malformed_output",
            "validation_reasons": ["output:invalid_json"],
            "structured_output": "json_schema",
            "structured_output_reason": "tools_bound",
        },
        {
            "operation": "summary",
            "outcome": "success",
            "validation_reasons": ["output:invalid_json"],
            "structured_output": "json_schema",
            "structured_output_reason": "tools_bound",
        },
        {
            "operation": "summary",
            "outcome": "failed",
            "failure_category": "tool_call_rejected",
            "validation_reasons": ["output:invalid_json"],
            "structured_output": "json_object",
            "structured_output_reason": "json_schema_model_unsupported",
        },
    ):
        scoped = build_diagnostic_event(
            correlation_id="f" * 32,
            provider="openrouter",
            **kwargs,
        )
        assert scoped is not None
        assert scoped["validation_reasons"] is None
        if kwargs["operation"] == "explanation":
            assert scoped["structured_output"] is None
            assert scoped["structured_output_reason"] is None
        else:
            assert scoped["structured_output"] in ("json_schema", "json_object")
        assert_redacted(json.dumps(scoped))


def test_summary_malformed_field_reason_logged_without_payload_leak(
    caplog: pytest.LogCaptureFixture,
) -> None:
    content = '{"findings": [{"text": "' + RAW_ERROR_CANARY + '", "evidence_ids": []'

    def respond(record: Dict[str, Any]) -> Any:
        del record
        return 200, chat_completion(content)

    with ModelStubServer(respond) as stub:
        caplog.clear()
        model = LangChainInvestigationModel(
            ExplanationConfig(
                provider="openrouter",
                model="google/gemini-2.5-flash-lite",
                base_url=stub.base_url + "/v1",
                api_key=MODEL_KEY,
            )
        )
        result = run_summary(model)

    assert result.failure_code == "malformed_output"
    assert result.summary["status"] == "unavailable"
    assert result.summary["failure"]["code"] == "malformed_output"
    event = only_event(caplog)
    assert event["operation"] == "summary"
    assert event["provider"] == "openrouter"
    assert event["outcome"] == "failed"
    assert event["failure_category"] == "malformed_output"
    assert event["validation_reasons"] == ["output:invalid_json"]
    assert event["structured_output"] == "prompt_only"
    assert event["structured_output_reason"] == "tools_bound"
    assert_redacted(caplog.text)
    assert_redacted(json.dumps(event))
    assert RAW_ERROR_CANARY not in caplog.text
    assert RAW_ERROR_CANARY not in json.dumps(event)


def test_diagnostic_event_sanitizer_is_allowlisted_and_bounded() -> None:
    event = build_diagnostic_event(
        correlation_id="x" * 500 + MODEL_KEY,
        operation="explanation",
        provider="OpenCode-Go",
        outcome="failed",
        failure_category=RAW_ERROR_CANARY,
        http_status=429,
        rejection_reason="malformed",
        tool_name="opencode_runner",
        tool_call_count=2,
    )
    assert event is not None
    assert set(event) == {
        "event",
        "correlation_id",
        "operation",
        "provider",
        "outcome",
        "failure_category",
        "http_status",
        "rejection_reason",
        "tool_name",
        "tool_call_count",
        "validation_reasons",
        "structured_output",
        "structured_output_reason",
    }
    assert event["event"] == "provider_diagnostic"
    assert event["operation"] == "explanation"
    assert event["provider"] == "opencode_go"
    assert event["outcome"] == "failed"
    assert event["failure_category"] == "unexpected_error"
    assert event["http_status"] == 429
    assert event["rejection_reason"] is None
    assert event["tool_name"] is None
    assert event["tool_call_count"] is None
    assert event["validation_reasons"] is None
    assert event["structured_output"] is None
    assert event["structured_output_reason"] is None
    assert_correlation_id(event)
    assert_redacted(json.dumps(event))

    rejected = build_diagnostic_event(
        correlation_id="a" * 32,
        operation="summary",
        provider="openrouter",
        outcome="failed",
        failure_category="tool_call_rejected",
        rejection_reason="invalid_arguments",
        tool_name="opencode_runner",
        tool_call_count=1,
    )
    assert rejected is not None
    assert rejected["failure_category"] == "tool_call_rejected"
    assert rejected["rejection_reason"] == "invalid_arguments"
    assert rejected["tool_name"] == "opencode_runner"
    assert rejected["tool_call_count"] == 1
    assert_redacted(json.dumps(rejected))

    unsafe = build_diagnostic_event(
        correlation_id=MODEL_KEY,
        operation="summary",
        provider=MODEL_KEY,
        outcome="failed",
        failure_category=RAW_ERROR_CANARY,
        http_status="429 " + MODEL_KEY,
    )
    assert unsafe is not None
    assert unsafe["provider"] is None
    assert unsafe["failure_category"] == "unexpected_error"
    assert unsafe["http_status"] is None
    assert unsafe["rejection_reason"] is None
    assert unsafe["tool_name"] is None
    assert unsafe["tool_call_count"] is None
    assert_correlation_id(unsafe)
    assert_redacted(json.dumps(unsafe))

    for bad_tool_name in (
        MODEL_KEY,
        "fetch_awx_jobs",
        "opencode_runner\n" + MODEL_KEY,
    ):
        unsafe_rejected = build_diagnostic_event(
            correlation_id="b" * 32,
            operation="summary",
            provider="openai",
            outcome="failed",
            failure_category="tool_call_rejected",
            rejection_reason=MODEL_KEY,
            tool_name=bad_tool_name,
            tool_call_count=10**6,
        )
        assert unsafe_rejected is not None
        assert unsafe_rejected["rejection_reason"] is None
        assert unsafe_rejected["tool_name"] is None
        assert unsafe_rejected["tool_call_count"] is None
        assert_redacted(json.dumps(unsafe_rejected))

    for invalid_count in (True, False, 4, -1, "1", 1.0):
        bounded = build_diagnostic_event(
            correlation_id="c" * 32,
            operation="summary",
            provider="openai",
            outcome="failed",
            failure_category="tool_call_rejected",
            rejection_reason="over_budget",
            tool_name="opencode_runner",
            tool_call_count=invalid_count,
        )
        assert bounded is not None
        assert bounded["tool_call_count"] is None

    assert (
        build_diagnostic_event(
            correlation_id=None,
            operation="not-an-operation",
            provider="openai",
            outcome="failed",
            failure_category="provider_error",
        )
        is None
    )

    class StatusError(Exception):
        def __init__(self, status_code: Any = None, response: Any = None) -> None:
            super().__init__(RAW_ERROR_CANARY)
            self.status_code = status_code
            self.response = response

    assert extract_http_status(StatusError(status_code=429)) == 429
    assert (
        extract_http_status(StatusError(response=SimpleNamespace(status_code=403)))
        == 403
    )
    assert extract_http_status(StatusError(status_code=True)) is None
    assert extract_http_status(StatusError(status_code="401")) is None
    assert extract_http_status(StatusError(status_code=999)) is None
    assert extract_http_status(StatusError()) is None


def test_build_diagnostic_event_rejects_unhashable_operation_and_outcome() -> None:
    invalid_operation_values = ([], {}, None, ["summary"], {"operation": "summary"})
    for operation in invalid_operation_values:
        assert (
            build_diagnostic_event(
                correlation_id="a" * 32,
                operation=operation,
                provider="openai",
                outcome="failed",
                failure_category="provider_error",
            )
            is None
        )
        assert (
            emit_provider_diagnostic(
                correlation_id="a" * 32,
                operation=operation,
                provider="openai",
                outcome="failed",
                failure_category="provider_error",
            )
            is None
        )

    invalid_outcome_values = ([], {}, None, ["success"], {"outcome": "success"})
    for outcome in invalid_outcome_values:
        assert (
            build_diagnostic_event(
                correlation_id="a" * 32,
                operation="summary",
                provider="openai",
                outcome=outcome,
                failure_category="provider_error",
            )
            is None
        )
        assert (
            emit_provider_diagnostic(
                correlation_id="a" * 32,
                operation="summary",
                provider="openai",
                outcome=outcome,
                failure_category="provider_error",
            )
            is None
        )

    valid = build_diagnostic_event(
        correlation_id=None,
        operation="summary",
        provider="openai",
        outcome="success",
    )
    assert valid is not None
    assert valid["operation"] == "summary"
    assert valid["outcome"] == "success"


def test_explanation_unconfigured_and_invalid_config_emit_events_without_calls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    for provider in (None, "none"):
        caplog.clear()
        chain = FakeChain(result=AIMessage(content=FAILURE_TEXT))
        generator, factory_calls = fake_generator(chain, provider=provider)
        response = asyncio.run(
            generator.generate(explanation_response(), RequestBudget(30.0))
        )
        assert response["status"] == "unknown"
        assert response["failure"]["code"] == "not_configured"
        assert factory_calls == []
        assert chain.calls == 0
        event = only_event(caplog)
        assert event["operation"] == "explanation"
        assert event["outcome"] == "skipped"
        assert event["failure_category"] == "not_configured"
        assert event["provider"] is None
        assert event["http_status"] is None
        assert_correlation_id(event)
        assert_redacted(caplog.text)
        assert_redacted(json.dumps(event))

    cases = [
        ("mystery", "https://provider.invalid/v1", MODEL_KEY, None),
        ("openai", None, MODEL_KEY, "openai"),
        ("openai", "https://provider.invalid/v1", None, "openai"),
    ]
    for provider, base_url, api_key, expected_provider in cases:
        caplog.clear()
        chain = FakeChain(result=AIMessage(content=FAILURE_TEXT))
        generator, factory_calls = fake_generator(
            chain, provider=provider, base_url=base_url, api_key=api_key
        )
        response = asyncio.run(
            generator.generate(explanation_response(), RequestBudget(30.0))
        )
        assert response["status"] == "failed"
        assert response["failure"]["code"] == "invalid_configuration"
        assert factory_calls == []
        assert chain.calls == 0
        event = only_event(caplog)
        assert event["operation"] == "explanation"
        assert event["outcome"] == "failed"
        assert event["failure_category"] == "invalid_configuration"
        assert event["provider"] == expected_provider
        assert event["http_status"] is None
        assert_correlation_id(event)
        assert_redacted(caplog.text, "https://provider.invalid")
        assert_redacted(json.dumps(event), "https://provider.invalid")


def test_explanation_configured_providers_emit_success_and_redact(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with ModelStubServer(success_responder(FAILURE_TEXT)) as stub:
        for provider in ("openai", "opencode_go"):
            caplog.clear()
            before = len(stub.requests)
            config = ExplanationConfig(
                provider=provider,
                model=MODEL_NAME,
                base_url=stub.base_url + "/v1",
                api_key=MODEL_KEY,
            )
            generator = ExplanationGenerator(config)
            response = asyncio.run(
                generator.generate(explanation_response(), RequestBudget(30.0))
            )
            assert response["status"] == "ok"
            assert len(stub.requests) == before + 1
            request = stub.requests[-1]
            assert PROMPT_CANARY.encode("utf-8") in request["body"]
            session = request["headers"].get("x-opencode-session")
            if provider == "opencode_go":
                assert session is not None
                assert re.fullmatch(r"[0-9a-f]{32}", session)
            else:
                assert session is None
            event = only_event(caplog)
            assert event["operation"] == "explanation"
            assert event["outcome"] == "success"
            assert event["provider"] == provider
            assert event["failure_category"] is None
            assert event["http_status"] is None
            correlation_id = assert_correlation_id(event)
            assert correlation_id != session
            assert_redacted(caplog.text, stub.base_url, session or "")
            assert_redacted(json.dumps(event), stub.base_url, session or "")


def test_explanation_http_failures_emit_category_status_and_redact(
    caplog: pytest.LogCaptureFixture,
) -> None:
    state = {"status": 401}

    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        del record
        return state["status"], {
            "error": {
                "message": "{} {} {}".format(RAW_ERROR_CANARY, MODEL_KEY, BEARER_CANARY),
                "type": "provider_error",
            }
        }

    cases = [
        (401, "credential_rejected"),
        (403, "credential_rejected"),
        (429, "rate_limited"),
        (500, "provider_error"),
        (503, "provider_error"),
    ]
    correlation_ids: List[str] = []
    with ModelStubServer(respond) as stub:
        for status, expected_category in cases:
            state["status"] = status
            caplog.clear()
            before = len(stub.requests)
            config = ExplanationConfig(
                provider="openai",
                model=MODEL_NAME,
                base_url=stub.base_url + "/v1",
                api_key=MODEL_KEY,
            )
            generator = ExplanationGenerator(config)
            response = asyncio.run(
                generator.generate(explanation_response(), RequestBudget(30.0))
            )
            assert response["status"] == "failed"
            assert response["failure"]["code"] == expected_category
            assert len(stub.requests) == before + 1
            event = only_event(caplog)
            assert event["operation"] == "explanation"
            assert event["outcome"] == "failed"
            assert event["failure_category"] == expected_category
            assert event["provider"] == "openai"
            assert event["http_status"] == status
            correlation_ids.append(assert_correlation_id(event))
            assert_redacted(caplog.text, stub.base_url)
            assert_redacted(json.dumps(event), stub.base_url)
    assert len(set(correlation_ids)) == len(correlation_ids)


def test_explanation_timeout_transport_and_unexpected_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cases = [
        (asyncio.TimeoutError(), "timed_out"),
        (
            ConnectionError(
                "{} {} {}".format(RAW_ERROR_CANARY, MODEL_KEY, BEARER_CANARY)
            ),
            "unavailable",
        ),
        (
            RuntimeError(
                "{} {} {}".format(RAW_ERROR_CANARY, MODEL_KEY, BEARER_CANARY)
            ),
            "unexpected_error",
        ),
    ]
    for exc, expected_category in cases:
        caplog.clear()
        chain = FakeChain(exc=exc)
        generator, factory_calls = fake_generator(chain)
        response = asyncio.run(
            generator.generate(explanation_response(), RequestBudget(30.0))
        )
        assert response["status"] == "failed"
        assert response["failure"]["code"] == expected_category
        assert len(factory_calls) == 1
        assert chain.calls == 1
        event = only_event(caplog)
        assert event["operation"] == "explanation"
        assert event["outcome"] == "failed"
        assert event["failure_category"] == expected_category
        assert event["provider"] == "openai"
        assert event["http_status"] is None
        assert_correlation_id(event)
        assert_redacted(caplog.text)
        assert_redacted(json.dumps(event))


def test_summary_unconfigured_and_invalid_config_emit_events_without_calls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    models = [
        None,
        LangChainInvestigationModel(
            ExplanationConfig(
                provider="none",
                model=MODEL_NAME,
                base_url="http://127.0.0.1:9/v1",
                api_key=MODEL_KEY,
            )
        ),
    ]
    for model in models:
        caplog.clear()
        gateway = FakeGateway()
        awx = FakeAwx()
        investigator = GraphInvestigator(
            gateway, awx, model, graph_deadline_seconds=10.0
        )
        result = asyncio.run(investigator.investigate(RUN_ID, RequestBudget(30.0)))
        assert result.failure_code == "not_configured"
        assert gateway.calls == 1
        assert awx.calls == 1
        event = only_event(caplog)
        assert event["operation"] == "summary"
        assert event["outcome"] == "skipped"
        assert event["failure_category"] == "not_configured"
        assert event["provider"] is None
        assert event["http_status"] is None
        assert_correlation_id(event)
        assert_redacted(caplog.text)
        assert_redacted(json.dumps(event))

    caplog.clear()
    invalid_model = LangChainInvestigationModel(
        ExplanationConfig(
            provider="openai",
            model=MODEL_NAME,
            base_url=None,
            api_key=MODEL_KEY,
        )
    )
    result = run_summary(invalid_model)
    assert result.failure_code == "invalid_configuration"
    event = only_event(caplog)
    assert event["operation"] == "summary"
    assert event["outcome"] == "failed"
    assert event["failure_category"] == "invalid_configuration"
    assert event["provider"] == "openai"
    assert event["http_status"] is None
    assert_correlation_id(event)
    assert_redacted(caplog.text)
    assert_redacted(json.dumps(event))


def test_summary_configured_providers_emit_success_and_redact(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with ModelStubServer(success_responder(SUMMARY_OK_CONTENT)) as stub:
        for provider in ("openai", "opencode_go"):
            caplog.clear()
            before = len(stub.requests)
            model = LangChainInvestigationModel(
                ExplanationConfig(
                    provider=provider,
                    model=MODEL_NAME,
                    base_url=stub.base_url + "/v1",
                    api_key=MODEL_KEY,
                )
            )
            gateway = FakeGateway()
            awx = FakeAwx()
            investigator = GraphInvestigator(
                gateway, awx, model, graph_deadline_seconds=10.0
            )
            result = asyncio.run(
                investigator.investigate(RUN_ID, RequestBudget(30.0))
            )
            assert result.summary["status"] == "ok"
            assert gateway.calls == 1
            assert awx.calls == 1
            assert len(stub.requests) == before + 1
            request = stub.requests[-1]
            assert PROMPT_CANARY.encode("utf-8") in request["body"]
            session = request["headers"].get("x-opencode-session")
            if provider == "opencode_go":
                assert session is not None
                assert re.fullmatch(r"[0-9a-f]{32}", session)
            else:
                assert session is None
            event = only_event(caplog)
            assert event["operation"] == "summary"
            assert event["outcome"] == "success"
            assert event["provider"] == provider
            assert event["failure_category"] is None
            assert event["http_status"] is None
            correlation_id = assert_correlation_id(event)
            assert correlation_id != session
            assert_redacted(caplog.text, stub.base_url, session or "")
            assert_redacted(json.dumps(event), stub.base_url, session or "")


def test_summary_http_failures_emit_category_status_and_redact(
    caplog: pytest.LogCaptureFixture,
) -> None:
    state = {"status": 401}

    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        del record
        return state["status"], {
            "error": {
                "message": "{} {} {}".format(RAW_ERROR_CANARY, MODEL_KEY, BEARER_CANARY),
                "type": "provider_error",
            }
        }

    cases = [
        (401, "credential_rejected"),
        (403, "credential_rejected"),
        (429, "rate_limited"),
        (500, "provider_error"),
        (503, "provider_error"),
    ]
    correlation_ids: List[str] = []
    with ModelStubServer(respond) as stub:
        for status, expected_category in cases:
            state["status"] = status
            caplog.clear()
            before = len(stub.requests)
            model = LangChainInvestigationModel(
                ExplanationConfig(
                    provider="openai",
                    model=MODEL_NAME,
                    base_url=stub.base_url + "/v1",
                    api_key=MODEL_KEY,
                )
            )
            result = run_summary(model)
            assert result.failure_code == expected_category
            assert len(stub.requests) == before + 1
            event = only_event(caplog)
            assert event["operation"] == "summary"
            assert event["outcome"] == "failed"
            assert event["failure_category"] == expected_category
            assert event["provider"] == "openai"
            assert event["http_status"] == status
            correlation_ids.append(assert_correlation_id(event))
            assert_redacted(caplog.text, stub.base_url)
            assert_redacted(json.dumps(event), stub.base_url)
    assert len(set(correlation_ids)) == len(correlation_ids)


def test_summary_timeout_transport_and_unexpected_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cases = [
        (asyncio.TimeoutError(), "timed_out"),
        (
            ConnectionError(
                "{} {} {}".format(RAW_ERROR_CANARY, MODEL_KEY, BEARER_CANARY)
            ),
            "unavailable",
        ),
        (
            RuntimeError(
                "{} {} {}".format(RAW_ERROR_CANARY, MODEL_KEY, BEARER_CANARY)
            ),
            "unexpected_error",
        ),
    ]
    for exc, expected_category in cases:
        caplog.clear()
        model = ScriptedModel([exc], provider="openrouter")
        result = run_summary(model)
        assert result.failure_code == expected_category
        assert model.calls == 1
        event = only_event(caplog)
        assert event["operation"] == "summary"
        assert event["outcome"] == "failed"
        assert event["failure_category"] == expected_category
        assert event["provider"] == "openrouter"
        assert event["http_status"] is None
        assert_correlation_id(event)
        assert_redacted(caplog.text)
        assert_redacted(json.dumps(event))


@pytest.mark.parametrize(
    "tool_calls,expected_reason,expected_tool_name",
    [
        pytest.param(
            [
                {
                    "name": "opencode_runner",
                    "args": "{not-json raw-tool-argument-canary",
                }
            ],
            "malformed",
            "opencode_runner",
            id="malformed",
        ),
        pytest.param(
            [
                {
                    "name": MODEL_KEY,
                    "args": {"raw-tool-argument-canary": BEARER_CANARY},
                }
            ],
            "unknown_tool",
            None,
            id="unknown-tool",
        ),
        pytest.param(
            [{"name": "cluster_overview", "args": {}}],
            "unavailable_tool",
            "cluster_overview",
            id="unavailable-tool",
        ),
        pytest.param(
            [{"name": "opencode_runner", "args": {"query": MODEL_KEY}}],
            "invalid_arguments",
            "opencode_runner",
            id="invalid-arguments",
        ),
    ],
)
def test_summary_tool_call_rejections_report_distinct_safe_reasons(
    caplog: pytest.LogCaptureFixture,
    tool_calls: List[Any],
    expected_reason: str,
    expected_tool_name: Optional[str],
) -> None:
    caplog.clear()
    model = ScriptedModel(
        [{"content": PROMPT_CANARY, "tool_calls": tool_calls}],
        provider="openrouter",
    )
    result = run_summary(model)

    assert result.failure_code == "tool_call_rejected"
    assert result.summary["status"] == "unavailable"
    assert result.summary["failure"]["code"] == "tool_call_rejected"
    assert result.tool_calls == 0
    event = only_event(caplog)
    assert event["operation"] == "summary"
    assert event["provider"] == "openrouter"
    assert event["outcome"] == "failed"
    assert event["failure_category"] == "tool_call_rejected"
    assert event["rejection_reason"] == expected_reason
    assert event["tool_name"] == expected_tool_name
    assert event["tool_call_count"] == 0
    assert event["http_status"] is None
    assert_correlation_id(event)
    assert_redacted(caplog.text, "raw-tool-argument-canary")
    assert_redacted(json.dumps(event), "raw-tool-argument-canary")


def test_summary_over_budget_tool_call_reports_safe_diagnostic(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.clear()
    model = ScriptedModel(
        [
            {
                "content": PROMPT_CANARY,
                "tool_calls": [{"name": "opencode_runner", "args": {}}],
            }
            for _ in range(4)
        ],
        provider="openrouter",
    )
    result = run_summary(model)

    assert model.calls == 4
    assert result.failure_code == "tool_call_rejected"
    assert result.summary["status"] == "unavailable"
    assert result.summary["failure"]["code"] == "tool_call_rejected"
    assert result.tool_calls == 3
    events = diagnostic_events(caplog)
    rejections = [
        item
        for item in events
        if item["failure_category"] == "tool_call_rejected"
    ]
    assert len(rejections) == 1
    event = rejections[0]
    assert event["operation"] == "summary"
    assert event["provider"] == "openrouter"
    assert event["outcome"] == "failed"
    assert event["rejection_reason"] == "over_budget"
    assert event["tool_name"] == "opencode_runner"
    assert event["tool_call_count"] == 3
    assert event["http_status"] is None
    assert_correlation_id(event)
    assert {item["correlation_id"] for item in events} == {
        event["correlation_id"]
    }
    assert_redacted(caplog.text)
    assert_redacted(json.dumps(event))


def test_api_correlates_summary_and_explanation_without_extra_requests(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with ModelStubServer(dual_success_responder) as stub:
        config = ExplanationConfig(
            provider="opencode_go",
            model=MODEL_NAME,
            base_url=stub.base_url + "/v1",
            api_key=MODEL_KEY,
        )
        app = create_app(
            client=FakeGateway(),
            awx_client=FakeAwx(),
            investigation_model=LangChainInvestigationModel(config),
            explanation_generator=ExplanationGenerator(config),
        )
        with TestClient(app) as client, caplog.at_level(logging.DEBUG):
            first = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
            first_text = caplog.text
            first_events = diagnostic_events(caplog)
            caplog.clear()
            second = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
            second_text = caplog.text
            second_events = diagnostic_events(caplog)

        for response in (first, second):
            assert response.status_code == 200
            body = response.json()
            assert validate_document(body) == "response"
            assert body["summary"]["status"] == "ok"
            assert body["explanation"]["status"] == "ok"
            assert body["decision"]["authorizes_action"] is False
            assert MODEL_KEY not in response.text
            assert stub.base_url not in response.text

        assert len(first_events) == 2
        assert len(second_events) == 2
        first_ids = {assert_correlation_id(event) for event in first_events}
        second_ids = {assert_correlation_id(event) for event in second_events}
        assert len(first_ids) == 1
        assert len(second_ids) == 1
        assert first_ids.isdisjoint(second_ids)
        for event in first_events + second_events:
            assert event["operation"] in ("summary", "explanation")
            assert event["outcome"] == "success"
            assert event["provider"] == "opencode_go"
            assert event["failure_category"] is None
            assert event["http_status"] is None
        assert {event["operation"] for event in first_events} == {
            "summary",
            "explanation",
        }
        assert {event["operation"] for event in second_events} == {
            "summary",
            "explanation",
        }

        assert len(stub.requests) == 4
        sessions = [
            request["headers"].get("x-opencode-session")
            for request in stub.requests
        ]
        assert all(session for session in sessions)
        assert all(re.fullmatch(r"[0-9a-f]{32}", session) for session in sessions)
        assert len(set(sessions)) == len(sessions)
        combined_text = first_text + second_text
        all_events_json = json.dumps(first_events + second_events)
        for session in sessions:
            assert session not in combined_text
            assert session not in all_events_json
            assert session not in first_ids
            assert session not in second_ids
        assert_redacted(combined_text, stub.base_url)
        assert_redacted(all_events_json, stub.base_url)
