from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from afk_investigator.budget import RequestBudget
from afk_investigator.gateway import (
    GatewayClient,
    GatewayConfig,
    build_execution_bindings_url,
    build_run_url,
    normalize_base_url,
)

RUN_ID = "run-2026-001"
LIVE_RUN_ID = "01MA67RHF2B43E3TCM9EM43WRJ"
FIXED_NOW = "2026-12-18T03:37:00Z"
TOKEN = "test-gateway-token-not-a-live-credential"
BASE = "https://gateway.example.invalid"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gateway"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def ok_envelope(data):
    return {"status": "ok", "data": data}


def run_detail(afk_run_id=RUN_ID, outcome_status="merged", **run_fields):
    run = {"afk_run_id": afk_run_id, "outcome_status": outcome_status}
    run.update(run_fields)
    return ok_envelope({"run": run})


def binding(
    binding_id="binding-1",
    *,
    afk_run_id=RUN_ID,
    job_id="job-101",
    template_id=501,
    outcome="completed",
    stage="develop_loop",
    **fields,
):
    item = {
        "binding_id": binding_id,
        "afk_run_id": afk_run_id,
        "awx_job": {"job_id": job_id, "job_template_id": template_id},
        "outcome": outcome,
        "stage": stage,
    }
    item.update(fields)
    return item


