from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List

import httpx

from afk_investigator.awx import (
    AwxClient,
    AwxConfig,
    build_job_url,
    build_jobs_url,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "awx"
RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
TOKEN = "test-awx-token-not-a-live-credential"
BASE = "https://awx.example.invalid"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def fetch(handler: Callable[[httpx.Request], httpx.Response], config: AwxConfig = None):
    return AwxClient(
        config or AwxConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    ).fetch_run(RUN_ID)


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
        {"AFK_AWX_BASE_URL": BASE, "AFK_AWX_TOKEN": TOKEN, "AFK_AWX_TIMEOUT_SECONDS": "x"}
    )
    assert invalid_timeout.timeout_seconds > 0


def test_awx_url_builders_encode_and_link_read_only_endpoints():
    assert build_jobs_url(BASE, "run/with slash?") == (
        BASE + "/api/v2/jobs/?afk_run_id=run%2Fwith%20slash%3F"
    )
    assert build_job_url(BASE, "job/1.2") == BASE + "/api/v2/jobs/job%2F1%2E2/"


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


def test_awx_client_uses_get_with_bearer_auth_query_and_normalized_base():
    seen: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=fixture("jobs_success.json"))

    client = AwxClient(
        AwxConfig(base_url=BASE + "/prefix/", token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run(RUN_ID)

    assert result.source_state == {"source": "awx", "status": "answered_with_match"}
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/prefix/api/v2/jobs/"
    assert request.url.params["afk_run_id"] == RUN_ID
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


def test_awx_client_maps_multiple_executions_sessions_and_keeps_failed_execution():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=fixture("jobs_multi_execution_sessions.json"))

    result = fetch(handler)

    assert result.source_state == {"source": "awx", "status": "answered_with_match"}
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

    bindings = {item["binding_id"]: item for item in result.execution_bindings}
    assert set(bindings) == {"awx-binding-job-101", "awx-binding-job-102"}
    assert bindings["awx-binding-job-101"]["job_id"] == "job-101"
    assert bindings["awx-binding-job-101"]["session_id"] == "session-101"
    assert bindings["awx-binding-job-101"]["evidence_ids"] == ["ev-awx-job-job-101"]
    assert bindings["awx-binding-job-102"]["job_id"] == "job-102"
    assert bindings["awx-binding-job-102"]["session_id"] == "session-102"
    assert result.uncertainties == []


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
    for raw_status, expected in mapping.items():
        payload = {
            "results": [
                {
                    "id": "job-1",
                    "status": raw_status,
                    "afk_run_id": RUN_ID,
                    "execution_id": "exec-1",
                }
            ]
        }
        result = fetch(lambda request, p=payload: httpx.Response(200, json=p))
        evidence = result.evidence[0]
        assert evidence["fact_state"] == "established", raw_status
        assert evidence["fact_value"] == expected, raw_status
        assert evidence["observed_at"] == FIXED_NOW


def test_awx_client_reports_missing_and_unrecognized_status_without_fact():
    payload = {
        "results": [
            {"id": "job-1", "afk_run_id": RUN_ID, "execution_id": "exec-1"},
            {
                "id": "job-2",
                "status": "mystery",
                "afk_run_id": RUN_ID,
                "execution_id": "exec-2",
            },
        ]
    }
    result = fetch(lambda request: httpx.Response(200, json=payload))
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


def test_awx_client_requires_proven_bindings_and_never_reassigns_foreign_jobs():
    empty = fetch(lambda request: httpx.Response(200, json=fixture("jobs_empty.json")))
    assert empty.source_state == {
        "source": "awx",
        "status": "answered_no_match",
        "detail": "AWX returned no job evidence matching the AFK run.",
    }
    assert empty.evidence == [] and empty.execution_bindings == []

    not_found = fetch(lambda request: httpx.Response(404, json={"detail": "no"}))
    assert not_found.source_state == {
        "source": "awx",
        "status": "answered_no_match",
        "detail": "AWX reported that no job evidence matched the AFK run (HTTP 404).",
    }

    foreign = fetch(
        lambda request: httpx.Response(200, json=fixture("jobs_foreign_run.json"))
    )
    assert foreign.source_state["status"] == "answered_no_match"
    assert foreign.evidence == []
    assert foreign.execution_bindings == []
    assert foreign.uncertainties == []
    assert TOKEN not in repr(foreign)

    missing_run = fetch(
        lambda request: httpx.Response(200, json=fixture("jobs_missing_binding.json"))
    )
    assert missing_run.source_state["status"] == "answered_no_match"
    assert missing_run.evidence == []
    assert missing_run.execution_bindings == []
    assert missing_run.uncertainties == [
        {
            "topic": "execution_binding",
            "state": "missing",
            "evidence_ids": [],
            "detail": "AWX job job-302 did not declare the requested AFK run; binding was not established.",
        }
    ]

    ambiguous = fetch(
        lambda request: httpx.Response(200, json=fixture("jobs_ambiguous_binding.json"))
    )
    assert ambiguous.source_state == {"source": "awx", "status": "answered_with_match"}
    assert ambiguous.evidence == []
    assert ambiguous.execution_bindings == []
    assert ambiguous.uncertainties == [
        {
            "topic": "execution_binding",
            "state": "ambiguous",
            "evidence_ids": [],
            "detail": "AWX job job-301 did not identify an execution; binding was not established.",
        }
    ]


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
        return httpx.Response(200, json={"results": [{"status": "successful"}]})

    def duplicate_job_id(request: httpx.Request) -> httpx.Response:
        job = {
            "id": "job-1",
            "status": "successful",
            "afk_run_id": RUN_ID,
            "execution_id": "exec-1",
        }
        return httpx.Response(200, json={"results": [job, dict(job)]})

    def invalid_field_type(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "job-1",
                        "status": "successful",
                        "afk_run_id": RUN_ID,
                        "execution_id": 7,
                    }
                ]
            },
        )

    cases = [
        (timeout_handler, "timed_out", "AWX request timed out."),
        (connect_handler, "unavailable", "AWX could not be reached."),
        (invalid_json_handler, "failed", "AWX returned a response that was not valid JSON."),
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
        (invalid_field_type, "failed", "AWX returned an unexpected response shape."),
    ]
    with caplog.at_level(logging.DEBUG):
        for handler, status, detail in cases:
            calls: List[httpx.Request] = []

            def recording_handler(request: httpx.Request) -> httpx.Response:
                calls.append(request)
                return handler(request)

            result = AwxClient(
                config,
                transport=httpx.MockTransport(recording_handler),
                now=lambda: FIXED_NOW,
            ).fetch_run(RUN_ID)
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
