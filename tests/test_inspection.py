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
    MAX_JOB_EVENT_PAGES,
    MAX_JOB_EVENT_RECORDS,
)
from afk_investigator.budget import RequestBudget
from afk_investigator.gateway import GatewayConfig, GatewayFetchResult
from afk_investigator.graph import GraphInvestigator, ok_summary
from afk_investigator.inspection import AwxInspectionAdapter
from afk_investigator.validate import validate_document, validation_errors

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "awx"
RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"
CLUSTER_CONTEXT = "public-prod"
AWX_BASE = "https://awx.example.invalid"
RAW_EVENT_SECRET = "must-not-escape"
RAW_STDOUT_SECRET = "raw-sensitive-log"
EXCEPTION_TEXT = "raw exception text must not escape"


def load_events_fixture() -> Dict[str, Any]:
    return json.loads(
        (FIXTURES / "job_events_cluster_overview.json").read_text(encoding="utf-8")
    )


def load_job_18165_events_fixture() -> Dict[str, Any]:
    return json.loads(
        (
            FIXTURES / "job_events_cluster_overview_job_18165.json"
        ).read_text(encoding="utf-8")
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
                "succeeded",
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
                "source_link": AWX_BASE + "/api/v2/jobs/101/",
                "evidence_ids": ["ev-awx-job-101"],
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
        cluster_context: str = CLUSTER_CONTEXT,
        baseline_result: Optional[AwxFetchResult] = None,
        launch_error: Optional[BaseException] = None,
        status_error: Optional[BaseException] = None,
        events_error: Optional[BaseException] = None,
        events_payload: Optional[Any] = None,
        launch_status: str = "successful",
        delay: float = 0.0,
    ) -> None:
        self.config = AwxConfig(
            base_url=AWX_BASE,
            token=AWX_TOKEN,
            cluster_context=cluster_context,
        )
        self.baseline_result = baseline_result or awx_success_result()
        self.launch_error = launch_error
        self.status_error = status_error
        self.events_error = events_error
        self.events_payload = (
            load_events_fixture() if events_payload is None else events_payload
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


class SlowModel:
    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.inputs: List[Dict[str, Any]] = []

    async def ainvoke(self, payload: Dict[str, Any]) -> Any:
        self.inputs.append(copy.deepcopy(payload))
        await asyncio.sleep(self.delay)
        return summary_message()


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


def tool_call(name: str = "cluster_overview", args: Optional[Dict[str, Any]] = None) -> AIMessage:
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


def make_app(gateway: FakeGateway, awx: Optional[FakeAwx], model: Any = None, **kwargs: Any):
    return create_app(
        client=gateway,
        awx_client=awx,
        investigation_model=model,
        clock=lambda: FIXED_NOW,
        **kwargs,
    )


def post_investigation_timed(app: Any):
    started = time.monotonic()
    with TestClient(app) as client:
        response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
    return response, time.monotonic() - started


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


def test_cluster_overview_uses_approved_template_normalizes_events_and_redacts(caplog):
    gateway = FakeGateway()
    awx = FakeAwx()

    def cite_supplemental(payload: Dict[str, Any]) -> AIMessage:
        inspection_ids = [
            item["evidence_id"]
            for item in payload["evidence"]
            if item.get("fact_kind") == "inspection_result"
        ]
        assert inspection_ids
        return summary_message(
            findings=[
                {
                    "text": "The configured public cluster reports three ready nodes.",
                    "evidence_ids": [inspection_ids[0]],
                }
            ],
            hypotheses=[
                {
                    "text": "A future node capacity review may be useful.",
                    "confirmed": False,
                }
            ],
            next_checks=[
                {"text": "Review cluster node status read-only."}
            ],
        )

    model = ScriptedModel(
        [tool_call(args={"query": "cluster_overview"}), cite_supplemental]
    )
    with caplog.at_level(logging.DEBUG):
        response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert validation_errors(body) == []
    assert awx.launch_calls == [
        {
            "template_id": 500,
            "extra_vars": {
                "query": "cluster_overview",
                "cluster_context": CLUSTER_CONTEXT,
            },
        }
    ]
    assert len(model.inputs) == 2
    first_payload, second_payload = model.inputs
    assert [tool_item["name"] for tool_item in first_payload["available_tools"]] == [
        "cluster_overview",
        "opencode_runner",
    ]
    assert second_payload["tool_calls_used"] == 1
    assert len(second_payload["tool_results"]) == 1
    envelope = second_payload["tool_results"][0]
    assert set(envelope) == {
        "status",
        "target",
        "observed_at",
        "evidence",
        "warnings",
    }
    assert envelope["status"] == "ok"
    assert envelope["target"] == CLUSTER_CONTEXT
    assert envelope["observed_at"] == "2026-12-18T03:38:02Z"
    assert envelope["warnings"] == []
    assert envelope["evidence"]
    for item in envelope["evidence"]:
        assert item["source"] == "awx"
        assert item["fact_kind"] == "inspection_result"
        assert item["fact_state"] == "established"
        assert item["identity"] == {
            "afk_run_id": RUN_ID,
            "execution_id": None,
        }
        assert item["source_link"].startswith(AWX_BASE)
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
    serialized_inputs = json.dumps(model.inputs)
    for forbidden in (
        AWX_TOKEN,
        GATEWAY_TOKEN,
        RAW_EVENT_SECRET,
        RAW_STDOUT_SECRET,
        "event_data",
        "stdout",
        "raw_secret",
        "Traceback",
    ):
        assert forbidden not in response.text
        assert forbidden not in serialized_inputs
        assert forbidden not in caplog.text


def post_investigation_timed_inner(gateway, awx, model, **kwargs):
    with TestClient(make_app(gateway, awx, model, **kwargs)) as client:
        return client.post("/v1/investigations", json={"afk_run_id": RUN_ID})


def _summary_diagnostic_events(caplog: Any) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for record in caplog.records:
        if record.name != "afk_investigator.diagnostics":
            continue
        try:
            parsed = json.loads(record.getMessage())
        except (TypeError, ValueError):
            continue
        if (
            isinstance(parsed, dict)
            and parsed.get("event") == "provider_diagnostic"
            and parsed.get("operation") == "summary"
        ):
            events.append(parsed)
    return events


def test_cluster_overview_normalizes_ansible_facts_nested_job_18165_fixture():
    awx = FakeAwx(events_payload=load_job_18165_events_fixture())
    adapter = AwxInspectionAdapter(awx, cluster_context=CLUSTER_CONTEXT)
    envelope = asyncio.run(
        adapter.inspect_cluster_overview(RUN_ID, budget=RequestBudget(5.0))
    )

    assert envelope.status == "ok"
    assert envelope.target == CLUSTER_CONTEXT
    assert envelope.warnings == []
    assert len(envelope.evidence) == 15
    fact_values = {item["fact_value"] for item in envelope.evidence}
    assert "cluster_overview[public-prod].nodes_total=3" in fact_values
    assert "cluster_overview[public-prod].pods_running=12" in fact_values
    assert "cluster_overview[public-prod].kubernetes_version=v1.28.3" in fact_values
    for item in envelope.evidence:
        assert item["source"] == "awx"
        assert item["fact_kind"] == "inspection_result"
        assert item["fact_state"] == "established"
        assert item["source_link"] == AWX_BASE + "/api/v2/jobs/42/"
        assert item["identity"] == {
            "afk_run_id": RUN_ID,
            "execution_id": None,
        }
    serialized = json.dumps(envelope.to_dict())
    for forbidden in (
        AWX_TOKEN,
        RAW_EVENT_SECRET,
        RAW_STDOUT_SECRET,
        "ansible_facts",
        "event_data",
        "stdout",
        "raw_secret",
    ):
        assert forbidden not in serialized


@pytest.mark.parametrize(
    "payload_shape",
    ["bare_list", "ansible_facts_wrapper", "msg_wrapper", "named_var_wrapper"],
)
def test_cluster_overview_accepts_alternate_event_envelopes(payload_shape):
    contract_payload = {
        "query": "cluster_overview",
        "cluster_context": CLUSTER_CONTEXT,
        "facts": {
            "nodes_total": 3,
            "nodes_ready": 3,
            "kubernetes_version": "  v1.28.3\n",
        },
    }
    result = contract_payload
    if payload_shape == "ansible_facts_wrapper":
        result = {"ansible_facts": contract_payload, "changed": False}
    elif payload_shape == "msg_wrapper":
        result = {"msg": contract_payload, "changed": False}
    elif payload_shape == "named_var_wrapper":
        result = {"cluster_overview": contract_payload, "changed": False}
    event = {
        "id": 91,
        "job": 42,
        "event": "runner_on_ok",
        "counter": 1,
        "finished": FIXED_NOW,
        "event_data": {"task": "cluster_overview", "res": result},
    }
    payload = [event] if payload_shape == "bare_list" else {"results": [event]}
    awx = FakeAwx(events_payload=payload)
    adapter = AwxInspectionAdapter(awx, cluster_context=CLUSTER_CONTEXT)
    envelope = asyncio.run(
        adapter.inspect_cluster_overview(RUN_ID, budget=RequestBudget(5.0))
    )

    assert envelope.status == "ok"
    assert envelope.warnings == []
    fact_values = {item["fact_value"] for item in envelope.evidence}
    assert fact_values == {
        "cluster_overview[public-prod].nodes_total=3",
        "cluster_overview[public-prod].nodes_ready=3",
        "cluster_overview[public-prod].kubernetes_version=v1.28.3",
    }


def test_cluster_overview_marks_incomplete_event_page_as_truncated():
    event = load_events_fixture()["results"][0]
    awx = FakeAwx(
        events_payload={
            "count": 2,
            "next": AWX_BASE + "/api/v2/jobs/42/job_events/?page=2&page_size=50",
            "results": [event],
        }
    )
    adapter = AwxInspectionAdapter(awx, cluster_context=CLUSTER_CONTEXT)
    envelope = asyncio.run(
        adapter.inspect_cluster_overview(RUN_ID, budget=RequestBudget(5.0))
    )

    assert envelope.status == "partial"
    assert envelope.evidence
    assert "AWX job-event data was truncated." in envelope.warnings
    assert "AWX job events contained no cluster_overview result." not in envelope.warnings


def test_cluster_overview_restores_result_from_later_paginated_event_page():
    seen: List[httpx.Request] = []
    events = load_events_fixture()["results"]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"id": 42, "status": "successful"})
        if request.url.path == "/api/v2/jobs/42/":
            return httpx.Response(200, json={"id": 42, "status": "successful"})
        if request.url.path == "/api/v2/jobs/42/job_events/":
            if request.url.params.get("page") == "2":
                return httpx.Response(
                    200,
                    json={"count": 2, "next": None, "results": [events[0]]},
                )
            return httpx.Response(
                200,
                json={
                    "count": 2,
                    "next": (
                        AWX_BASE
                        + "/api/v2/jobs/42/job_events/?page=2&page_size=50"
                    ),
                    "results": [{"id": 90, "event": "playbook_on_start"}],
                },
            )
        return httpx.Response(404, json={"detail": "Not found."})

    client = AwxClient(
        AwxConfig(
            base_url=AWX_BASE,
            token=AWX_TOKEN,
            cluster_context=CLUSTER_CONTEXT,
        ),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    adapter = AwxInspectionAdapter(
        client, cluster_context=CLUSTER_CONTEXT, poll_interval_seconds=0.001
    )
    envelope = asyncio.run(
        adapter.inspect_cluster_overview(RUN_ID, budget=RequestBudget(5.0))
    )

    assert envelope.status == "ok"
    assert envelope.warnings == []
    assert envelope.evidence
    assert all(item["fact_value"].startswith("cluster_overview[public-prod].") for item in envelope.evidence)
    event_requests = [
        request
        for request in seen
        if request.url.path == "/api/v2/jobs/42/job_events/"
    ]
    assert len(event_requests) == 2
    assert [request.url.params.get("page") for request in event_requests] == [
        None,
        "2",
    ]
    assert all(
        request.headers["authorization"] == "Bearer {}".format(AWX_TOKEN)
        for request in event_requests
    )


def test_awx_fetch_job_events_rejects_unsafe_next_link_without_credentials():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "count": 2,
                "next": "https://evil.example.invalid/api/v2/jobs/42/job_events/?page=2",
                "results": [load_events_fixture()["results"][0]],
            },
        )

    client = AwxClient(
        AwxConfig(base_url=AWX_BASE, token=AWX_TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    with pytest.raises(AwxInspectionError) as exc:
        asyncio.run(client.fetch_job_events("42"))

    assert exc.value.code == "malformed_response"
    assert len(seen) == 1
    assert seen[0].url.host == "awx.example.invalid"


def test_awx_fetch_job_events_is_bounded_when_pagination_never_ends():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        page = int(request.url.params.get("page", "1"))
        return httpx.Response(
            200,
            json={
                "count": 1000,
                "next": (
                    AWX_BASE
                    + "/api/v2/jobs/42/job_events/?page={}&page_size=50".format(
                        page + 1
                    )
                ),
                "results": [
                    {
                        "id": page,
                        "event": "playbook_on_task_start",
                        "counter": page,
                    }
                ],
            },
        )

    client = AwxClient(
        AwxConfig(base_url=AWX_BASE, token=AWX_TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    payload = asyncio.run(client.fetch_job_events("42"))

    assert len(seen) <= MAX_JOB_EVENT_PAGES
    assert len(payload["results"]) <= MAX_JOB_EVENT_RECORDS
    assert payload["next"] is not None
    assert payload["truncated"] is True


@pytest.mark.parametrize(
    "overrides,expected_status,expected_warnings",
    [
        (
            {
                "launch_status": "failed",
                "events_payload": {
                    "results": [
                        {
                            "id": 1,
                            "job": 42,
                            "event": "runner_on_failed",
                            "counter": 1,
                            "finished": FIXED_NOW,
                            "event_data": {
                                "task": "cluster_overview",
                                "res": {
                                    "failed": True,
                                    "msg": "raw fabricator output must-not-escape",
                                },
                            },
                        }
                    ]
                },
            },
            "error",
            [
                "AWX job events contained no cluster_overview result.",
                "AWX inspection job did not complete successfully.",
            ],
        ),
        (
            {
                "launch_status": "successful",
                "events_error": AwxInspectionError("not_found"),
            },
            "unavailable",
            ["AWX job-event data was unavailable."],
        ),
        (
            {
                "launch_status": "successful",
                "events_payload": {
                    "results": [
                        {
                            "id": 1,
                            "job": 42,
                            "event": "runner_on_ok",
                            "counter": 1,
                            "finished": FIXED_NOW,
                            "event_data": {
                                "task": "cluster_overview",
                                "res": {
                                    "query": "cluster_overview",
                                    "cluster_context": CLUSTER_CONTEXT,
                                    "facts": "not-a-mapping",
                                },
                            },
                        }
                    ]
                },
            },
            "error",
            ["AWX job-event data was malformed."],
        ),
    ],
)
def test_cluster_overview_distinguishes_template_event_and_normalization_failures(
    overrides, expected_status, expected_warnings
):
    awx = FakeAwx(**overrides)
    adapter = AwxInspectionAdapter(awx, cluster_context=CLUSTER_CONTEXT)
    envelope = asyncio.run(
        adapter.inspect_cluster_overview(RUN_ID, budget=RequestBudget(5.0))
    )

    assert envelope.status == expected_status
    assert envelope.target == CLUSTER_CONTEXT
    assert envelope.evidence == []
    assert envelope.warnings == expected_warnings
    serialized = json.dumps(envelope.to_dict())
    assert AWX_TOKEN not in serialized
    assert RAW_EVENT_SECRET not in serialized
    assert "raw fabricator output" not in serialized


@pytest.mark.parametrize(
    "tool_name,args",
    [
        ("fetch_awx_jobs", {}),
        ("cluster_overview", {"template_id": 500}),
        ("cluster_overview", {"query": "secrets"}),
        ("cluster_overview", {"target": "other-cluster"}),
        ("cluster_overview", {"cluster_context": "other"}),
        ("cluster_overview", {"namespace": "default"}),
        ("cluster_overview", {"command": "kubectl get secrets"}),
        ("cluster_overview", {"write": True}),
        ("cluster_overview", {"url": "https://evil.example.invalid"}),
        ("cluster_overview", {"job_id": 42}),
    ],
)
def test_unapproved_tools_arguments_templates_and_writes_are_rejected(tool_name, args):
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call(name=tool_name, args=args)])
    response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert awx.launch_calls == []
    assert len(model.inputs) == 1
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == [
        "cluster_overview",
        "opencode_runner",
    ]
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"


def test_envelope_missing_template_malformed_unavailable_and_tool_failure_are_sanitized():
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
    ]
    for name, overrides, expected_status, warning_fragment in cases:
        gateway = FakeGateway()
        awx = FakeAwx(**overrides)
        model = ScriptedModel([tool_call(), summary_message()])
        response = post_investigation_timed_inner(gateway, awx, model)
        assert response.status_code == 200, name
        body = response.json()
        assert validate_document(body) == "response", name
        assert body["decision"]["category"] == "no_failure_detected", name
        assert body["failure_stage"]["value"] == "none", name
        assert len(model.inputs) == 2, name
        envelope = model.inputs[1]["tool_results"][0]
        assert envelope["status"] == expected_status, name
        assert envelope["target"] == CLUSTER_CONTEXT, name
        assert envelope["warnings"], name
        assert any(
            warning_fragment in warning for warning in envelope["warnings"]
        ), name
        serialized = json.dumps(model.inputs) + response.text
        assert EXCEPTION_TEXT not in serialized, name
        assert AWX_TOKEN not in serialized, name


@pytest.mark.parametrize(
    "launch_status,overrides,expected_status,expected_warnings",
    [
        (
            "successful",
            {"events_error": AwxInspectionError("not_found")},
            "unavailable",
            ["AWX job-event data was unavailable."],
        ),
        (
            "successful",
            {"events_error": AwxInspectionError("unavailable")},
            "unavailable",
            ["AWX supplemental inspection was unavailable."],
        ),
        (
            "successful",
            {"events_error": AwxInspectionError("malformed_response")},
            "error",
            ["AWX job-event data was malformed."],
        ),
        (
            "successful",
            {"events_payload": {"results": []}},
            "unavailable",
            ["AWX job events contained no cluster_overview result."],
        ),
        (
            "failed",
            {"events_error": AwxInspectionError("not_found")},
            "error",
            [
                "AWX job-event data was unavailable.",
                "AWX inspection job did not complete successfully.",
            ],
        ),
        (
            "failed",
            {"events_error": AwxInspectionError("unavailable")},
            "error",
            [
                "AWX supplemental inspection was unavailable.",
                "AWX inspection job did not complete successfully.",
            ],
        ),
        (
            "failed",
            {"events_error": AwxInspectionError("malformed_response")},
            "error",
            [
                "AWX job-event data was malformed.",
                "AWX inspection job did not complete successfully.",
            ],
        ),
        (
            "failed",
            {"events_payload": {"results": []}},
            "error",
            [
                "AWX job events contained no cluster_overview result.",
                "AWX inspection job did not complete successfully.",
            ],
        ),
        (
            "failed",
            {"events_payload": {"unexpected": []}},
            "error",
            [
                "AWX job-event data was malformed.",
                "AWX inspection job did not complete successfully.",
            ],
        ),
    ],
)
def test_supplemental_job_failure_and_event_failures_are_distinguished(
    launch_status, overrides, expected_status, expected_warnings
):
    gateway = FakeGateway()
    awx = FakeAwx(launch_status=launch_status, **overrides)
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == expected_status
    assert envelope["target"] == CLUSTER_CONTEXT
    assert envelope["evidence"] == []
    assert envelope["warnings"] == expected_warnings


@pytest.mark.parametrize(
    "status_error,expected_status,expected_warning",
    [
        (
            AwxInspectionError("not_found"),
            "unavailable",
            "AWX inspection job was unavailable.",
        ),
        (
            AwxInspectionError("malformed_response"),
            "error",
            "AWX inspection job data was malformed.",
        ),
    ],
)
def test_job_status_lookup_failures_do_not_use_event_warnings(
    status_error, expected_status, expected_warning
):
    awx = FakeAwx(launch_status="running", status_error=status_error)
    adapter = AwxInspectionAdapter(
        awx,
        cluster_context=CLUSTER_CONTEXT,
        poll_interval_seconds=0.001,
    )
    envelope = asyncio.run(
        adapter.inspect_cluster_overview(RUN_ID, budget=RequestBudget(5.0))
    )

    assert envelope.status == expected_status
    assert envelope.target == CLUSTER_CONTEXT
    assert envelope.evidence == []
    assert envelope.warnings == [expected_warning]
    assert awx.events_calls == []


def test_job_launch_malformed_response_does_not_use_event_warning():
    awx = FakeAwx(launch_error=AwxInspectionError("malformed_response"))
    adapter = AwxInspectionAdapter(awx, cluster_context=CLUSTER_CONTEXT)
    envelope = asyncio.run(
        adapter.inspect_cluster_overview(RUN_ID, budget=RequestBudget(5.0))
    )

    assert envelope.status == "error"
    assert envelope.target == CLUSTER_CONTEXT
    assert envelope.evidence == []
    assert envelope.warnings == ["AWX inspection job data was malformed."]
    assert awx.events_calls == []


def test_envelope_partial_events_retain_valid_normalized_evidence():
    gateway = FakeGateway()
    valid = load_events_fixture()["results"][0]
    awx = FakeAwx(events_payload={"results": [valid, "malformed-event-entry"]})
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "partial"
    assert envelope["evidence"]
    assert any("malformed" in warning for warning in envelope["warnings"])
    assert body["decision"]["category"] == "no_failure_detected"


@pytest.mark.parametrize(
    "settings",
    [
        {"deadline_seconds": 5.0, "graph_deadline_seconds": 0.2},
        {"deadline_seconds": 0.2, "graph_deadline_seconds": 5.0},
    ],
)
def test_supplemental_inspection_is_bounded_by_graph_deadline_and_shared_budget(settings):
    gateway = FakeGateway()
    awx = FakeAwx(delay=2.0)
    model = ScriptedModel([tool_call()])
    response, elapsed = post_investigation_timed(
        make_app(gateway, awx, model, **settings)
    )

    assert response.status_code == 200
    assert elapsed < 1.0
    body = response.json()
    assert validate_document(body) == "response"
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] in ("timed_out", "deadline_exceeded")
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"
    assert len(awx.launch_calls) == 1


