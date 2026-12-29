from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest

from afk_investigator.awx import (
    MAX_JOB_PAGES,
    MAX_JOB_RECORDS,
    AwxClient,
    AwxConfig,
    build_bound_jobs_url,
    build_job_events_url,
    build_job_url,
)
from afk_investigator.budget import RequestBudget
from afk_investigator.gateway import (
    GatewayClient,
    GatewayConfig,
    normalize_base_url,
    valid_token,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "awx"
GATEWAY_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gateway"
RUN_ID = "run-2026-001"
LIVE_RUN_ID = "01MA67RHF2B43E3TCM9EM43WRJ"
LIVE_JOBS = {"18040", "18042"}
LIVE_WATCHER_JOBS = {"18041", "18043"}
FIXED_NOW = "2026-12-18T03:37:00Z"
TOKEN = "test-awx-token-not-a-live-credential"
BASE = "https://awx.example.invalid"
DEFAULT_BINDING_ID = "exec-1"
DEFAULT_JOB_ID = "job-101"


def fixture(name: str, directory: Path = FIXTURES) -> Any:
    return json.loads((directory / name).read_text(encoding="utf-8"))


def make_binding(
    job_id: Optional[str] = DEFAULT_JOB_ID,
    *,
    binding_id: str = DEFAULT_BINDING_ID,
    session_id: Optional[str] = None,
    run_id: str = RUN_ID,
    **extra: Any,
) -> Dict[str, Any]:
    binding = {
        "binding_id": binding_id,
        "afk_run_id": run_id,
        "execution_id": binding_id,
        "job_id": job_id,
        "session_id": session_id,
        "status": "established",
        "source": "gateway",
        "source_link": "{}/api/v1/afk/executions/runs/{}#binding-{}".format(
            BASE, run_id, binding_id
        ),
        "evidence_ids": ["ev-gw-execution-{}".format(binding_id)],
    }
    binding.update(extra)
    return binding


def default_binding() -> Dict[str, Any]:
    return make_binding()


def job_record(
    job_id: Any = DEFAULT_JOB_ID,
    *,
    status: Any = "successful",
    run_id: Optional[str] = RUN_ID,
    extra_vars: Optional[str] = None,
    started: Optional[str] = None,
    finished: Optional[str] = None,
    include_status: bool = True,
    job_template: int = 501,
) -> Dict[str, Any]:
    if extra_vars is None:
        extra: Dict[str, Any] = {}
        if run_id is not None:
            extra["afk_run_id"] = run_id
        extra["source_event_id"] = "event-1"
        extra_vars = json.dumps(extra)
    record: Dict[str, Any] = {
        "id": job_id,
        "job_template": job_template,
        "extra_vars": extra_vars,
    }
    if include_status:
        record["status"] = status
    if started is not None:
        record["started"] = started
    if finished is not None:
        record["finished"] = finished
    return record


def page_payload(
    results: List[Any],
    *,
    next_link: Any = None,
    count: Optional[int] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "count": len(results) if count is None else count,
        "results": results,
    }
    if next_link is not None:
        payload["next"] = next_link
    return payload


def page_two_url(job_ids: Optional[List[str]] = None) -> str:
    ids = job_ids if job_ids is not None else [DEFAULT_JOB_ID]
    return BASE + "/api/v2/jobs/?id__in={}&page=2".format(",".join(ids))


def fetch(
    handler: Callable[[httpx.Request], httpx.Response],
    config: Optional[AwxConfig] = None,
    *,
    bindings: Any = "default",
    budget: Optional[RequestBudget] = None,
    run_id: str = RUN_ID,
):
    selected_bindings = (
        [default_binding()] if bindings == "default" else bindings
    )
    return AwxClient(
        config or AwxConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    ).fetch_run(run_id, bindings=selected_bindings, budget=budget)


def test_awx_config_loads_runtime_environment_and_defaults():
    config = AwxConfig.from_env(
        {
            "AFK_AWX_BASE_URL": BASE + "/",
            "AFK_AWX_TOKEN": TOKEN,
            "AFK_AWX_TIMEOUT_SECONDS": "2.5",
        }
    )
    assert config.base_url == BASE + "/"
    assert config.token == TOKEN
    assert config.timeout_seconds == 2.5
    assert TOKEN not in repr(config)
    assert TOKEN not in repr(AwxConfig(base_url=BASE, token=TOKEN))

    default = AwxConfig.from_env({})
    assert default.base_url == ""
    assert default.token is None
    assert default.timeout_seconds > 0

    invalid_timeout = AwxConfig.from_env(
        {
            "AFK_AWX_BASE_URL": BASE,
            "AFK_AWX_TOKEN": TOKEN,
            "AFK_AWX_TIMEOUT_SECONDS": "x",
        }
    )
    assert invalid_timeout.timeout_seconds > 0


def test_awx_url_builders_encode_and_link_read_only_endpoints():
    assert build_bound_jobs_url(BASE, ["job-101"]) == (
        BASE + "/api/v2/jobs/?id__in=job-101"
    )
    assert build_bound_jobs_url(BASE, ["job/1.2", "job 2"]) == (
        BASE + "/api/v2/jobs/?id__in=job%2F1.2,job%202"
    )
    assert "afk_run_id" not in build_bound_jobs_url(BASE, ["job-101"])
    assert "extra_vars" not in build_bound_jobs_url(BASE, ["job-101"])
    assert build_job_url(BASE, "job/1.2") == BASE + "/api/v2/jobs/job%2F1%2E2/"
    assert build_job_events_url(BASE, "job/1.2") == (
        BASE + "/api/v2/jobs/job%2F1%2E2/job_events/?page_size=50"
    )


def test_awx_client_requires_valid_base_url_and_token_before_any_request():
    calls: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=fixture("jobs_empty.json"))

    invalid_configs = [
        AwxConfig(base_url="", token=TOKEN),
        AwxConfig(base_url="ftp://awx.invalid", token=TOKEN),
        AwxConfig(base_url="https://user:pass@awx.invalid", token=TOKEN),
        AwxConfig(base_url="https://awx.invalid/api?x=1", token=TOKEN),
        AwxConfig(base_url="https://awx.invalid#fragment", token=TOKEN),
        AwxConfig(base_url=BASE, token=None),
        AwxConfig(base_url=BASE, token="bad token"),
    ]
    for config in invalid_configs:
        result = fetch(handler, config)
        assert result.source_state["source"] == "awx"
        assert result.source_state["status"] == "failed"
        assert result.source_state.get("detail")
        assert result.evidence == []
        assert result.execution_bindings == []
        assert result.uncertainties == []
        assert TOKEN not in repr(result)
    assert calls == []


