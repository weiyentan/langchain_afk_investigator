from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from afk_investigator import graph as graph_module
from afk_investigator.api import create_app
from afk_investigator.awx import AwxConfig, AwxFetchResult, MAX_JOB_RECORDS
from afk_investigator.budget import RequestBudget
from afk_investigator.explanations import (
    EXPLANATION_ENV_VARS,
    PROVIDER_ENV_NAMES,
    ExplanationConfig,
    resolve_provider_config,
)
from afk_investigator.gateway import GatewayConfig, GatewayFetchResult
from afk_investigator.graph import (
    GraphInvestigator,
    LangChainInvestigationModel,
    MAX_TOOL_CALLS,
    bound_evidence,
    investigation_config_from_env,
    ok_summary,
)
from afk_investigator.transport import (
    OPENCODE_GO_CANONICAL_BASE_URL,
    application_user_agent,
)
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


def test_api_graph_collects_required_baseline_before_model_and_returns_cited_summary():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel(
        [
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
    assert len(model.inputs) == 1
    assert model.inputs[0]["source_states"] == [
        {"source": "gateway", "status": "answered_with_match"},
        {"source": "awx", "status": "answered_with_match"},
    ]
    assert "ev-awx-job-101" in {
        item["evidence_id"] for item in model.inputs[0]["evidence"]
    }
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == ["opencode_runner"]
    assert all(
        item.get("source_link", "").startswith("https://")
        for item in model.inputs[0]["evidence"]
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


def test_model_summarizing_immediately_still_has_configured_awx_baseline():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel(
        [
            summary_message(
                findings=[
                    {
                        "text": "The AWX job for execution exec-1 failed.",
                        "evidence_ids": ["ev-awx-job-101"],
                    }
                ],
                hypotheses=[],
                next_checks=[],
            )
        ]
    )
    response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert gateway.calls == 1
    assert awx.calls == 1
    assert [state["source"] for state in body["source_states"]] == [
        "gateway",
        "awx",
    ]
    assert body["decision"]["category"] == "failure_detected"
    assert body["failure_stage"]["value"] == "execution"
    assert body["summary"]["status"] == "ok"
    assert body["summary"]["findings"][0]["evidence_ids"] == ["ev-awx-job-101"]


def test_graph_model_tool_request_is_rejected_without_extra_awx_lookup():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call_message() for _ in range(5)])
    response = post_investigation(make_app(gateway, awx, model))

    assert MAX_TOOL_CALLS == 3
    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert awx.calls == 1
    assert len(model.inputs) == 1
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == ["opencode_runner"]
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["summary"]["findings"] == []
    assert body["decision"]["category"] == "failure_detected"
    assert body["failure_stage"]["value"] == "execution"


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
    binding_ids = {item["binding_id"] for item in body["execution_bindings"]}
    assert "binding-dropped" not in binding_ids
    assert "awx-binding-101" in binding_ids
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
    assert len(model.inputs) == 1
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


def test_graph_fails_closed_before_awx_when_gateway_bindings_exceed_cap():
    evidence = []
    bindings = []
    for index in range(MAX_JOB_RECORDS + 1):
        binding_id = "exec-{}".format(index)
        evidence_id = "ev-gw-execution-{}".format(binding_id)
        evidence.append(
            make_evidence(
                evidence_id,
                "gateway",
                "execution_status",
                "succeeded",
                execution_id=binding_id,
            )
        )
        bindings.append(
            {
                "binding_id": binding_id,
                "afk_run_id": RUN_ID,
                "execution_id": binding_id,
                "job_id": "job-{}".format(index),
                "session_id": None,
                "status": "established",
                "source": "gateway",
                "source_link": (
                    "https://gateway.example.invalid/api/v1/afk/"
                    "executions/runs/{}/binding-{}".format(RUN_ID, binding_id)
                ),
                "evidence_ids": [evidence_id],
            }
        )
    gateway = FakeGateway(
        GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=evidence,
            execution_bindings=bindings,
        )
    )
    awx = FakeAwx()
    response = post_investigation(make_app(gateway, awx))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert validation_errors(body) == []
    assert gateway.calls == 1
    assert awx.calls == 0
    assert body["source_states"] == [
        {"source": "gateway", "status": "answered_with_match"},
        {
            "source": "awx",
            "status": "failed",
            "detail": (
                "AWX bound job lookup exceeded the record limit; "
                "evidence is incomplete."
            ),
        },
    ]
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["recommended_action"] == "collect_missing_evidence"
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert body["failure_stage"] == {
        "status": "unknown",
        "value": None,
        "evidence_ids": [],
    }
    assert all(item["source"] != "awx" for item in body["evidence"])
    assert all(
        binding["source"] != "awx" for binding in body["execution_bindings"]
    )
    assert any(
        item["topic"] == "execution_binding"
        and item["state"] == "missing"
        and "more than {} bound AWX job bindings".format(MAX_JOB_RECORDS)
        in item.get("detail", "")
        for item in body["uncertainties"]
    )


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
    assert len(model.inputs) == 1
    assert len(model.inputs[0]["evidence"]) <= 50
    assert "ev-awx-job-101" in {
        item["evidence_id"] for item in model.inputs[0]["evidence"]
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


def _deterministic_fields(body: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "decision": body["decision"],
        "failure_stage": body["failure_stage"],
        "evidence": body["evidence"],
        "execution_bindings": body["execution_bindings"],
        "source_states": body["source_states"],
    }


def test_issue19_required_baseline_collected_before_model_for_all_model_behaviors():
    class FailingModel:
        async def ainvoke(self, payload: Dict[str, Any]) -> Any:
            raise RuntimeError("model failed")

    class SlowModel:
        async def ainvoke(self, payload: Dict[str, Any]) -> Any:
            await asyncio.sleep(2.0)
            return summary_message()

    summary = summary_message(
        findings=[
            {
                "text": "The AWX job for execution exec-1 failed.",
                "evidence_ids": ["ev-awx-job-101", "ev-gw-run"],
            }
        ]
    )
    scenarios = [
        ("unconfigured", None, {}),
        ("summarizes_immediately", ScriptedModel([summary]), {}),
        ("attempts_awx_tool", ScriptedModel([tool_call_message(), summary]), {}),
        ("model_fails", FailingModel(), {}),
        (
            "model_times_out",
            SlowModel(),
            {"graph_deadline_seconds": 0.2, "deadline_seconds": 5.0},
        ),
    ]
    baseline = None
    for name, model, kwargs in scenarios:
        gateway = FakeGateway()
        awx = FakeAwx()
        response = post_investigation(make_app(gateway, awx, model, **kwargs))
        assert response.status_code == 200, name
        body = response.json()
        assert validate_document(body) == "response", name
        assert gateway.calls == 1, name
        assert awx.calls == 1, name
        assert body["decision"]["category"] == "failure_detected", name
        assert body["decision"]["recommended_action"] == "inspect_failure", name
        assert body["failure_stage"] == {
            "status": "established",
            "value": "execution",
            "evidence_ids": ["ev-awx-job-101"],
        }, name
        assert [state["source"] for state in body["source_states"]] == [
            "gateway",
            "awx",
        ], name
        assert all(
            state["status"] == "answered_with_match"
            for state in body["source_states"]
        ), name
        if model is not None and getattr(model, "inputs", None) is not None:
            assert "ev-awx-job-101" in {
                item["evidence_id"] for item in model.inputs[0]["evidence"]
            }, name
            assert [item["name"] for item in model.inputs[0]["available_tools"]] == ["opencode_runner"], name
        fields = _deterministic_fields(body)
        if baseline is None:
            baseline = fields
        else:
            assert fields == baseline, name


def test_issue19_unconfigured_awx_baseline_is_gateway_only_with_model():
    gateway = FakeGateway()
    model = ScriptedModel(
        [
            summary_message(
                findings=[
                    {
                        "text": "Gateway reports a successful run.",
                        "evidence_ids": ["ev-gw-run"],
                    }
                ]
            )
        ]
    )
    response = post_investigation(make_app(gateway, None, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert gateway.calls == 1
    assert [state["source"] for state in body["source_states"]] == ["gateway"]
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"
    assert model.inputs[0]["available_tools"] == []
    assert "awx" not in json.dumps(model.inputs[0]).lower()


def test_issue19_required_source_absence_and_incomplete_states_never_false_clean():
    summary = summary_message()

    def run(gateway_result, awx_result):
        awx = FakeAwx(awx_result) if awx_result is not None else None
        response = post_investigation(
            make_app(
                FakeGateway(gateway_result),
                awx,
                ScriptedModel([copy.deepcopy(summary)]),
            )
        )
        assert response.status_code == 200
        body = response.json()
        assert validate_document(body) == "response"
        return body

    gateway_success = gateway_success_result()
    cases = [
        (
            "gateway_failed",
            GatewayFetchResult(
                source_state={
                    "source": "gateway",
                    "status": "failed",
                    "detail": "Gateway failed.",
                }
            ),
            None,
            "insufficient_evidence",
            "source.unavailable",
        ),
        (
            "gateway_timed_out",
            GatewayFetchResult(
                source_state={
                    "source": "gateway",
                    "status": "timed_out",
                    "detail": "Gateway request timed out.",
                }
            ),
            None,
            "insufficient_evidence",
            "source.unavailable",
        ),
        (
            "gateway_no_match",
            GatewayFetchResult(
                source_state={
                    "source": "gateway",
                    "status": "answered_no_match",
                    "detail": "Gateway returned no match.",
                }
            ),
            None,
            "insufficient_evidence",
            "source.no_match",
        ),
        (
            "awx_failed",
            gateway_success,
            AwxFetchResult(
                source_state={
                    "source": "awx",
                    "status": "failed",
                    "detail": "AWX failed.",
                }
            ),
            "insufficient_evidence",
            "source.unavailable",
        ),
        (
            "awx_timed_out",
            gateway_success,
            AwxFetchResult(
                source_state={
                    "source": "awx",
                    "status": "timed_out",
                    "detail": "AWX request timed out.",
                }
            ),
            "insufficient_evidence",
            "source.unavailable",
        ),
        (
            "awx_no_match",
            gateway_success,
            AwxFetchResult(
                source_state={
                    "source": "awx",
                    "status": "answered_no_match",
                    "detail": "AWX returned no match.",
                }
            ),
            "insufficient_evidence",
            "source.no_match",
        ),
        (
            "awx_incomplete_no_evidence",
            gateway_success,
            AwxFetchResult(
                source_state={"source": "awx", "status": "answered_with_match"}
            ),
            "unknown",
            "evidence.unresolved",
        ),
        (
            "gateway_incomplete_no_evidence",
            GatewayFetchResult(
                source_state={"source": "gateway", "status": "answered_with_match"}
            ),
            None,
            "unknown",
            "evidence.unresolved",
        ),
    ]
    for name, gateway_result, awx_result, category, rule_id in cases:
        body = run(gateway_result, awx_result)
        assert body["decision"]["category"] == category, name
        assert body["decision"]["rule_id"] == rule_id, name
        assert body["failure_stage"]["status"] == "unknown", name
        if name.endswith("incomplete_no_evidence"):
            assert any(
                item["topic"] == "evidence" and item["state"] == "missing"
                for item in body["uncertainties"]
            ), name
        else:
            assert body["decision"]["category"] != "no_failure_detected", name

    class MissingSourceStateGateway:
        config = None

        def fetch_run(self, afk_run_id: str) -> Any:
            return SimpleNamespace(
                source_state=None,
                evidence=[],
                execution_bindings=[],
                uncertainties=[],
            )

    response = post_investigation(
        create_app(
            client=MissingSourceStateGateway(),
            investigation_model=ScriptedModel([copy.deepcopy(summary)]),
            clock=lambda: FIXED_NOW,
        )
    )
    body = response.json()
    assert response.status_code == 200
    assert validate_document(body) == "response"
    assert body["source_states"] == [
        {
            "source": "gateway",
            "status": "failed",
            "detail": "Gateway lookup returned an incomplete result.",
        }
    ]
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert any(
        item["topic"] == "evidence" and item["state"] == "not_established"
        for item in body["uncertainties"]
    )


def test_issue19_duplicate_evidence_id_contradictions_remain_explicit():
    first = make_evidence(
        "ev-gw-execution-exec-1",
        "gateway",
        "execution_status",
        "failed",
        execution_id="exec-1",
    )
    first["observed_at"] = "2026-12-18T03:38:00Z"
    second = copy.deepcopy(first)
    second["fact_value"] = "succeeded"
    second["observed_at"] = "2026-12-18T03:39:00Z"
    gateway = FakeGateway(
        GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=[first, second],
        )
    )
    model = ScriptedModel([summary_message()])
    response = post_investigation(make_app(gateway, None, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["decision"]["category"] == "conflicting_evidence"
    assert body["decision"]["recommended_action"] == "manual_review"
    assert body["failure_stage"] == {
        "status": "unknown",
        "value": None,
        "evidence_ids": [],
    }
    evidence_ids = [item["evidence_id"] for item in body["evidence"]]
    assert len(evidence_ids) == len(set(evidence_ids)) == 2
    assert {item["fact_value"] for item in body["evidence"]} == {
        "failed",
        "succeeded",
    }
    assert any(
        item["topic"] == "evidence"
        and item["state"] == "conflicting"
        and "duplicate evidence_id" in item.get("detail", "")
        for item in body["uncertainties"]
    )
    assert len(model.inputs[0]["evidence"]) == 2


def test_issue19_identical_repeated_observations_dedupe_to_freshest():
    old = make_evidence("ev-gw-run-old", "gateway", "run_status", "succeeded")
    old["observed_at"] = "2026-12-18T03:36:00Z"
    new = copy.deepcopy(old)
    new["evidence_id"] = "ev-gw-run-new"
    new["observed_at"] = "2026-12-18T03:37:00Z"
    gateway = FakeGateway(
        GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=[old, new],
        )
    )
    response = post_investigation(
        make_app(gateway, None, ScriptedModel([summary_message()]))
    )

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(body["evidence"]) == 1
    assert body["evidence"][0]["evidence_id"] == "ev-gw-run-new"
    assert body["evidence"][0]["observed_at"] == "2026-12-18T03:37:00Z"
    assert body["decision"]["category"] == "no_failure_detected"


def test_issue25_distinct_equal_status_awx_jobs_preserve_bindings_and_conflict():
    gateway = FakeGateway(
        GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=[make_evidence("ev-gw-run", "gateway", "run_status", "succeeded")],
        )
    )
    job_101 = make_evidence(
        "ev-awx-job-job-101",
        "awx",
        "execution_status",
        "succeeded",
        execution_id="exec-1",
    )
    job_101["source_link"] = "https://awx.example.invalid/api/v2/jobs/job-101/"
    job_101["observed_at"] = "2026-12-18T03:36:50Z"
    job_202 = make_evidence(
        "ev-awx-job-job-202",
        "awx",
        "execution_status",
        "succeeded",
        execution_id="exec-1",
    )
    job_202["source_link"] = "https://awx.example.invalid/api/v2/jobs/job-202/"
    job_202["observed_at"] = "2026-12-18T03:36:59Z"
    awx = FakeAwx(
        AwxFetchResult(
            source_state={"source": "awx", "status": "answered_with_match"},
            evidence=[job_101, job_202],
            execution_bindings=[
                {
                    "binding_id": "awx-binding-job-101",
                    "afk_run_id": RUN_ID,
                    "execution_id": "exec-1",
                    "job_id": "job-101",
                    "session_id": None,
                    "status": "established",
                    "source": "awx",
                    "source_link": job_101["source_link"],
                    "evidence_ids": ["ev-awx-job-job-101"],
                },
                {
                    "binding_id": "awx-binding-job-202",
                    "afk_run_id": RUN_ID,
                    "execution_id": "exec-1",
                    "job_id": "job-202",
                    "session_id": None,
                    "status": "established",
                    "source": "awx",
                    "source_link": job_202["source_link"],
                    "evidence_ids": ["ev-awx-job-job-202"],
                },
            ],
        )
    )
    response = post_investigation(
        make_app(gateway, awx, ScriptedModel([summary_message()]))
    )

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    evidence_ids = {item["evidence_id"] for item in body["evidence"]}
    assert {
        "ev-gw-run",
        "ev-awx-job-job-101",
        "ev-awx-job-job-202",
    } <= evidence_ids
    bindings = {item["binding_id"]: item for item in body["execution_bindings"]}
    assert bindings["awx-binding-job-101"]["evidence_ids"] == [
        "ev-awx-job-job-101"
    ]
    assert bindings["awx-binding-job-202"]["evidence_ids"] == [
        "ev-awx-job-job-202"
    ]
    assert body["decision"]["category"] == "conflicting_evidence"
    assert body["decision"]["recommended_action"] == "manual_review"
    assert body["decision"]["rule_id"] == "conflict.fail_closed"
    assert body["failure_stage"]["status"] == "unknown"


def test_issue25_exact_duplicate_job_observations_still_collapse_to_freshest():
    job_link = "https://awx.example.invalid/api/v2/jobs/job-101/"
    old = make_evidence(
        "ev-awx-job-job-101-old",
        "awx",
        "execution_status",
        "succeeded",
        execution_id="exec-1",
    )
    old["source_link"] = job_link
    old["observed_at"] = "2026-12-18T03:36:50Z"
    new = copy.deepcopy(old)
    new["evidence_id"] = "ev-awx-job-job-101"
    new["observed_at"] = "2026-12-18T03:36:59Z"
    awx = FakeAwx(
        AwxFetchResult(
            source_state={"source": "awx", "status": "answered_with_match"},
            evidence=[old, new],
            execution_bindings=[
                {
                    "binding_id": "awx-binding-job-101",
                    "afk_run_id": RUN_ID,
                    "execution_id": "exec-1",
                    "job_id": "job-101",
                    "session_id": None,
                    "status": "established",
                    "source": "awx",
                    "source_link": job_link,
                    "evidence_ids": ["ev-awx-job-job-101"],
                }
            ],
        )
    )
    response = post_investigation(
        make_app(FakeGateway(), awx, ScriptedModel([summary_message()]))
    )

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    awx_evidence = [item for item in body["evidence"] if item["source"] == "awx"]
    assert len(awx_evidence) == 1
    assert awx_evidence[0]["evidence_id"] == "ev-awx-job-job-101"
    assert awx_evidence[0]["observed_at"] == "2026-12-18T03:36:59Z"
    assert body["decision"]["category"] == "no_failure_detected"


def test_issue25_cap_preserves_conflicting_job_bindings_and_evidence_refs():
    filler = [
        make_evidence(
            "ev-awx-job-filler-{}".format(index),
            "awx",
            "execution_status",
            "succeeded",
            execution_id="exec-filler-{}".format(index),
        )
        for index in range(55)
    ]
    job_101 = make_evidence(
        "ev-awx-job-conflict-101",
        "awx",
        "execution_status",
        "succeeded",
        execution_id="exec-conflict",
    )
    job_101["source_link"] = "https://awx.example.invalid/api/v2/jobs/conflict-101/"
    job_202 = make_evidence(
        "ev-awx-job-conflict-202",
        "awx",
        "execution_status",
        "succeeded",
        execution_id="exec-conflict",
    )
    job_202["source_link"] = "https://awx.example.invalid/api/v2/jobs/conflict-202/"
    bindings = [
        {
            "binding_id": "awx-binding-conflict-101",
            "afk_run_id": RUN_ID,
            "execution_id": "exec-conflict",
            "job_id": "conflict-101",
            "session_id": None,
            "status": "established",
            "source": "awx",
            "source_link": job_101["source_link"],
            "evidence_ids": ["ev-awx-job-conflict-101"],
        },
        {
            "binding_id": "awx-binding-conflict-202",
            "afk_run_id": RUN_ID,
            "execution_id": "exec-conflict",
            "job_id": "conflict-202",
            "session_id": None,
            "status": "established",
            "source": "awx",
            "source_link": job_202["source_link"],
            "evidence_ids": ["ev-awx-job-conflict-202"],
        },
    ]

    kept, filtered_bindings, uncertainties = bound_evidence(
        filler + [job_101, job_202], bindings, []
    )

    kept_ids = {item["evidence_id"] for item in kept}
    assert len(kept) == 50
    assert {
        "ev-awx-job-conflict-101",
        "ev-awx-job-conflict-202",
    } <= kept_ids
    by_id = {item["binding_id"]: item for item in filtered_bindings}
    assert by_id["awx-binding-conflict-101"]["evidence_ids"] == [
        "ev-awx-job-conflict-101"
    ]
    assert by_id["awx-binding-conflict-202"]["evidence_ids"] == [
        "ev-awx-job-conflict-202"
    ]
    assert uncertainties == []


def test_issue19_failed_then_recovered_execution_remains_distinct_and_failed():
    gateway_failed = make_evidence(
        "ev-gw-execution-exec-1",
        "gateway",
        "execution_status",
        "failed",
        execution_id="exec-1",
    )
    gateway_recovered = make_evidence(
        "ev-gw-execution-exec-2",
        "gateway",
        "execution_status",
        "succeeded",
        execution_id="exec-2",
    )
    gateway_recovered["observed_at"] = "2026-12-18T03:39:45Z"
    gateway = FakeGateway(
        GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=[gateway_failed, gateway_recovered],
            execution_bindings=[
                {
                    "binding_id": "binding-2",
                    "afk_run_id": RUN_ID,
                    "execution_id": "exec-2",
                    "job_id": "102",
                    "session_id": None,
                    "status": "established",
                    "source": "gateway",
                    "source_link": "https://gateway.example.invalid/binding/2",
                    "evidence_ids": ["ev-gw-execution-exec-2"],
                }
            ],
        )
    )
    awx_failed = make_evidence(
        "ev-awx-job-job-101",
        "awx",
        "execution_status",
        "failed",
        execution_id="exec-1",
    )
    awx_failed["observed_at"] = "2026-12-18T03:38:30Z"
    awx_recovered = make_evidence(
        "ev-awx-job-job-102",
        "awx",
        "execution_status",
        "succeeded",
        execution_id="exec-2",
    )
    awx_recovered["observed_at"] = "2026-12-18T03:39:45Z"
    awx = FakeAwx(
        AwxFetchResult(
            source_state={"source": "awx", "status": "answered_with_match"},
            evidence=[awx_failed, awx_recovered],
            execution_bindings=[],
        )
    )
    model = ScriptedModel(
        [
            summary_message(
                findings=[
                    {
                        "text": "Execution exec-1 failed while exec-2 recovered.",
                        "evidence_ids": [
                            "ev-awx-job-job-101",
                            "ev-gw-execution-exec-1",
                        ],
                    }
                ]
            )
        ]
    )
    response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["decision"]["category"] == "failure_detected"
    assert body["failure_stage"] == {
        "status": "established",
        "value": "execution",
        "evidence_ids": [
            "ev-awx-job-job-101",
            "ev-gw-execution-exec-1",
        ],
    }
    assert {item["evidence_id"] for item in body["evidence"]} == {
        "ev-gw-execution-exec-1",
        "ev-gw-execution-exec-2",
        "ev-awx-job-job-101",
        "ev-awx-job-job-102",
    }
    identities = {
        (item["identity"]["execution_id"], item["fact_value"])
        for item in body["evidence"]
    }
    assert identities == {("exec-1", "failed"), ("exec-2", "succeeded")}
    assert body["summary"]["status"] == "ok"


def test_issue19_cap_preserves_decision_critical_evidence_and_fails_closed_on_overflow():
    successes = [
        make_evidence(
            "ev-gw-execution-exec-{}".format(index),
            "gateway",
            "execution_status",
            "succeeded",
            execution_id="exec-{}".format(index),
        )
        for index in range(59)
    ]
    failed = make_evidence(
        "ev-gw-execution-exec-failed",
        "gateway",
        "execution_status",
        "failed",
        execution_id="exec-failed",
    )
    gateway = FakeGateway(
        GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=successes + [failed],
        )
    )
    response = post_investigation(
        make_app(gateway, NothingAwx(), ScriptedModel([summary_message()]))
    )

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(body["evidence"]) == 50
    kept_ids = {item["evidence_id"] for item in body["evidence"]}
    assert "ev-gw-execution-exec-failed" in kept_ids
    assert body["decision"]["category"] == "failure_detected"
    assert body["failure_stage"]["value"] == "execution"
    assert "ev-gw-execution-exec-failed" in body["failure_stage"]["evidence_ids"]

    all_failed = [
        make_evidence(
            "ev-gw-execution-exec-{}".format(index),
            "gateway",
            "execution_status",
            "failed",
            execution_id="exec-{}".format(index),
        )
        for index in range(60)
    ]
    overflow_gateway = FakeGateway(
        GatewayFetchResult(
            source_state={"source": "gateway", "status": "answered_with_match"},
            evidence=all_failed,
        )
    )
    overflow = post_investigation(
        make_app(overflow_gateway, None, ScriptedModel([summary_message()]))
    )
    overflow_body = overflow.json()
    assert overflow.status_code == 200
    assert validate_document(overflow_body) == "response"
    assert len(overflow_body["evidence"]) == 50
    assert overflow_body["decision"]["category"] == "conflicting_evidence"
    assert overflow_body["decision"]["recommended_action"] == "manual_review"
    assert overflow_body["failure_stage"]["status"] == "unknown"
    assert any(
        item["topic"] == "evidence"
        and item["state"] == "conflicting"
        and "fails closed" in item.get("detail", "")
        for item in overflow_body["uncertainties"]
    )


