from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from afk_investigator.api import create_app
from afk_investigator.awx import (
    AwxClient,
    AwxConfig,
    AwxFetchResult,
    AwxInspectionError,
)
from afk_investigator.budget import RequestBudget
from afk_investigator.gateway import (
    GatewayClient,
    GatewayConfig,
    GatewayFetchResult,
)
from afk_investigator.graph import GraphInvestigator
from afk_investigator.inspection import AwxInspectionAdapter
from afk_investigator.validate import validate_document, validation_errors

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "awx"
GATEWAY_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gateway"
RUN_ID = "run-2026-001"
ISSUE53_RUN_ID = "01MAZ2M77H3C8TSHR534PA0TMW"
ISSUE53_PRIMARY_SESSION = "session-101"
ISSUE53_RETRY_BINDING_ID = "00000000-0000-4000-8000-000000018151"
FIXED_NOW = "2026-12-18T03:37:00Z"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"
OPENCODE_DB = "/var/lib/opencode/opencode.db"
SESSION_ID = "session-101"
AWX_BASE = "https://awx.example.invalid"
RAW_EVENT_SECRET = "must-not-escape"
RAW_STDOUT_SECRET = "raw-sensitive-log"
RAW_ARGS_SECRET = "raw-sensitive-command-arg-must-not-escape"
EXCEPTION_TEXT = "raw exception text must not escape"


def load_opencode_events() -> Dict[str, Any]:
    return json.loads(
        (FIXTURES / "job_events_opencode_activity.json").read_text(encoding="utf-8")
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


def gateway_success_result() -> GatewayFetchResult:
    return GatewayFetchResult(
        source_state={"source": "gateway", "status": "answered_with_match"},
        evidence=[make_evidence("ev-gw-run", "gateway", "run_status", "succeeded")],
    )


def opencode_awx_result(
    session_id: Optional[str] = SESSION_ID,
    execution_id: str = "exec-1",
    afk_run_id: str = RUN_ID,
    evidence_ids: Optional[List[str]] = None,
) -> AwxFetchResult:
    evidence_id = "ev-awx-job-101"
    return AwxFetchResult(
        source_state={"source": "awx", "status": "answered_with_match"},
        evidence=[
            {
                "evidence_id": evidence_id,
                "source": "awx",
                "source_link": AWX_BASE + "/api/v2/jobs/101/",
                "identity": {
                    "afk_run_id": afk_run_id,
                    "execution_id": execution_id,
                },
                "observed_at": FIXED_NOW,
                "fact_kind": "execution_status",
                "fact_state": "established",
                "fact_value": "succeeded",
            }
        ],
        execution_bindings=[
            {
                "binding_id": "awx-binding-101",
                "afk_run_id": afk_run_id,
                "execution_id": execution_id,
                "job_id": "101",
                "session_id": session_id,
                "status": "established",
                "source": "awx",
                "source_link": AWX_BASE + "/api/v2/jobs/101/",
                "evidence_ids": [evidence_id] if evidence_ids is None else evidence_ids,
            }
        ],
    )


def gateway_binding_result(
    session_id: Optional[str] = SESSION_ID,
    execution_id: str = "exec-1",
) -> GatewayFetchResult:
    evidence_id = "ev-gw-execution-{}".format(execution_id)
    return GatewayFetchResult(
        source_state={"source": "gateway", "status": "answered_with_match"},
        evidence=[
            make_evidence("ev-gw-run", "gateway", "run_status", "succeeded"),
            make_evidence(
                evidence_id,
                "gateway",
                "execution_status",
                "succeeded",
                execution_id=execution_id,
            ),
        ],
        execution_bindings=[
            {
                "binding_id": execution_id,
                "afk_run_id": RUN_ID,
                "execution_id": execution_id,
                "job_id": "101",
                "session_id": session_id,
                "status": "established",
                "source": "gateway",
                "source_link": (
                    "https://gateway.example.invalid/executions#binding-{}".format(
                        execution_id
                    )
                ),
                "evidence_ids": [evidence_id],
            }
        ],
    )


class FakeGateway:
    def __init__(self, result: Optional[GatewayFetchResult] = None) -> None:
        self.config = GatewayConfig(
            base_url="https://gateway.example.invalid", token=GATEWAY_TOKEN
        )
        self.result = result or gateway_success_result()
        self.calls = 0

    def fetch_run(self, afk_run_id: str) -> GatewayFetchResult:
        self.calls += 1
        return copy.deepcopy(self.result)


class FakeAwx:
    def __init__(
        self,
        *,
        cluster_context: str = "",
        opencode_database_path: str = OPENCODE_DB,
        baseline_result: Optional[AwxFetchResult] = None,
        launch_error: Optional[BaseException] = None,
        status_error: Optional[BaseException] = None,
        events_error: Optional[BaseException] = None,
        events_payload: Optional[Any] = None,
        launch_status: str = "successful",
        delay: float = 0.0,
    ) -> None:
        config_kwargs: Dict[str, Any] = {
            "base_url": AWX_BASE,
            "token": AWX_TOKEN,
            "cluster_context": cluster_context,
        }
        if hasattr(AwxConfig, "opencode_database_path"):
            config_kwargs["opencode_database_path"] = opencode_database_path
        self.config = AwxConfig(**config_kwargs)
        self._opencode_database_path = opencode_database_path
        self.baseline_result = baseline_result or opencode_awx_result()
        self.launch_error = launch_error
        self.status_error = status_error
        self.events_error = events_error
        self.events_payload = (
            load_opencode_events() if events_payload is None else events_payload
        )
        self.launch_status = launch_status
        self.delay = delay
        self.calls = 0
        self.launch_calls: List[Dict[str, Any]] = []
        self.status_calls: List[str] = []
        self.events_calls: List[str] = []

    def fetch_run(self, afk_run_id: str) -> AwxFetchResult:
        self.calls += 1
        return copy.deepcopy(self.baseline_result)

    async def launch_approved_inspection_job(
        self, template_id: int, extra_vars: Dict[str, Any], *, budget: Any = None
    ) -> Any:
        self.launch_calls.append(
            {"template_id": template_id, "extra_vars": copy.deepcopy(extra_vars)}
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.launch_error is not None:
            raise self.launch_error
        job_id = 42 + len(self.launch_calls) - 1
        return {"id": job_id, "status": self.launch_status}

    async def fetch_job_status(self, job_id: str, *, budget: Any = None) -> Any:
        self.status_calls.append(str(job_id))
        if self.status_error is not None:
            raise self.status_error
        return {"id": job_id, "status": self.launch_status}

    async def fetch_job_events(self, job_id: str, *, budget: Any = None) -> Any:
        self.events_calls.append(str(job_id))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.events_error is not None:
            raise self.events_error
        return copy.deepcopy(self.events_payload)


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


def tool_call(
    name: str = "opencode_activity", args: Optional[Dict[str, Any]] = None
) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": name,
                "args": {} if args is None else args,
                "id": "call-1",
                "type": "tool_call",
            }
        ],
    )