def test_awx_client_uses_get_with_bearer_auth_bound_query_and_normalized_base():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=fixture("jobs_success.json"))

    client = AwxClient(
        AwxConfig(base_url=BASE + "/prefix/", token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run(RUN_ID, bindings=[default_binding()])

    assert result.source_state == {"source": "awx", "status": "answered_with_match"}
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/prefix/api/v2/jobs/"
    assert request.url.params["id__in"] == DEFAULT_JOB_ID
    assert "afk_run_id" not in request.url.params
    assert all(
        not name.startswith("extra_vars") for name in request.url.params.keys()
    )
    assert request.headers["authorization"] == "Bearer {}".format(TOKEN)
    assert request.headers["accept"] == "application/json"
    assert request.content == b""
    assert TOKEN not in repr(result)
    assert result.evidence == [
        {
            "evidence_id": "ev-awx-job-job-101",
            "source": "awx",
            "source_link": BASE + "/prefix/api/v2/jobs/job-101/",
            "identity": {"afk_run_id": RUN_ID, "execution_id": "exec-1"},
            "observed_at": "2026-12-18T03:36:59Z",
            "fact_kind": "execution_status",
            "fact_state": "established",
            "fact_value": "succeeded",
        }
    ]
    assert result.execution_bindings == [
        {
            "binding_id": "awx-binding-job-101",
            "afk_run_id": RUN_ID,
            "execution_id": "exec-1",
            "job_id": "job-101",
            "session_id": None,
            "status": "established",
            "source": "awx",
            "source_link": BASE + "/prefix/api/v2/jobs/job-101/",
            "evidence_ids": ["ev-awx-job-job-101"],
        }
    ]
    assert result.uncertainties == []


def test_awx_client_maps_multiple_executions_sessions_from_gateway_bindings():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json=fixture("jobs_multi_execution_sessions.json")
        )

    bindings = [
        make_binding("job-101", binding_id="exec-1", session_id="session-101"),
        make_binding("job-102", binding_id="exec-2", session_id="session-102"),
    ]
    result = fetch(handler, bindings=bindings)

    assert result.source_state == {"source": "awx", "status": "answered_with_match"}
    assert seen[0].url.params["id__in"] == "job-101,job-102"
    assert "afk_run_id" not in seen[0].url.params
    evidence = {item["evidence_id"]: item for item in result.evidence}
    assert evidence["ev-awx-job-job-101"] == {
        "evidence_id": "ev-awx-job-job-101",
        "source": "awx",
        "source_link": BASE + "/api/v2/jobs/job-101/",
        "identity": {"afk_run_id": RUN_ID, "execution_id": "exec-1"},
        "observed_at": "2026-12-18T03:38:30Z",
        "fact_kind": "execution_status",
        "fact_state": "established",
        "fact_value": "failed",
    }
    assert evidence["ev-awx-job-job-102"]["identity"] == {
        "afk_run_id": RUN_ID,
        "execution_id": "exec-2",
    }
    assert evidence["ev-awx-job-job-102"]["observed_at"] == "2026-12-18T03:39:45Z"
    assert evidence["ev-awx-job-job-102"]["fact_value"] == "succeeded"

    bindings_by_id = {
        item["binding_id"]: item for item in result.execution_bindings
    }
    assert set(bindings_by_id) == {
        "awx-binding-job-101",
        "awx-binding-job-102",
    }
    assert bindings_by_id["awx-binding-job-101"]["execution_id"] == "exec-1"
    assert bindings_by_id["awx-binding-job-101"]["job_id"] == "job-101"
    assert bindings_by_id["awx-binding-job-101"]["session_id"] == "session-101"
    assert bindings_by_id["awx-binding-job-101"]["evidence_ids"] == [
        "ev-awx-job-job-101"
    ]
    assert bindings_by_id["awx-binding-job-102"]["execution_id"] == "exec-2"
    assert bindings_by_id["awx-binding-job-102"]["job_id"] == "job-102"
    assert bindings_by_id["awx-binding-job-102"]["session_id"] == "session-102"
    assert result.uncertainties == []


def test_awx_client_reports_missing_bound_job_when_awx_returns_subset():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page_payload([job_record("job-101")]))

    bindings = [
        make_binding("job-101", binding_id="exec-1"),
        make_binding("job-102", binding_id="exec-2"),
    ]
    result = fetch(handler, bindings=bindings)

    assert result.source_state == {"source": "awx", "status": "answered_with_match"}
    assert len(result.evidence) == 1
    assert result.evidence[0]["evidence_id"] == "ev-awx-job-job-101"
    assert len(result.execution_bindings) == 1
    assert result.execution_bindings[0]["binding_id"] == "awx-binding-job-101"
    assert result.uncertainties == [
        {
            "topic": "execution_binding",
            "state": "missing",
            "evidence_ids": [],
            "detail": (
                "AWX did not return bound job job-102; "
                "binding was not established."
            ),
        }
    ]


