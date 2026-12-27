from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from fastapi.testclient import TestClient

from afk_investigator.api import create_app
from afk_investigator.gateway import GatewayConfig
from afk_investigator.validate import validate_document, validation_errors

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gateway"
RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
TOKEN = "test-gateway-token-not-a-live-credential"


BINDINGS_FIXTURES = {
    "run_success.json": "bindings_success.json",
    "run_failure_recovery.json": "bindings_failure_recovery.json",
    "run_multi_execution_sessions.json": "bindings_multi_execution_sessions.json",
    "run_empty_evidence.json": "bindings_empty.json",
}


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def gateway_responder(run_name: str):
    run_payload = fixture(run_name)
    bindings_payload = fixture(BINDINGS_FIXTURES[run_name])

    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        if "/api/v1/afk/executions/runs/" in record["path"]:
            return (200, bindings_payload)
        if "/api/v1/afk/runs/" in record["path"]:
            return (200, run_payload)
        return (404, fixture("run_not_found.json"))

    return respond


class StubGateway:
    """Real local HTTP server used as an offline Gateway stub."""

    def __init__(self, responder: Callable[[Dict[str, Any]], Tuple[Any, ...]]) -> None:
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
                status, payload = outer.responder(record)
                encoded = (
                    json.dumps(payload).encode("utf-8")
                    if isinstance(payload, (dict, list))
                    else payload.encode("utf-8") if isinstance(payload, str) else payload
                )
                try:
                    self.send_response(int(status))
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except BrokenPipeError:
                    pass

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_PATCH = _handle
            do_DELETE = _handle

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="stub-gateway", daemon=True
        )

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:{}".format(self._server.server_address[1])

    def __enter__(self) -> "StubGateway":
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def make_app(base_url: str, token: str = TOKEN):
    return create_app(
        config=GatewayConfig(base_url=base_url, token=token),
        clock=lambda: FIXED_NOW,
    )


def test_healthz_returns_ok_without_contacting_gateway():
    with StubGateway(lambda r: (200, {})) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert stub.requests == []


def test_invalid_inputs_return_contract_errors_and_make_no_gateway_request():
    with StubGateway(gateway_responder("run_success.json")) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            invalid_payloads = [
                {},
                {"afk_run_id": ""},
                {"afk_run_id": "   "},
                {"afk_run_id": "run 1"},
                {"afk_run_id": "abc\n"},
                {"afk_run_id": "abc "},
                {"afk_run_id": " abc"},
                {"afk_run_id": 123},
                {"afk_run_id": RUN_ID, "extra": True},
                {"afk_run_id": RUN_ID, "gateway_base_url": "http://attacker.invalid"},
                [],
            ]
            for payload in invalid_payloads:
                response = client.post("/v1/investigations", json=payload)
                assert response.status_code == 422, payload
                body = response.json()
                assert validate_document(body) == "error"
                assert body["error"]["code"] == "invalid_request"
                assert body["error"]["kind"] == "rejection"
                assert body["error"]["details"]
                assert "Traceback" not in response.text

            malformed = [
                b"{not json",
                b"",
                b'{"afk_run_id": "run-2026-001", "afk_run_id": "run-other"}',
            ]
            for raw in malformed:
                response = client.post(
                    "/v1/investigations",
                    content=raw,
                    headers={"content-type": "application/json"},
                )
                assert response.status_code == 400
                body = response.json()
                assert validate_document(body) == "error"
                assert body["error"]["code"] == "invalid_request"
                assert body["error"]["kind"] == "rejection"
                assert "Traceback" not in response.text

            query_response = client.post(
                "/v1/investigations?afk_run_id=run-other",
                json={"afk_run_id": RUN_ID},
            )
            assert query_response.status_code == 422
            assert validate_document(query_response.json()) == "error"

        assert stub.requests == []


