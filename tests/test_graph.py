from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from afk_investigator.api import create_app
from afk_investigator.awx import AwxConfig, AwxFetchResult
from afk_investigator.budget import RequestBudget
from afk_investigator.gateway import GatewayConfig, GatewayFetchResult
from afk_investigator.graph import GraphInvestigator, ok_summary
from afk_investigator.validate import validate_document, validation_errors

RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"
RAW_BODY = "raw-upstream-body-must-not-escape"
EXCEPTION_TEXT = "unexpected exception detail must not escape"


def make_evidence(
    evidence_id: str,
    source: str,
    fact_kind: str,
    fact_value: Any,
    execution_id: Optional[str] = None,
    fact_state: str = "established",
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
        "fact_state": fact_state,
        "fact_value": fact_value,
    }


def gateway_success_result() -> GatewayFetchResult:
    return GatewayFetchResult(
        source_state={"source": "gateway", "status": "answered_with_match"},
        evidence=[
            make_evidence("ev-gw-run", "gateway", "run_status", "succeeded")
        ],
    )


def awx_success_result() -> AwxFetchResult:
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


class FakeGateway:
    def __init__(
        self,
        result: Optional[GatewayFetchResult] = None,
        *,
        exc: Optional[BaseException] = None,
        delay: float = 0.0,
    ) -> None:
        self.config = GatewayConfig(
            base_url="https://gateway.example.invalid", token=GATEWAY_TOKEN
        )
        self.result = result or gateway_success_result()
        self.exc = exc
        self.delay = delay
        self.calls = 0

    def fetch_run(self, afk_run_id: str) -> GatewayFetchResult:
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        result = copy.deepcopy(self.result)
        result.raw_body = RAW_BODY
        return result


class FakeAwx:
    def __init__(
        self,
        result: Optional[AwxFetchResult] = None,
        *,
        exc: Optional[BaseException] = None,
        delay: float = 0.0,
    ) -> None:
        self.config = AwxConfig(
            base_url="https://awx.example.invalid", token=AWX_TOKEN
        )
        self.result = result or awx_success_result()
        self.exc = exc
        self.delay = delay
        self.calls = 0

    def fetch_run(self, afk_run_id: str) -> AwxFetchResult:
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        result = copy.deepcopy(self.result)
        result.raw_body = RAW_BODY
        return result


class ScriptedModel:
    def __init__(self, responses: List[Any]) -> None:
        self.responses = list(responses)
        self.inputs: List[Dict[str, Any]] = []

    async def ainvoke(self, payload: Dict[str, Any]) -> Any:
        self.inputs.append(copy.deepcopy(payload))
        if not self.responses:
            raise AssertionError("Scripted model ran out of responses")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            return response(payload)
        return response


def tool_call_message() -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "fetch_awx_jobs",
                "args": {"afk_run_id": RUN_ID},
                "id": "call-1",
                "type": "tool_call",
            }
        ],
    )


def summary_message(findings=None, hypotheses=None, next_checks=None) -> AIMessage:
    return AIMessage(
        content=json.dumps(
            {
                "findings": findings if findings is not None else [],
                "hypotheses": hypotheses if hypotheses is not None else [],
                "next_checks": next_checks if next_checks is not None else [],
            }
        )
    )


def post_investigation(app: Any) -> Any:
    with TestClient(app) as client:
        return client.post("/v1/investigations", json={"afk_run_id": RUN_ID})


def make_app(gateway: FakeGateway, awx: Optional[FakeAwx] = None, model: Any = None, **kwargs: Any):
    return create_app(
        client=gateway,
        awx_client=awx,
        investigation_model=model,
        clock=lambda: FIXED_NOW,
        **kwargs,
    )