def test_awx_client_resolves_gateway_external_session_ids_for_session_binding():
    bindings = [
        make_binding(
            "job-101",
            binding_id="exec-1",
            session_id=None,
            external_session_id="session-primary",
            external_session_ids=["session-secondary"],
        )
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=fixture("jobs_success.json"))

    result = fetch(handler, bindings=bindings)
    assert result.execution_bindings[0]["session_id"] == "session-primary"

    fallback_binding = make_binding(
        "job-101",
        binding_id="exec-1",
        session_id=None,
        external_session_id=None,
        external_session_ids=["session-first", "session-second"],
    )
    result = fetch(handler, bindings=[fallback_binding])
    assert result.execution_bindings[0]["session_id"] == "session-first"


def test_awx_client_maps_awx_status_values_without_guessing():
    mapping = {
        "successful": "succeeded",
        "succeeded": "succeeded",
        "failed": "failed",
        "error": "failed",
        "running": "running",
        "pending": "pending",
        "waiting": "pending",
        "new": "pending",
        "canceled": "cancelled",
        "cancelled": "cancelled",
        "timed_out": "timed_out",
    }
    bindings = [make_binding("job-1", binding_id="exec-1")]
    for raw_status, expected in mapping.items():
        payload = page_payload([job_record("job-1", status=raw_status)])
        result = fetch(
            lambda request, p=payload: httpx.Response(200, json=p),
            bindings=bindings,
        )
        evidence = result.evidence[0]
        assert evidence["fact_state"] == "established", raw_status
        assert evidence["fact_value"] == expected, raw_status
        assert evidence["observed_at"] == FIXED_NOW


def test_awx_client_reports_missing_and_unrecognized_status_without_fact():
    payload = page_payload(
        [
            job_record("job-1", include_status=False),
            job_record("job-2", status="mystery"),
        ]
    )
    bindings = [
        make_binding("job-1", binding_id="exec-1"),
        make_binding("job-2", binding_id="exec-2"),
    ]
    result = fetch(
        lambda request: httpx.Response(200, json=payload),
        bindings=bindings,
    )
    evidence = {item["evidence_id"]: item for item in result.evidence}
    assert evidence["ev-awx-job-job-1"]["fact_state"] == "not_established"
    assert evidence["ev-awx-job-job-1"]["fact_value"] is None
    assert evidence["ev-awx-job-job-2"]["fact_state"] == "unknown"
    assert evidence["ev-awx-job-job-2"]["fact_value"] is None
    assert {
        (item["topic"], item["state"], tuple(item["evidence_ids"]))
        for item in result.uncertainties
    } == {
        ("execution_outcome", "missing", ("ev-awx-job-job-1",)),
        ("execution_outcome", "unknown", ("ev-awx-job-job-2",)),
    }
    assert result.source_state == {"source": "awx", "status": "answered_with_match"}