def test_inspection_timeout_envelope_is_exposed_on_graph_result():
    gateway = FakeGateway()
    awx = FakeAwx(delay=2.0)
    model = ScriptedModel([tool_call()])
    investigator = GraphInvestigator(
        gateway,
        awx,
        model,
        graph_deadline_seconds=0.2,
    )
    result = asyncio.run(
        investigator.investigate(RUN_ID, RequestBudget(deadline_seconds=5.0))
    )
    assert len(result.inspections) == 1
    envelope = result.inspections[0]
    assert envelope["status"] == "unavailable"
    assert any("timed out" in warning for warning in envelope["warnings"])
    assert result.summary["status"] == "unavailable"
    assert result.evidence


def test_three_supplemental_call_limit_and_early_completion():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call() for _ in range(4)])
    response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(awx.launch_calls) == 3
    assert len(model.inputs) == 4
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["decision"]["category"] == "no_failure_detected"

    gateway_early = FakeGateway()
    awx_early = FakeAwx()
    early_model = ScriptedModel([tool_call(), summary_message()])
    early_response = post_investigation_timed_inner(
        gateway_early, awx_early, early_model
    )
    assert early_response.status_code == 200
    early_body = early_response.json()
    assert validate_document(early_body) == "response"
    assert len(awx_early.launch_calls) == 1
    assert len(early_model.inputs) == 2
    assert early_body["summary"]["status"] == "ok"
    assert early_body["decision"]["category"] == "no_failure_detected"


