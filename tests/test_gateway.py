from __future__ import annotations

import httpx

from afk_investigator.gateway import GatewayClient, GatewayConfig, normalize_base_url

RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
TOKEN = "test-gateway-token-not-a-live-credential"
BASE = "https://gateway.example.invalid"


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
            json={
                "run": {"afk_run_id": "run-other", "status": "succeeded"},
                "executions": [],
            },
        )

    def wrong_shape_handler(request):
        return httpx.Response(200, json=["not", "an", "object"])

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


def test_client_encodes_run_id_path_and_uses_get_with_auth_header():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "run": {"afk_run_id": "run/with-slash", "status": "succeeded"},
                "executions": [],
                "execution_bindings": [],
            },
        )

    client = GatewayClient(
        GatewayConfig(base_url=BASE + "/prefix/", token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run("run/with-slash")

    assert result.source_state == {"source": "gateway", "status": "answered_with_match"}
    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert "run%2Fwith-slash" in str(seen[0].url)
    assert seen[0].headers["authorization"] == "Bearer {}".format(TOKEN)
    assert result.evidence[0]["source_link"] == (
        BASE + "/prefix/api/v1/afk-runs/run%2Fwith-slash"
    )
    assert result.evidence[0]["observed_at"] == FIXED_NOW


def test_client_maps_missing_statuses_and_incomplete_bindings_without_guessing():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "run": {"afk_run_id": RUN_ID, "status": "mystery"},
                "executions": [
                    {"execution_id": "exec-1"},
                    {"execution_id": "exec-2", "status": "succeeded", "observed_at": "bad"},
                ],
                "execution_bindings": [
                    {"binding_id": "binding-1", "execution_id": "exec-1"},
                    {
                        "binding_id": "binding-2",
                        "execution_id": "exec-missing",
                        "job_id": "job-999",
                    },
                ],
            },
        )

    client = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run(RUN_ID)

    evidence = {item["evidence_id"]: item for item in result.evidence}
    assert evidence["ev-gw-run"]["fact_state"] == "unknown"
    assert evidence["ev-gw-run"]["fact_value"] is None
    assert evidence["ev-gw-run"]["observed_at"] == FIXED_NOW
    assert evidence["ev-gw-execution-exec-1"]["fact_state"] == "not_established"
    assert evidence["ev-gw-execution-exec-1"]["fact_value"] is None
    assert evidence["ev-gw-execution-exec-2"]["fact_state"] == "established"
    assert evidence["ev-gw-execution-exec-2"]["fact_value"] == "succeeded"
    assert evidence["ev-gw-execution-exec-2"]["observed_at"] == FIXED_NOW

    bindings = {item["binding_id"]: item for item in result.execution_bindings}
    assert bindings["binding-1"]["status"] == "missing"
    assert bindings["binding-1"]["job_id"] is None
    assert bindings["binding-1"]["session_id"] is None
    assert bindings["binding-1"]["source_link"] is None
    assert bindings["binding-1"]["evidence_ids"] == []
    assert bindings["binding-2"]["status"] == "unknown"
    assert bindings["binding-2"]["job_id"] is None
    assert bindings["binding-2"]["session_id"] is None
    assert bindings["binding-2"]["source_link"] is None
    assert bindings["binding-2"]["evidence_ids"] == []

    topics = {(item["topic"], item["state"]) for item in result.uncertainties}
    assert ("evidence", "unknown") in topics
    assert ("execution_outcome", "missing") in topics
    assert ("execution_binding", "missing") in topics
    assert ("execution_binding", "unknown") in topics
    assert TOKEN not in repr(result)