def summary_message(
    findings: Optional[List[Dict[str, Any]]] = None,
    hypotheses: Optional[List[Dict[str, Any]]] = None,
    next_checks: Optional[List[Dict[str, Any]]] = None,
) -> AIMessage:
    return AIMessage(
        content=json.dumps(
            {
                "findings": findings if findings is not None else [],
                "hypotheses": hypotheses if hypotheses is not None else [],
                "next_checks": next_checks if next_checks is not None else [],
            }
        )
    )


def make_app(
    gateway: FakeGateway,
    awx: Optional[FakeAwx],
    model: Any = None,
    **kwargs: Any,
):
    if awx is not None and hasattr(awx, "_opencode_database_path"):
        kwargs.setdefault("opencode_database_path", awx._opencode_database_path)
    return create_app(
        client=gateway,
        awx_client=awx,
        investigation_model=model,
        clock=lambda: FIXED_NOW,
        **kwargs,
    )


def post_investigation(
    gateway: FakeGateway,
    awx: Optional[FakeAwx],
    model: Any = None,
    *,
    run_id: str = RUN_ID,
    **kwargs: Any,
):
    with TestClient(make_app(gateway, awx, model, **kwargs)) as client:
        return client.post("/v1/investigations", json={"afk_run_id": run_id})


def issue53_results(bindings_fixture: str):
    run_payload = json.loads(
        (GATEWAY_FIXTURES / "run_{}.json".format(ISSUE53_RUN_ID)).read_text(
            encoding="utf-8"
        )
    )
    bindings_payload = json.loads(
        (GATEWAY_FIXTURES / bindings_fixture).read_text(encoding="utf-8")
    )

    def gateway_handler(request: httpx.Request) -> httpx.Response:
        if "/api/v1/afk/executions/runs/" in request.url.path:
            return httpx.Response(200, json=bindings_payload)
        return httpx.Response(200, json=run_payload)

    gateway_result = GatewayClient(
        GatewayConfig(base_url="https://gateway.example.invalid", token=GATEWAY_TOKEN),
        transport=httpx.MockTransport(gateway_handler),
        now=lambda: FIXED_NOW,
    ).fetch_run(ISSUE53_RUN_ID)
    assert gateway_result.source_state["status"] == "answered_with_match"
    jobs_payload = json.loads(
        (FIXTURES / "jobs_{}.json".format(ISSUE53_RUN_ID)).read_text(
            encoding="utf-8"
        )
    )

    def awx_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=jobs_payload)

    awx_result = AwxClient(
        AwxConfig(base_url=AWX_BASE, token=AWX_TOKEN),
        transport=httpx.MockTransport(awx_handler),
        now=lambda: FIXED_NOW,
    ).fetch_run(ISSUE53_RUN_ID, bindings=gateway_result.execution_bindings)
    return gateway_result, awx_result