def test_fifty_record_cap_preserves_critical_baseline_and_reconciles_envelopes():
    gateway_evidence = [
        make_evidence(
            "ev-gw-execution-exec-{}".format(index),
            "gateway",
            "execution_status",
            "succeeded",
            execution_id="exec-{}".format(index),
        )
        for index in range(49)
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
            evidence=gateway_evidence + [failed],
            execution_bindings=[],
        )
    )
    fact_names = [
        "nodes_total",
        "nodes_ready",
        "nodes_not_ready",
        "namespaces_total",
        "pods_total",
        "pods_running",
        "pods_pending",
        "pods_failed",
        "pods_succeeded",
        "services_total",
        "deployments_total",
        "deployments_unavailable",
        "daemonsets_total",
        "statefulsets_total",
        "kubernetes_version",
    ]
    overflow_events = {
        "results": [
            {
                "id": index,
                "job": 42,
                "event": "runner_on_ok",
                "counter": index,
                "finished": "2026-12-18T03:38:02Z",
                "event_data": {
                    "task": "cluster_overview",
                    "res": {
                        "query": "cluster_overview",
                        "cluster_context": CLUSTER_CONTEXT,
                        "facts": {
                            fact_names[index % len(fact_names)]: (
                                "v{}".format(index)
                                if fact_names[index % len(fact_names)]
                                == "kubernetes_version"
                                else index
                            )
                        },
                    },
                },
            }
            for index in range(60)
        ]
    }
    awx = FakeAwx(baseline_result=awx_success_result(), events_payload=overflow_events)
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(body["evidence"]) == 50
    assert all(
        item.get("fact_kind") != "inspection_result" for item in body["evidence"]
    )
    kept_ids = {item["evidence_id"] for item in body["evidence"]}
    assert "ev-gw-execution-exec-failed" in kept_ids
    assert body["decision"]["category"] == "failure_detected"
    assert body["failure_stage"]["value"] == "execution"
    assert "ev-gw-execution-exec-failed" in body["failure_stage"]["evidence_ids"]
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "partial"
    assert any("cap" in warning for warning in envelope["warnings"])
    assert (
        "Some supplemental inspection evidence was omitted by the response "
        "evidence cap."
    ) in envelope["warnings"]
    assert envelope["evidence"] == []

    baseline_body = post_investigation_timed_inner(
        gateway,
        FakeAwx(baseline_result=awx_success_result()),
        ScriptedModel([summary_message()]),
    ).json()
    assert validate_document(baseline_body) == "response"
    assert baseline_fields(body) == baseline_fields(baseline_body)