def test_awx_client_requires_gateway_bindings_and_ignores_unbound_jobs():
    calls: List[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=fixture("jobs_success.json"))

    empty = fetch(recording_handler, bindings=[])
    assert empty.source_state == {
        "source": "awx",
        "status": "answered_no_match",
        "detail": "AWX returned no job evidence matching the AFK run.",
    }
    assert empty.evidence == [] and empty.execution_bindings == []
    assert calls == []

    no_bindings = fetch(recording_handler, bindings=None)
    assert no_bindings.source_state["status"] == "answered_no_match"
    assert calls == []

    not_found = fetch(
        lambda request: httpx.Response(404, json={"detail": "no"}),
        bindings=[default_binding()],
    )
    assert not_found.source_state == {
        "source": "awx",
        "status": "answered_no_match",
        "detail": (
            "AWX reported that no job evidence matched the AFK run (HTTP 404)."
        ),
    }

    foreign = fetch(
        lambda request: httpx.Response(
            200, json=fixture("jobs_foreign_run.json")
        ),
        bindings=[make_binding("job-401")],
    )
    assert foreign.source_state["status"] == "answered_no_match"
    assert foreign.evidence == []
    assert foreign.execution_bindings == []
    assert foreign.uncertainties == []
    assert TOKEN not in repr(foreign)

    missing_run = fetch(
        lambda request: httpx.Response(
            200, json=fixture("jobs_missing_binding.json")
        )
    )
    assert missing_run.source_state["status"] == "answered_no_match"
    assert missing_run.evidence == []
    assert missing_run.execution_bindings == []
    assert missing_run.uncertainties == [
        {
            "topic": "execution_binding",
            "state": "missing",
            "evidence_ids": [],
            "detail": (
                "AWX job job-101 did not declare the requested AFK run; "
                "binding was not established."
            ),
        }
    ]

    # A job carrying afk_run_id in extra_vars is not a binding unless Gateway
    # bound its job ID; watcher jobs are ignored.
    watcher_only = fetch(
        lambda request: httpx.Response(
            200, json=fixture("jobs_ambiguous_binding.json")
        )
    )
    assert watcher_only.source_state["status"] == "answered_no_match"
    assert watcher_only.evidence == []
    assert watcher_only.execution_bindings == []
    assert watcher_only.uncertainties == []

    ambiguous_bindings: List[httpx.Request] = []

    def ambiguous_handler(request: httpx.Request) -> httpx.Response:
        ambiguous_bindings.append(request)
        return httpx.Response(200, json=fixture("jobs_success.json"))

    ambiguous = fetch(
        ambiguous_handler,
        bindings=[{"job_id": "job-101", "session_id": "session-101"}],
    )
    assert ambiguous.source_state == {"source": "awx", "status": "answered_with_match"}
    assert ambiguous.evidence == []
    assert ambiguous.execution_bindings == []
    assert ambiguous.uncertainties == [
        {
            "topic": "execution_binding",
            "state": "ambiguous",
            "evidence_ids": [],
            "detail": (
                "Gateway binding for AWX job job-101 did not identify an "
                "execution; binding was not established."
            ),
        }
    ]
    assert ambiguous_bindings == []


def test_awx_client_fails_closed_on_malformed_gateway_bindings():
    malformed_bindings = [
        {"job_id": "job-101"},
        ["not-a-binding"],
        [make_binding("job-101", session_id=123)],
        [make_binding("job-101", external_session_id=123)],
        [make_binding("job-101", external_session_ids="session-1")],
        [make_binding("job-101", external_session_ids=[123])],
    ]
    for bad_bindings in malformed_bindings:
        calls: List[httpx.Request] = []

        def handler(
            request: httpx.Request, calls: List[httpx.Request] = calls
        ) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json=fixture("jobs_success.json"))

        result = fetch(handler, bindings=bad_bindings)
        assert result.source_state == {
            "source": "awx",
            "status": "failed",
            "detail": "AWX returned an unexpected response shape.",
        }
        assert result.evidence == []
        assert result.execution_bindings == []
        assert result.uncertainties == []
        assert calls == []