def test_bound_evidence_prioritizes_noncritical_baseline_over_supplemental_results():
    critical = [
        make_evidence(
            "crit-{}".format(index),
            "gateway",
            "failure_stage",
            "critical-{}".format(index),
            execution_id="exec-crit-{}".format(index),
        )
        for index in range(45)
    ]
    baseline = [
        make_evidence(
            "base-{}".format(index),
            "awx",
            "execution_status",
            "succeeded",
            execution_id="exec-base-{}".format(index),
        )
        for index in range(3)
    ]
    supplemental = [
        make_evidence(
            "supp-{}".format(index),
            "awx",
            "inspection_result",
            "supplemental-{}".format(index),
        )
        for index in range(10)
    ]
    kept, bindings, uncertainties = bound_evidence(
        critical + baseline + supplemental, [], []
    )

    kept_ids = {item["evidence_id"] for item in kept}
    assert len(kept) == 50
    assert len(kept_ids) == 50
    assert {item["evidence_id"] for item in critical} <= kept_ids
    assert {item["evidence_id"] for item in baseline} <= kept_ids
    kept_supplemental = [
        item for item in kept if item.get("fact_kind") == "inspection_result"
    ]
    assert len(kept_supplemental) == 2
    assert bindings == []
    assert uncertainties == []