def test_supplemental_outcomes_and_model_failures_do_not_change_deterministic_fields():
    baseline_gateway = FakeGateway()
    baseline_awx = FakeAwx()
    baseline_response = post_investigation_timed_inner(
        baseline_gateway, baseline_awx, None
    )
    assert baseline_response.status_code == 200
    baseline_body = baseline_response.json()
    assert validate_document(baseline_body) == "response"
    expected = baseline_fields(baseline_body)
    assert baseline_body["decision"]["category"] == "no_failure_detected"

    class FailingModel:
        async def ainvoke(self, payload: Dict[str, Any]) -> Any:
            raise RuntimeError(EXCEPTION_TEXT)

    scenarios = [
        ("skip", ScriptedModel([summary_message()]), {}),
        ("successful_tool", ScriptedModel([tool_call(), summary_message()]), {}),
        (
            "missing_template",
            ScriptedModel([tool_call(), summary_message()]),
            {"launch_error": AwxInspectionError("missing_template")},
        ),
        (
            "malformed_events",
            ScriptedModel([tool_call(), summary_message()]),
            {"events_payload": {"bad": []}},
        ),
        ("model_fails", FailingModel(), {}),
        (
            "model_timeout",
            SlowModel(2.0),
            {"graph_deadline_seconds": 0.2, "deadline_seconds": 5.0},
        ),
    ]
    for name, model, overrides in scenarios:
        gateway = FakeGateway()
        app_keys = {"graph_deadline_seconds", "deadline_seconds"}
        awx_overrides = {
            key: value for key, value in overrides.items() if key not in app_keys
        }
        app_overrides = {
            key: value for key, value in overrides.items() if key in app_keys
        }
        awx = FakeAwx(**awx_overrides)
        response = post_investigation_timed_inner(
            gateway, awx, model, **app_overrides
        )
        assert response.status_code == 200, name
        body = response.json()
        assert validate_document(body) == "response", name
        assert baseline_fields(body) == expected, name
        assert EXCEPTION_TEXT not in response.text, name