def test_awx_client_reports_conflicting_gateway_bindings_and_fails_closed():
    calls: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=fixture("jobs_success.json"))

    bindings = [
        make_binding("job-101", binding_id="exec-1", session_id="session-101"),
        make_binding("job-101", binding_id="exec-2", session_id="session-102"),
    ]
    result = fetch(handler, bindings=bindings)

    assert result.source_state == {
        "source": "awx",
        "status": "answered_with_match",
    }
    assert len(calls) == 1
    assert calls[0].url.params["id__in"] == "job-101"
    assert len(result.evidence) == 1
    assert len(result.execution_bindings) == 1
    assert result.execution_bindings[0]["execution_id"] == "exec-1"
    assert result.execution_bindings[0]["session_id"] == "session-101"
    assert result.uncertainties == [
        {
            "topic": "execution_binding",
            "state": "conflicting",
            "evidence_ids": [],
            "detail": (
                "Gateway returned conflicting execution bindings for "
                "AWX job job-101."
            ),
        }
    ]


def test_awx_client_ignores_watcher_jobs_and_maps_only_gateway_bound_live_jobs():
    gateway_bindings = fixture(
        "bindings_live_01MA67RHF2B43E3TCM9EM43WRJ.json", GATEWAY_FIXTURES
    )["data"]
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json=fixture("jobs_live_01MA67RHF2B43E3TCM9EM43WRJ.json"),
        )

    client = AwxClient(
        AwxConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run(LIVE_RUN_ID, bindings=gateway_bindings)

    assert result.source_state == {"source": "awx", "status": "answered_with_match"}
    assert seen[0].url.params["id__in"] == "18040,18042"
    assert "afk_run_id" not in seen[0].url.params
    evidence = {item["evidence_id"]: item for item in result.evidence}
    assert set(evidence) == {"ev-awx-job-18040", "ev-awx-job-18042"}
    assert not any(
        "ev-awx-job-{}".format(job_id) in evidence
        for job_id in LIVE_WATCHER_JOBS
    )
    assert evidence["ev-awx-job-18040"]["identity"] == {
        "afk_run_id": LIVE_RUN_ID,
        "execution_id": "binding-18040",
    }
    assert evidence["ev-awx-job-18042"]["identity"] == {
        "afk_run_id": LIVE_RUN_ID,
        "execution_id": "binding-18042",
    }
    assert evidence["ev-awx-job-18040"]["fact_value"] == "succeeded"
    assert evidence["ev-awx-job-18042"]["fact_value"] == "succeeded"
    bindings = {item["job_id"]: item for item in result.execution_bindings}
    assert set(bindings) == LIVE_JOBS
    assert bindings["18040"]["execution_id"] == "binding-18040"
    assert bindings["18040"]["session_id"] == "session-18040"
    assert bindings["18042"]["execution_id"] == "binding-18042"
    assert bindings["18042"]["session_id"] == "session-18042"
    assert result.uncertainties == []


def test_awx_client_fails_closed_on_http_transport_and_shape_errors(caplog):
    config = AwxConfig(base_url=BASE, token=TOKEN)

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    def invalid_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://attacker.invalid/"})

    def credential_rejection(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "bad token {}".format(TOKEN)})

    def forbidden(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": TOKEN})

    def server_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"detail": TOKEN})

    def invalid_shape(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=fixture("jobs_invalid_shape.json"))

    def missing_job_id(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "status": "successful",
                        "extra_vars": "{\"afk_run_id\": \"run-2026-001\"}",
                    }
                ]
            },
        )

    def duplicate_job_id(request: httpx.Request) -> httpx.Response:
        job = job_record("job-1")
        return httpx.Response(200, json={"results": [job, dict(job)]})

    def invalid_extra_vars_type(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "job-1",
                        "status": "successful",
                        "extra_vars": {"afk_run_id": RUN_ID},
                    }
                ]
            },
        )

    def malformed_extra_vars_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=page_payload(
                [job_record("job-1", extra_vars="{not-json")]
            ),
        )

    cases = [
        (timeout_handler, "timed_out", "AWX request timed out."),
        (connect_handler, "unavailable", "AWX could not be reached."),
        (
            invalid_json_handler,
            "failed",
            "AWX returned a response that was not valid JSON.",
        ),
        (redirect_handler, "failed", "AWX returned HTTP 302."),
        (
            credential_rejection,
            "failed",
            "AWX rejected the configured credentials (HTTP 401).",
        ),
        (forbidden, "failed", "AWX refused the request (HTTP 403)."),
        (server_error, "failed", "AWX returned HTTP 502."),
        (invalid_shape, "failed", "AWX returned an unexpected response shape."),
        (missing_job_id, "failed", "AWX returned an unexpected response shape."),
        (duplicate_job_id, "failed", "AWX returned duplicate job identities."),
        (
            invalid_extra_vars_type,
            "failed",
            "AWX returned an unexpected response shape.",
        ),
        (
            malformed_extra_vars_json,
            "failed",
            "AWX returned an unexpected response shape.",
        ),
    ]
    bindings = [make_binding("job-1", binding_id="exec-1")]
    with caplog.at_level(logging.DEBUG):
        for handler, status, detail in cases:
            calls: List[httpx.Request] = []

            def recording_handler(
                request: httpx.Request, handler=handler
            ) -> httpx.Response:
                calls.append(request)
                return handler(request)

            result = fetch(recording_handler, config, bindings=bindings)
            assert result.source_state == {
                "source": "awx",
                "status": status,
                "detail": detail,
            }, detail
            assert result.evidence == []
            assert result.execution_bindings == []
            assert result.uncertainties == []
            assert len(calls) == 1
            assert calls[0].method == "GET"
            assert TOKEN not in repr(result)
    assert TOKEN not in caplog.text
    assert "bad token" not in caplog.text