def test_opencode_activity_uses_template_219_trusted_db_and_proven_session(caplog):
    gateway = FakeGateway()
    awx = FakeAwx()

    def cite_activity(payload: Dict[str, Any]) -> AIMessage:
        ids = [
            item["evidence_id"]
            for item in payload["evidence"]
            if item.get("fact_kind") == "inspection_result"
        ]
        assert ids
        return summary_message(
            findings=[
                {
                    "text": "OpenCode session activity shows a completed read_file tool call.",
                    "evidence_ids": [ids[0]],
                }
            ],
            next_checks=[{"text": "Review the OpenCode session activity read-only."}],
        )

    model = ScriptedModel(
        [tool_call(args={"query": "opencode_activity"}), cite_activity]
    )
    with caplog.at_level(logging.DEBUG):
        response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert validation_errors(body) == []
    assert awx.launch_calls == [
        {
            "template_id": 219,
            "extra_vars": {
                "query": "opencode_activity",
                "database_path": OPENCODE_DB,
                "session_id": SESSION_ID,
            },
        }
    ]
    assert len(model.inputs) == 2
    first_payload, second_payload = model.inputs
    assert [tool_item["name"] for tool_item in first_payload["available_tools"]] == [
        "opencode_activity",
        "opencode_runner",
    ]
    assert second_payload["tool_calls_used"] == 1
    envelope = second_payload["tool_results"][0]
    assert envelope["status"] == "ok"
    assert envelope["target"] == SESSION_ID
    assert envelope["observed_at"] == "2026-12-18T03:38:02Z"
    assert envelope["warnings"] == []
    assert envelope["evidence"]
    fact_values = " ".join(item["fact_value"] for item in envelope["evidence"])
    assert "opencode_activity[session-101]" in fact_values
    assert "tool=read_file" in fact_values
    assert "total_cost_usd=0.0123" in fact_values
    assert "total_tokens=1250" in fact_values
    for item in envelope["evidence"]:
        assert item["source"] == "awx"
        assert item["fact_kind"] == "inspection_result"
        assert item["fact_state"] == "established"
        assert item["identity"] == {
            "afk_run_id": RUN_ID,
            "execution_id": "exec-1",
        }
        assert item["source_link"].startswith(AWX_BASE)
        assert len(item["fact_value"]) <= 512
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"
    assert body["summary"]["status"] == "ok"
    inspection_ids = {
        item["evidence_id"]
        for item in body["evidence"]
        if item["fact_kind"] == "inspection_result"
    }
    assert inspection_ids
    for finding in body["summary"]["findings"]:
        assert set(finding["evidence_ids"]).issubset(
            {item["evidence_id"] for item in body["evidence"]}
        )
    serialized = json.dumps(model.inputs) + response.text + caplog.text
    for forbidden in (
        AWX_TOKEN,
        GATEWAY_TOKEN,
        RAW_EVENT_SECRET,
        RAW_STDOUT_SECRET,
        RAW_ARGS_SECRET,
        "event_data",
        "stdout",
        "raw_secret",
        "Authorization: Bearer",
        "Traceback",
    ):
        assert forbidden not in serialized


CLUSTER_CONTEXT = "public-prod"


def baseline_fields(body: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "decision": body["decision"],
        "failure_stage": body["failure_stage"],
        "source_states": body["source_states"],
        "baseline_evidence": [
            item
            for item in body["evidence"]
            if item.get("fact_kind") != "inspection_result"
        ],
        "execution_bindings": body["execution_bindings"],
    }


@pytest.mark.parametrize(
    "tool_name,args",
    [
        ("fetch_awx_jobs", {}),
        ("opencode_activity", {"template_id": 219}),
        ("opencode_activity", {"playbook": "session_activity.yml"}),
        ("opencode_activity", {"database_path": OPENCODE_DB}),
        ("opencode_activity", {"session_id": SESSION_ID}),
        ("opencode_activity", {"target": "other-session"}),
        ("opencode_activity", {"query": "secrets"}),
        ("opencode_activity", {"command": "sqlite3 opencode.db"}),
        ("opencode_activity", {"write": True}),
        ("opencode_activity", {"url": "https://evil.example.invalid"}),
        ("opencode_activity", {"job_id": 42}),
    ],
)
def test_unapproved_opencode_activity_tools_arguments_and_parameters_are_rejected(
    tool_name, args
):
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call(name=tool_name, args=args)])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert awx.launch_calls == []
    assert len(model.inputs) == 1
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == [
        "opencode_activity",
        "opencode_runner",
    ]
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"