def test_missing_required_baseline_is_never_turned_clean_by_supplemental_success():
    failed_baseline = AwxFetchResult(
        source_state={
            "source": "awx",
            "status": "failed",
            "detail": "AWX lookup failed.",
        }
    )
    gateway = FakeGateway()
    awx = FakeAwx(baseline_result=failed_baseline)
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation_timed_inner(gateway, awx, model)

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


def test_cluster_overview_tool_unavailable_without_configured_cluster_context():
    gateway = FakeGateway()
    awx = FakeAwx(cluster_context="")
    model = ScriptedModel([tool_call()])
    response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == [
        "opencode_runner"
    ]
    assert awx.launch_calls == []
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["decision"]["category"] == "no_failure_detected"


def test_contract_1_0_and_1_1_existing_fixtures_remain_valid():
    root = Path(__file__).resolve().parent.parent / "fixtures" / "valid"
    for path in sorted(root.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        assert validate_document(document) in ("request", "response", "error"), path


def test_awx_client_inspection_methods_are_restricted_to_approved_read_only_endpoints():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"id": 42, "status": "successful"})
        if request.url.path.endswith("/job_events/"):
            return httpx.Response(200, json=load_events_fixture())
        return httpx.Response(200, json={"id": 42, "status": "successful"})

    client = AwxClient(
        AwxConfig(
            base_url=AWX_BASE,
            token=AWX_TOKEN,
            cluster_context=CLUSTER_CONTEXT,
        ),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )

    async def exercise():
        launch = await client.launch_approved_inspection_job(
            500,
            {"query": "cluster_overview", "cluster_context": CLUSTER_CONTEXT},
        )
        status = await client.fetch_job_status("42")
        events = await client.fetch_job_events("42")
        rejected = []
        bad_calls = [
            (
                219,
                {"query": "cluster_overview", "cluster_context": CLUSTER_CONTEXT},
            ),
            (
                500,
                {"query": "cluster_overview", "cluster_context": "other-cluster"},
            ),
            (500, {"query": "cluster_overview"}),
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
    assert rejected == ["unapproved_template"] * 3
    assert launch["id"] == 42
    assert status["status"] == "successful"
    assert events["count"] == 2
    assert len(seen) == 3
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/api/v2/job_templates/500/launch/"
    assert json.loads(seen[0].content) == {
        "extra_vars": {
            "query": "cluster_overview",
            "cluster_context": CLUSTER_CONTEXT,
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


def test_create_app_accepts_explicit_trusted_cluster_context_override():
    gateway = FakeGateway()
    awx = FakeAwx(cluster_context="")
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation_timed_inner(
        gateway, awx, model, cluster_context=CLUSTER_CONTEXT
    )
    assert response.status_code == 200
    assert awx.launch_calls == [
        {
            "template_id": 500,
            "extra_vars": {
                "query": "cluster_overview",
                "cluster_context": CLUSTER_CONTEXT,
            },
        }
    ]
    assert model.inputs[0]["available_tools"][0]["name"] == "cluster_overview"


def test_http_response_exposes_sanitized_reconciled_inspections():
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert isinstance(body["inspections"], list)
    assert len(body["inspections"]) == 1
    envelope = body["inspections"][0]
    assert set(envelope) == {
        "status",
        "target",
        "observed_at",
        "evidence",
        "warnings",
    }
    assert envelope["status"] == "ok"
    assert envelope["target"] == CLUSTER_CONTEXT
    assert envelope["warnings"] == []
    assert envelope["evidence"]
    response_ids = {item["evidence_id"] for item in body["evidence"]}
    for item in envelope["evidence"]:
        assert item["evidence_id"] in response_ids
        assert item["source"] == "awx"
        assert item["fact_kind"] == "inspection_result"
    serialized = json.dumps(body["inspections"])
    for forbidden in (
        RAW_EVENT_SECRET,
        RAW_STDOUT_SECRET,
        "event_data",
        "stdout",
        "raw_secret",
    ):
        assert forbidden not in serialized


def test_inspection_dispatch_exception_is_sanitized(monkeypatch, caplog):
    secret_exception_text = "secret dispatch exception text must not escape"

    async def fail_dispatch(self, *args, **kwargs):
        raise RuntimeError(secret_exception_text)

    monkeypatch.setattr(
        AwxInspectionAdapter, "inspect_cluster_overview", fail_dispatch
    )
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call(), summary_message()])
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="afk_investigator.diagnostics"):
        response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert awx.launch_calls == []
    assert len(model.inputs) == 2
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "error"
    assert envelope["target"] == "unproven"
    assert envelope["evidence"] == []
    assert envelope["warnings"] == [
        "Supplemental inspection failed unexpectedly."
    ]
    assert body["inspections"] == [envelope]
    serialized = json.dumps(model.inputs) + response.text
    assert secret_exception_text not in serialized
    events = _summary_diagnostic_events(caplog)
    assert events
    last = events[-1]
    assert last["outcome"] == "success"
    assert last["tool_calls_requested"] == 1
    assert last["tool_calls_accepted"] == 1
    assert last["tool_calls_rejected"] == 0
    assert last["awx_inspection_launches_executed"] == 0
    assert last["tool_names"] == ["cluster_overview"]
    assert last["rejection_reasons"] == []