def test_awx_client_follows_pagination_and_reports_later_page_failure():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(
                200,
                json=page_payload(
                    [
                        job_record(
                            "job-102",
                            status="failed",
                            started="2026-12-18T03:39:00Z",
                            finished="2026-12-18T03:39:45Z",
                        ),
                        job_record(
                            "job-foreign",
                            status="failed",
                            run_id="other-run",
                        ),
                    ],
                    count=2,
                ),
            )
        return httpx.Response(
            200,
            json=page_payload(
                [
                    job_record(
                        "job-101",
                        status="successful",
                        started="2026-12-18T03:36:40Z",
                        finished="2026-12-18T03:36:59Z",
                    )
                ],
                next_link=page_two_url(["job-101", "job-102"]),
                count=2,
            ),
        )

    bindings = [
        make_binding("job-101", binding_id="exec-1"),
        make_binding("job-102", binding_id="exec-2"),
    ]
    result = fetch(handler, bindings=bindings)

    assert len(seen) == 2
    assert [request.url.path for request in seen] == [
        "/api/v2/jobs/",
        "/api/v2/jobs/",
    ]
    assert all(
        request.url.params["id__in"] == "job-101,job-102" for request in seen
    )
    assert all("afk_run_id" not in request.url.params for request in seen)
    assert seen[1].url.params["page"] == "2"
    assert all(
        request.headers["authorization"] == "Bearer {}".format(TOKEN)
        for request in seen
    )
    assert result.source_state == {"source": "awx", "status": "answered_with_match"}
    evidence = {item["evidence_id"]: item for item in result.evidence}
    assert set(evidence) == {"ev-awx-job-job-101", "ev-awx-job-job-102"}
    assert evidence["ev-awx-job-job-101"]["fact_value"] == "succeeded"
    assert evidence["ev-awx-job-job-102"]["fact_value"] == "failed"
    assert evidence["ev-awx-job-job-102"]["identity"]["execution_id"] == "exec-2"
    assert "ev-awx-job-job-foreign" not in evidence
    assert result.uncertainties == []
    assert TOKEN not in repr(result)


def test_awx_client_rejects_duplicate_job_across_pages():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=page_payload([job_record("job-101")]))
        return httpx.Response(
            200,
            json=page_payload(
                [job_record("job-101")],
                next_link=page_two_url(),
            ),
        )

    result = fetch(handler)

    assert len(seen) == 2
    assert result.source_state == {
        "source": "awx",
        "status": "failed",
        "detail": "AWX returned duplicate job identities.",
    }
    assert result.evidence == []
    assert result.execution_bindings == []
    assert result.uncertainties == []


def test_awx_client_rejects_unsafe_next_links_without_sending_credentials():
    unsafe_links = [
        "https://evil.example.invalid/api/v2/jobs/?id__in={}&page=2".format(
            DEFAULT_JOB_ID
        ),
        "http://awx.example.invalid/api/v2/jobs/?id__in={}&page=2".format(
            DEFAULT_JOB_ID
        ),
        "https://awx.example.invalid:8443/api/v2/jobs/?id__in={}&page=2".format(
            DEFAULT_JOB_ID
        ),
        "https://user:secret@awx.example.invalid/api/v2/jobs/?id__in={}&page=2".format(
            DEFAULT_JOB_ID
        ),
        BASE + "/api/v2/job_templates/?id__in={}&page=2".format(DEFAULT_JOB_ID),
        BASE + "/api/v2/jobs/?id__in=other-job&page=2",
        BASE + "/api/v2/jobs/?page=2",
        BASE
        + "/api/v2/jobs/?id__in={}&afk_run_id={}&page=2".format(
            DEFAULT_JOB_ID, RUN_ID
        ),
        BASE
        + "/api/v2/jobs/?id__in={}&extra_vars__icontains={}&page=2".format(
            DEFAULT_JOB_ID, RUN_ID
        ),
        BASE
        + "/api/v2/jobs/?id__in={}&search={}&page=2".format(
            DEFAULT_JOB_ID, RUN_ID
        ),
        "//evil.example.invalid/api/v2/jobs/?id__in={}&page=2".format(
            DEFAULT_JOB_ID
        ),
        BASE + "/api/v2/jobs/../job_templates/?id__in={}&page=2".format(
            DEFAULT_JOB_ID
        ),
    ]
    for link in unsafe_links:
        calls: List[httpx.Request] = []

        def handler(request: httpx.Request, link: str = link) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                200,
                json=page_payload([job_record("job-101")], next_link=link),
            )

        result = fetch(handler)

        assert result.source_state["source"] == "awx", link
        assert result.source_state["status"] == "failed", link
        assert result.evidence == [], link
        assert result.execution_bindings == [], link
        assert result.uncertainties == [], link
        assert len(calls) == 1, link
        assert TOKEN not in repr(result)
        assert "secret" not in repr(result)
        assert link not in repr(result)