@pytest.mark.parametrize(
    "database_path", ["", "relative/opencode.db", "/var/lib/../secret.db"]
)
def test_opencode_activity_requires_configured_trusted_database_path(database_path):
    gateway = FakeGateway()
    awx = FakeAwx(opencode_database_path=database_path)
    model = ScriptedModel([tool_call()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == [
        "opencode_runner"
    ]
    assert awx.launch_calls == []
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["decision"]["category"] == "no_failure_detected"


def test_opencode_database_path_comes_from_runtime_config_or_trusted_override():
    config = AwxConfig.from_env(
        {"AFK_AWX_OPENCODE_DATABASE_PATH": OPENCODE_DB}
    )
    assert config.opencode_database_path == OPENCODE_DB
    assert AwxConfig.from_env({}).opencode_database_path == ""

    gateway = FakeGateway()
    awx = FakeAwx(opencode_database_path="")
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(
        gateway, awx, model, opencode_database_path=OPENCODE_DB
    )

    assert response.status_code == 200
    assert validate_document(response.json()) == "response"
    assert awx.launch_calls == [
        {
            "template_id": 219,
            "extra_vars": {
                "query": "opencode_activity",
                "database_path": OPENCODE_DB,
                "session_id": SESSION_ID,
            },
        }
    ]
    assert model.inputs[0]["available_tools"][0]["name"] == "opencode_activity"


def _ambiguous_awx_result() -> AwxFetchResult:
    base = opencode_awx_result()
    first_evidence = copy.deepcopy(base.evidence[0])
    first_binding = copy.deepcopy(base.execution_bindings[0])
    second_evidence = copy.deepcopy(first_evidence)
    second_evidence["evidence_id"] = "ev-awx-job-102"
    second_evidence["identity"] = {
        "afk_run_id": RUN_ID,
        "execution_id": "exec-2",
    }
    second_binding = copy.deepcopy(first_binding)
    second_binding.update(
        {
            "binding_id": "awx-binding-102",
            "job_id": "102",
            "execution_id": "exec-2",
            "session_id": "session-102",
            "evidence_ids": ["ev-awx-job-102"],
        }
    )
    return AwxFetchResult(
        source_state={"source": "awx", "status": "answered_with_match"},
        evidence=[first_evidence, second_evidence],
        execution_bindings=[first_binding, second_binding],
    )


@pytest.mark.parametrize(
    "baseline_result,expected_fragment",
    [
        (
            AwxFetchResult(
                source_state={"source": "awx", "status": "answered_with_match"},
                evidence=opencode_awx_result().evidence,
                execution_bindings=[],
            ),
            "not established",
        ),
        (opencode_awx_result(session_id=None), "not proven"),
        (opencode_awx_result(evidence_ids=[]), "not established"),
        (_ambiguous_awx_result(), "ambiguous"),
    ],
)
def test_opencode_activity_rejects_missing_ambiguous_and_foreign_bindings(
    baseline_result, expected_fragment
):
    gateway = FakeGateway()
    awx = FakeAwx(baseline_result=baseline_result)
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert awx.launch_calls == []
    assert len(model.inputs) == 2
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] in ("error", "unavailable")
    assert envelope["target"] == "unproven"
    assert envelope["evidence"] == []
    assert any(expected_fragment in warning for warning in envelope["warnings"])


def test_opencode_activity_rejects_foreign_binding_without_launch():
    awx = FakeAwx()
    adapter = AwxInspectionAdapter(
        awx, opencode_database_path=OPENCODE_DB
    )
    baseline = opencode_awx_result()
    foreign_binding = dict(
        baseline.execution_bindings[0], afk_run_id="run-other"
    )
    envelope = asyncio.run(
        adapter.inspect_opencode_activity(
            RUN_ID,
            execution_bindings=[foreign_binding],
            evidence=baseline.evidence,
            budget=RequestBudget(5.0),
        )
    )

    assert envelope.status == "unavailable"
    assert envelope.target == "unproven"
    assert envelope.evidence == []
    assert any("different AFK run" in warning for warning in envelope.warnings)
    assert awx.launch_calls == []


def test_opencode_activity_rejects_binding_with_mismatched_evidence_identity():
    baseline = opencode_awx_result()
    baseline.evidence[0]["identity"] = {
        "afk_run_id": RUN_ID,
        "execution_id": "exec-other",
    }
    gateway = FakeGateway()
    awx = FakeAwx(baseline_result=baseline)
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    assert validate_document(response.json()) == "response"
    assert awx.launch_calls == []
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "unavailable"
    assert any("not proven" in warning for warning in envelope["warnings"])


@pytest.mark.parametrize(
    "evidence_kwargs",
    [
        {},
        {"evidence": None},
        {"evidence": "not-a-list"},
        {"evidence": {"not": "a-list"}},
    ],
)
def test_opencode_activity_rejects_unproven_evidence_list_fail_closed(
    evidence_kwargs,
):
    awx = FakeAwx()
    adapter = AwxInspectionAdapter(awx, opencode_database_path=OPENCODE_DB)
    baseline = opencode_awx_result()
    envelope = asyncio.run(
        adapter.inspect_opencode_activity(
            RUN_ID,
            execution_bindings=baseline.execution_bindings,
            budget=RequestBudget(5.0),
            **evidence_kwargs,
        )
    )

    assert envelope.status == "unavailable"
    assert envelope.target == "unproven"
    assert envelope.evidence == []
    assert envelope.warnings
    assert any("not proven" in warning for warning in envelope.warnings)
    assert awx.launch_calls == []


def test_opencode_activity_rejects_matching_binding_when_foreign_binding_present():
    awx = FakeAwx()
    adapter = AwxInspectionAdapter(awx, opencode_database_path=OPENCODE_DB)
    baseline = opencode_awx_result()
    foreign_binding = dict(
        baseline.execution_bindings[0],
        binding_id="awx-binding-999",
        afk_run_id="run-other",
    )
    envelope = asyncio.run(
        adapter.inspect_opencode_activity(
            RUN_ID,
            execution_bindings=baseline.execution_bindings + [foreign_binding],
            evidence=baseline.evidence,
            budget=RequestBudget(5.0),
        )
    )

    assert envelope.status == "unavailable"
    assert envelope.target == "unproven"
    assert envelope.evidence == []
    assert any("different AFK run" in warning for warning in envelope.warnings)
    assert awx.launch_calls == []


def test_opencode_activity_merged_gateway_binding_does_not_poison_awx_proof():
    gateway = FakeGateway(gateway_binding_result())
    awx = FakeAwx()
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(awx.launch_calls) == 1
    assert awx.launch_calls[0]["extra_vars"]["session_id"] == SESSION_ID
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "ok"
    assert envelope["target"] == SESSION_ID
    assert envelope["evidence"]
    assert body["decision"]["category"] == "no_failure_detected"


def test_opencode_activity_gateway_only_binding_remains_unproven():
    awx = FakeAwx()
    adapter = AwxInspectionAdapter(awx, opencode_database_path=OPENCODE_DB)
    gateway_result = gateway_binding_result()
    envelope = asyncio.run(
        adapter.inspect_opencode_activity(
            RUN_ID,
            execution_bindings=gateway_result.execution_bindings,
            evidence=gateway_result.evidence,
            budget=RequestBudget(5.0),
        )
    )

    assert envelope.status == "unavailable"
    assert envelope.target == "unproven"
    assert envelope.evidence == []
    assert any("not proven" in warning for warning in envelope.warnings)
    assert awx.launch_calls == []


def test_opencode_activity_accepts_opaque_nonempty_execution_id():
    awx = FakeAwx()
    adapter = AwxInspectionAdapter(awx, opencode_database_path=OPENCODE_DB)
    baseline = opencode_awx_result()
    execution_id = "binding/with/slash-" + "x" * 70
    binding = dict(baseline.execution_bindings[0], execution_id=execution_id)
    evidence = [
        dict(
            baseline.evidence[0],
            identity={"afk_run_id": RUN_ID, "execution_id": execution_id},
        )
    ]
    envelope = asyncio.run(
        adapter.inspect_opencode_activity(
            RUN_ID,
            execution_bindings=[binding],
            evidence=evidence,
            budget=RequestBudget(5.0),
        )
    )

    assert envelope.status == "ok"
    assert envelope.target == SESSION_ID
    assert len(awx.launch_calls) == 1
    assert envelope.evidence
    for item in envelope.evidence:
        assert item["identity"]["execution_id"] == execution_id


def test_opencode_activity_conflicting_binding_uncertainty_fails_closed():
    awx = FakeAwx()
    adapter = AwxInspectionAdapter(awx, opencode_database_path=OPENCODE_DB)
    baseline = opencode_awx_result()
    envelope = asyncio.run(
        adapter.inspect_opencode_activity(
            RUN_ID,
            execution_bindings=baseline.execution_bindings,
            evidence=baseline.evidence,
            uncertainties=[
                {
                    "topic": "execution_binding",
                    "state": "conflicting",
                    "evidence_ids": [],
                    "detail": "Gateway returned conflicting execution bindings for AWX job 101.",
                }
            ],
            budget=RequestBudget(5.0),
        )
    )

    assert envelope.status == "error"
    assert envelope.target == "unproven"
    assert envelope.evidence == []
    assert any("conflicting" in warning for warning in envelope.warnings)
    assert awx.launch_calls == []


def test_opencode_activity_multiple_awx_proven_sessions_remain_ambiguous():
    awx = FakeAwx()
    adapter = AwxInspectionAdapter(awx, opencode_database_path=OPENCODE_DB)
    baseline = _ambiguous_awx_result()
    envelope = asyncio.run(
        adapter.inspect_opencode_activity(
            RUN_ID,
            execution_bindings=baseline.execution_bindings,
            evidence=baseline.evidence,
            budget=RequestBudget(5.0),
        )
    )

    assert envelope.status == "error"
    assert envelope.target == "unproven"
    assert envelope.evidence == []
    assert any("ambiguous" in warning for warning in envelope.warnings)
    assert awx.launch_calls == []


def test_opencode_activity_ignores_events_from_a_different_playbook():
    events = copy.deepcopy(load_opencode_events())
    assert events["results"][0]["event_data"]["playbook"] == "session_activity.yml"
    events["results"][0]["event_data"]["playbook"] = "runner_inspection.yml"
    gateway = FakeGateway()
    awx = FakeAwx(events_payload=events)
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "error"
    assert envelope["target"] == SESSION_ID
    assert envelope["evidence"] == []
    assert not any(
        item.get("fact_kind") == "inspection_result"
        for item in body["evidence"]
    )
    assert any(
        "different inspection scope" in warning
        for warning in envelope["warnings"]
    )
    assert body["decision"]["category"] == "no_failure_detected"
    serialized = json.dumps(model.inputs) + response.text
    for forbidden in (
        AWX_TOKEN,
        GATEWAY_TOKEN,
        RAW_EVENT_SECRET,
        RAW_STDOUT_SECRET,
        RAW_ARGS_SECRET,
        "event_data",
        "stdout",
        "raw_secret",
    ):
        assert forbidden not in serialized


def _overflow_activity_events() -> Dict[str, Any]:
    return {
        "count": 1,
        "results": [
            {
                "id": 20,
                "job": 43,
                "event": "runner_on_ok",
                "counter": 1,
                "finished": "2026-12-18T03:38:02Z",
                "stdout": RAW_STDOUT_SECRET,
                "event_data": {
                    "task": "opencode_activity",
                    "playbook": "session_activity.yml",
                    "res": {
                        "query": "opencode_activity",
                        "database_path": OPENCODE_DB,
                        "session_id": SESSION_ID,
                        "activity": [
                            {
                                "id": "act-{:03d}".format(index),
                                "timestamp": "2026-12-18T03:37:10Z",
                                "kind": "tool_call",
                                "role": "assistant",
                                "tool": "read_file",
                                "status": "completed",
                                "tokens": index,
                                "cost_usd": 0.0001,
                                "command": RAW_ARGS_SECRET,
                                "content": RAW_STDOUT_SECRET,
                            }
                            for index in range(60)
                        ],
                        "cost_summary": {
                            "input_tokens": 1000,
                            "output_tokens": 250,
                            "total_tokens": 1250,
                            "total_cost_usd": 0.0123,
                            "raw_secret": RAW_EVENT_SECRET,
                        },
                    },
                },
            }
        ],
    }


def test_opencode_activity_caps_records_redacts_and_respects_shared_evidence_cap():
    gateway = FakeGateway()
    awx = FakeAwx(events_payload=_overflow_activity_events())
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(body["evidence"]) == 50
    kept_ids = {item["evidence_id"] for item in body["evidence"]}
    assert "ev-gw-run" in kept_ids
    assert "ev-awx-job-101" in kept_ids
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "partial"
    assert any("50" in warning for warning in envelope["warnings"])
    assert len(envelope["evidence"]) <= 50
    assert envelope["evidence"]
    for item in envelope["evidence"]:
        assert item["evidence_id"] in kept_ids
        assert item["source"] == "awx"
        assert item["fact_kind"] == "inspection_result"
        assert item["source_link"].startswith(AWX_BASE)
        assert len(item["fact_value"]) <= 512
    fact_values = " ".join(item["fact_value"] for item in envelope["evidence"])
    assert "activity_summary" in fact_values
    assert "cost_summary" in fact_values
    assert "total_cost_usd=0.0123" in fact_values
    activity_items = [
        item
        for item in envelope["evidence"]
        if item["evidence_id"].endswith("-activity")
    ]
    assert 1 <= len(activity_items) <= 50
    serialized = json.dumps(model.inputs) + response.text
    for forbidden in (
        AWX_TOKEN,
        GATEWAY_TOKEN,
        RAW_EVENT_SECRET,
        RAW_STDOUT_SECRET,
        RAW_ARGS_SECRET,
    ):
        assert forbidden not in serialized


def test_opencode_activity_envelope_failures_are_sanitized_and_preserve_baseline():
    baseline_gateway = FakeGateway()
    baseline_awx = FakeAwx()
    baseline_response = post_investigation(baseline_gateway, baseline_awx, None)
    assert baseline_response.status_code == 200
    expected = baseline_fields(baseline_response.json())

    cases = [
        (
            "missing_template",
            {"launch_error": AwxInspectionError("missing_template")},
            "unavailable",
            "template",
        ),
        (
            "malformed_events",
            {"events_payload": {"unexpected": []}},
            "error",
            "malformed",
        ),
        (
            "unavailable_events",
            {"events_error": AwxInspectionError("unavailable")},
            "unavailable",
            "unavailable",
        ),
        (
            "timeout",
            {"launch_error": AwxInspectionError("timed_out")},
            "unavailable",
            "timed out",
        ),
        (
            "tool_failure",
            {"launch_error": RuntimeError(EXCEPTION_TEXT + " " + AWX_TOKEN)},
            "error",
            "failed",
        ),
        (
            "failed_job_with_events",
            {"launch_status": "failed"},
            "partial",
            "did not complete",
        ),
        (
            "failed_job_unavailable_events",
            {
                "launch_status": "failed",
                "events_error": AwxInspectionError("unavailable"),
            },
            "error",
            "did not complete",
        ),
        (
            "failed_job_not_found_events",
            {
                "launch_status": "failed",
                "events_error": AwxInspectionError("not_found"),
            },
            "error",
            "did not complete",
        ),
    ]
    for name, overrides, expected_status, warning_fragment in cases:
        gateway = FakeGateway()
        awx = FakeAwx(**overrides)
        model = ScriptedModel([tool_call(), summary_message()])
        response = post_investigation(gateway, awx, model)
        assert response.status_code == 200, name
        body = response.json()
        assert validate_document(body) == "response", name
        assert baseline_fields(body) == expected, name
        assert len(model.inputs) == 2, name
        envelope = model.inputs[1]["tool_results"][0]
        assert envelope["status"] == expected_status, name
        assert envelope["target"] == SESSION_ID, name
        assert envelope["warnings"], name
        assert any(
            warning_fragment in warning for warning in envelope["warnings"]
        ), name
        serialized = json.dumps(model.inputs) + response.text
        assert EXCEPTION_TEXT not in serialized, name
        assert AWX_TOKEN not in serialized, name


def test_opencode_activity_partial_events_retain_valid_normalized_evidence():
    gateway = FakeGateway()
    valid = load_opencode_events()["results"][0]
    awx = FakeAwx(events_payload={"results": [valid, "malformed-event-entry"]})
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "partial"
    assert envelope["evidence"]
    assert any("malformed" in warning for warning in envelope["warnings"])
    assert body["decision"]["category"] == "no_failure_detected"


def test_opencode_activity_model_failure_does_not_change_deterministic_fields():
    baseline_response = post_investigation(FakeGateway(), FakeAwx(), None)
    expected = baseline_fields(baseline_response.json())

    class FailingModel:
        async def ainvoke(self, payload: Dict[str, Any]) -> Any:
            raise RuntimeError(EXCEPTION_TEXT)

    response = post_investigation(FakeGateway(), FakeAwx(), FailingModel())
    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert baseline_fields(body) == expected
    assert EXCEPTION_TEXT not in response.text


def test_missing_required_baseline_is_never_turned_clean_by_opencode_activity():
    baseline = opencode_awx_result()
    failed_baseline = AwxFetchResult(
        source_state={
            "source": "awx",
            "status": "failed",
            "detail": "AWX lookup failed.",
        },
        evidence=baseline.evidence,
        execution_bindings=baseline.execution_bindings,
    )
    gateway = FakeGateway()
    awx = FakeAwx(baseline_result=failed_baseline)
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(awx.launch_calls) == 1
    assert any(
        item.get("fact_kind") == "inspection_result" for item in body["evidence"]
    )
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert body["decision"]["recommended_action"] == "collect_missing_evidence"
    assert body["failure_stage"]["status"] == "unknown"
    assert body["decision"]["category"] != "no_failure_detected"


def test_shared_three_call_limit_across_inspection_families():
    gateway = FakeGateway()
    awx = FakeAwx(cluster_context=CLUSTER_CONTEXT)
    model = ScriptedModel(
        [
            tool_call("opencode_activity"),
            tool_call("cluster_overview"),
            tool_call("opencode_activity"),
            tool_call("opencode_activity"),
        ]
    )
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert [item["template_id"] for item in awx.launch_calls] == [219, 500, 219]
    assert len(model.inputs) == 4
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == [
        "cluster_overview",
        "opencode_activity",
        "opencode_runner",
    ]
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"


def test_opencode_activity_is_bounded_by_graph_deadline_and_shared_budget():
    gateway = FakeGateway()
    awx = FakeAwx(delay=2.0)
    model = ScriptedModel([tool_call()])
    started = time.monotonic()
    with TestClient(
        make_app(
            gateway,
            awx,
            model,
            graph_deadline_seconds=0.2,
            deadline_seconds=5.0,
        )
    ) as client:
        response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
    elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert elapsed < 1.0
    body = response.json()
    assert validate_document(body) == "response"
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] in ("timed_out", "deadline_exceeded")
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"
    assert len(awx.launch_calls) == 1