def test_oversized_request_body_is_rejected_without_contacting_sources():
    with StubGateway(gateway_responder("run_success.json")) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            oversized = json.dumps(
                {"afk_run_id": "x" * (65 * 1024)}
            ).encode("utf-8")
            response = client.post(
                "/v1/investigations",
                content=oversized,
                headers={"content-type": "application/json"},
            )
        assert response.status_code == 413
        body = response.json()
        assert validate_document(body) == "error"
        assert body["error"]["code"] == "invalid_request"
        assert body["error"]["kind"] == "rejection"
        assert body["error"]["details"]
        assert stub.requests == []


def test_unknown_path_returns_contract_not_found_without_contacting_sources():
    with StubGateway(gateway_responder("run_success.json")) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            for method, path in [
                ("GET", "/nope"),
                ("POST", "/nope"),
                ("GET", "/nope/secret-untrusted-value?probe=secret-query-value"),
            ]:
                response = client.request(method, path)
                assert response.status_code == 404, (method, path)
                body = response.json()
                assert validation_errors(body) == []
                assert validate_document(body) == "error"
                assert body == {
                    "schema_version": "1.0",
                    "error": {
                        "code": "not_found",
                        "kind": "error",
                        "message": "Resource not found.",
                    },
                }
                assert "secret-untrusted-value" not in response.text
                assert "secret-query-value" not in response.text
                assert "Traceback" not in response.text
        assert stub.requests == []


def test_wrong_method_returns_contract_rejection_without_contacting_sources():
    with StubGateway(gateway_responder("run_success.json")) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            for method, path in [
                ("GET", "/v1/investigations"),
                ("PUT", "/v1/investigations"),
                ("DELETE", "/v1/investigations"),
                ("POST", "/healthz"),
            ]:
                response = client.request(method, path)
                assert response.status_code == 405, (method, path)
                body = response.json()
                assert validation_errors(body) == []
                assert validate_document(body) == "error"
                assert body == {
                    "schema_version": "1.0",
                    "error": {
                        "code": "invalid_request",
                        "kind": "rejection",
                        "message": "Method not allowed.",
                        "details": [
                            {"field": "method", "issue": "method_not_allowed"}
                        ],
                    },
                }
                assert "Traceback" not in response.text
        assert stub.requests == []


def test_wrong_method_response_preserves_allow_header_and_contract_body():
    with StubGateway(gateway_responder("run_success.json")) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            for method, path, expected_allowed in [
                ("GET", "/v1/investigations", "POST"),
                ("PUT", "/v1/investigations", "POST"),
                ("DELETE", "/v1/investigations", "POST"),
                ("POST", "/healthz", "GET"),
            ]:
                response = client.request(method, path)
                assert response.status_code == 405, (method, path)
                allow = response.headers.get("allow")
                assert allow is not None, (method, path)
                allowed_methods = {
                    item.strip().upper() for item in allow.split(",") if item.strip()
                }
                assert expected_allowed in allowed_methods, (method, path, allow)
                body = response.json()
                assert validation_errors(body) == []
                assert validate_document(body) == "error"
                assert body == {
                    "schema_version": "1.0",
                    "error": {
                        "code": "invalid_request",
                        "kind": "rejection",
                        "message": "Method not allowed.",
                        "details": [
                            {"field": "method", "issue": "method_not_allowed"}
                        ],
                    },
                }
                assert "Traceback" not in response.text
        assert stub.requests == []


def test_trailing_slash_returns_contract_not_found_instead_of_redirect():
    with StubGateway(gateway_responder("run_success.json")) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            post_response = client.post(
                "/v1/investigations/",
                json={"afk_run_id": RUN_ID},
                follow_redirects=False,
            )
            health_response = client.get("/healthz/", follow_redirects=False)
        for response in (post_response, health_response):
            assert response.status_code == 404
            assert "location" not in response.headers
            body = response.json()
            assert validation_errors(body) == []
            assert validate_document(body) == "error"
            assert body["error"] == {
                "code": "not_found",
                "kind": "error",
                "message": "Resource not found.",
            }
        assert stub.requests == []