def test_awx_client_fails_closed_on_malformed_next_link():
    for bad_next in (123, "", ["url"], {"url": "x"}):
        calls: List[httpx.Request] = []

        def handler(
            request: httpx.Request, bad_next: Any = bad_next
        ) -> httpx.Response:
            calls.append(request)
            payload = page_payload([job_record("job-101")])
            payload["next"] = bad_next
            return httpx.Response(200, json=payload)

        result = fetch(handler)

        assert result.source_state["status"] == "failed", bad_next
        assert result.evidence == []
        assert len(calls) == 1


def test_awx_client_fails_closed_on_pagination_page_and_record_caps():
    calls: List[httpx.Request] = []

    def endless(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        page_number = len(calls)
        return httpx.Response(
            200,
            json=page_payload(
                [job_record("job-{}".format(page_number))],
                next_link=BASE
                + "/api/v2/jobs/?id__in={}&page={}".format(
                    DEFAULT_JOB_ID, page_number + 1
                ),
            ),
        )

    page_capped = fetch(endless)
    assert page_capped.source_state["status"] == "failed"
    assert "incomplete" in page_capped.source_state["detail"]
    assert page_capped.evidence == []
    assert len(calls) == MAX_JOB_PAGES

    record_calls: List[httpx.Request] = []

    def too_many_records(request: httpx.Request) -> httpx.Response:
        record_calls.append(request)
        return httpx.Response(
            200,
            json=page_payload(
                [
                    job_record("job-{}".format(index))
                    for index in range(MAX_JOB_RECORDS + 1)
                ]
            ),
        )

    record_capped = fetch(too_many_records)
    assert record_capped.source_state["status"] == "failed"
    assert "incomplete" in record_capped.source_state["detail"]
    assert record_capped.evidence == []
    assert len(record_calls) == 1


def test_awx_client_bounds_bound_job_count_before_any_request():
    calls: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=fixture("jobs_success.json"))

    bindings = [
        make_binding("job-{}".format(index), binding_id="exec-{}".format(index))
        for index in range(MAX_JOB_RECORDS + 1)
    ]
    result = fetch(handler, bindings=bindings)
    assert result.source_state["status"] == "failed"
    assert "incomplete" in result.source_state["detail"]
    assert result.evidence == []
    assert result.execution_bindings == []
    assert result.uncertainties == [
        {
            "topic": "execution_binding",
            "state": "missing",
            "evidence_ids": [],
            "detail": (
                "Gateway returned more than {} bound AWX job bindings; "
                "bindings beyond the limit were not queried."
            ).format(MAX_JOB_RECORDS),
        }
    ]
    assert calls == []


def test_awx_client_fails_closed_when_reported_count_is_not_retrieved():
    result = fetch(
        lambda request: httpx.Response(
            200,
            json=page_payload([job_record("job-101")], count=2),
        )
    )
    assert result.source_state["status"] == "failed"
    assert "incomplete" in result.source_state["detail"]
    assert result.evidence == []


def test_awx_client_stops_pagination_when_shared_budget_expires_between_pages():
    now = [100.0]
    budget = RequestBudget(10.0, clock=lambda: now[0])
    calls: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            now[0] = 111.0
            return httpx.Response(
                200,
                json=page_payload(
                    [job_record("job-101")], next_link=page_two_url()
                ),
            )
        return httpx.Response(200, json=page_payload([job_record("job-102")]))

    result = fetch(handler, bindings=[default_binding()], budget=budget)

    assert len(calls) == 1
    assert result.source_state == {
        "source": "awx",
        "status": "timed_out",
        "detail": "AWX request timed out.",
    }
    assert result.evidence == []