def test_awx_client_template_219_is_restricted_to_approved_read_only_endpoint():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"id": 42, "status": "successful"})
        if request.url.path.endswith("/job_events/"):
            return httpx.Response(200, json=load_opencode_events())
        return httpx.Response(200, json={"id": 42, "status": "successful"})

    client = AwxClient(
        AwxConfig(
            base_url=AWX_BASE,
            token=AWX_TOKEN,
            opencode_database_path=OPENCODE_DB,
        ),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )

    async def exercise():
        launch = await client.launch_approved_inspection_job(
            219,
            {
                "query": "opencode_activity",
                "database_path": OPENCODE_DB,
                "session_id": SESSION_ID,
            },
        )
        status = await client.fetch_job_status("42")
        events = await client.fetch_job_events("42")
        rejected = []
        bad_calls = [
            (
                219,
                {
                    "query": "opencode_activity",
                    "database_path": OPENCODE_DB,
                    "session_id": SESSION_ID,
                    "command": "sqlite3",
                },
            ),
            (
                219,
                {
                    "query": "cluster_overview",
                    "database_path": OPENCODE_DB,
                    "session_id": SESSION_ID,
                },
            ),
            (
                219,
                {
                    "query": "opencode_activity",
                    "database_path": "relative.db",
                    "session_id": SESSION_ID,
                },
            ),
            (
                219,
                {
                    "query": "opencode_activity",
                    "database_path": OPENCODE_DB,
                    "session_id": "../escape",
                },
            ),
            (
                303,
                {
                    "query": "opencode_activity",
                    "database_path": OPENCODE_DB,
                    "session_id": SESSION_ID,
                },
            ),
            (
                500,
                {
                    "query": "opencode_activity",
                    "database_path": OPENCODE_DB,
                    "session_id": SESSION_ID,
                },
            ),
        ]
        for template_id, extra_vars in bad_calls:
            try:
                await client.launch_approved_inspection_job(
                    template_id, extra_vars
                )
            except AwxInspectionError as exc:
                rejected.append(exc.code)
        return launch, status, events, rejected

    launch, status, events, rejected = asyncio.run(exercise())
    assert launch["id"] == 42
    assert status["status"] == "successful"
    assert events["count"] == 2
    assert rejected == ["unapproved_template"] * 6
    assert len(seen) == 3
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/api/v2/job_templates/219/launch/"
    assert json.loads(seen[0].content) == {
        "extra_vars": {
            "query": "opencode_activity",
            "database_path": OPENCODE_DB,
            "session_id": SESSION_ID,
        }
    }
    assert seen[1].method == "GET"
    assert seen[1].url.path == "/api/v2/jobs/42/"
    assert seen[2].method == "GET"
    assert seen[2].url.path == "/api/v2/jobs/42/job_events/"
    assert all(
        request.headers["authorization"] == "Bearer {}".format(AWX_TOKEN)
        for request in seen
    )