def test_api_graph_routes_required_gateway_then_model_selected_awx_tool_and_cited_summary():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel(
        [
            tool_call_message(),
            summary_message(
                findings=[
                    {
                        "text": "The AWX job for execution exec-1 failed.",
                        "evidence_ids": ["ev-awx-job-101", "ev-gw-run"],
                    }
                ],
                hypotheses=[
                    {
                        "text": "The failed execution may be related to an upstream error.",
                        "confirmed": False,
                    }
                ],
                next_checks=[
                    {"text": "Inspect the linked AWX job output and Gateway run history."}
                ],
            ),
        ]
    )
    response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert validation_errors(body) == []
    assert body["schema_version"] == "1.1"
    assert gateway.calls == 1
    assert awx.calls == 1
    assert len(model.inputs) == 2
    assert model.inputs[0]["source_states"] == [
        {"source": "gateway", "status": "answered_with_match"}
    ]
    assert "ev-awx-job-101" not in {
        item["evidence_id"] for item in model.inputs[0]["evidence"]
    }
    assert {item["name"] for item in model.inputs[0]["available_tools"]} == {
        "fetch_awx_jobs"
    }
    assert "ev-awx-job-101" in {
        item["evidence_id"] for item in model.inputs[1]["evidence"]
    }
    assert all(
        item.get("source_link", "").startswith("https://")
        for item in model.inputs[1]["evidence"]
    )

    assert body["decision"]["category"] == "failure_detected"
    assert body["decision"]["recommended_action"] == "inspect_failure"
    assert body["failure_stage"] == {
        "status": "established",
        "value": "execution",
        "evidence_ids": ["ev-awx-job-101"],
    }
    assert [state["source"] for state in body["source_states"]] == [
        "gateway",
        "awx",
    ]
    assert body["summary"]["version"] == "1"
    assert body["summary"]["status"] == "ok"
    assert body["summary"]["findings"] == [
        {
            "text": "The AWX job for execution exec-1 failed.",
            "evidence_ids": ["ev-awx-job-101", "ev-gw-run"],
        }
    ]
    assert body["summary"]["hypotheses"] == [
        {
            "text": "The failed execution may be related to an upstream error.",
            "confirmed": False,
        }
    ]
    assert body["summary"]["next_checks"] == [
        {"text": "Inspect the linked AWX job output and Gateway run history."}
    ]
    evidence_ids = {item["evidence_id"] for item in body["evidence"]}
    for finding in body["summary"]["findings"]:
        assert set(finding["evidence_ids"]).issubset(evidence_ids)


def test_model_can_choose_not_to_call_configured_awx_and_summary_stays_cited():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel(
        [
            summary_message(
                findings=[{"text": "Gateway reports a successful run.", "evidence_ids": ["ev-gw-run"]}],
                hypotheses=[{"text": "No execution evidence was requested.", "confirmed": False}],
                next_checks=[{"text": "Review Gateway evidence if more detail is needed."}],
            )
        ]
    )
    response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert gateway.calls == 1
    assert awx.calls == 0
    assert [state["source"] for state in body["source_states"]] == ["gateway"]
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["summary"]["status"] == "ok"
    assert body["summary"]["findings"][0]["evidence_ids"] == ["ev-gw-run"]


def test_graph_limits_tool_calls_to_three():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call_message() for _ in range(5)])
    response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert awx.calls == 3
    assert len(model.inputs) == 4
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["summary"]["findings"] == []
    assert body["decision"]["category"] == "failure_detected"


def test_graph_caps_evidence_list_and_references_at_fifty_items():
    gateway_evidence = [
        make_evidence(
            "ev-gw-execution-exec-{}".format(index),
            "gateway",
            "execution_status",
            "succeeded",
            execution_id="exec-{}".format(index),
        )
        for index in range(60)
    ]
    gateway_result = GatewayFetchResult(
        source_state={"source": "gateway", "status": "answered_with_match"},
        evidence=gateway_evidence,
        execution_bindings=[
            {
                "binding_id": "binding-dropped",
                "afk_run_id": RUN_ID,
                "execution_id": "exec-59",
                "job_id": "59",
                "session_id": None,
                "status": "established",
                "source": "gateway",
                "source_link": "https://gateway.example.invalid/binding/59",
                "evidence_ids": ["ev-gw-execution-exec-59"],
            }
        ],
    )
    gateway = FakeGateway(gateway_result)
    awx = FakeAwx()
    model = ScriptedModel(
        [
            summary_message(
                findings=[
                    {
                        "text": "The first Gateway execution succeeded.",
                        "evidence_ids": ["ev-gw-execution-exec-0"],
                    }
                ]
            )
        ]
    )
    response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(body["evidence"]) == 50
    assert len(body["evidence"]) <= 50
    assert len(model.inputs[0]["evidence"]) <= 50
    evidence_ids = {item["evidence_id"] for item in body["evidence"]}
    for binding in body["execution_bindings"]:
        assert set(binding["evidence_ids"]).issubset(evidence_ids)
    assert body["execution_bindings"] == []
    for uncertainty in body["uncertainties"]:
        assert set(uncertainty["evidence_ids"]).issubset(evidence_ids)


