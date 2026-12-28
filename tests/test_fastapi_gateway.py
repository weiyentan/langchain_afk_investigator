from __future__ import annotations

import asyncio
import copy
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
import yaml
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
from afk_investigator.gateway import GatewayConfig, GatewayFetchResult
from afk_investigator.inspection import INSPECTION_ALLOWLIST, AwxInspectionAdapter
from afk_investigator.validate import validate_document

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "awx"
RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:39:00Z"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"
AWX_BASE = "https://awx.example.invalid"
TARGET_URL = "https://fastapi-gateway.example.invalid"
TARGET_NAMESPACE = "gateway-prod"
TARGET_POD = "fastapi-gateway-0"
RAW_LOG_SECRET = "raw-sensitive-pod-log-secret-must-not-escape"
RAW_STDOUT_SECRET = "raw-sensitive-gateway-log"
RAW_METRICS_SECRET = "raw prometheus exposition must-not-escape"
RAW_EVENT_SECRET = "must-not-escape"
EXCEPTION_TEXT = "raw exception text must not escape"


def load_gateway_events() -> Dict[str, Any]:
    return json.loads(
        (FIXTURES / "job_events_fastapi_gateway.json").read_text(encoding="utf-8")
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


def awx_success_result() -> AwxFetchResult:
    evidence_id = "ev-awx-job-101"
    return AwxFetchResult(
        source_state={"source": "awx", "status": "answered_with_match"},
        evidence=[
            {
                "evidence_id": evidence_id,
                "source": "awx",
                "source_link": AWX_BASE + "/api/v2/jobs/101/",
                "identity": {"afk_run_id": RUN_ID, "execution_id": "exec-1"},
                "observed_at": FIXED_NOW,
                "fact_kind": "execution_status",
                "fact_state": "established",
                "fact_value": "succeeded",
            }
        ],
        execution_bindings=[
            {
                "binding_id": "awx-binding-101",
                "afk_run_id": RUN_ID,
                "execution_id": "exec-1",
                "job_id": "101",
                "session_id": "session-101",
                "status": "established",
                "source": "awx",
                "source_link": AWX_BASE + "/api/v2/jobs/101/",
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
        baseline_result: Optional[AwxFetchResult] = None,
        launch_error: Optional[BaseException] = None,
        status_error: Optional[BaseException] = None,
        events_error: Optional[BaseException] = None,
        events_payload: Optional[Any] = None,
        launch_status: str = "successful",
        delay: float = 0.0,
        fastapi_gateway_url: str = TARGET_URL,
        fastapi_gateway_namespace: str = TARGET_NAMESPACE,
        fastapi_gateway_pod: str = TARGET_POD,
        fastapi_gateway_template_id: int = 507,
        opencode_database_path: str = "",
        cluster_context: str = "",
    ) -> None:
        self.config_kwargs: Dict[str, Any] = {
            "base_url": AWX_BASE,
            "token": AWX_TOKEN,
            "cluster_context": cluster_context,
        }
        if hasattr(AwxConfig, "opencode_database_path"):
            self.config_kwargs["opencode_database_path"] = opencode_database_path
        if hasattr(AwxConfig, "fastapi_gateway_url"):
            self.config_kwargs.update(
                {
                    "fastapi_gateway_url": fastapi_gateway_url,
                    "fastapi_gateway_namespace": fastapi_gateway_namespace,
                    "fastapi_gateway_pod": fastapi_gateway_pod,
                }
            )
        if hasattr(AwxConfig, "fastapi_gateway_template_id"):
            self.config_kwargs["fastapi_gateway_template_id"] = (
                fastapi_gateway_template_id
            )
        self.config = AwxConfig(**self.config_kwargs)
        self._opencode_database_path = opencode_database_path
        self._fastapi_gateway_url = fastapi_gateway_url
        self._fastapi_gateway_namespace = fastapi_gateway_namespace
        self._fastapi_gateway_pod = fastapi_gateway_pod
        self._fastapi_gateway_template_id = fastapi_gateway_template_id
        self.baseline_result = baseline_result or awx_success_result()
        self.launch_error = launch_error
        self.status_error = status_error
        self.events_error = events_error
        self.events_payload = (
            load_gateway_events() if events_payload is None else events_payload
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
        job_id = 61 + len(self.launch_calls) - 1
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
    name: str = "fastapi_gateway", args: Optional[Dict[str, Any]] = None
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
    gateway: FakeGateway, awx: Optional[FakeAwx], model: Any = None, **kwargs: Any
):
    if awx is not None:
        if hasattr(awx, "_opencode_database_path"):
            kwargs.setdefault(
                "opencode_database_path", awx._opencode_database_path
            )
        kwargs.setdefault("fastapi_gateway_url", awx._fastapi_gateway_url)
        kwargs.setdefault("fastapi_gateway_namespace", awx._fastapi_gateway_namespace)
        kwargs.setdefault("fastapi_gateway_pod", awx._fastapi_gateway_pod)
        if hasattr(awx, "_fastapi_gateway_template_id"):
            kwargs.setdefault(
                "fastapi_gateway_template_id", awx._fastapi_gateway_template_id
            )
    return create_app(
        client=gateway,
        awx_client=awx,
        investigation_model=model,
        clock=lambda: FIXED_NOW,
        **kwargs,
    )


def post_investigation(
    gateway: FakeGateway, awx: Optional[FakeAwx], model: Any = None, **kwargs: Any
):
    with TestClient(make_app(gateway, awx, model, **kwargs)) as client:
        return client.post("/v1/investigations", json={"afk_run_id": RUN_ID})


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


def test_fastapi_gateway_allowlist_entry_is_fixed():
    entry = INSPECTION_ALLOWLIST["fastapi_gateway"]
    assert entry.family == "fastapi_gateway"
    assert entry.tool_name == "fastapi_gateway"
    assert entry.template_id == 507
    assert entry.query == "fastapi_gateway"
    assert entry.playbook == "fastapi_gateway_inspection.yml"
    assert set(INSPECTION_ALLOWLIST) == {
        "cluster_overview",
        "fastapi_gateway",
        "opencode_activity",
        "opencode_runner",
    }


def test_fastapi_gateway_uses_template_507_probes_metrics_logs_and_redacts(caplog):
    gateway = FakeGateway()
    awx = FakeAwx()

    def cite_gateway(payload: Dict[str, Any]) -> AIMessage:
        ids = [
            item["evidence_id"]
            for item in payload["evidence"]
            if item.get("fact_kind") == "inspection_result"
        ]
        assert ids
        return summary_message(
            findings=[
                {
                    "text": "FastAPI Gateway health, readiness and metrics were observed.",
                    "evidence_ids": [ids[0]],
                }
            ],
            next_checks=[{"text": "Review FastAPI Gateway metrics read-only."}],
        )

    model = ScriptedModel(
        [tool_call(args={"query": "fastapi_gateway"}), cite_gateway]
    )
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert awx.launch_calls == [
        {
            "template_id": 507,
            "extra_vars": {
                "query": "fastapi_gateway",
                "gateway_url": TARGET_URL,
                "namespace": TARGET_NAMESPACE,
                "pod": TARGET_POD,
            },
        }
    ]
    assert len(model.inputs) == 2
    first_payload, second_payload = model.inputs
    assert [item["name"] for item in first_payload["available_tools"]] == [
        "opencode_runner",
        "fastapi_gateway",
    ]
    assert second_payload["tool_calls_used"] == 1
    envelope = second_payload["tool_results"][0]
    assert envelope["status"] == "partial"
    assert envelope["target"] == TARGET_URL
    assert envelope["observed_at"] == "2026-12-18T03:39:02Z"
    assert any(
        "non-allowlisted FastAPI Gateway metric" in warning
        for warning in envelope["warnings"]
    )
    assert envelope["evidence"]
    fact_values = " ".join(item["fact_value"] for item in envelope["evidence"])
    assert "fastapi_gateway[{}]".format(TARGET_URL) in fact_values
    assert "endpoint=/health" in fact_values
    assert "status_code=200" in fact_values
    assert "latency_ms=12.5" in fact_values
    assert "endpoint=/ready" in fact_values
    assert "latency_ms=8.25" in fact_values
    assert "http_requests_total=1420" in fact_values
    assert "http_request_duration_seconds=0.1234" in fact_values
    assert "process_resident_memory_bytes=104857600" in fact_values
    assert "lines=4" in fact_values
    assert "redacted=1" in fact_values
    assert "INFO request completed status=200" in fact_values
    assert "[REDACTED]" in fact_values
    assert "secret_debug_metric" not in fact_values
    assert "raw_metric_payload" not in fact_values
    for item in envelope["evidence"]:
        assert item["source"] == "awx"
        assert item["fact_kind"] == "inspection_result"
        assert item["fact_state"] == "established"
        assert item["identity"] == {
            "afk_run_id": RUN_ID,
            "execution_id": None,
        }
        assert item["source_link"].startswith(AWX_BASE)
        assert len(item["fact_value"]) <= 512
    envelope_text = json.dumps(envelope)
    for forbidden in (
        "event_data",
        "stdout",
        "raw_secret",
        "metrics_text",
        RAW_LOG_SECRET,
        RAW_STDOUT_SECRET,
        RAW_METRICS_SECRET,
        RAW_EVENT_SECRET,
    ):
        assert forbidden not in envelope_text
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"
    assert body["summary"]["status"] == "ok"
    for finding in body["summary"]["findings"]:
        assert set(finding["evidence_ids"]).issubset(
            {item["evidence_id"] for item in body["evidence"]}
        )
    assert isinstance(body["inspections"], list)
    assert body["inspections"]
    response_evidence_ids = {
        item["evidence_id"] for item in body["evidence"]
    }
    for inspection in body["inspections"]:
        assert set(inspection) == {
            "status",
            "target",
            "observed_at",
            "evidence",
            "warnings",
        }
        for item in inspection["evidence"]:
            assert item["evidence_id"] in response_evidence_ids
        inspection_text = json.dumps(inspection)
        for forbidden in (
            "event_data",
            "stdout",
            "raw_secret",
            "metrics_text",
            RAW_LOG_SECRET,
            RAW_STDOUT_SECRET,
            RAW_METRICS_SECRET,
            RAW_EVENT_SECRET,
        ):
            assert forbidden not in inspection_text
    serialized = json.dumps(model.inputs) + response.text + caplog.text
    for forbidden in (
        AWX_TOKEN,
        GATEWAY_TOKEN,
        RAW_LOG_SECRET,
        RAW_STDOUT_SECRET,
        RAW_METRICS_SECRET,
        RAW_EVENT_SECRET,
        "event_data",
        "stdout",
        "raw_secret",
        "Authorization: Bearer",
        "Traceback",
    ):
        assert forbidden not in serialized


def test_fastapi_gateway_runtime_configuration_and_target_gating():
    config = AwxConfig.from_env(
        {
            "AFK_AWX_FASTAPI_GATEWAY_URL": TARGET_URL + "/",
            "AFK_AWX_FASTAPI_GATEWAY_NAMESPACE": TARGET_NAMESPACE,
            "AFK_AWX_FASTAPI_GATEWAY_POD": TARGET_POD,
        }
    )
    assert config.fastapi_gateway_url == TARGET_URL + "/"
    assert config.fastapi_gateway_namespace == TARGET_NAMESPACE
    assert config.fastapi_gateway_pod == TARGET_POD
    empty = AwxConfig.from_env({})
    assert empty.fastapi_gateway_url == ""
    assert empty.fastapi_gateway_namespace == ""
    assert empty.fastapi_gateway_pod == ""

    gateway = FakeGateway()
    awx = FakeAwx()
    model = ScriptedModel([tool_call(), summary_message()])
    with TestClient(
        create_app(
            client=gateway,
            awx_client=awx,
            investigation_model=model,
            clock=lambda: FIXED_NOW,
        )
    ) as client:
        response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
    assert response.status_code == 200
    assert awx.launch_calls[0]["extra_vars"]["gateway_url"] == TARGET_URL
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == [
        "opencode_runner",
        "fastapi_gateway",
    ]


@pytest.mark.parametrize(
    "fastapi_gateway_url,namespace,pod",
    [
        ("", TARGET_NAMESPACE, TARGET_POD),
        (TARGET_URL, "", TARGET_POD),
        (TARGET_URL, TARGET_NAMESPACE, ""),
        ("file:///etc/passwd", TARGET_NAMESPACE, TARGET_POD),
        ("https://user:pass@fastapi-gateway.example.invalid", TARGET_NAMESPACE, TARGET_POD),
        (TARGET_URL, "../escape", TARGET_POD),
        (TARGET_URL, TARGET_NAMESPACE, "bad pod"),
    ],
)
def test_fastapi_gateway_requires_valid_configured_target(
    fastapi_gateway_url, namespace, pod
):
    gateway = FakeGateway()
    awx = FakeAwx(
        fastapi_gateway_url=fastapi_gateway_url,
        fastapi_gateway_namespace=namespace,
        fastapi_gateway_pod=pod,
    )
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert awx.launch_calls == []
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == [
        "opencode_runner"
    ]
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["decision"]["category"] == "no_failure_detected"


def test_fastapi_gateway_tool_unavailable_without_awx():
    gateway = FakeGateway()
    model = ScriptedModel([tool_call()])
    response = post_investigation(gateway, None, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert model.inputs[0]["available_tools"] == []
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"


@pytest.mark.parametrize(
    "tool_name,args",
    [
        ("fetch_awx_jobs", {}),
        ("fastapi_gateway", {"template_id": 507}),
        ("fastapi_gateway", {"playbook": "fastapi_gateway_inspection.yml"}),
        ("fastapi_gateway", {"target": "other"}),
        ("fastapi_gateway", {"host": "other-host"}),
        ("fastapi_gateway", {"url": "https://evil.example.invalid"}),
        ("fastapi_gateway", {"gateway_url": "https://evil.example.invalid"}),
        ("fastapi_gateway", {"namespace": "other-namespace"}),
        ("fastapi_gateway", {"pod": "other-pod"}),
        ("fastapi_gateway", {"command": "kubectl logs"}),
        ("fastapi_gateway", {"metric": "http_requests_total"}),
        ("fastapi_gateway", {"metrics": ["http_requests_total"]}),
        ("fastapi_gateway", {"query": "/metrics"}),
        ("fastapi_gateway", {"write": True}),
        ("fastapi_gateway", {"job_id": 61}),
    ],
)
def test_unapproved_fastapi_gateway_tools_arguments_and_targets_are_rejected(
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
        "opencode_runner",
        "fastapi_gateway",
    ]
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"


def _overflow_gateway_events() -> Dict[str, Any]:
    lines = ["INFO request {} completed".format(index) for index in range(60)]
    lines[4] = "DEBUG authorization=Bearer {}".format(RAW_LOG_SECRET)
    return {
        "count": 1,
        "results": [
            {
                "id": 70,
                "job": 71,
                "event": "runner_on_ok",
                "counter": 1,
                "finished": "2026-12-18T03:39:02Z",
                "stdout": RAW_STDOUT_SECRET,
                "event_data": {
                    "task": "fastapi_gateway",
                    "playbook": "fastapi_gateway_inspection.yml",
                    "res": {
                        "query": "fastapi_gateway",
                        "target": {
                            "url": TARGET_URL,
                            "namespace": TARGET_NAMESPACE,
                            "pod": TARGET_POD,
                        },
                        "health": {
                            "endpoint": "/health",
                            "status_code": 200,
                            "ok": True,
                            "latency_ms": 1.5,
                        },
                        "readiness": {
                            "endpoint": "/ready",
                            "status_code": 503,
                            "ok": False,
                            "latency_ms": 2.5,
                        },
                        "pod_logs": {"pod": TARGET_POD, "lines": lines},
                        "metrics": {
                            "http_requests_total": 99,
                            "http_request_duration_seconds": 0.5,
                            "evil_metric": 1,
                            "raw_metric_payload": RAW_METRICS_SECRET,
                        },
                        "raw_secret": RAW_EVENT_SECRET,
                    },
                },
            }
        ],
    }


def test_fastapi_gateway_caps_logs_metrics_and_shared_evidence():
    gateway = FakeGateway()
    awx = FakeAwx(events_payload=_overflow_gateway_events())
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
    assert any("metric" in warning for warning in envelope["warnings"])
    assert len(envelope["evidence"]) <= 50
    assert envelope["evidence"]
    for item in envelope["evidence"]:
        assert item["evidence_id"] in kept_ids
        assert item["source"] == "awx"
        assert item["fact_kind"] == "inspection_result"
        assert item["source_link"].startswith(AWX_BASE)
        assert len(item["fact_value"]) <= 512
    fact_values = " ".join(item["fact_value"] for item in envelope["evidence"])
    assert "status_code=503" in fact_values
    assert "ok=false" in fact_values
    assert "evil_metric" not in fact_values
    assert "raw_metric_payload" not in fact_values
    assert "[REDACTED]" in fact_values
    assert fact_values.count("pod_log[") <= 50
    serialized = json.dumps(model.inputs) + response.text
    for forbidden in (
        AWX_TOKEN,
        GATEWAY_TOKEN,
        RAW_LOG_SECRET,
        RAW_STDOUT_SECRET,
        RAW_METRICS_SECRET,
        RAW_EVENT_SECRET,
    ):
        assert forbidden not in serialized


def test_fastapi_gateway_envelope_failures_are_sanitized_and_preserve_baseline():
    baseline_response = post_investigation(FakeGateway(), FakeAwx(), None)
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
        (
            "raw_metrics_payload",
            {
                "events_payload": {
                    "results": [
                        {
                            "event": "runner_on_ok",
                            "finished": "2026-12-18T03:39:02Z",
                            "event_data": {
                                "task": "fastapi_gateway",
                                "res": {
                                    "query": "fastapi_gateway",
                                    "target": {
                                        "url": TARGET_URL,
                                        "namespace": TARGET_NAMESPACE,
                                        "pod": TARGET_POD,
                                    },
                                    "health": {
                                        "endpoint": "/health",
                                        "status_code": 200,
                                        "ok": True,
                                    },
                                    "readiness": {
                                        "endpoint": "/ready",
                                        "status_code": 200,
                                        "ok": True,
                                    },
                                    "pod_logs": {"pod": TARGET_POD, "lines": []},
                                    "metrics": RAW_METRICS_SECRET,
                                },
                            },
                        }
                    ]
                }
            },
            "partial",
            "malformed",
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
        assert envelope["target"] == TARGET_URL, name
        assert envelope["warnings"], name
        assert any(
            warning_fragment in warning for warning in envelope["warnings"]
        ), name
        serialized = json.dumps(model.inputs) + response.text
        assert EXCEPTION_TEXT not in serialized, name
        assert AWX_TOKEN not in serialized, name
        assert RAW_METRICS_SECRET not in serialized, name


def test_fastapi_gateway_partial_events_retain_valid_normalized_evidence():
    gateway = FakeGateway()
    valid = load_gateway_events()["results"][0]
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


def test_fastapi_gateway_ignores_events_for_a_different_scope():
    events = copy.deepcopy(load_gateway_events())
    events["results"][0]["event_data"]["res"]["target"]["pod"] = "other-pod"
    gateway = FakeGateway()
    awx = FakeAwx(events_payload=events)
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] in ("error", "unavailable")
    assert envelope["evidence"] == []
    assert any("different inspection scope" in w for w in envelope["warnings"])
    assert body["decision"]["category"] == "no_failure_detected"


def test_fastapi_gateway_model_failure_does_not_change_deterministic_fields():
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


def test_fastapi_gateway_model_timeout_does_not_change_deterministic_fields():
    baseline_response = post_investigation(FakeGateway(), FakeAwx(), None)
    expected = baseline_fields(baseline_response.json())

    class SlowModel:
        async def ainvoke(self, payload: Dict[str, Any]) -> Any:
            await asyncio.sleep(2.0)
            return summary_message()

    started = time.monotonic()
    response = post_investigation(
        FakeGateway(),
        FakeAwx(),
        SlowModel(),
        graph_deadline_seconds=0.2,
        deadline_seconds=5.0,
    )
    elapsed = time.monotonic() - started
    assert response.status_code == 200
    assert elapsed < 1.0
    body = response.json()
    assert validate_document(body) == "response"
    assert baseline_fields(body) == expected
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] in ("timed_out", "deadline_exceeded")


def test_missing_required_baseline_is_never_turned_clean_by_fastapi_gateway():
    baseline = awx_success_result()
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


def test_shared_three_call_limit_across_all_four_inspection_families():
    gateway = FakeGateway()
    awx = FakeAwx(
        cluster_context="public-prod",
        opencode_database_path="/var/lib/opencode/opencode.db",
    )
    model = ScriptedModel(
        [
            tool_call("fastapi_gateway"),
            tool_call("opencode_runner"),
            tool_call("cluster_overview"),
            tool_call("fastapi_gateway"),
        ]
    )
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert [item["template_id"] for item in awx.launch_calls] == [507, 303, 500]
    assert len(model.inputs) == 4
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == [
        "cluster_overview",
        "opencode_activity",
        "opencode_runner",
        "fastapi_gateway",
    ]
    assert body["summary"]["status"] == "unavailable"
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"


def test_fastapi_gateway_is_bounded_by_graph_deadline_and_shared_budget():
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


def test_fastapi_gateway_playbook_is_present_and_read_only():
    playbook = (
        Path(__file__).resolve().parent.parent
        / "playbooks"
        / "fastapi_gateway_inspection.yml"
    ).read_text(encoding="utf-8")
    assert "name: fastapi_gateway" in playbook
    assert "fastapi_gateway_inspection" not in playbook.splitlines()[0]
    assert "/health" in playbook
    assert "/ready" in playbook
    assert "/metrics" in playbook
    assert "http_requests_total" in playbook
    assert "tail_lines: 50" in playbook
    for forbidden in (
        "method: POST",
        "method: PUT",
        "method: PATCH",
        "method: DELETE",
        "kubectl exec",
        "state: present",
        "ansible.builtin.shell",
        "ansible.builtin.command",
    ):
        assert forbidden not in playbook

    allowed_actions = {
        "ansible.builtin.assert",
        "ansible.builtin.uri",
        "ansible.builtin.set_fact",
        "ansible.builtin.debug",
        "kubernetes.core.k8s_log",
    }
    forbidden_actions = {
        "ansible.builtin.shell",
        "ansible.builtin.command",
        "ansible.builtin.raw",
        "ansible.builtin.script",
        "ansible.builtin.copy",
        "ansible.builtin.template",
        "ansible.builtin.file",
        "ansible.builtin.lineinfile",
        "ansible.builtin.replace",
        "ansible.builtin.service",
        "ansible.builtin.systemd",
        "ansible.builtin.cron",
        "ansible.builtin.user",
        "kubernetes.core.k8s",
        "kubernetes.core.k8s_exec",
        "kubernetes.core.k8s_delete",
        "kubernetes.core.k8s_scale",
    }
    parsed = yaml.safe_load(playbook)
    assert isinstance(parsed, list) and parsed
    saw_uri = False
    saw_k8s_log = False
    for play in parsed:
        assert isinstance(play, dict)
        tasks = play.get("tasks")
        assert isinstance(tasks, list) and tasks
        for task in tasks:
            assert isinstance(task, dict)
            action_keys = [key for key in task if "." in key]
            assert action_keys, task.get("name")
            assert len(action_keys) == 1, action_keys
            action = action_keys[0]
            assert action in allowed_actions, action
            assert action not in forbidden_actions, action
            module_args = task[action]
            assert isinstance(module_args, dict), action
            if action == "ansible.builtin.uri":
                saw_uri = True
                assert module_args.get("method") == "GET", task.get("name")
            if action == "kubernetes.core.k8s_log":
                saw_k8s_log = True
                assert module_args.get("tail_lines") == 50, task.get("name")
    assert saw_uri
    assert saw_k8s_log


def _load_fastapi_gateway_playbook():
    path = (
        Path(__file__).resolve().parent.parent
        / "playbooks"
        / "fastapi_gateway_inspection.yml"
    )
    parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    tasks = [task for play in parsed for task in play["tasks"]]
    return parsed, tasks, {task["name"]: task for task in tasks}


def test_fastapi_gateway_playbook_suppresses_raw_sensitive_task_output_with_no_log():
    parsed, tasks, by_name = _load_fastapi_gateway_playbook()

    final_task = by_name["fastapi_gateway"]
    assert final_task.get("no_log") is not True
    final_text = json.dumps(final_task)
    for raw_reference in (
        "gateway_metrics_response",
        "gateway_pod_logs",
        "gateway_log_lines",
        "metric_matches",
        "metric_raw",
        ".content",
        ".log_lines",
    ):
        assert raw_reference not in final_text
    for sanitized_reference in (
        "gateway_redacted_log_lines",
        "gateway_metrics_summary",
    ):
        assert sanitized_reference in final_text

    sensitive_actions = {
        "ansible.builtin.uri",
        "ansible.builtin.set_fact",
        "kubernetes.core.k8s_log",
    }
    for task in tasks:
        action_keys = [key for key in task if "." in key]
        assert len(action_keys) == 1, task["name"]
        task_text = json.dumps(task)
        touches_raw = (
            "gateway_metrics_response" in task_text
            or "gateway_pod_logs" in task_text
        )
        if task is final_task:
            continue
        if action_keys[0] in sensitive_actions or touches_raw:
            assert task.get("no_log") is True, task["name"]

    for name in (
        "Probe configured /health endpoint read-only",
        "Probe configured /ready endpoint read-only",
        "Fetch configured /metrics endpoint read-only",
        "Initialize allowlisted numeric metric summary",
        "Extract only allowlisted numeric metrics",
        "Read bounded pod logs read-only",
        "Redact sensitive pod-log lines and keep at most 50 lines",
    ):
        assert by_name[name].get("no_log") is True, name
    assert parsed[0]["vars"]["gateway_metric_allowlist"]


def test_fastapi_gateway_playbook_sanitizes_secrets_in_logs_and_metrics_output():
    parsed, _tasks, by_name = _load_fastapi_gateway_playbook()
    allowlist = parsed[0]["vars"]["gateway_metric_allowlist"]
    redaction_task = by_name[
        "Redact sensitive pod-log lines and keep at most 50 lines"
    ]
    redaction_expr = redaction_task["ansible.builtin.set_fact"][
        "gateway_redacted_log_lines"
    ]
    assert "[:50]" in redaction_expr
    match = re.search(
        r"map\('regex_replace',\s*'([^']+)',\s*'\[REDACTED\]'\)",
        redaction_expr,
    )
    assert match is not None
    redaction_pattern = match.group(1)

    log_secret = "raw-pod-log-secret-value-must-not-escape"
    metric_label_secret = "metric-label-secret-value-must-not-escape"
    metric_unlisted_secret = "unlisted-metric-secret-must-not-escape"
    raw_metrics_body_secret = "raw-metrics-body-secret-must-not-escape"
    raw_logs = [
        "INFO request completed status=200",
        "DEBUG authorization=Bearer {}".format(log_secret),
        "WARN password={}".format(log_secret),
        "INFO private_key={}".format(log_secret),
        "INFO benign log line",
    ]
    redacted_logs = [
        re.sub(redaction_pattern, "[REDACTED]", str(line))
        for line in raw_logs
    ][:50]
    assert len(redacted_logs) == len(raw_logs)
    assert any("[REDACTED]" in line for line in redacted_logs)

    raw_metrics = "\n".join(
        (
            "# {}".format(raw_metrics_body_secret),
            'http_requests_total{instance="prod",token="%s"} 1420'
            % metric_label_secret,
            'http_request_duration_seconds{path="/health"} 0.1234',
            'secret_debug_metric{api_key="%s"} 99'
            % metric_unlisted_secret,
            "process_resident_memory_bytes 104857600",
        )
    )
    metrics_summary: Dict[str, Any] = {}
    for metric_name in allowlist:
        pattern = r"^{}(?:\{{[^}}]*\}})?\s+([0-9eE.+\-]+)$".format(
            re.escape(metric_name)
        )
        metric_matches = [
            line.strip()
            for line in raw_metrics.splitlines()
            if re.match(pattern, line.strip())
        ]
        if metric_matches:
            metric_raw = re.sub(pattern, r"\1", metric_matches[0])
            metrics_summary[metric_name] = (
                int(metric_raw)
                if re.fullmatch(r"[0-9]+", metric_raw)
                else float(metric_raw)
            )
    assert metrics_summary == {
        "http_requests_total": 1420,
        "http_request_duration_seconds": 0.1234,
        "process_resident_memory_bytes": 104857600,
    }

    final_output = {
        "query": "fastapi_gateway",
        "target": {
            "url": TARGET_URL,
            "namespace": TARGET_NAMESPACE,
            "pod": TARGET_POD,
        },
        "health": {
            "endpoint": "/health",
            "status_code": 200,
            "ok": True,
            "latency_ms": 12.5,
        },
        "readiness": {
            "endpoint": "/ready",
            "status_code": 200,
            "ok": True,
            "latency_ms": 2.5,
        },
        "pod_logs": {"pod": TARGET_POD, "lines": redacted_logs},
        "metrics": metrics_summary,
    }
    captured = json.dumps(final_output)
    for forbidden in (
        log_secret,
        metric_label_secret,
        metric_unlisted_secret,
        raw_metrics_body_secret,
    ):
        assert forbidden not in captured

    events = {
        "count": 1,
        "results": [
            {
                "id": 82,
                "job": 83,
                "event": "runner_on_ok",
                "finished": "2026-12-18T03:39:02Z",
                "event_data": {"task": "fastapi_gateway", "res": final_output},
            }
        ],
    }
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(
        FakeGateway(), FakeAwx(events_payload=events), model
    )
    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "ok"
    fact_values = " ".join(
        item["fact_value"] for item in envelope["evidence"]
    )
    assert "http_requests_total=1420" in fact_values
    assert "[REDACTED]" in fact_values
    serialized = (
        json.dumps(model.inputs)
        + response.text
        + json.dumps(body["evidence"])
        + json.dumps(body["inspections"])
    )
    for forbidden in (
        log_secret,
        metric_label_secret,
        metric_unlisted_secret,
        raw_metrics_body_secret,
    ):
        assert forbidden not in serialized


def test_awx_client_template_507_is_restricted_to_approved_read_only_endpoint():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"id": 61, "status": "successful"})
        if request.url.path.endswith("/job_events/"):
            return httpx.Response(200, json=load_gateway_events())
        return httpx.Response(200, json={"id": 61, "status": "successful"})

    client = AwxClient(
        AwxConfig(
            base_url=AWX_BASE,
            token=AWX_TOKEN,
            fastapi_gateway_url=TARGET_URL,
            fastapi_gateway_namespace=TARGET_NAMESPACE,
            fastapi_gateway_pod=TARGET_POD,
            fastapi_gateway_template_id=507,
        ),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    valid = {
        "query": "fastapi_gateway",
        "gateway_url": TARGET_URL,
        "namespace": TARGET_NAMESPACE,
        "pod": TARGET_POD,
    }

    invalid_seen: List[httpx.Request] = []

    def invalid_handler(request: httpx.Request) -> httpx.Response:
        invalid_seen.append(request)
        return httpx.Response(202, json={"id": 62, "status": "successful"})

    invalid_client = AwxClient(
        AwxConfig(
            base_url=AWX_BASE,
            token=AWX_TOKEN,
            fastapi_gateway_url=TARGET_URL,
            fastapi_gateway_namespace=TARGET_NAMESPACE,
            fastapi_gateway_pod=TARGET_POD,
            fastapi_gateway_template_id=0,
        ),
        transport=httpx.MockTransport(invalid_handler),
        now=lambda: FIXED_NOW,
    )

    async def exercise():
        launch = await client.launch_approved_inspection_job(507, valid)
        status = await client.fetch_job_status("61")
        events = await client.fetch_job_events("61")
        rejected = []
        bad_calls = [
            (507, {**valid, "query": "opencode_runner"}),
            (507, {**valid, "command": "kubectl exec"}),
            (507, {**valid, "target": "other"}),
            (507, {**valid, "gateway_url": "https://user:pass@evil.invalid"}),
            (507, {**valid, "gateway_url": "file:///etc/passwd"}),
            (
                507,
                {**valid, "gateway_url": "https://other-gateway.example.invalid"},
            ),
            (507, {**valid, "namespace": "../escape"}),
            (507, {**valid, "namespace": "other-ns"}),
            (507, {**valid, "pod": "../escape"}),
            (507, {**valid, "pod": "other-pod-0"}),
            (303, valid),
            (501, valid),
            (500, valid),
            (999, valid),
        ]
        for template_id, extra_vars in bad_calls:
            try:
                await client.launch_approved_inspection_job(
                    template_id, extra_vars
                )
            except AwxInspectionError as exc:
                rejected.append(exc.code)
        invalid_rejected = None
        try:
            await invalid_client.launch_approved_inspection_job(507, valid)
        except AwxInspectionError as exc:
            invalid_rejected = exc.code
        return launch, status, events, rejected, invalid_rejected

    launch, status, events, rejected, invalid_rejected = asyncio.run(exercise())
    assert launch["id"] == 61
    assert status["status"] == "successful"
    assert events["count"] == 2
    assert rejected == ["unapproved_template"] * 14
    assert invalid_rejected == "unapproved_template"
    assert invalid_seen == []
    assert len(seen) == 3
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/api/v2/job_templates/507/launch/"
    assert json.loads(seen[0].content) == {"extra_vars": {
        "inspection_query": "fastapi_gateway",
        "gateway_url": TARGET_URL,
        "target_namespace": TARGET_NAMESPACE,
        "pod": TARGET_POD,
    }}
    assert seen[1].method == "GET"
    assert seen[1].url.path == "/api/v2/jobs/61/"
    assert seen[2].method == "GET"
    assert seen[2].url.path == "/api/v2/jobs/61/job_events/"
    assert seen[2].url.params["page_size"] == "50"
    assert all(
        request.headers["authorization"] == "Bearer {}".format(AWX_TOKEN)
        for request in seen
    )


def test_fastapi_gateway_template_id_comes_from_trusted_runtime_configuration():
    assert AwxConfig.from_env({}).fastapi_gateway_template_id == 507
    assert (
        AwxConfig.from_env(
            {"AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID": "507"}
        ).fastapi_gateway_template_id
        == 507
    )
    for invalid in ("500", "abc", "0", "-1", ""):
        assert (
            AwxConfig.from_env(
                {"AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID": invalid}
            ).fastapi_gateway_template_id
            == 0
        ), invalid

    gateway = FakeGateway()
    awx = FakeAwx(fastapi_gateway_template_id=0)
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)
    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert [item["name"] for item in model.inputs[0]["available_tools"]] == [
        "opencode_runner"
    ]
    assert body["summary"]["failure"]["code"] == "tool_call_rejected"
    assert awx.launch_calls == []

    valid_awx = FakeAwx(fastapi_gateway_template_id=507)
    valid_model = ScriptedModel([tool_call(), summary_message()])
    valid_response = post_investigation(FakeGateway(), valid_awx, valid_model)
    assert valid_response.status_code == 200
    assert validate_document(valid_response.json()) == "response"
    assert [item["name"] for item in valid_model.inputs[0]["available_tools"]] == [
        "opencode_runner",
        "fastapi_gateway",
    ]
    assert [call["template_id"] for call in valid_awx.launch_calls] == [507]


def _playbook_shaped_events(stringify_numeric: bool = False) -> Dict[str, Any]:
    def _number(value: Any) -> Any:
        return str(value) if stringify_numeric else value

    return {
        "count": 1,
        "results": [
            {
                "id": 80,
                "job": 81,
                "event": "runner_on_ok",
                "finished": "2026-12-18T03:39:02Z",
                "event_data": {
                    "task": "fastapi_gateway",
                    "res": {
                        "query": "fastapi_gateway",
                        "target": {
                            "url": TARGET_URL,
                            "namespace": TARGET_NAMESPACE,
                            "pod": TARGET_POD,
                        },
                        "health": {
                            "endpoint": "/health",
                            "status_code": _number(200),
                            "ok": True,
                            "latency_ms": _number(12.5),
                        },
                        "readiness": {
                            "endpoint": "/ready",
                            "status_code": _number(503),
                            "ok": False,
                            "latency_ms": _number(2.5),
                        },
                        "pod_logs": {
                            "pod": TARGET_POD,
                            "lines": [
                                "INFO request completed status=200",
                                "[REDACTED]",
                            ],
                        },
                        "metrics": {
                            "http_requests_total": _number(1420),
                            "http_request_duration_seconds": _number(0.1234),
                            "secret_debug_metric": _number(99),
                        },
                    },
                },
            }
        ],
    }


@pytest.mark.parametrize("stringify_numeric", [False, True])
def test_fastapi_gateway_accepts_playbook_shaped_probe_and_metric_values(
    stringify_numeric,
):
    gateway = FakeGateway()
    awx = FakeAwx(
        events_payload=_playbook_shaped_events(stringify_numeric=stringify_numeric)
    )
    model = ScriptedModel([tool_call(), summary_message()])
    response = post_investigation(gateway, awx, model)

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    envelope = model.inputs[1]["tool_results"][0]
    assert envelope["status"] == "partial"
    assert any(
        "non-allowlisted FastAPI Gateway metric" in warning
        for warning in envelope["warnings"]
    )
    fact_values = " ".join(item["fact_value"] for item in envelope["evidence"])
    assert "endpoint=/health" in fact_values
    assert "status_code=200" in fact_values
    assert "ok=true" in fact_values
    assert "latency_ms=12.5" in fact_values
    assert "endpoint=/ready" in fact_values
    assert "status_code=503" in fact_values
    assert "ok=false" in fact_values
    assert "latency_ms=2.5" in fact_values
    assert "http_requests_total=1420" in fact_values
    assert "http_request_duration_seconds=0.1234" in fact_values
    assert "secret_debug_metric" not in fact_values
    assert body["decision"]["category"] == "no_failure_detected"
    assert body["failure_stage"]["value"] == "none"


def test_fastapi_gateway_playbook_emits_native_typed_probe_contract():
    playbook = (
        Path(__file__).resolve().parent.parent
        / "playbooks"
        / "fastapi_gateway_inspection.yml"
    ).read_text(encoding="utf-8")
    assert "'status_code': gateway_health_response.status | default(0) | int" in playbook
    assert "'latency_ms': (((gateway_health_response.elapsed | default(0)) | float * 1000) | round(3))" in playbook
    assert "'ok': (gateway_health_response.status | default(0) | int) == 200" in playbook
    assert "status_code: \"{{" not in playbook
    assert "latency_ms: \"{{" not in playbook
    assert "msg: >-" in playbook