def test_opencode_activity_issue53_proven_retry_binding_succeeds():
    gateway_result, awx_result = issue53_results(
        "bindings_{}_proven.json".format(ISSUE53_RUN_ID)
    )
    assert [item["session_id"] for item in gateway_result.execution_bindings] == [
        None,
        ISSUE53_PRIMARY_SESSION,
    ]
    assert [item["session_id"] for item in awx_result.execution_bindings] == [
        None,
        ISSUE53_PRIMARY_SESSION,
    ]
    gateway = FakeGateway(gateway_result)
    awx = FakeAwx(baseline_result=awx_result)
    model = ScriptedModel([tool_call(), summary_message()])

    response = post_investigation(
        gateway, awx, model, run_id=ISSUE53_RUN_ID
    )

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert awx.launch_calls == [
        {
            "template_id": 219,
            "extra_vars": {
                "query": "opencode_activity",
                "database_path": OPENCODE_DB,
                "session_id": ISSUE53_PRIMARY_SESSION,
            },
        }
    ]
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "ok"
    assert envelope["target"] == ISSUE53_PRIMARY_SESSION
    assert envelope["evidence"]
    for item in envelope["evidence"]:
        assert item["identity"] == {
            "afk_run_id": ISSUE53_RUN_ID,
            "execution_id": ISSUE53_RETRY_BINDING_ID,
        }