def routed_handler(run_payload, bindings_payload, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        if "/api/v1/afk/executions/runs/" in request.url.path:
            return httpx.Response(200, json=bindings_payload)
        if "/api/v1/afk/runs/" in request.url.path:
            return httpx.Response(200, json=run_payload)
        return httpx.Response(404, json={"status": "error", "error": {"code": "NOT_FOUND"}})

    return handler


def test_normalize_base_url_strips_trailing_slash_and_rejects_unsafe_shapes():
    assert normalize_base_url("https://gateway.example.invalid/") == BASE
    assert normalize_base_url("HTTP://gateway.example.invalid/prefix/") == (
        "http://gateway.example.invalid/prefix"
    )
    assert normalize_base_url("") is None
    assert normalize_base_url(None) is None
    assert normalize_base_url("ftp://gateway.example.invalid") is None
    assert normalize_base_url("https://user:pass@gateway.example.invalid") is None
    assert normalize_base_url("https://gateway.example.invalid/a?x=1") is None
    assert normalize_base_url("https://gateway.example.invalid/#frag") is None


def test_canonical_gateway_url_builders_use_real_routes_and_escape_ids():
    assert build_run_url(BASE, "run/with.dot") == (
        BASE + "/api/v1/afk/runs/run%2Fwith%2Edot"
    )
    assert build_execution_bindings_url(BASE, "run/with.dot") == (
        BASE + "/api/v1/afk/executions/runs/run%2Fwith%2Edot"
    )


def test_gateway_config_repr_redacts_token():
    config = GatewayConfig(base_url=BASE, token=TOKEN)
    assert config.token == TOKEN
    assert TOKEN not in repr(config)
    env_config = GatewayConfig.from_env(
        {"AFK_GATEWAY_BASE_URL": BASE, "AFK_GATEWAY_TOKEN": TOKEN}
    )
    assert env_config.token == TOKEN
    assert TOKEN not in repr(env_config)


def test_client_requires_valid_base_url_and_token_before_any_request():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    invalid_configs = [
        GatewayConfig(base_url="", token=TOKEN),
        GatewayConfig(base_url="ftp://gateway.invalid", token=TOKEN),
        GatewayConfig(base_url="https://user:pass@gateway.invalid", token=TOKEN),
        GatewayConfig(base_url="https://gateway.invalid/api?x=1", token=TOKEN),
        GatewayConfig(base_url="https://gateway.invalid#fragment", token=TOKEN),
        GatewayConfig(base_url=BASE, token=None),
        GatewayConfig(base_url=BASE, token="bad token"),
    ]
    for config in invalid_configs:
        result = GatewayClient(config, transport=transport, now=lambda: FIXED_NOW).fetch_run(
            RUN_ID
        )
        assert result.source_state["source"] == "gateway"
        assert result.source_state["status"] == "failed"
        assert result.source_state.get("detail")
        assert result.evidence == []
        assert TOKEN not in repr(result)
    assert calls == []


def test_client_maps_transport_failures_and_malformed_responses_safely():
    config = GatewayConfig(base_url=BASE, token=TOKEN)

    def timeout_handler(request):
        raise httpx.ReadTimeout("timed out", request=request)

    def connect_handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    def invalid_json_handler(request):
        return httpx.Response(200, content=b"not-json")

    def wrong_run_handler(request):
        return httpx.Response(
            200,
            json=run_detail(afk_run_id="run-other", outcome_status="merged"),
        )

    def wrong_shape_handler(request):
        return httpx.Response(200, json=["not", "an", "object"])

    def error_envelope_handler(request):
        return httpx.Response(
            200,
            json={"status": "error", "error": {"code": "INTERNAL", "message": "boom"}},
        )

    def forbidden_handler(request):
        return httpx.Response(403, json={"error": "forbidden"})

    def fetch(handler):
        client = GatewayClient(
            config, transport=httpx.MockTransport(handler), now=lambda: FIXED_NOW
        )
        return client.fetch_run(RUN_ID)

    cases = [
        (timeout_handler, "timed_out", "Gateway request timed out."),
        (connect_handler, "unavailable", "Gateway could not be reached."),
        (invalid_json_handler, "failed", "Gateway returned a response that was not valid JSON."),
        (wrong_run_handler, "failed", "Gateway returned evidence for a different AFK run."),
        (wrong_shape_handler, "failed", "Gateway returned an unexpected response shape."),
        (error_envelope_handler, "failed", "Gateway returned an unexpected response shape."),
        (forbidden_handler, "failed", "Gateway refused the request (HTTP 403)."),
    ]
    for handler, status, detail in cases:
        result = fetch(handler)
        assert result.source_state == {
            "source": "gateway",
            "status": status,
            "detail": detail,
        }
        assert result.evidence == []
        assert result.execution_bindings == []
        assert result.uncertainties == []
        assert TOKEN not in repr(result)


def _bindings_failure_handler(bindings_response):
    def handler(request):
        if "/api/v1/afk/executions/runs/" in request.url.path:
            if isinstance(bindings_response, Exception):
                raise bindings_response
            return bindings_response
        return httpx.Response(200, json=run_detail())

    return handler


def _fetch_bindings_outcome(handler, client=None):
    client = client or GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    return client.fetch_run(RUN_ID)


def test_client_preserves_run_evidence_when_bindings_lookup_fails():
    cases = [
        (
            _bindings_failure_handler(
                httpx.Response(200, json=ok_envelope({"not": "a list"}))
            ),
            "failed",
            "Gateway returned an unexpected response shape.",
        ),
        (
            _bindings_failure_handler(httpx.Response(404, json={"status": "error"})),
            "failed",
            "Gateway returned HTTP 404.",
        ),
        (
            _bindings_failure_handler(httpx.Response(502, json={"status": "error"})),
            "failed",
            "Gateway returned HTTP 502.",
        ),
        (
            _bindings_failure_handler(
                httpx.Response(
                    200,
                    json=ok_envelope([binding("binding-1"), binding("binding-1")]),
                )
            ),
            "failed",
            "Gateway returned duplicate binding identities.",
        ),
        (
            _bindings_failure_handler(httpx.Response(200, content=b"not-json")),
            "failed",
            "Gateway returned a response that was not valid JSON.",
        ),
        (
            _bindings_failure_handler(httpx.ReadTimeout("timed out")),
            "timed_out",
            "Gateway request timed out.",
        ),
    ]
    for handler, status, detail in cases:
        result = _fetch_bindings_outcome(handler)
        assert result.source_state == {
            "source": "gateway",
            "status": status,
            "detail": detail,
        }
        assert [item["evidence_id"] for item in result.evidence] == ["ev-gw-run"]
        run_evidence = result.evidence[0]
        assert run_evidence["fact_kind"] == "run_outcome"
        assert run_evidence["fact_state"] == "established"
        assert run_evidence["fact_value"] == "merged"
        assert result.execution_bindings == []
        assert result.uncertainties == [
            {
                "topic": "execution_binding",
                "state": "missing",
                "evidence_ids": [],
                "detail": (
                    "Gateway execution-binding lookup failed: {}".format(detail)
                ),
            }
        ]
        assert TOKEN not in repr(result)


def test_client_preserves_run_uncertainties_and_marks_missing_bindings_on_failure():
    def run_missing_outcome(request):
        if "/api/v1/afk/executions/runs/" in request.url.path:
            return httpx.Response(502, json={"status": "error"})
        return httpx.Response(200, json=run_detail(outcome_status=None))

    result = _fetch_bindings_outcome(run_missing_outcome)
    assert result.source_state == {
        "source": "gateway",
        "status": "failed",
        "detail": "Gateway returned HTTP 502.",
    }
    assert [item["evidence_id"] for item in result.evidence] == ["ev-gw-run"]
    assert result.evidence[0]["fact_state"] == "not_established"
    assert result.evidence[0]["fact_value"] is None
    assert result.execution_bindings == []
    topics = {(item["topic"], item["state"]): item for item in result.uncertainties}
    assert set(topics) == {
        ("evidence", "missing"),
        ("execution_binding", "missing"),
    }
    assert topics[("evidence", "missing")]["detail"] == (
        "Gateway did not report an outcome_status for the AFK run."
    )
    binding_uncertainty = topics[("execution_binding", "missing")]
    assert binding_uncertainty["evidence_ids"] == []
    assert binding_uncertainty["detail"] == (
        "Gateway execution-binding lookup failed: Gateway returned HTTP 502."
    )


def test_client_preserves_run_evidence_when_bindings_budget_expires():
    now = [0.0]

    def handler(request):
        if "/api/v1/afk/executions/runs/" in request.url.path:
            raise AssertionError("bindings request must not be sent after deadline")
        now[0] = 2.0
        return httpx.Response(200, json=run_detail())

    budget = RequestBudget(1.0, clock=lambda: now[0])
    client = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run(RUN_ID, budget=budget)
    assert result.source_state == {
        "source": "gateway",
        "status": "timed_out",
        "detail": "Gateway request timed out.",
    }
    assert [item["evidence_id"] for item in result.evidence] == ["ev-gw-run"]
    assert result.execution_bindings == []
    assert result.uncertainties == [
        {
            "topic": "execution_binding",
            "state": "missing",
            "evidence_ids": [],
            "detail": (
                "Gateway execution-binding lookup failed: Gateway request timed out."
            ),
        }
    ]


def test_async_client_preserves_run_evidence_when_bindings_lookup_fails():
    def handler(request):
        if "/api/v1/afk/executions/runs/" in request.url.path:
            return httpx.Response(502, json={"status": "error"})
        return httpx.Response(200, json=run_detail())

    client = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = asyncio.run(client.fetch_run_async(RUN_ID))
    assert result.source_state == {
        "source": "gateway",
        "status": "failed",
        "detail": "Gateway returned HTTP 502.",
    }
    assert [item["evidence_id"] for item in result.evidence] == ["ev-gw-run"]
    assert result.evidence[0]["fact_value"] == "merged"
    assert result.execution_bindings == []
    assert result.uncertainties == [
        {
            "topic": "execution_binding",
            "state": "missing",
            "evidence_ids": [],
            "detail": (
                "Gateway execution-binding lookup failed: Gateway returned HTTP 502."
            ),
        }
    ]
    assert TOKEN not in repr(result)


def test_client_calls_both_canonical_routes_with_get_and_auth_header():
    seen = []
    run_payload = run_detail(
        afk_run_id="run/with-slash", outcome_status="merged"
    )
    bindings_payload = ok_envelope(
        [
            binding(
                "binding/1",
                afk_run_id="run/with-slash",
                job_id="job-1",
                template_id=1,
                outcome="completed",
                stage="develop_loop",
                external_session_id="session-1",
                external_session_ids=["session-1", "session-2"],
                started_at="2026-12-18T03:36:40Z",
                finished_at="2026-12-18T03:36:59Z",
                failure_reason=None,
                failure_summary=None,
            )
        ]
    )
    handler = routed_handler(run_payload, bindings_payload, seen)
    client = GatewayClient(
        GatewayConfig(base_url=BASE + "/prefix/", token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run("run/with-slash")

    assert result.source_state == {"source": "gateway", "status": "answered_with_match"}
    assert len(seen) == 2
    assert [request.method for request in seen] == ["GET", "GET"]
    assert {str(request.url) for request in seen} == {
        BASE + "/prefix/api/v1/afk/runs/run%2Fwith-slash",
        BASE + "/prefix/api/v1/afk/executions/runs/run%2Fwith-slash",
    }
    for request in seen:
        assert request.headers["authorization"] == "Bearer {}".format(TOKEN)

    run_evidence = result.evidence[0]
    assert run_evidence == {
        "evidence_id": "ev-gw-run",
        "source": "gateway",
        "source_link": BASE + "/prefix/api/v1/afk/runs/run%2Fwith-slash",
        "identity": {"afk_run_id": "run/with-slash", "execution_id": None},
        "observed_at": FIXED_NOW,
        "fact_kind": "run_outcome",
        "fact_state": "established",
        "fact_value": "merged",
    }
    bindings_url = BASE + "/prefix/api/v1/afk/executions/runs/run%2Fwith-slash"
    execution_evidence = result.evidence[1]
    assert execution_evidence == {
        "evidence_id": "ev-gw-execution-binding/1",
        "source": "gateway",
        "source_link": bindings_url + "#execution-binding%2F1",
        "identity": {"afk_run_id": "run/with-slash", "execution_id": "binding/1"},
        "observed_at": "2026-12-18T03:36:59Z",
        "fact_kind": "execution_status",
        "fact_state": "established",
        "fact_value": "succeeded",
    }
    assert result.execution_bindings == [
        {
            "binding_id": "binding/1",
            "afk_run_id": "run/with-slash",
            "execution_id": "binding/1",
            "job_id": "job-1",
            "session_id": "session-1",
            "status": "established",
            "source": "gateway",
            "source_link": bindings_url + "#binding-binding%2F1",
            "evidence_ids": ["ev-gw-execution-binding/1"],
            "stage": "develop_loop",
            "outcome": "succeeded",
            "job_template_id": 1,
            "external_session_id": "session-1",
            "external_session_ids": ["session-1", "session-2"],
            "started_at": "2026-12-18T03:36:40Z",
            "finished_at": "2026-12-18T03:36:59Z",
            "failure_reason": None,
            "failure_summary": None,
        }
    ]


def test_client_preserves_canonical_run_outcome_statuses_without_guessing():
    for outcome_status in ("merged", "closed", "abandoned", "open"):
        handler = routed_handler(
            run_detail(outcome_status=outcome_status), ok_envelope([])
        )
        result = GatewayClient(
            GatewayConfig(base_url=BASE, token=TOKEN),
            transport=httpx.MockTransport(handler),
            now=lambda: FIXED_NOW,
        ).fetch_run(RUN_ID)
        assert result.evidence[0]["fact_kind"] == "run_outcome"
        assert result.evidence[0]["fact_state"] == "established"
        assert result.evidence[0]["fact_value"] == outcome_status
        assert result.uncertainties == []


def test_gateway_execution_outcomes_map_deterministically():
    expected = {
        "completed": "succeeded",
        "failed": "failed",
        "cancelled": "cancelled",
        "running": "running",
    }
    for raw_outcome, mapped_outcome in expected.items():
        handler = routed_handler(
            run_detail(),
            ok_envelope([binding("binding-1", outcome=raw_outcome)]),
        )
        result = GatewayClient(
            GatewayConfig(base_url=BASE, token=TOKEN),
            transport=httpx.MockTransport(handler),
            now=lambda: FIXED_NOW,
        ).fetch_run(RUN_ID)
        assert result.source_state == {
            "source": "gateway",
            "status": "answered_with_match",
        }
        execution = result.evidence[1]
        assert execution["evidence_id"] == "ev-gw-execution-binding-1"
        assert execution["fact_kind"] == "execution_status"
        assert execution["fact_state"] == "established"
        assert execution["fact_value"] == mapped_outcome
        assert result.execution_bindings[0]["outcome"] == mapped_outcome
        assert result.execution_bindings[0]["status"] == "established"


def test_client_maps_missing_and_unrecognized_outcomes_without_guessing():
    run_payload = run_detail(outcome_status="mystery")
    bindings_payload = ok_envelope(
        [
            binding("binding-1", job_id="job-1", template_id=1, outcome=None),
            binding(
                "binding-2",
                job_id="job-2",
                template_id=1,
                outcome="mystery",
                started_at="bad",
                finished_at="also-bad",
            ),
            {
                "binding_id": "binding-3",
                "afk_run_id": RUN_ID,
                "outcome": "completed",
                "stage": "develop_loop",
            },
        ]
    )
    handler = routed_handler(run_payload, bindings_payload)
    result = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    ).fetch_run(RUN_ID)

    evidence = {item["evidence_id"]: item for item in result.evidence}
    assert evidence["ev-gw-run"]["fact_state"] == "unknown"
    assert evidence["ev-gw-run"]["fact_value"] is None
    assert evidence["ev-gw-run"]["observed_at"] == FIXED_NOW
    assert evidence["ev-gw-execution-binding-1"]["fact_state"] == "not_established"
    assert evidence["ev-gw-execution-binding-1"]["fact_value"] is None
    assert evidence["ev-gw-execution-binding-2"]["fact_state"] == "unknown"
    assert evidence["ev-gw-execution-binding-2"]["fact_value"] is None
    assert evidence["ev-gw-execution-binding-2"]["observed_at"] == FIXED_NOW
    assert evidence["ev-gw-execution-binding-3"]["fact_state"] == "established"
    assert evidence["ev-gw-execution-binding-3"]["fact_value"] == "succeeded"

    bindings = {item["binding_id"]: item for item in result.execution_bindings}
    assert bindings["binding-1"]["status"] == "established"
    assert bindings["binding-1"]["outcome"] is None
    assert bindings["binding-2"]["status"] == "established"
    assert bindings["binding-2"]["outcome"] is None
    assert bindings["binding-2"]["started_at"] is None
    assert bindings["binding-2"]["finished_at"] is None
    assert bindings["binding-3"]["status"] == "missing"
    assert bindings["binding-3"]["job_id"] is None
    assert bindings["binding-3"]["session_id"] is None
    assert bindings["binding-3"]["source_link"] is None
    assert bindings["binding-3"]["evidence_ids"] == []

    topics = {(item["topic"], item["state"]) for item in result.uncertainties}
    assert ("evidence", "unknown") in topics
    assert ("execution_outcome", "missing") in topics
    assert ("execution_outcome", "unknown") in topics
    assert ("execution_binding", "missing") in topics
    assert TOKEN not in repr(result)


def test_client_rejects_wrong_run_identity_and_duplicate_binding():
    invalid_bindings = [
        [binding("binding-1", afk_run_id="run-other")],
        [binding("binding-1"), binding("binding-1")],
    ]
    for bindings_data in invalid_bindings:
        handler = routed_handler(run_detail(), ok_envelope(bindings_data))
        result = GatewayClient(
            GatewayConfig(base_url=BASE, token=TOKEN),
            transport=httpx.MockTransport(handler),
            now=lambda: FIXED_NOW,
        ).fetch_run(RUN_ID)
        assert result.source_state["status"] == "failed"
        assert result.source_state["detail"] in (
            "Gateway returned evidence for a different AFK run.",
            "Gateway returned duplicate binding identities.",
        )
        assert [item["evidence_id"] for item in result.evidence] == ["ev-gw-run"]
        assert result.execution_bindings == []
        assert [
            (item["topic"], item["state"]) for item in result.uncertainties
        ] == [("execution_binding", "missing")]


def test_gateway_live_verified_run_maps_bindings_for_jobs_18040_and_18042():
    run_payload = fixture("run_live_01MA67RHF2B43E3TCM9EM43WRJ.json")
    bindings_payload = fixture("bindings_live_01MA67RHF2B43E3TCM9EM43WRJ.json")
    handler = routed_handler(run_payload, bindings_payload)
    result = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    ).fetch_run(LIVE_RUN_ID)

    assert result.source_state == {
        "source": "gateway",
        "status": "answered_with_match",
    }
    assert result.evidence[0]["evidence_id"] == "ev-gw-run"
    assert result.evidence[0]["fact_kind"] == "run_outcome"
    assert result.evidence[0]["fact_state"] == "established"
    assert result.evidence[0]["fact_value"] == "merged"

    bindings = {item["job_id"]: item for item in result.execution_bindings}
    assert set(bindings) == {"18040", "18042"}
    assert bindings["18040"]["stage"] == "develop_loop"
    assert bindings["18040"]["outcome"] == "succeeded"
    assert bindings["18040"]["status"] == "established"
    assert bindings["18040"]["external_session_id"] == "session-18040"
    assert bindings["18042"]["stage"] == "mr_reviewer"
    assert bindings["18042"]["outcome"] == "succeeded"
    assert bindings["18042"]["status"] == "established"
    assert bindings["18042"]["external_session_id"] == "session-18042"
    assert [item["fact_value"] for item in result.evidence[1:]] == [
        "succeeded",
        "succeeded",
    ]
    assert result.uncertainties == []


def test_client_maps_legacy_binding_session_id_and_noncanonical_stage():
    bindings_payload = ok_envelope(
        [
            binding(
                "binding-legacy",
                job_id="job-legacy",
                external_session_id=None,
                external_session_ids=[],
                session_id="session-legacy",
                stage="legacy-job-stage",
            ),
            binding(
                "binding-primary",
                job_id="job-primary",
                external_session_id="session-primary",
                external_session_ids=["session-primary", "session-secondary"],
                session_id="session-legacy",
                stage="develop_loop",
            ),
        ]
    )
    handler = routed_handler(run_detail(), bindings_payload)
    result = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    ).fetch_run(RUN_ID)

    assert result.source_state == {
        "source": "gateway",
        "status": "answered_with_match",
    }
    bindings = {item["binding_id"]: item for item in result.execution_bindings}
    assert bindings["binding-legacy"]["status"] == "established"
    assert bindings["binding-legacy"]["session_id"] == "session-legacy"
    assert bindings["binding-legacy"]["external_session_id"] is None
    assert bindings["binding-legacy"]["external_session_ids"] == []
    assert bindings["binding-legacy"]["stage"] is None
    assert bindings["binding-primary"]["session_id"] == "session-primary"
    assert bindings["binding-primary"]["external_session_id"] == "session-primary"
    assert bindings["binding-primary"]["external_session_ids"] == [
        "session-primary",
        "session-secondary",
    ]
    assert bindings["binding-primary"]["stage"] == "develop_loop"