def test_bound_evidence_handles_missing_and_non_string_binding_ids_without_collapse():
    evidence = [
        make_evidence(
            "ev-awx-job-101",
            "awx",
            "execution_status",
            "succeeded",
            execution_id="exec-1",
        )
    ]
    missing_one = {
        "afk_run_id": RUN_ID,
        "execution_id": "exec-1",
        "status": "established",
        "evidence_ids": ["ev-awx-job-101"],
    }
    missing_two = copy.deepcopy(missing_one)
    non_string = dict(missing_one, binding_id=123)
    null_id = dict(missing_one, binding_id=None)
    identical_binding = dict(missing_one, binding_id="binding-1")
    duplicate_identical = copy.deepcopy(identical_binding)

    kept, filtered_bindings, uncertainties = bound_evidence(
        evidence,
        [
            missing_one,
            missing_two,
            non_string,
            null_id,
            identical_binding,
            duplicate_identical,
        ],
        [],
    )

    assert len(kept) == 1
    assert uncertainties == []
    assert len(filtered_bindings) == 5
    assert sum(1 for item in filtered_bindings if "binding_id" not in item) == 2
    assert (
        sum(1 for item in filtered_bindings if item.get("binding_id") == 123) == 1
    )
    assert (
        sum(
            1
            for item in filtered_bindings
            if "binding_id" in item and item["binding_id"] is None
        )
        == 1
    )
    assert (
        sum(
            1
            for item in filtered_bindings
            if item.get("binding_id") == "binding-1"
        )
        == 1
    )
    assert all(
        item["evidence_ids"] == ["ev-awx-job-101"] for item in filtered_bindings
    )


