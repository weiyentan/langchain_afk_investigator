from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from afk_investigator.api import create_app
from afk_investigator.awx import AwxClient, AwxConfig
from afk_investigator.gateway import GatewayConfig, GatewayFetchResult
from afk_investigator.validate import validate_document

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "awx"
RUN_ID = "run-2026-cross-issue-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"
CLUSTER_CONTEXT = "public-prod"
AWX_BASE = "https://awx.example.invalid"
DIAGNOSTIC_LOGGER = "afk_investigator.diagnostics"
SENSITIVE_TOOL_ARGS_CANARY = "raw-sensitive-tool-args-canary"


def load_events_fixture() -> Dict[str, Any]:
    return json.loads(
        (FIXTURES / "job_events_cluster_overview.json").read_text(encoding="utf-8")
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


class ScriptedModel:
    def __init__(
        self, responses: List[Any], *, provider: Optional[str] = None
    ) -> None:
        self.responses = list(responses)
        self.provider = provider
        self.inputs: List[Dict[str, Any]] = []

    async def ainvoke(self, payload: Dict[str, Any]) -> Any:
        self.inputs.append(copy.deepcopy(payload))
        if not self.responses:
            raise AssertionError("Scripted model ran out of responses")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def tool_call(
    name: str = "cluster_overview",
    args: Optional[Dict[str, Any]] = None,
    call_id: str = "call-1",
) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": name,
                "args": {} if args is None else args,
                "id": call_id,
                "type": "tool_call",
            }
        ],
    )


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


def test_rejection_diagnostics_combine_with_corrected_job_events_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorded_requests: List[httpx.Request] = []
    events_payload = load_events_fixture()

    def handler(request: httpx.Request) -> httpx.Response:
        recorded_requests.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"id": 42, "status": "successful"})
        if request.url.path == "/api/v2/jobs/42/":
            return httpx.Response(200, json={"id": 42, "status": "successful"})
        if request.url.path == "/api/v2/jobs/42/job_events/":
            return httpx.Response(200, json=events_payload)
        return httpx.Response(404, json={"detail": "Not found."})

    awx_client = AwxClient(
        AwxConfig(
            base_url=AWX_BASE,
            token=AWX_TOKEN,
            cluster_context=CLUSTER_CONTEXT,
        ),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    gateway = FakeGateway()
    model = ScriptedModel(
        [
            tool_call(name="cluster_overview", args={}),
            tool_call(
                name="fetch_awx_jobs",
                args={"token": SENSITIVE_TOOL_ARGS_CANARY},
                call_id="call-2",
            ),
        ],
        provider="openrouter",
    )
    app = create_app(
        client=gateway,
        awx_client=awx_client,
        investigation_model=model,
        clock=lambda: FIXED_NOW,
        cluster_context=CLUSTER_CONTEXT,
    )

    with caplog.at_level(logging.DEBUG, logger=DIAGNOSTIC_LOGGER):
        with TestClient(app) as client:
            response = client.post(
                "/v1/investigations", json={"afk_run_id": RUN_ID}
            )

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"

    assert len(model.inputs) == 2
    second_input = model.inputs[1]
    assert second_input["tool_calls_used"] == 1
    assert second_input["tool_results"]
    envelope = second_input["tool_results"][0]
    assert envelope["status"] == "ok"
    assert envelope["target"] == CLUSTER_CONTEXT
    assert envelope["evidence"]

    job_events_requests = [
        request
        for request in recorded_requests
        if request.method == "GET"
        and request.url.path == "/api/v2/jobs/42/job_events/"
    ]
    assert len(job_events_requests) == 1
    assert job_events_requests[0].url.params["page_size"] == "50"
    assert all(
        not request.url.path.endswith("/events/")
        for request in recorded_requests
    )

    rejection_events = [
        event
        for event in diagnostic_events(caplog)
        if event["failure_category"] == "tool_call_rejected"
    ]
    assert len(rejection_events) == 1
    event = rejection_events[0]
    assert event["operation"] == "summary"
    assert event["provider"] == "openrouter"
    assert event["outcome"] == "failed"
    assert event["rejection_reason"] == "unknown_tool"
    assert event["tool_name"] is None
    assert event["tool_call_count"] == 1
    assert event["tool_calls_requested"] == 2
    assert event["tool_calls_accepted"] == 1
    assert event["tool_calls_rejected"] == 1
    assert event["awx_inspection_launches_executed"] == 1
    assert event["tool_names"] == ["cluster_overview"]
    assert event["rejection_reasons"] == ["unknown_tool"]
    assert re.fullmatch(r"[0-9a-f]{32}", event["correlation_id"])
    assert SENSITIVE_TOOL_ARGS_CANARY not in caplog.text
    assert SENSITIVE_TOOL_ARGS_CANARY not in json.dumps(event)
    assert SENSITIVE_TOOL_ARGS_CANARY not in response.text