def test_graph_default_hard_deadline_is_configurable_180s_and_can_finish_earlier(monkeypatch):
    gateway = FakeGateway()
    default_app = make_app(gateway, None, ScriptedModel([]))
    assert default_app.state.graph_deadline_seconds == 180.0

    monkeypatch.setenv("AFK_GRAPH_DEADLINE_SECONDS", "42")
    env_app = make_app(gateway, None, ScriptedModel([]))
    assert env_app.state.graph_deadline_seconds == 42.0
    monkeypatch.delenv("AFK_GRAPH_DEADLINE_SECONDS")

    class SlowModel:
        async def ainvoke(self, payload: Dict[str, Any]) -> Any:
            await asyncio.sleep(2.0)
            return summary_message()

    response, elapsed = post_investigation_timed(
        make_app(
            gateway,
            None,
            SlowModel(),
            deadline_seconds=5.0,
            graph_deadline_seconds=0.2,
        )
    )
    assert elapsed < 1.0
    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] in ("timed_out", "deadline_exceeded")
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["evidence"][0]["evidence_id"] == "ev-gw-run"


def post_investigation_timed(app: Any):
    started = time.monotonic()
    response = post_investigation(app)
    return response, time.monotonic() - started


def test_graph_invalid_citation_marks_summary_unavailable_and_preserves_deterministic_fields():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel(
        [
            summary_message(
                findings=[
                    {"text": "Cites missing evidence.", "evidence_ids": ["ev-ghost"]}
                ]
            )
        ]
    )
    response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "ungrounded_output"
    assert body["summary"]["findings"] == []
    # A model failure falls back to the deterministic investigation.
    assert awx.calls == 1
    assert body["decision"]["category"] == "failure_detected"
    assert body["failure_stage"] == {
        "status": "established",
        "value": "execution",
        "evidence_ids": ["ev-awx-job-101"],
    }


def test_graph_model_failure_returns_deterministic_investigation_and_unavailable_summary(caplog):
    gateway = FakeGateway()
    awx = FakeAwx()
    baseline = post_investigation(make_app(gateway, awx)).json()
    assert baseline["summary"]["status"] == "unavailable"
    assert baseline["summary"]["failure"]["code"] == "not_configured"

    gateway.calls = 0
    awx.calls = 0

    class FailingModel:
        async def ainvoke(self, payload: Dict[str, Any]) -> Any:
            raise RuntimeError("{} {}".format(EXCEPTION_TEXT, AWX_TOKEN))

    with caplog.at_level(logging.DEBUG):
        response = post_investigation(make_app(gateway, awx, FailingModel()))
    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["decision"] == baseline["decision"]
    assert body["failure_stage"] == baseline["failure_stage"]
    assert body["evidence"] == baseline["evidence"]
    assert body["execution_bindings"] == baseline["execution_bindings"]
    assert body["source_states"] == baseline["source_states"]
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "unexpected_error"
    assert body["summary"]["findings"] == []
    assert body["summary"]["hypotheses"] == []
    assert body["summary"]["next_checks"] == []
    assert EXCEPTION_TEXT not in response.text
    assert AWX_TOKEN not in response.text
    assert EXCEPTION_TEXT not in caplog.text
    assert AWX_TOKEN not in caplog.text
    assert awx.calls == 1


def test_graph_model_input_and_response_exclude_credentials_raw_bodies_and_exception_text(caplog):
    gateway = FakeGateway()
    awx = FakeAwx(exc=RuntimeError("{} {}".format(EXCEPTION_TEXT, AWX_TOKEN)))
    model = ScriptedModel(
        [
            tool_call_message(),
            summary_message(
                findings=[
                    {"text": "Gateway reports a successful run.", "evidence_ids": ["ev-gw-run"]}
                ],
                hypotheses=[{"text": "AWX evidence was unavailable.", "confirmed": False}],
                next_checks=[{"text": "Inspect Gateway evidence only."}],
            ),
        ]
    )
    with caplog.at_level(logging.DEBUG):
        response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(model.inputs) == 2
    serialized_inputs = json.dumps(model.inputs)
    for forbidden in (
        GATEWAY_TOKEN,
        AWX_TOKEN,
        RAW_BODY,
        EXCEPTION_TEXT,
        "Traceback",
        "Authorization: Bearer",
    ):
        assert forbidden not in serialized_inputs
        assert forbidden not in response.text
        assert forbidden not in caplog.text
    awx_state = [state for state in body["source_states"] if state["source"] == "awx"]
    assert awx_state == [
        {
            "source": "awx",
            "status": "failed",
            "detail": "AWX lookup failed unexpectedly.",
        }
    ]
    assert body["summary"]["status"] == "ok"