class NothingAwx(FakeAwx):
    def __init__(self) -> None:
        super().__init__(
            AwxFetchResult(
                source_state={
                    "source": "awx",
                    "status": "answered_no_match",
                    "detail": "AWX returned no match.",
                }
            )
        )


def test_graph_fabricated_summary_claims_are_advisory_and_cannot_change_decisions():
    gateway = FakeGateway()
    awx = FakeAwx()
    baseline = post_investigation(make_app(gateway, awx)).json()
    assert baseline["summary"]["status"] == "unavailable"
    assert baseline["summary"]["failure"]["code"] == "not_configured"
    assert baseline["decision"]["category"] == "failure_detected"

    gateway.calls = 0
    awx.calls = 0
    fabricated_claim = "The AWX job succeeded and the run completed cleanly."
    model = ScriptedModel(
        [
            summary_message(
                findings=[
                    {
                        "text": fabricated_claim,
                        "evidence_ids": ["ev-awx-job-101", "ev-gw-run"],
                    }
                ],
                hypotheses=[
                    {
                        "text": "No failure occurred in this run.",
                        "confirmed": False,
                    }
                ],
                next_checks=[{"text": "No further investigation is needed."}],
            )
        ]
    )
    response = post_investigation(make_app(gateway, awx, model))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    # Only citation IDs are validated; support for the claim is not checked.
    assert body["summary"]["status"] == "ok"
    assert body["summary"]["findings"] == [
        {"text": fabricated_claim, "evidence_ids": ["ev-awx-job-101", "ev-gw-run"]}
    ]
    # Fabricated advisory claims cannot change deterministic fields.
    for field in (
        "decision",
        "failure_stage",
        "evidence",
        "execution_bindings",
        "source_states",
        "uncertainties",
    ):
        assert body[field] == baseline[field]
    assert body["decision"]["category"] == "failure_detected"
    assert body["decision"]["recommended_action"] == "inspect_failure"
    assert body["decision"]["advisory_only"] is True
    assert body["decision"]["authorizes_action"] is False
    assert body["failure_stage"] == {
        "status": "established",
        "value": "execution",
        "evidence_ids": ["ev-awx-job-101"],
    }