def test_summary_diagnostics_report_no_tool_counts(caplog):
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([summary_message()])
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="afk_investigator.diagnostics"):
        response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    assert validate_document(response.json()) == "response"
    assert awx.launch_calls == []
    events = _summary_diagnostic_events(caplog)
    assert len(events) == 1
    event = events[0]
    assert event["outcome"] == "success"
    assert event["tool_calls_requested"] == 0
    assert event["tool_calls_accepted"] == 0
    assert event["tool_calls_rejected"] == 0
    assert event["awx_inspection_launches_executed"] == 0
    assert event["tool_names"] == []
    assert event["rejection_reasons"] == []


def test_summary_diagnostics_report_accepted_tool_and_launch_counts(caplog):
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call(), summary_message()])
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="afk_investigator.diagnostics"):
        response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    assert validate_document(response.json()) == "response"
    assert len(awx.launch_calls) == 1
    events = _summary_diagnostic_events(caplog)
    assert len(events) == 2
    first, last = events
    for event in events:
        assert event["outcome"] == "success"
        assert event["tool_calls_requested"] == 1
        assert event["tool_calls_accepted"] == 1
        assert event["tool_calls_rejected"] == 0
        assert event["tool_names"] == ["cluster_overview"]
        assert event["rejection_reasons"] == []
    assert first["awx_inspection_launches_executed"] == 0
    assert last["awx_inspection_launches_executed"] == 1