def test_client_maps_legacy_top_level_job_id_fallback():
    bindings_payload = ok_envelope(
        [
            {
                "binding_id": "binding-legacy-job",
                "afk_run_id": RUN_ID,
                "job_id": "job-legacy",
                "awx_job": {"job_template_id": 501},
                "outcome": "completed",
                "stage": "develop_loop",
            },
            {
                "binding_id": "binding-top-level-job",
                "afk_run_id": RUN_ID,
                "job_id": "job-top-level",
                "outcome": "completed",
                "stage": "develop_loop",
            },
            {
                "binding_id": "binding-nested-job",
                "afk_run_id": RUN_ID,
                "job_id": "job-top-level",
                "awx_job": {"job_id": "job-nested", "job_template_id": 501},
                "outcome": "completed",
                "stage": "develop_loop",
            },
        ]
    )
    handler = routed_handler(run_detail(), bindings_payload)
    result = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    ).fetch_run(RUN_ID)

    assert result.source_state == {
        "source": "gateway",
        "status": "answered_with_match",
    }
    bindings_url = build_execution_bindings_url(BASE, RUN_ID)
    bindings = {item["binding_id"]: item for item in result.execution_bindings}
    legacy_job = bindings["binding-legacy-job"]
    assert legacy_job["status"] == "established"
    assert legacy_job["job_id"] == "job-legacy"
    assert legacy_job["source_link"] == (
        bindings_url + "#binding-binding-legacy-job"
    )
    assert legacy_job["evidence_ids"] == [
        "ev-gw-execution-binding-legacy-job"
    ]
    assert bindings["binding-top-level-job"]["status"] == "established"
    assert bindings["binding-top-level-job"]["job_id"] == "job-top-level"
    assert bindings["binding-nested-job"]["status"] == "established"
    assert bindings["binding-nested-job"]["job_id"] == "job-nested"

    evidence = {item["evidence_id"]: item for item in result.evidence}
    legacy_evidence = evidence["ev-gw-execution-binding-legacy-job"]
    assert legacy_evidence["fact_kind"] == "execution_status"
    assert legacy_evidence["fact_state"] == "established"
    assert legacy_evidence["fact_value"] == "succeeded"
    assert legacy_evidence["identity"] == {
        "afk_run_id": RUN_ID,
        "execution_id": "binding-legacy-job",
    }
    assert result.uncertainties == []