def test_request_rejection_details_are_bounded():
    with StubGateway(gateway_responder("run_success.json")) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            payload = {"afk_run_id": RUN_ID}
            payload.update({"extra_{}".format(index): True for index in range(100)})
            payload["a" * 500] = True
            response = client.post("/v1/investigations", json=payload)

            query_params = {"q_{}".format(index): "x" for index in range(100)}
            query_params["b" * 500] = "x"
            query_response = client.post(
                "/v1/investigations",
                params=query_params,
                json={"afk_run_id": RUN_ID},
            )
        assert response.status_code == 422
        body = response.json()
        assert validate_document(body) == "error"
        assert body["error"]["code"] == "invalid_request"
        details = body["error"]["details"]
        assert 0 < len(details) <= 20
        assert all(len(item["field"]) <= 64 for item in details)
        assert any(len(item["field"]) == 64 for item in details)

        assert query_response.status_code == 422
        query_body = query_response.json()
        assert validate_document(query_body) == "error"
        assert query_body["error"]["code"] == "invalid_request"
        query_details = query_body["error"]["details"]
        assert 0 < len(query_details) <= 20
        assert all(len(item["field"]) <= 64 for item in query_details)
        assert any(len(item["field"]) == 64 for item in query_details)
        assert stub.requests == []


def test_successful_run_returns_source_linked_contract_evidence_and_binding():
    with StubGateway(gateway_responder("run_success.json")) as stub:
        with TestClient(make_app(stub.base_url + "/")) as client:
            response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})

        assert response.status_code == 200
        body = response.json()
        assert validation_errors(body) == []
        assert validate_document(body) == "response"
        assert TOKEN not in response.text
        assert "awx" not in response.text.lower()
        assert body["decision"] == {
            "category": "no_failure_detected",
            "recommended_action": "no_action",
            "advisory_only": True,
            "authorizes_action": False,
            "rule_id": "no_failure.clean",
            "basis_evidence_ids": ["ev-gw-execution-exec-1", "ev-gw-run"],
        }
        assert body["failure_stage"] == {
            "status": "established",
            "value": "none",
            "evidence_ids": ["ev-gw-execution-exec-1", "ev-gw-run"],
        }
        assert body["source_states"] == [
            {"source": "gateway", "status": "answered_with_match"}
        ]
        assert body["uncertainties"] == []

        evidence = {item["evidence_id"]: item for item in body["evidence"]}
        assert evidence["ev-gw-run"] == {
            "evidence_id": "ev-gw-run",
            "source": "gateway",
            "source_link": "{}/api/v1/afk/runs/{}".format(stub.base_url, RUN_ID),
            "identity": {"afk_run_id": RUN_ID, "execution_id": None},
            "observed_at": "2026-12-18T03:36:58Z",
            "fact_kind": "run_outcome",
            "fact_state": "established",
            "fact_value": "merged",
        }
        assert evidence["ev-gw-execution-exec-1"] == {
            "evidence_id": "ev-gw-execution-exec-1",
            "source": "gateway",
            "source_link": "{}/api/v1/afk/executions/runs/{}#execution-exec-1".format(
                stub.base_url, RUN_ID
            ),
            "identity": {"afk_run_id": RUN_ID, "execution_id": "exec-1"},
            "observed_at": "2026-12-18T03:36:59Z",
            "fact_kind": "execution_status",
            "fact_state": "established",
            "fact_value": "succeeded",
        }
        assert body["execution_bindings"] == [
            {
                "binding_id": "exec-1",
                "afk_run_id": RUN_ID,
                "execution_id": "exec-1",
                "job_id": "job-101",
                "session_id": None,
                "status": "established",
                "source": "gateway",
                "source_link": "{}/api/v1/afk/executions/runs/{}#binding-exec-1".format(
                    stub.base_url, RUN_ID
                ),
                "evidence_ids": ["ev-gw-execution-exec-1"],
                "stage": "develop_loop",
                "outcome": "succeeded",
                "job_template_id": 501,
                "external_session_id": None,
                "external_session_ids": [],
                "started_at": "2026-12-18T03:36:40Z",
                "finished_at": "2026-12-18T03:36:59Z",
                "failure_reason": None,
                "failure_summary": None,
            }
        ]
        assert len(stub.requests) == 2
        assert {request["method"] for request in stub.requests} == {"GET"}
        assert {request["path"] for request in stub.requests} == {
            "/api/v1/afk/runs/{}".format(RUN_ID),
            "/api/v1/afk/executions/runs/{}".format(RUN_ID),
        }
        for request in stub.requests:
            assert request["body"] == b""
            assert request["headers"].get("authorization") == "Bearer {}".format(TOKEN)