@pytest.mark.parametrize(
    "message,expected_tool_names,expected_tool_name,expected_reason",
    [
        (
            tool_call(
                name="fetch_awx_jobs",
                args={"token": "raw-diagnostic-args-canary"},
            ),
            [],
            None,
            "unknown_tool",
        ),
        (
            tool_call(args={"query": "raw-diagnostic-args-canary"}),
            ["cluster_overview"],
            "cluster_overview",
            "invalid_arguments",
        ),
    ],
)
def test_summary_diagnostics_report_safe_rejected_tool_call_counts(
    caplog,
    message,
    expected_tool_names,
    expected_tool_name,
    expected_reason,
):
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([message])
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="afk_investigator.diagnostics"):
        response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert awx.launch_calls == []
    events = _summary_diagnostic_events(caplog)
    assert len(events) == 1
    event = events[0]
    assert event["outcome"] == "failed"
    assert event["failure_category"] == "tool_call_rejected"
    assert event["rejection_reason"] == expected_reason
    assert event["tool_name"] == expected_tool_name
    assert event["tool_call_count"] == 0
    assert event["tool_calls_requested"] == 1
    assert event["tool_calls_accepted"] == 0
    assert event["tool_calls_rejected"] == 1
    assert event["awx_inspection_launches_executed"] == 0
    assert event["tool_names"] == expected_tool_names
    assert event["rejection_reasons"] == [expected_reason]
    assert "raw-diagnostic-args-canary" not in caplog.text
    assert "raw-diagnostic-args-canary" not in json.dumps(event)
    assert "raw-diagnostic-args-canary" not in response.text