def test_graph_mixed_unknown_citation_rejects_summary_as_ungrounded():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel(
        [
            summary_message(
                findings=[
                    {
                        "text": "The AWX job failed.",
                        "evidence_ids": ["ev-awx-job-101", "ev-ghost"],
                    }
                ],
                hypotheses=[
                    {"text": "The upstream failed.", "confirmed": False}
                ],
                next_checks=[{"text": "Inspect AWX job output."}],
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
    assert body["summary"]["hypotheses"] == []
    assert body["summary"]["next_checks"] == []
    assert body["decision"]["category"] == "failure_detected"
    assert body["failure_stage"]["value"] == "execution"


MODEL_NAME = "test-model"
MODEL_KEY = "test-summary-model-key-not-live-credential"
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


class _ModelStubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ModelStubServer:
    """Local offline OpenAI-compatible endpoint for summary/explanation tests."""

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

        self._server = _ModelStubHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="graph-model-stub", daemon=True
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


def tool_call_completion(
    name: str = "opencode_runner", arguments: str = "{}"
) -> Dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1766000000,
        "model": MODEL_NAME,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": name, "arguments": arguments},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def clear_model_env(monkeypatch: Any) -> None:
    names = (
        "AFK_INVESTIGATION_PROVIDER",
        "AFK_INVESTIGATION_MODEL",
    ) + tuple(EXPLANATION_ENV_VARS)
    for name in names:
        monkeypatch.delenv(name, raising=False)


def configure_investigation_env(
    monkeypatch: Any,
    provider: str,
    base_url: Optional[str],
    *,
    model: str = MODEL_NAME,
    api_key: str = MODEL_KEY,
) -> None:
    clear_model_env(monkeypatch)
    monkeypatch.setenv("AFK_INVESTIGATION_PROVIDER", provider)
    monkeypatch.setenv("AFK_INVESTIGATION_MODEL", model)
    base_var, key_var = PROVIDER_ENV_NAMES[provider]
    if base_url is not None:
        monkeypatch.setenv(base_var, base_url)
    monkeypatch.setenv(key_var, api_key)


def configure_explanation_env(
    monkeypatch: Any,
    provider: str,
    base_url: Optional[str],
    *,
    model: str = MODEL_NAME,
    api_key: str = MODEL_KEY,
) -> None:
    monkeypatch.setenv("AFK_EXPLANATION_PROVIDER", provider)
    monkeypatch.setenv("AFK_EXPLANATION_MODEL", model)
    base_var, key_var = PROVIDER_ENV_NAMES[provider]
    if base_url is not None:
        monkeypatch.setenv(base_var, base_url)
    monkeypatch.setenv(key_var, api_key)


def is_explanation_request(record: Dict[str, Any]) -> bool:
    payload = json.loads(record["body"].decode("utf-8"))
    messages = payload.get("messages", [])
    text = "\n".join(
        str(item.get("content", "")) for item in messages if isinstance(item, dict)
    )
    return "deterministic investigation result" in text


def assert_opaque_session(session: Any) -> None:
    assert isinstance(session, str)
    assert re.fullmatch(r"[0-9a-f]{32}", session) is not None
    assert MODEL_KEY not in session


def test_opencode_go_summary_headers_go_path_and_redaction(monkeypatch, caplog):
    clear_model_env(monkeypatch)
    baseline = post_investigation(make_app(FakeGateway(), FakeAwx())).json()
    assert baseline["summary"]["failure"]["code"] == "not_configured"

    def model_respond(record: Dict[str, Any]) -> Any:
        return 200, chat_completion(SUMMARY_OK_CONTENT)

    with ModelStubServer(model_respond) as model_stub:
        configure_investigation_env(
            monkeypatch,
            "opencode_go",
            model_stub.base_url + "/inference/go/openai/v1",
        )
        with caplog.at_level(logging.DEBUG):
            response = post_investigation(make_app(FakeGateway(), FakeAwx()))
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        assert body["summary"]["status"] == "ok"
        for field in (
            "decision",
            "failure_stage",
            "evidence",
            "execution_bindings",
            "source_states",
            "uncertainties",
        ):
            assert body[field] == baseline[field]
        assert len(model_stub.requests) == 1
        request = model_stub.requests[0]
        assert request["path"] == "/inference/go/openai/v1/chat/completions"
        assert request["headers"]["authorization"] == "Bearer {}".format(MODEL_KEY)
        session = request["headers"].get("x-opencode-session")
        assert_opaque_session(session)
        user_agent = request["headers"].get("user-agent", "")
        assert user_agent == application_user_agent()
        assert user_agent.startswith("langchain-afk-investigator/")
        assert "OpenAI/Python" not in user_agent
        assert "httpx" not in user_agent.lower()
        assert session not in response.text
        assert session not in caplog.text
        assert MODEL_KEY not in response.text
        assert MODEL_KEY not in caplog.text
        assert model_stub.base_url not in response.text
        assert model_stub.base_url not in caplog.text

    canonical_config = investigation_config_from_env(
        {
            "AFK_INVESTIGATION_PROVIDER": "opencode_go",
            "AFK_INVESTIGATION_MODEL": MODEL_NAME,
            "OPENCODE_GO_API_KEY": MODEL_KEY,
        }
    )
    assert canonical_config.base_url is None
    resolved_canonical, canonical_provider, _, canonical_failure = (
        resolve_provider_config(canonical_config)
    )
    assert canonical_failure is None
    assert canonical_provider == "opencode_go"
    assert resolved_canonical is not None
    assert resolved_canonical.base_url == OPENCODE_GO_CANONICAL_BASE_URL
    override_url = "http://127.0.0.1:9/v1"
    override_config = investigation_config_from_env(
        {
            "AFK_INVESTIGATION_PROVIDER": "opencode_go",
            "AFK_INVESTIGATION_MODEL": MODEL_NAME,
            "OPENCODE_GO_BASE_URL": override_url,
            "OPENCODE_GO_API_KEY": MODEL_KEY,
        }
    )
    assert override_config.base_url == override_url
    resolved_override, _, _, override_failure = resolve_provider_config(
        override_config
    )
    assert override_failure is None
    assert resolved_override is not None
    assert resolved_override.base_url == override_url


def test_langchain_investigation_model_opencode_go_defaults_to_canonical_base_url():
    model = LangChainInvestigationModel(
        ExplanationConfig(
            provider="opencode_go", model=MODEL_NAME, api_key=MODEL_KEY
        )
    )
    assert model.provider == "opencode_go"
    assert model.uses_opencode_go_transport is True
    assert model._failure is None
    assert model._resolved is not None
    assert model._resolved.base_url == OPENCODE_GO_CANONICAL_BASE_URL

    alias_model = LangChainInvestigationModel(
        ExplanationConfig(
            provider="opencode", model=MODEL_NAME, api_key=MODEL_KEY
        )
    )
    assert alias_model.provider == "opencode_go"
    assert alias_model.uses_opencode_go_transport is True


@pytest.mark.parametrize(
    "config",
    [
        ExplanationConfig(
            provider="opencode_go", model=None, api_key=MODEL_KEY
        ),
        ExplanationConfig(provider="opencode_go", model=MODEL_NAME),
        ExplanationConfig(
            provider="opencode_go",
            model="invalid model name",
            api_key=MODEL_KEY,
        ),
        ExplanationConfig(
            provider="opencode_go",
            model=MODEL_NAME,
            base_url="not-a-valid-base-url",
            api_key=MODEL_KEY,
        ),
    ],
)
def test_invalid_opencode_go_config_does_not_use_go_transport(config):
    model = LangChainInvestigationModel(config)
    assert model.provider == "opencode_go"
    assert model.uses_opencode_go_transport is False


@pytest.mark.parametrize(
    "config",
    [
        ExplanationConfig(
            provider="openai",
            model=MODEL_NAME,
            base_url="https://openai.example.invalid/v1",
            api_key=MODEL_KEY,
        ),
        ExplanationConfig(
            provider="openrouter",
            model=MODEL_NAME,
            base_url="https://openrouter.example.invalid/v1",
            api_key=MODEL_KEY,
        ),
        ExplanationConfig(provider="none"),
    ],
)
def test_non_opencode_go_model_does_not_use_go_transport(config):
    model = LangChainInvestigationModel(config)
    assert model.uses_opencode_go_transport is False


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "AFK_INVESTIGATION_PROVIDER": "opencode_go",
            "AFK_INVESTIGATION_MODEL": MODEL_NAME,
        },
        {"AFK_INVESTIGATION_PROVIDER": "opencode_go"},
        {
            "AFK_INVESTIGATION_PROVIDER": "opencode_go",
            "AFK_INVESTIGATION_MODEL": "invalid model name",
            "OPENCODE_GO_API_KEY": MODEL_KEY,
        },
        {
            "AFK_INVESTIGATION_PROVIDER": "opencode_go",
            "AFK_INVESTIGATION_MODEL": MODEL_NAME,
            "OPENCODE_GO_BASE_URL": "not-a-valid-base-url",
            "OPENCODE_GO_API_KEY": MODEL_KEY,
        },
    ],
)
def test_invalid_opencode_go_summary_config_does_not_mint_session(
    monkeypatch, overrides
):
    clear_model_env(monkeypatch)
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)

    def unexpected_session() -> str:
        raise AssertionError(
            "invalid OpenCode Go summary config must not mint a session"
        )

    monkeypatch.setattr(
        graph_module, "new_conversation_session_id", unexpected_session
    )
    response = post_investigation(make_app(FakeGateway(), FakeAwx()))
    body = response.json()
    assert response.status_code == 200
    assert validate_document(body) == "response"
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "invalid_configuration"


def test_opencode_go_summary_session_stable_across_turns_and_distinct_per_investigation(
    monkeypatch, caplog
):
    clear_model_env(monkeypatch)
    minted_sessions: List[str] = []
    real_new_session = graph_module.new_conversation_session_id

    def counting_new_session() -> str:
        value = real_new_session()
        minted_sessions.append(value)
        return value

    monkeypatch.setattr(
        graph_module, "new_conversation_session_id", counting_new_session
    )
    calls = {"count": 0}

    def model_respond(record: Dict[str, Any]) -> Any:
        calls["count"] += 1
        if calls["count"] % 2 == 1:
            return 200, tool_call_completion()
        return 200, chat_completion(SUMMARY_OK_CONTENT)

    with ModelStubServer(model_respond) as model_stub:
        configure_investigation_env(
            monkeypatch, "opencode_go", model_stub.base_url + "/v1"
        )
        app = make_app(FakeGateway(), FakeAwx())
        with caplog.at_level(logging.DEBUG), TestClient(app) as client:
            first = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
            second = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
        first_body = first.json()
        second_body = second.json()
        assert first.status_code == 200
        assert second.status_code == 200
        assert validate_document(first_body) == "response"
        assert validate_document(second_body) == "response"
        assert first_body["summary"]["status"] == "ok"
        assert second_body["summary"]["status"] == "ok"
        assert len(first_body["inspections"]) == 1
        assert len(second_body["inspections"]) == 1
        assert len(model_stub.requests) == 4
        sessions = [
            request["headers"].get("x-opencode-session")
            for request in model_stub.requests
        ]
        for session in sessions:
            assert_opaque_session(session)
        # Multiple model turns within one summary conversation share a session.
        assert sessions[0] == sessions[1]
        assert sessions[2] == sessions[3]
        # Separate investigations never share a summary session.
        assert sessions[0] != sessions[2]
        assert len(set(sessions)) == 2
        # Exactly one fresh summary session is minted per investigation.
        assert len(minted_sessions) == 2
        assert set(minted_sessions) == set(sessions)
        for request in model_stub.requests:
            headers = request["headers"]
            assert headers["authorization"] == "Bearer {}".format(MODEL_KEY)
            user_agent = headers.get("user-agent", "")
            assert user_agent == application_user_agent()
            assert user_agent.startswith("langchain-afk-investigator/")
            assert "OpenAI/Python" not in user_agent
        for session in sessions:
            assert session not in first.text
            assert session not in second.text
            assert session not in caplog.text
        assert MODEL_KEY not in first.text
        assert MODEL_KEY not in second.text
        assert MODEL_KEY not in caplog.text
        assert model_stub.base_url not in first.text
        assert model_stub.base_url not in second.text
        assert model_stub.base_url not in caplog.text