def test_opencode_activity_issue53_legacy_session_id_and_stage_proof_succeeds():
    gateway_result, awx_result = issue53_results(
        "bindings_{}_legacy.json".format(ISSUE53_RUN_ID)
    )
    gateway_binding = gateway_result.execution_bindings[0]
    assert gateway_binding["status"] == "established"
    assert gateway_binding["session_id"] == ISSUE53_PRIMARY_SESSION
    assert gateway_binding["external_session_id"] is None
    assert gateway_binding["external_session_ids"] == []
    assert gateway_binding["stage"] is None
    assert awx_result.execution_bindings[0]["session_id"] == ISSUE53_PRIMARY_SESSION
    gateway = FakeGateway(gateway_result)
    awx = FakeAwx(baseline_result=awx_result)
    model = ScriptedModel([tool_call(), summary_message()])

    response = post_investigation(
        gateway, awx, model, run_id=ISSUE53_RUN_ID
    )

    assert response.status_code == 200
    assert validate_document(response.json()) == "response"
    assert awx.launch_calls == [
        {
            "template_id": 219,
            "extra_vars": {
                "query": "opencode_activity",
                "database_path": OPENCODE_DB,
                "session_id": ISSUE53_PRIMARY_SESSION,
            },
        }
    ]
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "ok"
    assert envelope["target"] == ISSUE53_PRIMARY_SESSION