def test_failed_execution_decision_is_deterministic_across_repeats():
    with StubGateway(gateway_responder("run_failure_recovery.json")) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            first = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
            second = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        body = first.json()
        validate_document(body)
        assert body["decision"]["category"] == "failure_detected"
        assert body["decision"]["recommended_action"] == "inspect_failure"
        assert body["decision"]["basis_evidence_ids"] == ["ev-gw-execution-exec-1"]
        assert body["failure_stage"] == {
            "status": "established",
            "value": "execution",
            "evidence_ids": ["ev-gw-execution-exec-1"],
        }
        assert {b["job_id"] for b in body["execution_bindings"]} == {"job-101", "job-102"}
        assert [r["method"] for r in stub.requests] == ["GET", "GET", "GET", "GET"]
        assert {r["path"] for r in stub.requests} == {
            "/api/v1/afk/runs/{}".format(RUN_ID),
            "/api/v1/afk/executions/runs/{}".format(RUN_ID),
        }


def test_run_not_found_maps_to_answered_no_match_and_insufficient_evidence():
    with StubGateway(lambda r: (404, fixture("run_not_found.json"))) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
        assert response.status_code == 200
        body = response.json()
        validate_document(body)
        assert body["decision"]["category"] == "insufficient_evidence"
        assert body["decision"]["recommended_action"] == "collect_missing_evidence"
        assert body["decision"]["rule_id"] == "source.no_match"
        assert body["evidence"] == []
        assert body["execution_bindings"] == []
        assert body["uncertainties"] == []
        assert len(body["source_states"]) == 1
        assert body["source_states"][0]["source"] == "gateway"
        assert body["source_states"][0]["status"] == "answered_no_match"
        assert body["source_states"][0].get("detail")
        assert stub.requests[0]["method"] == "GET"


def test_empty_evidence_produces_explicit_unknown_not_invented_category():
    with StubGateway(gateway_responder("run_empty_evidence.json")) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
        assert response.status_code == 200
        body = response.json()
        validate_document(body)
        assert body["source_states"] == [
            {"source": "gateway", "status": "answered_with_match"}
        ]
        assert len(body["evidence"]) == 1
        run_evidence = body["evidence"][0]
        assert run_evidence["evidence_id"] == "ev-gw-run"
        assert run_evidence["fact_state"] == "not_established"
        assert run_evidence["fact_value"] is None
        assert run_evidence["observed_at"] == FIXED_NOW
        assert body["decision"] == {
            "category": "unknown",
            "recommended_action": "manual_review",
            "advisory_only": True,
            "authorizes_action": False,
            "rule_id": "evidence.unresolved",
            "basis_evidence_ids": ["ev-gw-run"],
        }
        assert body["failure_stage"] == {
            "status": "unknown",
            "value": None,
            "evidence_ids": [],
        }
        assert body["uncertainties"] == [
            {
                "topic": "evidence",
                "state": "missing",
                "evidence_ids": ["ev-gw-run"],
                "detail": "Gateway did not report an outcome_status for the AFK run.",
            }
        ]