def test_opencode_go_summary_and_explanation_sessions_are_distinct(
    monkeypatch, caplog
):
    clear_model_env(monkeypatch)

    def model_respond(record: Dict[str, Any]) -> Any:
        if is_explanation_request(record):
            return 200, chat_completion(EXPLANATION_OK_TEXT)
        return 200, chat_completion(SUMMARY_OK_CONTENT)

    with ModelStubServer(model_respond) as model_stub:
        base_url = model_stub.base_url + "/inference/go/openai/v1"
        configure_investigation_env(monkeypatch, "opencode_go", base_url)
        configure_explanation_env(monkeypatch, "opencode_go", base_url)
        app = make_app(FakeGateway(), FakeAwx())
        with caplog.at_level(logging.DEBUG), TestClient(app) as client:
            first = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
            second = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
        first_body = first.json()
        second_body = second.json()
        assert first.status_code == 200
        assert second.status_code == 200
        assert validate_document(first_body) == "response"
        assert validate_document(second_body) == "response"
        assert first_body["summary"]["status"] == "ok"
        assert second_body["summary"]["status"] == "ok"
        assert first_body["explanation"]["status"] == "ok"
        assert second_body["explanation"]["status"] == "ok"
        assert len(model_stub.requests) == 4
        summary_requests = [
            request
            for request in model_stub.requests
            if not is_explanation_request(request)
        ]
        explanation_requests = [
            request for request in model_stub.requests if is_explanation_request(request)
        ]
        assert len(summary_requests) == 2
        assert len(explanation_requests) == 2
        for request in model_stub.requests:
            assert request["path"] == "/inference/go/openai/v1/chat/completions"
            headers = request["headers"]
            assert headers["authorization"] == "Bearer {}".format(MODEL_KEY)
            assert_opaque_session(headers.get("x-opencode-session"))
            assert headers.get("user-agent") == application_user_agent()
        summary_sessions = [
            request["headers"].get("x-opencode-session")
            for request in summary_requests
        ]
        explanation_sessions = [
            request["headers"].get("x-opencode-session")
            for request in explanation_requests
        ]
        assert summary_sessions[0] != summary_sessions[1]
        assert explanation_sessions[0] != explanation_sessions[1]
        assert summary_sessions[0] != explanation_sessions[0]
        assert summary_sessions[1] != explanation_sessions[1]
        all_sessions = set(summary_sessions) | set(explanation_sessions)
        assert len(all_sessions) == 4
        for session in all_sessions:
            assert session not in first.text
            assert session not in second.text
            assert session not in caplog.text
        for secret in (MODEL_KEY, model_stub.base_url):
            assert secret not in first.text
            assert secret not in second.text
            assert secret not in caplog.text


class _CapturingStateGraph:
    def __init__(self, captured: Dict[str, Any]) -> None:
        self.captured = captured

    async def ainvoke(self, initial: Dict[str, Any]) -> Dict[str, Any]:
        self.captured.update(initial)
        return {}


def test_summary_conversation_session_state_is_only_set_for_opencode_go(
    monkeypatch,
):
    minted: List[str] = []
    real_new_session = graph_module.new_conversation_session_id

    def counting_new_session() -> str:
        value = real_new_session()
        minted.append(value)
        return value

    monkeypatch.setattr(
        graph_module, "new_conversation_session_id", counting_new_session
    )

    def capture_initial(model: Any) -> Dict[str, Any]:
        captured: Dict[str, Any] = {}
        investigator = GraphInvestigator(FakeGateway(), FakeAwx(), model=model)
        monkeypatch.setattr(
            investigator,
            "_build_graph",
            lambda: _CapturingStateGraph(captured),
        )
        asyncio.run(investigator.investigate(RUN_ID, RequestBudget(30.0)))
        return captured

    captured = capture_initial(None)
    assert captured["conversation_session_id"] is None
    assert minted == []

    for provider in ("openai", "openrouter"):
        model = LangChainInvestigationModel(
            ExplanationConfig(
                provider=provider,
                model=MODEL_NAME,
                base_url="https://{}.example.invalid/v1".format(provider),
                api_key=MODEL_KEY,
            )
        )
        assert model.provider == provider
        captured = capture_initial(model)
        assert captured["conversation_session_id"] is None
        assert minted == []

    go_model = LangChainInvestigationModel(
        ExplanationConfig(
            provider="opencode_go", model=MODEL_NAME, api_key=MODEL_KEY
        )
    )
    assert go_model.provider == "opencode_go"
    captured = capture_initial(go_model)
    assert_opaque_session(captured["conversation_session_id"])
    assert minted == [captured["conversation_session_id"]]


def test_non_opencode_go_summary_paths_do_not_mint_sessions(monkeypatch):
    def unexpected_session() -> str:
        raise AssertionError(
            "conversation session must only be minted for OpenCode Go"
        )

    monkeypatch.setattr(
        graph_module, "new_conversation_session_id", unexpected_session
    )
    clear_model_env(monkeypatch)

    response = post_investigation(make_app(FakeGateway(), FakeAwx()))
    body = response.json()
    assert response.status_code == 200
    assert validate_document(body) == "response"
    assert body["summary"]["status"] == "unavailable"

    class CustomModel:
        async def ainvoke(self, payload: Dict[str, Any]) -> Any:
            return summary_message()

    response = post_investigation(
        make_app(FakeGateway(), FakeAwx(), model=CustomModel())
    )
    body = response.json()
    assert response.status_code == 200
    assert validate_document(body) == "response"
    assert body["summary"]["status"] == "ok"


@pytest.mark.parametrize("provider", ["openai", "openrouter"])
def test_openai_and_openrouter_summary_requests_keep_unchanged_headers(
    monkeypatch, provider
):
    clear_model_env(monkeypatch)

    def unexpected_session() -> str:
        raise AssertionError(
            "conversation session must only be minted for OpenCode Go"
        )

    monkeypatch.setattr(
        graph_module, "new_conversation_session_id", unexpected_session
    )

    def model_respond(record: Dict[str, Any]) -> Any:
        return 200, chat_completion(SUMMARY_OK_CONTENT)

    with ModelStubServer(model_respond) as model_stub:
        configure_investigation_env(
            monkeypatch, provider, model_stub.base_url + "/v1"
        )
        response = post_investigation(make_app(FakeGateway(), FakeAwx()))
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        assert body["summary"]["status"] == "ok"
        assert len(model_stub.requests) == 1
        request = model_stub.requests[0]
        assert request["path"] == "/v1/chat/completions"
        assert request["headers"]["authorization"] == "Bearer {}".format(MODEL_KEY)
        assert "x-opencode-session" not in request["headers"]
        user_agent = request["headers"].get("user-agent", "")
        assert not user_agent.startswith("langchain-afk-investigator/")


def test_opencode_go_summary_failure_timeout_and_redaction(monkeypatch, caplog):
    clear_model_env(monkeypatch)
    baseline = post_investigation(make_app(FakeGateway(), FakeAwx())).json()

    def error_model(record: Dict[str, Any]) -> Any:
        session = record["headers"].get("x-opencode-session", "")
        message = "bad key {} path {} session {}".format(
            MODEL_KEY, record.get("path"), session
        )
        return 401, {
            "error": {"message": message, "type": "invalid_request_error"}
        }

    with ModelStubServer(error_model) as model_stub:
        configure_investigation_env(
            monkeypatch, "opencode_go", model_stub.base_url + "/v1"
        )
        with caplog.at_level(logging.DEBUG):
            response = post_investigation(make_app(FakeGateway(), FakeAwx()))
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        for field in (
            "decision",
            "failure_stage",
            "evidence",
            "execution_bindings",
            "source_states",
            "uncertainties",
        ):
            assert body[field] == baseline[field]
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] == "credential_rejected"
        assert body["summary"]["findings"] == []
        assert len(model_stub.requests) == 1
        session = model_stub.requests[0]["headers"].get("x-opencode-session")
        assert_opaque_session(session)
        for leaked in (session, MODEL_KEY, model_stub.base_url, "bad key"):
            assert leaked not in response.text
            assert leaked not in caplog.text

    def slow_model(record: Dict[str, Any]) -> Any:
        return 200, chat_completion(SUMMARY_OK_CONTENT), 2.0

    with ModelStubServer(slow_model) as model_stub:
        configure_investigation_env(
            monkeypatch, "opencode_go", model_stub.base_url + "/v1"
        )
        with caplog.at_level(logging.DEBUG):
            response, elapsed = post_investigation_timed(
                make_app(FakeGateway(), FakeAwx(), deadline_seconds=0.4)
            )
        assert elapsed < 0.4 + 0.6, elapsed
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        for field in (
            "decision",
            "failure_stage",
            "evidence",
            "execution_bindings",
            "source_states",
            "uncertainties",
        ):
            assert body[field] == baseline[field]
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] in (
            "timed_out",
            "deadline_exceeded",
        )
        assert len(model_stub.requests) == 1
        session = model_stub.requests[0]["headers"].get("x-opencode-session")
        assert_opaque_session(session)
        for leaked in (session, MODEL_KEY, model_stub.base_url):
            assert leaked not in response.text
            assert leaked not in caplog.text