def test_summary_diagnostics_report_failed_inspection_launch_counts(caplog):
    gateway = FakeGateway()
    awx = FakeAwx(launch_error=RuntimeError(EXCEPTION_TEXT + " " + AWX_TOKEN))
    model = ScriptedModel([tool_call(), summary_message()])
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="afk_investigator.diagnostics"):
        response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert len(awx.launch_calls) == 1
    assert body["inspections"][0]["status"] == "error"
    events = _summary_diagnostic_events(caplog)
    assert len(events) == 2
    last = events[-1]
    assert last["outcome"] == "success"
    assert last["tool_calls_requested"] == 1
    assert last["tool_calls_accepted"] == 1
    assert last["tool_calls_rejected"] == 0
    assert last["awx_inspection_launches_executed"] == 1
    assert last["tool_names"] == ["cluster_overview"]
    assert last["rejection_reasons"] == []
    assert EXCEPTION_TEXT not in caplog.text
    assert AWX_TOKEN not in caplog.text


def test_summary_diagnostics_report_over_budget_counts(caplog):
    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call() for _ in range(4)])
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="afk_investigator.diagnostics"):
        response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert len(awx.launch_calls) == 3
    events = _summary_diagnostic_events(caplog)
    assert len(events) == 4
    assert events[0]["outcome"] == "success"
    assert events[0]["awx_inspection_launches_executed"] == 0
    event = events[-1]
    assert event["outcome"] == "failed"
    assert event["failure_category"] == "tool_call_rejected"
    assert event["rejection_reason"] == "over_budget"
    assert event["tool_name"] == "cluster_overview"
    assert event["tool_call_count"] == 3
    assert event["tool_calls_requested"] == 4
    assert event["tool_calls_accepted"] == 3
    assert event["tool_calls_rejected"] == 1
    assert event["awx_inspection_launches_executed"] == 3
    assert event["tool_names"] == ["cluster_overview"]
    assert event["rejection_reasons"] == ["over_budget"]


def test_summary_diagnostics_saturate_tool_call_counts(caplog):
    gateway = FakeGateway()
    awx = FakeAwx()
    batch = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "cluster_overview",
                "args": {},
                "id": "call-{}".format(index),
                "type": "tool_call",
            }
            for index in range(6)
        ],
    )
    model = ScriptedModel([batch])
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="afk_investigator.diagnostics"):
        response = post_investigation_timed_inner(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert awx.launch_calls == []
    events = _summary_diagnostic_events(caplog)
    assert len(events) == 1
    event = events[0]
    assert event["rejection_reason"] == "over_budget"
    assert event["tool_calls_requested"] == 4
    assert event["tool_calls_accepted"] == 0
    assert event["tool_calls_rejected"] == 4
    assert event["awx_inspection_launches_executed"] == 0
    assert event["tool_names"] == ["cluster_overview"]
    assert event["rejection_reasons"] == ["over_budget"]