def test_awx_client_reports_timeout_on_later_page():
    calls: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 2:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(
            200,
            json=page_payload(
                [job_record("job-101")], next_link=page_two_url()
            ),
        )

    result = fetch(handler)

    assert len(calls) == 2
    assert result.source_state == {
        "source": "awx",
        "status": "timed_out",
        "detail": "AWX request timed out.",
    }
    assert result.evidence == []


def test_awx_client_fails_closed_when_later_page_errors():
    for status_code, detail in (
        (500, "AWX returned HTTP 500."),
        (404, "AWX returned HTTP 404."),
        (401, "AWX rejected the configured credentials (HTTP 401)."),
    ):
        calls: List[httpx.Request] = []

        def handler(
            request: httpx.Request,
            status_code: int = status_code,
        ) -> httpx.Response:
            calls.append(request)
            if len(calls) == 2:
                return httpx.Response(status_code, json={"detail": TOKEN})
            return httpx.Response(
                200,
                json=page_payload(
                    [job_record("job-101")], next_link=page_two_url()
                ),
            )

        result = fetch(handler)

        assert len(calls) == 2
        assert result.source_state == {
            "source": "awx",
            "status": "failed",
            "detail": detail,
        }, detail
        assert result.evidence == []
        assert TOKEN not in repr(result)


def test_awx_client_fetch_run_async_follows_pagination():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(
                200, json=page_payload([job_record("job-102", status="failed")])
            )
        return httpx.Response(
            200,
            json=page_payload(
                [job_record("job-101")],
                next_link=page_two_url(["job-101", "job-102"]),
            ),
        )

    bindings = [
        make_binding("job-101", binding_id="exec-1"),
        make_binding("job-102", binding_id="exec-2"),
    ]
    client = AwxClient(
        AwxConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = asyncio.run(
        client.fetch_run_async(RUN_ID, bindings=bindings)
    )

    assert len(seen) == 2
    assert all(
        request.url.params["id__in"] == "job-101,job-102" for request in seen
    )
    assert result.source_state == {"source": "awx", "status": "answered_with_match"}
    evidence = {item["evidence_id"]: item for item in result.evidence}
    assert set(evidence) == {"ev-awx-job-job-101", "ev-awx-job-job-102"}
    assert evidence["ev-awx-job-job-102"]["fact_value"] == "failed"


def _awx_live_enabled() -> bool:
    if os.environ.get("AFK_AWX_LIVE_TEST") != "1":
        return False
    awx_config = AwxConfig.from_env()
    gateway_config = GatewayConfig.from_env()
    return (
        normalize_base_url(awx_config.base_url) is not None
        and valid_token(awx_config.token)
        and normalize_base_url(gateway_config.base_url) is not None
        and valid_token(gateway_config.token)
    )


@pytest.mark.skipif(
    not _awx_live_enabled(),
    reason=(
        "live AWX verification is skipped: set AFK_AWX_LIVE_TEST=1 and "
        "configure live AFK_AWX_BASE_URL/AFK_AWX_TOKEN and "
        "AFK_GATEWAY_BASE_URL/AFK_GATEWAY_TOKEN"
    ),
)
def test_live_awx_verified_run_returns_evidence_for_bound_jobs_18040_and_18042():
    gateway_result = GatewayClient(GatewayConfig.from_env()).fetch_run(LIVE_RUN_ID)
    assert gateway_result.source_state["status"] == "answered_with_match", (
        gateway_result.source_state["status"]
    )
    result = AwxClient(AwxConfig.from_env()).fetch_run(
        LIVE_RUN_ID, bindings=gateway_result.execution_bindings
    )
    assert result.source_state["status"] == "answered_with_match", (
        result.source_state["status"]
    )
    evidence = {item["evidence_id"]: item for item in result.evidence}
    assert {"ev-awx-job-18040", "ev-awx-job-18042"}.issubset(evidence)
    assert not any(
        "ev-awx-job-{}".format(job_id) in evidence
        for job_id in LIVE_WATCHER_JOBS
    )
    bindings = {item["job_id"]: item for item in result.execution_bindings}
    gateway_bindings = {
        item["job_id"]: item for item in gateway_result.execution_bindings
    }
    for job_id in LIVE_JOBS:
        assert job_id in bindings
        assert bindings[job_id]["execution_id"] == gateway_bindings[job_id][
            "binding_id"
        ]
        assert bindings[job_id]["session_id"] == gateway_bindings[job_id][
            "session_id"
        ]
        assert evidence["ev-awx-job-{}".format(job_id)]["identity"][
            "execution_id"
        ] == gateway_bindings[job_id]["binding_id"]