@pytest.mark.parametrize("leak_kind", ["api_key", "session"])
def test_opencode_go_summary_guardrail_rejects_echoed_key_and_session(
    monkeypatch, caplog, leak_kind
):
    clear_model_env(monkeypatch)
    baseline = post_investigation(make_app(FakeGateway(), FakeAwx())).json()

    def echo_model(record: Dict[str, Any]) -> Any:
        session = record["headers"].get("x-opencode-session", "")
        leaked = MODEL_KEY if leak_kind == "api_key" else session
        content = json.dumps(
            {
                "findings": [
                    {
                        "text": "Echoed value {} in summary text.".format(leaked),
                        "evidence_ids": ["ev-awx-job-101"],
                    }
                ],
                "hypotheses": [],
                "next_checks": [],
            }
        )
        return 200, chat_completion(content)

    with ModelStubServer(echo_model) as model_stub:
        configure_investigation_env(
            monkeypatch, "opencode_go", model_stub.base_url + "/v1"
        )
        with caplog.at_level(logging.DEBUG):
            response = post_investigation(make_app(FakeGateway(), FakeAwx()))
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        for field in (
            "decision",
            "failure_stage",
            "evidence",
            "execution_bindings",
            "source_states",
            "uncertainties",
        ):
            assert body[field] == baseline[field]
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] == "policy_violation"
        assert body["summary"]["findings"] == []
        assert len(model_stub.requests) == 1
        session = model_stub.requests[0]["headers"].get("x-opencode-session")
        assert_opaque_session(session)
        for leaked in (session, MODEL_KEY, model_stub.base_url):
            assert leaked not in response.text
            assert leaked not in caplog.text


def _provider_diagnostic_events_from_caplog(caplog: Any) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for record in caplog.records:
        if record.name != "afk_investigator.diagnostics":
            continue
        try:
            parsed = json.loads(record.getMessage())
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("event") == "provider_diagnostic":
            events.append(parsed)
    return events


def _summary_events_from_caplog(caplog: Any) -> List[Dict[str, Any]]:
    return [
        event
        for event in _provider_diagnostic_events_from_caplog(caplog)
        if event.get("operation") == "summary"
    ]


def test_issue52_openrouter_gemini_provider_summary_path_and_structured_output(
    caplog,
):
    caplog.set_level(logging.DEBUG)
    baseline_with_awx = post_investigation(make_app(FakeGateway(), FakeAwx())).json()
    baseline_gateway_only = post_investigation(make_app(FakeGateway(), None)).json()
    valid_summary = json.dumps(
        {
            "findings": [
                {
                    "text": "Gateway reports a successful run.",
                    "evidence_ids": ["ev-gw-run"],
                }
            ],
            "hypotheses": [],
            "next_checks": [{"text": "Inspect Gateway evidence only."}],
        }
    )
    contents = [
        "Here is the structured summary:\n```json\n"
        + valid_summary
        + "\n```\n",
        "Summary follows.\n" + valid_summary,
    ]

    def respond(record: Dict[str, Any]) -> Any:
        del record
        return 200, chat_completion(contents.pop(0))

    with ModelStubServer(respond) as model_stub:
        model = LangChainInvestigationModel(
            ExplanationConfig(
                provider="openrouter",
                model="google/gemini-2.5-flash-lite",
                base_url=model_stub.base_url + "/v1",
                api_key=MODEL_KEY,
            )
        )
        caplog.clear()
        with_awx = post_investigation(
            make_app(FakeGateway(), FakeAwx(), model=model)
        )
        with_awx_body = with_awx.json()
        assert with_awx.status_code == 200
        assert validate_document(with_awx_body) == "response"
        assert with_awx_body["summary"]["status"] == "ok"
        for field in (
            "decision",
            "failure_stage",
            "evidence",
            "execution_bindings",
            "source_states",
            "uncertainties",
        ):
            assert with_awx_body[field] == baseline_with_awx[field]
        tools_request = json.loads(
            model_stub.requests[-1]["body"].decode("utf-8")
        )
        assert "tools" in tools_request
        assert "response_format" not in tools_request
        tool_events = _summary_events_from_caplog(caplog)
        assert len(tool_events) == 1
        assert tool_events[0]["outcome"] == "success"
        assert tool_events[0]["provider"] == "openrouter"
        assert tool_events[0]["validation_reasons"] is None
        assert tool_events[0]["structured_output"] == "prompt_only"
        assert tool_events[0]["structured_output_reason"] == "tools_bound"

        caplog.clear()
        gateway_only = post_investigation(
            make_app(FakeGateway(), None, model=model)
        )
        gateway_only_body = gateway_only.json()
        assert gateway_only.status_code == 200
        assert validate_document(gateway_only_body) == "response"
        assert gateway_only_body["summary"]["status"] == "ok"
        for field in (
            "decision",
            "failure_stage",
            "evidence",
            "execution_bindings",
            "source_states",
            "uncertainties",
        ):
            assert gateway_only_body[field] == baseline_gateway_only[field]
        structured_request = json.loads(
            model_stub.requests[-1]["body"].decode("utf-8")
        )
        assert "tools" not in structured_request
        response_format = structured_request["response_format"]
        assert response_format["type"] == "json_schema"
        json_schema = response_format["json_schema"]
        assert json_schema["name"] == "investigation_summary"
        assert json_schema["strict"] is True
        schema = json_schema["schema"]
        assert schema["required"] == [
            "findings",
            "hypotheses",
            "next_checks",
        ]
        assert schema["additionalProperties"] is False
        hypothesis_schema = schema["properties"]["hypotheses"]["items"]
        assert hypothesis_schema["properties"]["confirmed"]["enum"] == [False]
        gateway_events = _summary_events_from_caplog(caplog)
        assert len(gateway_events) == 1
        assert gateway_events[0]["outcome"] == "success"
        assert gateway_events[0]["validation_reasons"] is None
        assert gateway_events[0]["structured_output"] == "json_schema"
        assert gateway_events[0]["structured_output_reason"] is None