def test_opencode_activity_issue53_missing_awx_session_stays_unproven():
    gateway_result, awx_result = issue53_results(
        "bindings_{}_missing.json".format(ISSUE53_RUN_ID)
    )
    gateway = FakeGateway(gateway_result)
    awx = FakeAwx(baseline_result=awx_result)
    model = ScriptedModel([tool_call(), summary_message()])

    response = post_investigation(
        gateway, awx, model, run_id=ISSUE53_RUN_ID
    )

    assert response.status_code == 200
    assert validate_document(response.json()) == "response"
    assert awx.launch_calls == []
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "unavailable"
    assert envelope["target"] == "unproven"
    assert envelope["evidence"] == []
    assert any("not proven" in warning for warning in envelope["warnings"])


def test_opencode_activity_issue53_ambiguous_sessions_remain_unavailable():
    gateway_result, awx_result = issue53_results(
        "bindings_{}_ambiguous.json".format(ISSUE53_RUN_ID)
    )
    gateway = FakeGateway(gateway_result)
    awx = FakeAwx(baseline_result=awx_result)
    model = ScriptedModel([tool_call(), summary_message()])

    response = post_investigation(
        gateway, awx, model, run_id=ISSUE53_RUN_ID
    )

    assert response.status_code == 200
    assert validate_document(response.json()) == "response"
    assert awx.launch_calls == []
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "error"
    assert envelope["target"] == "unproven"
    assert envelope["evidence"] == []
    assert any("ambiguous" in warning for warning in envelope["warnings"])


def test_opencode_activity_issue53_conflicting_bindings_remain_unavailable():
    gateway_result, awx_result = issue53_results(
        "bindings_{}_conflicting.json".format(ISSUE53_RUN_ID)
    )
    gateway = FakeGateway(gateway_result)
    awx = FakeAwx(baseline_result=awx_result)
    model = ScriptedModel([tool_call(), summary_message()])

    response = post_investigation(
        gateway, awx, model, run_id=ISSUE53_RUN_ID
    )

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["decision"]["rule_id"] == "conflict.fail_closed"
    assert awx.launch_calls == []
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "error"
    assert envelope["target"] == "unproven"
    assert envelope["evidence"] == []
    assert any(
        "conflicting" in warning and "not proven" in warning
        for warning in envelope["warnings"]
    )


def test_opencode_activity_issue53_foreign_binding_remains_unavailable():
    gateway_result, _ = issue53_results(
        "bindings_{}_legacy.json".format(ISSUE53_RUN_ID)
    )
    awx = FakeAwx()
    adapter = AwxInspectionAdapter(awx, opencode_database_path=OPENCODE_DB)
    foreign_binding = dict(
        gateway_result.execution_bindings[0], afk_run_id="run-foreign"
    )
    envelope = asyncio.run(
        adapter.inspect_opencode_activity(
            ISSUE53_RUN_ID,
            execution_bindings=[foreign_binding],
            evidence=gateway_result.evidence,
            budget=RequestBudget(5.0),
        )
    )

    assert envelope.status == "unavailable"
    assert envelope.target == "unproven"
    assert envelope.evidence == []
    assert any("different AFK run" in warning for warning in envelope.warnings)
    assert awx.launch_calls == []