def test_graph_summary_schema_rejects_confirmed_hypothesis_and_unknown_citation():
    base = {
        "schema_version": "1.1",
        "afk_run_id": RUN_ID,
        "evidence": [make_evidence("ev-gw-run", "gateway", "run_status", "succeeded")],
        "execution_bindings": [],
        "failure_stage": {
            "status": "established",
            "value": "none",
            "evidence_ids": ["ev-gw-run"],
        },
        "decision": {
            "category": "no_failure_detected",
            "recommended_action": "no_action",
            "advisory_only": True,
            "authorizes_action": False,
            "rule_id": "no_failure.clean",
            "basis_evidence_ids": ["ev-gw-run"],
        },
        "source_states": [{"source": "gateway", "status": "answered_with_match"}],
        "uncertainties": [],
        "summary": {
            "version": "1",
            "status": "ok",
            "findings": [
                {"text": "Run succeeded.", "evidence_ids": ["ev-gw-run"]}
            ],
            "hypotheses": [
                {"text": "Possible cause.", "confirmed": False}
            ],
            "next_checks": [{"text": "Check Gateway."}],
        },
    }
    assert validate_document(copy.deepcopy(base)) == "response"

    confirmed = copy.deepcopy(base)
    confirmed["summary"]["hypotheses"][0]["confirmed"] = True
    assert validation_errors(confirmed)

    unknown_citation = copy.deepcopy(base)
    unknown_citation["summary"]["findings"][0]["evidence_ids"] = ["ev-ghost"]
    assert any(
        "unknown evidence_id" in error
        for error in validation_errors(unknown_citation)
    )

    unavailable_with_findings = copy.deepcopy(base)
    unavailable_with_findings["summary"] = {
        "version": "1",
        "status": "unavailable",
        "findings": [{"text": "x", "evidence_ids": ["ev-gw-run"]}],
        "hypotheses": [],
        "next_checks": [],
        "failure": {"code": "timed_out", "detail": "Timed out."},
    }
    assert validation_errors(unavailable_with_findings)


MODEL_API_KEY = "test-investigation-model-api-key-not-live-credential"


@pytest.mark.parametrize("storage", ["config", "_resolved"])
def test_graph_summary_policy_rejects_investigation_model_api_key_echo(storage, caplog):
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel(
        [
            summary_message(
                findings=[
                    {
                        "text": "The model credential {} was echoed in summary text.".format(
                            MODEL_API_KEY
                        ),
                        "evidence_ids": ["ev-gw-run"],
                    }
                ]
            )
        ]
    )
    if storage == "config":
        model.config = SimpleNamespace(api_key=MODEL_API_KEY)
    else:
        model._resolved = SimpleNamespace(api_key=MODEL_API_KEY)

    with caplog.at_level(logging.DEBUG):
        response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "policy_violation"
    assert body["summary"]["findings"] == []
    assert MODEL_API_KEY not in response.text
    assert MODEL_API_KEY not in caplog.text


def test_graph_configured_secrets_tolerates_missing_model_and_configless_clients():
    class ConfiglessGateway:
        pass

    investigator = GraphInvestigator(ConfiglessGateway(), None, None)
    assert investigator._secrets == []

    class EmptyConfigModel:
        config = SimpleNamespace()
        _resolved = None

    investigator_with_model = GraphInvestigator(
        ConfiglessGateway(), ConfiglessGateway(), EmptyConfigModel()
    )
    assert investigator_with_model._secrets == []


def test_graph_ungrounded_citation_sets_result_failure_code():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel(
        [
            summary_message(
                findings=[
                    {"text": "Cites missing evidence.", "evidence_ids": ["ev-ghost"]}
                ]
            )
        ]
    )
    investigator = GraphInvestigator(gateway, awx, model)
    result = asyncio.run(
        investigator.investigate(RUN_ID, RequestBudget(deadline_seconds=30.0))
    )

    assert result.summary["status"] == "unavailable"
    assert result.summary["failure"]["code"] == "ungrounded_output"
    assert result.model_failed is True
    assert result.failure_code == "ungrounded_output"