def test_issue52_malformed_summaries_report_field_reasons_and_preserve_determinism(
    caplog,
):
    caplog.set_level(logging.DEBUG)
    canary = "raw-model-payload-canary-52"
    baseline = post_investigation(make_app(FakeGateway(), FakeAwx())).json()

    def summary_json(**overrides: Any) -> str:
        payload: Dict[str, Any] = {
            "findings": [
                {
                    "text": "Gateway reports a successful run.",
                    "evidence_ids": ["ev-gw-run"],
                }
            ],
            "hypotheses": [],
            "next_checks": [],
        }
        payload.update(overrides)
        return json.dumps(payload)

    too_many_findings = [
        {
            "text": canary if index == 0 else "Finding {}".format(index),
            "evidence_ids": ["ev-gw-run"],
        }
        for index in range(21)
    ]
    cases = [
        (
            "invalid-json",
            '{"findings": [{"text": "' + canary,
            "malformed_output",
            "output:invalid_json",
        ),
        (
            "not-object",
            json.dumps([canary]),
            "malformed_output",
            "output:not_object",
        ),
        (
            "root-extra-field",
            summary_json(extra_canary=canary),
            "malformed_output",
            "root:unexpected_field",
        ),
        (
            "version-mismatch",
            summary_json(
                version="2",
                findings=[
                    {"text": canary, "evidence_ids": ["ev-gw-run"]}
                ],
            ),
            "policy_violation",
            "version:must_equal_1",
        ),
        (
            "finding-extra-field",
            summary_json(
                findings=[
                    {
                        "text": "Finding.",
                        "evidence_ids": ["ev-gw-run"],
                        "extra": canary,
                    }
                ]
            ),
            "malformed_output",
            "findings[0]:unexpected_field",
        ),
        (
            "finding-unknown-evidence",
            summary_json(
                findings=[
                    {"text": canary, "evidence_ids": ["ev-ghost"]}
                ]
            ),
            "ungrounded_output",
            "findings[0].evidence_ids:unknown_evidence",
        ),
        (
            "finding-duplicate-evidence",
            summary_json(
                findings=[
                    {
                        "text": canary,
                        "evidence_ids": ["ev-gw-run", "ev-gw-run"],
                    }
                ]
            ),
            "malformed_output",
            "findings[0].evidence_ids:duplicate",
        ),
        (
            "hypothesis-confirmed",
            summary_json(
                hypotheses=[
                    {"text": "Supported cause.", "confirmed": False},
                    {"text": canary, "confirmed": True},
                ]
            ),
            "policy_violation",
            "hypotheses[1].confirmed:must_be_false",
        ),
        (
            "next-check-invalid-shape",
            summary_json(
                findings=[{"text": canary, "evidence_ids": ["ev-gw-run"]}],
                next_checks=[42],
            ),
            "malformed_output",
            "next_checks[0]:must_be_string_or_object",
        ),
        (
            "forbidden-marker",
            summary_json(
                findings=[
                    {
                        "text": "Traceback " + canary,
                        "evidence_ids": ["ev-gw-run"],
                    }
                ]
            ),
            "policy_violation",
            "findings[0].text:forbidden_marker",
        ),
        (
            "secret-echo",
            summary_json(
                findings=[
                    {
                        "text": "Echoed credential {} {}".format(
                            MODEL_KEY, canary
                        ),
                        "evidence_ids": ["ev-gw-run"],
                    }
                ]
            ),
            "policy_violation",
            "findings[0].text:secret_echo",
        ),
        (
            "too-many-findings",
            summary_json(findings=too_many_findings),
            "policy_violation",
            "findings:too_many_items",
        ),
        ("empty-output", "   \n  ", "empty_output", "output:empty"),
    ]

    state = {"content": ""}

    def respond(record: Dict[str, Any]) -> Any:
        del record
        return 200, chat_completion(state["content"])

    with ModelStubServer(respond) as model_stub:
        model = LangChainInvestigationModel(
            ExplanationConfig(
                provider="openrouter",
                model="google/gemini-2.5-flash-lite",
                base_url=model_stub.base_url + "/v1",
                api_key=MODEL_KEY,
            )
        )
        for label, content, expected_code, expected_reason in cases:
            state["content"] = content
            caplog.clear()
            response = post_investigation(
                make_app(FakeGateway(), FakeAwx(), model=model)
            )
            body = response.json()
            assert response.status_code == 200, label
            assert validate_document(body) == "response", label
            assert body["summary"]["status"] == "unavailable", label
            assert body["summary"]["failure"]["code"] == expected_code, label
            assert body["summary"]["findings"] == [], label
            assert body["summary"]["hypotheses"] == [], label
            assert body["summary"]["next_checks"] == [], label
            for field in (
                "decision",
                "failure_stage",
                "evidence",
                "execution_bindings",
                "source_states",
                "uncertainties",
            ):
                assert body[field] == baseline[field], (label, field)
            events = _summary_events_from_caplog(caplog)
            assert len(events) == 1, label
            event = events[0]
            assert event["provider"] == "openrouter", label
            assert event["outcome"] == "failed", label
            assert event["failure_category"] == expected_code, label
            assert event["validation_reasons"] == [expected_reason], label
            assert event["structured_output"] == "prompt_only", label
            assert event["structured_output_reason"] == "tools_bound", label
            assert canary not in response.text, label
            assert canary not in caplog.text, label
            assert MODEL_KEY not in response.text, label
            assert MODEL_KEY not in caplog.text, label


@pytest.mark.parametrize(
    "trailing",
    ["[]", "[1]", "{}", '{"extra": true}'],
)
def test_issue52_summary_candidate_rejects_trailing_arrays_and_objects(
    trailing,
):
    valid_summary = json.dumps(
        {
            "findings": [
                {
                    "text": "Gateway reports a successful run.",
                    "evidence_ids": ["ev-gw-run"],
                }
            ],
            "hypotheses": [],
            "next_checks": [],
        }
    )
    text = valid_summary + trailing
    assert graph_module._summary_json_candidate(text) == text
    parsed, failure_code, reasons = graph_module._parse_summary(
        text, {"ev-gw-run"}, []
    )
    assert parsed is None
    assert failure_code == "malformed_output"
    assert reasons == ["output:invalid_json"]


def test_issue52_summary_candidate_preserves_documented_success_shapes():
    valid_summary = json.dumps(
        {
            "findings": [
                {
                    "text": "Gateway reports a successful run.",
                    "evidence_ids": ["ev-gw-run"],
                }
            ],
            "hypotheses": [],
            "next_checks": [],
        }
    )
    cases = [
        ("bare", valid_summary),
        ("fenced", "```json\n" + valid_summary + "\n```"),
        ("prose", "Summary follows.\n" + valid_summary),
    ]
    for label, content in cases:
        candidate = graph_module._summary_json_candidate(content)
        assert candidate == valid_summary, label
        parsed, failure_code, reasons = graph_module._parse_summary(
            content, {"ev-gw-run"}, []
        )
        assert failure_code is None, label
        assert reasons == [], label
        assert parsed is not None, label
        assert parsed["findings"][0]["evidence_ids"] == ["ev-gw-run"], label


def test_issue52_structured_output_capability_modes_and_fallback_reasons(caplog):
    caplog.set_level(logging.DEBUG)
    valid_summary = json.dumps(
        {
            "findings": [
                {
                    "text": "Gateway reports a successful run.",
                    "evidence_ids": ["ev-gw-run"],
                }
            ],
            "hypotheses": [],
            "next_checks": [],
        }
    )

    def respond(record: Dict[str, Any]) -> Any:
        del record
        return 200, chat_completion(valid_summary)

    cases = [
        (
            "openai",
            "gpt-4o-mini",
            "json_schema",
            "json_schema",
            None,
        ),
        (
            "openrouter",
            "google/gemini-2.5-flash-lite",
            "json_schema",
            "json_schema",
            None,
        ),
        (
            "openai",
            "gpt-4-turbo",
            "json_object",
            "json_object",
            "json_schema_model_unsupported",
        ),
        (
            "opencode_go",
            "test-model",
            "json_object",
            "json_object",
            "json_schema_provider_unsupported",
        ),
    ]
    with ModelStubServer(respond) as model_stub:
        for (
            provider,
            model_name,
            expected_format,
            expected_mode,
            expected_reason,
        ) in cases:
            caplog.clear()
            before = len(model_stub.requests)
            model = LangChainInvestigationModel(
                ExplanationConfig(
                    provider=provider,
                    model=model_name,
                    base_url=model_stub.base_url + "/v1",
                    api_key=MODEL_KEY,
                )
            )
            response = post_investigation(
                make_app(FakeGateway(), None, model=model)
            )
            body = response.json()
            assert response.status_code == 200
            assert validate_document(body) == "response"
            assert body["summary"]["status"] == "ok"
            assert len(model_stub.requests) == before + 1
            request = json.loads(
                model_stub.requests[-1]["body"].decode("utf-8")
            )
            assert "tools" not in request
            assert request["response_format"]["type"] == expected_format
            events = _summary_events_from_caplog(caplog)
            assert len(events) == 1
            assert events[0]["outcome"] == "success"
            assert events[0]["structured_output"] == expected_mode
            assert events[0]["structured_output_reason"] == expected_reason
            assert events[0]["validation_reasons"] is None

        caplog.clear()
        before = len(model_stub.requests)
        unsupported = LangChainInvestigationModel(
            ExplanationConfig(
                provider="none",
                model="test-model",
                base_url=model_stub.base_url + "/v1",
                api_key=MODEL_KEY,
            )
        )
        response = post_investigation(
            make_app(FakeGateway(), None, model=unsupported)
        )
        body = response.json()
        assert response.status_code == 200
        assert validate_document(body) == "response"
        assert body["summary"]["status"] == "unavailable"
        assert body["summary"]["failure"]["code"] == "not_configured"
        assert len(model_stub.requests) == before
        events = _summary_events_from_caplog(caplog)
        assert len(events) == 1
        assert events[0]["outcome"] == "skipped"
        assert events[0]["failure_category"] == "not_configured"
        assert events[0]["structured_output"] == "prompt_only"
        assert events[0]["structured_output_reason"] == "provider_unsupported"
        assert events[0]["validation_reasons"] is None


def test_issue52_finalize_ungrounded_reason_is_logged(caplog):
    caplog.set_level(logging.DEBUG)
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
        "correlation_id": "a" * 32,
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
    caplog.clear()
    updates = asyncio.run(investigator._node_finalize(state))
    assert updates["summary"]["failure"]["code"] == "ungrounded_output"
    events = _summary_events_from_caplog(caplog)
    assert len(events) == 1
    assert events[0]["failure_category"] == "ungrounded_output"
    assert events[0]["validation_reasons"] == [
        "findings[0].evidence_ids:unknown_evidence"
    ]
    assert events[0]["structured_output"] is None
    assert events[0]["structured_output_reason"] is None