def test_credential_rejection_is_contract_valid_and_never_leaks_secret(caplog):
    echoed = dict(fixture("credential_rejected.json"))
    echoed["echo"] = "Authorization: Bearer {}".format(TOKEN)
    with StubGateway(lambda r: (401, echoed)) as stub:
        with caplog.at_level(logging.DEBUG):
            with TestClient(make_app(stub.base_url)) as client:
                response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
        assert response.status_code == 200
        body = response.json()
        validate_document(body)
        assert body["decision"]["category"] == "insufficient_evidence"
        assert body["decision"]["rule_id"] == "source.unavailable"
        assert body["evidence"] == []
        assert body["source_states"] == [
            {
                "source": "gateway",
                "status": "failed",
                "detail": "Gateway rejected the configured credentials (HTTP 401).",
            }
        ]
        assert TOKEN not in response.text
        assert TOKEN not in caplog.text
        assert "Bearer {}".format(TOKEN) not in caplog.text
        assert stub.requests[0]["method"] == "GET"
        assert stub.requests[0]["headers"]["authorization"] == "Bearer {}".format(TOKEN)


def test_gateway_server_failure_is_contract_valid_and_redacted():
    with StubGateway(lambda r: (502, {"error": "bad gateway", "echo": TOKEN})) as stub:
        with TestClient(make_app(stub.base_url)) as client:
            response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
        assert response.status_code == 200
        body = response.json()
        validate_document(body)
        assert body["decision"]["category"] == "insufficient_evidence"
        assert body["decision"]["rule_id"] == "source.unavailable"
        assert body["source_states"] == [
            {"source": "gateway", "status": "failed", "detail": "Gateway returned HTTP 502."}
        ]
        assert body["evidence"] == []
        assert TOKEN not in response.text
        assert len(stub.requests) == 1
        assert stub.requests[0]["method"] == "GET"


def test_unexpected_client_exception_returns_safe_contract_response(caplog):
    class ExplodingClient:
        def fetch_run(self, afk_run_id: str):
            raise RuntimeError("boom {}".format(TOKEN))

    app = create_app(client=ExplodingClient())
    with caplog.at_level(logging.DEBUG):
        with TestClient(app) as client:
            response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
    assert response.status_code == 200
    body = response.json()
    validate_document(body)
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert body["source_states"] == [
        {
            "source": "gateway",
            "status": "failed",
            "detail": "Gateway lookup failed unexpectedly.",
        }
    ]
    assert TOKEN not in response.text
    assert TOKEN not in caplog.text


def test_create_app_loads_gateway_configuration_from_runtime_environment(monkeypatch):
    with StubGateway(gateway_responder("run_success.json")) as stub:
        monkeypatch.setenv("AFK_GATEWAY_BASE_URL", stub.base_url + "/")
        monkeypatch.setenv("AFK_GATEWAY_TOKEN", TOKEN)
        app = create_app(clock=lambda: FIXED_NOW)
        with TestClient(app) as client:
            response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
        assert response.status_code == 200
        body = response.json()
        validate_document(body)
        assert body["evidence"][0]["source_link"] == "{}/api/v1/afk/runs/{}".format(
            stub.base_url, RUN_ID
        )
        assert [request["method"] for request in stub.requests] == ["GET", "GET"]
        assert [request["path"] for request in stub.requests] == [
            "/api/v1/afk/runs/{}".format(RUN_ID),
            "/api/v1/afk/executions/runs/{}".format(RUN_ID),
        ]
        for request in stub.requests:
            assert request["headers"]["authorization"] == "Bearer {}".format(TOKEN)
        assert TOKEN not in response.text


def test_missing_gateway_configuration_fails_closed_without_request():
    with StubGateway(gateway_responder("run_success.json")) as stub:
        app = create_app(
            config=GatewayConfig(base_url="", token=None),
            clock=lambda: FIXED_NOW,
        )
        with TestClient(app) as client:
            response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
        assert response.status_code == 200
        body = response.json()
        validate_document(body)
        assert body["decision"]["category"] == "insufficient_evidence"
        assert body["decision"]["rule_id"] == "source.unavailable"
        assert body["source_states"] == [
            {
                "source": "gateway",
                "status": "failed",
                "detail": "Gateway base URL is not configured or invalid.",
            }
        ]
        assert body["evidence"] == []
        assert stub.requests == []