def test_node_finalize_post_cap_downgrade_updates_failure_code():
    investigator = GraphInvestigator(FakeGateway(), None, ScriptedModel([]))
    evidence = [
        make_evidence(
            "ev-gw-execution-exec-{}".format(index),
            "gateway",
            "execution_status",
            "succeeded",
            execution_id="exec-{}".format(index),
        )
        for index in range(60)
    ]
    state = {
        "afk_run_id": RUN_ID,
        "budget": RequestBudget(deadline_seconds=30.0),
        "graph_deadline_at": time.monotonic() + 30.0,
        "evidence": evidence,
        "execution_bindings": [],
        "source_states": [{"source": "gateway", "status": "answered_with_match"}],
        "uncertainties": [],
        "tool_calls": 0,
        "model_calls": 1,
        "awx_fetched": False,
        "pending_tool_calls": [],
        "model_failed": False,
        "failure_code": None,
        "summary": ok_summary(
            [
                {
                    "text": "Cites an evidence item dropped by the cap.",
                    "evidence_ids": ["ev-gw-execution-exec-59"],
                }
            ],
            [],
            [],
        ),
    }
    updates = asyncio.run(investigator._node_finalize(state))

    assert updates["summary"]["status"] == "unavailable"
    assert updates["summary"]["failure"]["code"] == "ungrounded_output"
    assert updates["model_failed"] is True
    assert updates["failure_code"] == "ungrounded_output"


def test_node_finalize_missing_summary_sets_matching_failure_code():
    investigator = GraphInvestigator(FakeGateway(), None, ScriptedModel([]))
    state = {
        "afk_run_id": RUN_ID,
        "budget": RequestBudget(deadline_seconds=30.0),
        "graph_deadline_at": time.monotonic() + 30.0,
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
    updates = asyncio.run(investigator._node_finalize(state))

    assert updates["summary"]["status"] == "unavailable"
    assert updates["summary"]["failure"]["code"] == "unexpected_error"
    assert updates["failure_code"] == updates["summary"]["failure"]["code"]


def test_graph_caps_evidence_fairly_and_retains_awx_when_gateway_exceeds_cap():
    gateway_evidence = [
        make_evidence(
            "ev-gw-execution-exec-{}".format(index),
            "gateway",
            "execution_status",
            "succeeded",
            execution_id="exec-{}".format(index),
        )
        for index in range(60)
    ]
    gateway = FakeGateway(
        GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=gateway_evidence,
        )
    )
    awx = FakeAwx()
    model = ScriptedModel(
        [
            tool_call_message(),
            summary_message(
                findings=[
                    {
                        "text": "The AWX job for execution exec-1 failed.",
                        "evidence_ids": ["ev-awx-job-101", "ev-gw-execution-exec-0"],
                    }
                ],
                hypotheses=[
                    {"text": "The failure may have an upstream cause.", "confirmed": False}
                ],
                next_checks=[
                    {"text": "Inspect the linked AWX job and Gateway evidence."}
                ],
            )
        ]
    )
    response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert validation_errors(body) == []
    assert len(body["evidence"]) <= 50
    evidence_ids = {item["evidence_id"] for item in body["evidence"]}
    assert "ev-awx-job-101" in evidence_ids
    assert any(item["source"] == "awx" for item in body["evidence"])
    assert len(model.inputs) == 2
    assert len(model.inputs[0]["evidence"]) <= 50
    assert len(model.inputs[1]["evidence"]) <= 50
    assert "ev-awx-job-101" in {
        item["evidence_id"] for item in model.inputs[1]["evidence"]
    }
    for binding in body["execution_bindings"]:
        assert set(binding["evidence_ids"]).issubset(evidence_ids)
    assert any(
        binding["binding_id"] == "awx-binding-101"
        for binding in body["execution_bindings"]
    )
    for uncertainty in body["uncertainties"]:
        assert set(uncertainty["evidence_ids"]).issubset(evidence_ids)
    assert body["summary"]["status"] == "ok"
    assert body["summary"]["findings"][0]["evidence_ids"] == [
        "ev-awx-job-101",
        "ev-gw-execution-exec-0",
    ]
