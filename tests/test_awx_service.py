from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from fastapi.testclient import TestClient

from afk_investigator.api import create_app
from afk_investigator.awx import AwxConfig
from afk_investigator.gateway import GatewayConfig
from afk_investigator.validate import validate_document

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GATEWAY_FIXTURES = FIXTURES / "gateway"
AWX_FIXTURES = FIXTURES / "awx"
RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"


GATEWAY_BINDINGS = {
    "run_success.json": "bindings_success.json",
    "run_failure_recovery.json": "bindings_failure_recovery.json",
    "run_multi_execution_sessions.json": "bindings_multi_execution_sessions.json",
    "run_empty_evidence.json": "bindings_empty.json",
}


def fixture(directory: Path, name: str) -> Any:
    return json.loads((directory / name).read_text(encoding="utf-8"))


def gateway_responder(run_name: str):
    run_payload = fixture(GATEWAY_FIXTURES, run_name)
    bindings_payload = fixture(GATEWAY_FIXTURES, GATEWAY_BINDINGS[run_name])

    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        if "/api/v1/afk/executions/runs/" in record["path"]:
            return 200, bindings_payload
        if "/api/v1/afk/runs/" in record["path"]:
            return 200, run_payload
        return 404, {"status": "error", "error": {"code": "NOT_FOUND", "message": "Not Found"}}

    return respond


class StubSource:
    """Local fake HTTP source for offline Gateway or AWX tests."""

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
                    else payload.encode("utf-8")
                    if isinstance(payload, str)
                    else payload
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
            target=self._server.serve_forever, name="stub-source", daemon=True
        )

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:{}".format(self._server.server_address[1])

    def __enter__(self) -> "StubSource":
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def make_app(gateway: StubSource, awx: StubSource):
    return create_app(
        config=GatewayConfig(base_url=gateway.base_url, token=GATEWAY_TOKEN),
        awx_config=AwxConfig(base_url=awx.base_url, token=AWX_TOKEN),
        clock=lambda: FIXED_NOW,
    )


def post_investigation(app, payload: Dict[str, Any] = None):
    with TestClient(app) as client:
        return client.post(
            "/v1/investigations", json=payload or {"afk_run_id": RUN_ID}
        )


def test_combined_clean_investigation_includes_gateway_and_awx_evidence():
    with StubSource(gateway_responder("run_success.json")) as gw:
        with StubSource(lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"))) as awx:
            response = post_investigation(make_app(gw, awx))

        assert response.status_code == 200
        body = response.json()
        assert validate_document(body) == "response"
        assert body["explanation"]["status"] == "unknown"
        assert body["explanation"]["failure"]["code"] == "not_configured"
        assert body["decision"] == {
            "category": "no_failure_detected",
            "recommended_action": "no_action",
            "advisory_only": True,
            "authorizes_action": False,
            "rule_id": "no_failure.clean",
            "basis_evidence_ids": [
                "ev-awx-job-job-101",
                "ev-gw-execution-exec-1",
                "ev-gw-run",
            ],
        }
        assert body["failure_stage"] == {
            "status": "established",
            "value": "none",
            "evidence_ids": [
                "ev-awx-job-job-101",
                "ev-gw-execution-exec-1",
                "ev-gw-run",
            ],
        }
        assert body["source_states"] == [
            {"source": "gateway", "status": "answered_with_match"},
            {"source": "awx", "status": "answered_with_match"},
        ]
        assert body["uncertainties"] == []
        evidence = {item["evidence_id"]: item for item in body["evidence"]}
        assert evidence["ev-awx-job-job-101"] == {
            "evidence_id": "ev-awx-job-job-101",
            "source": "awx",
            "source_link": awx.base_url + "/api/v2/jobs/job-101/",
            "identity": {"afk_run_id": RUN_ID, "execution_id": "exec-1"},
            "observed_at": "2026-12-18T03:36:59Z",
            "fact_kind": "execution_status",
            "fact_state": "established",
            "fact_value": "succeeded",
        }
        bindings = {item["binding_id"]: item for item in body["execution_bindings"]}
        assert bindings["exec-1"]["job_id"] == "job-101"
        assert bindings["exec-1"]["source"] == "gateway"
        assert bindings["awx-binding-job-101"] == {
            "binding_id": "awx-binding-job-101",
            "afk_run_id": RUN_ID,
            "execution_id": "exec-1",
            "job_id": "job-101",
            "session_id": None,
            "status": "established",
            "source": "awx",
            "source_link": awx.base_url + "/api/v2/jobs/job-101/",
            "evidence_ids": ["ev-awx-job-job-101"],
        }
        assert GATEWAY_TOKEN not in response.text
        assert AWX_TOKEN not in response.text

        assert len(gw.requests) == 2
        assert {request["method"] for request in gw.requests} == {"GET"}
        assert {request["path"] for request in gw.requests} == {
            "/api/v1/afk/runs/{}".format(RUN_ID),
            "/api/v1/afk/executions/runs/{}".format(RUN_ID),
        }
        for request in gw.requests:
            assert request["body"] == b""
            assert request["headers"]["authorization"] == "Bearer {}".format(
                GATEWAY_TOKEN
            )
        assert len(awx.requests) == 1
        assert awx.requests[0]["method"] == "GET"
        assert awx.requests[0]["path"] == (
            "/api/v2/jobs/?afk_run_id={}".format(RUN_ID)
        )
        assert awx.requests[0]["body"] == b""
        assert awx.requests[0]["headers"]["authorization"] == "Bearer {}".format(
            AWX_TOKEN
        )


def test_multiple_executions_keep_failed_execution_even_after_recovery():
    with StubSource(
        gateway_responder("run_multi_execution_sessions.json")
    ) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_multi_execution_sessions.json"))
        ) as awx:
            app = make_app(gw, awx)
            first = post_investigation(app)
            second = post_investigation(app)

        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        body = first.json()
        assert validate_document(body) == "response"
        assert body["decision"]["category"] == "failure_detected"
        assert body["decision"]["recommended_action"] == "inspect_failure"
        assert body["decision"]["rule_id"] == "failure.detected"
        assert body["decision"]["basis_evidence_ids"] == [
            "ev-awx-job-job-101",
            "ev-gw-execution-exec-1",
        ]
        assert body["failure_stage"] == {
            "status": "established",
            "value": "execution",
            "evidence_ids": [
                "ev-awx-job-job-101",
                "ev-gw-execution-exec-1",
            ],
        }
        assert body["source_states"] == [
            {"source": "gateway", "status": "answered_with_match"},
            {"source": "awx", "status": "answered_with_match"},
        ]
        evidence = {item["evidence_id"]: item for item in body["evidence"]}
        assert evidence["ev-awx-job-job-101"]["fact_value"] == "failed"
        assert evidence["ev-awx-job-job-101"]["identity"]["execution_id"] == "exec-1"
        assert evidence["ev-awx-job-job-101"]["observed_at"] == "2026-12-18T03:38:30Z"
        assert evidence["ev-awx-job-job-101"]["source_link"] == (
            awx.base_url + "/api/v2/jobs/job-101/"
        )
        assert evidence["ev-awx-job-job-102"]["fact_value"] == "succeeded"
        assert evidence["ev-awx-job-job-102"]["identity"]["execution_id"] == "exec-2"
        assert evidence["ev-awx-job-job-102"]["observed_at"] == "2026-12-18T03:39:45Z"
        bindings = {item["binding_id"]: item for item in body["execution_bindings"]}
        assert bindings["awx-binding-job-101"]["job_id"] == "job-101"
        assert bindings["awx-binding-job-101"]["session_id"] == "session-101"
        assert bindings["awx-binding-job-102"]["job_id"] == "job-102"
        assert bindings["awx-binding-job-102"]["session_id"] == "session-102"
        assert {r["method"] for r in gw.requests} == {"GET"}
        assert {r["method"] for r in awx.requests} == {"GET"}
        assert {r["path"] for r in awx.requests} == {
            "/api/v2/jobs/?afk_run_id={}".format(RUN_ID)
        }


def test_no_awx_match_keeps_gateway_evidence_and_is_not_clean_success():
    empty_body = fixture(AWX_FIXTURES, "jobs_empty.json")
    for awx_response in (
        (200, empty_body),
        (404, {"detail": "not found"}),
        (200, fixture(AWX_FIXTURES, "jobs_foreign_run.json")),
    ):
        with StubSource(
            gateway_responder("run_success.json")
        ) as gw:
            with StubSource(lambda r, response=awx_response: response) as awx:
                response = post_investigation(make_app(gw, awx))

            assert response.status_code == 200
            body = response.json()
            assert validate_document(body) == "response"
            assert body["decision"]["category"] == "insufficient_evidence"
            assert body["decision"]["recommended_action"] == "collect_missing_evidence"
            assert body["decision"]["rule_id"] == "source.no_match"
            assert body["failure_stage"] == {
                "status": "unknown",
                "value": None,
                "evidence_ids": [],
            }
            assert body["source_states"][0] == {
                "source": "gateway",
                "status": "answered_with_match",
            }
            assert body["source_states"][1]["source"] == "awx"
            assert body["source_states"][1]["status"] == "answered_no_match"
            gateway_evidence = [
                item for item in body["evidence"] if item["source"] == "gateway"
            ]
            assert len(gateway_evidence) == 2
            assert [item for item in body["evidence"] if item["source"] == "awx"] == []
            assert body["explanation"]["status"] == "unknown"
            assert body["explanation"]["failure"]["code"] == "not_configured"


def test_no_awx_match_does_not_hide_known_failure_recovery():
    with StubSource(
        gateway_responder("run_failure_recovery.json")
    ) as gw:
        with StubSource(lambda r: (200, fixture(AWX_FIXTURES, "jobs_empty.json"))) as awx:
            response = post_investigation(make_app(gw, awx))
        body = response.json()
        assert validate_document(body) == "response"
        assert body["decision"]["category"] == "failure_detected"
        assert body["decision"]["recommended_action"] == "inspect_failure"
        assert body["decision"]["rule_id"] == "failure.detected"
        assert body["failure_stage"]["value"] == "execution"
        assert body["source_states"][1]["status"] == "answered_no_match"


def test_conflicting_awx_binding_fails_closed_to_manual_review():
    with StubSource(gateway_responder("run_success.json")) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_conflicting_binding.json"))
        ) as awx:
            response = post_investigation(make_app(gw, awx))
        body = response.json()
        assert validate_document(body) == "response"
        assert body["decision"]["category"] == "conflicting_evidence"
        assert body["decision"]["recommended_action"] == "manual_review"
        assert body["decision"]["rule_id"] == "conflict.fail_closed"
        assert body["failure_stage"] == {
            "status": "unknown",
            "value": None,
            "evidence_ids": [],
        }
        assert body["source_states"] == [
            {"source": "gateway", "status": "answered_with_match"},
            {"source": "awx", "status": "answered_with_match"},
        ]
        bindings = {item["binding_id"]: item for item in body["execution_bindings"]}
        assert bindings["exec-1"]["job_id"] == "job-101"
        assert bindings["awx-binding-job-202"]["job_id"] == "job-202"
        assert set(body["decision"]["basis_evidence_ids"]) == {
            "ev-awx-job-job-202",
            "ev-gw-execution-exec-1",
        }


def test_missing_and_ambiguous_awx_bindings_are_not_guessed():
    with StubSource(gateway_responder("run_success.json")) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_ambiguous_binding.json"))
        ) as awx:
            ambiguous_response = post_investigation(make_app(gw, awx))
        ambiguous = ambiguous_response.json()
        assert validate_document(ambiguous) == "response"
        assert ambiguous["decision"]["category"] == "conflicting_evidence"
        assert ambiguous["decision"]["recommended_action"] == "manual_review"
        assert ambiguous["decision"]["rule_id"] == "conflict.fail_closed"
        assert ambiguous["source_states"] == [
            {"source": "gateway", "status": "answered_with_match"},
            {"source": "awx", "status": "answered_with_match"},
        ]
        assert [item for item in ambiguous["evidence"] if item["source"] == "awx"] == []
        assert [item for item in ambiguous["execution_bindings"] if item["source"] == "awx"] == []
        assert ambiguous["uncertainties"] == [
            {
                "topic": "execution_binding",
                "state": "ambiguous",
                "evidence_ids": [],
                "detail": "AWX job job-301 did not identify an execution; binding was not established.",
            }
        ]

    with StubSource(gateway_responder("run_success.json")) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_missing_binding.json"))
        ) as awx:
            missing_response = post_investigation(make_app(gw, awx))
        missing = missing_response.json()
        assert validate_document(missing) == "response"
        assert missing["decision"]["category"] == "unknown"
        assert missing["decision"]["recommended_action"] == "manual_review"
        assert missing["decision"]["rule_id"] == "evidence.unresolved"
        assert missing["decision"]["category"] != "no_failure_detected"
        assert missing["source_states"][1]["status"] == "answered_no_match"
        assert [item for item in missing["evidence"] if item["source"] == "awx"] == []
        assert missing["uncertainties"] == [
            {
                "topic": "execution_binding",
                "state": "missing",
                "evidence_ids": [],
                "detail": "AWX job job-302 did not declare the requested AFK run; binding was not established.",
            }
        ]


def test_awx_credential_rejection_and_failures_are_redacted(caplog):
    echoed = {"detail": "rejected token {} and {}".format(AWX_TOKEN, GATEWAY_TOKEN)}
    with StubSource(gateway_responder("run_success.json")) as gw:
        with StubSource(lambda r: (401, echoed)) as awx:
            with caplog.at_level(logging.DEBUG):
                response = post_investigation(make_app(gw, awx))
        assert response.status_code == 200
        body = response.json()
        assert validate_document(body) == "response"
        assert body["source_states"] == [
            {"source": "gateway", "status": "answered_with_match"},
            {
                "source": "awx",
                "status": "failed",
                "detail": "AWX rejected the configured credentials (HTTP 401).",
            },
        ]
        assert body["decision"]["category"] == "insufficient_evidence"
        assert body["decision"]["recommended_action"] == "collect_missing_evidence"
        assert body["decision"]["rule_id"] == "source.unavailable"
        assert len([item for item in body["evidence"] if item["source"] == "gateway"]) == 2
        assert [item for item in body["evidence"] if item["source"] == "awx"] == []
        assert AWX_TOKEN not in response.text
        assert GATEWAY_TOKEN not in response.text
        assert AWX_TOKEN not in caplog.text
        assert GATEWAY_TOKEN not in caplog.text
        assert "rejected token" not in response.text
        assert "rejected token" not in caplog.text
        assert "Traceback" not in response.text
        assert awx.requests[0]["method"] == "GET"
        assert awx.requests[0]["headers"]["authorization"] == "Bearer {}".format(
            AWX_TOKEN
        )

    for awx_response, expected_detail in (
        ((403, {"detail": AWX_TOKEN}), "AWX refused the request (HTTP 403)."),
        ((502, {"detail": AWX_TOKEN}), "AWX returned HTTP 502."),
        (
            (200, fixture(AWX_FIXTURES, "jobs_invalid_shape.json")),
            "AWX returned an unexpected response shape.",
        ),
    ):
        with StubSource(
            gateway_responder("run_success.json")
        ) as gw:
            with StubSource(lambda r, response=awx_response: response) as awx:
                response = post_investigation(make_app(gw, awx))
            body = response.json()
            assert validate_document(body) == "response"
            assert body["source_states"][1] == {
                "source": "awx",
                "status": "failed",
                "detail": expected_detail,
            }
            assert body["decision"]["rule_id"] == "source.unavailable"
            assert AWX_TOKEN not in response.text
            assert "Traceback" not in response.text


def test_awx_client_exception_is_safe_contract_response(caplog):
    class ExplodingAwxClient:
        def fetch_run(self, afk_run_id: str):
            raise RuntimeError("boom {}".format(AWX_TOKEN))

    with StubSource(gateway_responder("run_success.json")) as gw:
        app = create_app(
            config=GatewayConfig(base_url=gw.base_url, token=GATEWAY_TOKEN),
            awx_client=ExplodingAwxClient(),
            clock=lambda: FIXED_NOW,
        )
        with caplog.at_level(logging.DEBUG):
            response = post_investigation(app)
    body = response.json()
    assert validate_document(body) == "response"
    assert body["source_states"][1] == {
        "source": "awx",
        "status": "failed",
        "detail": "AWX lookup failed unexpectedly.",
    }
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert AWX_TOKEN not in response.text
    assert AWX_TOKEN not in caplog.text
    assert "boom" not in response.text
    assert "boom" not in caplog.text


def test_create_app_loads_awx_runtime_environment(monkeypatch):
    with StubSource(gateway_responder("run_success.json")) as gw:
        with StubSource(lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"))) as awx:
            monkeypatch.setenv("AFK_GATEWAY_BASE_URL", gw.base_url + "/")
            monkeypatch.setenv("AFK_GATEWAY_TOKEN", GATEWAY_TOKEN)
            monkeypatch.setenv("AFK_AWX_BASE_URL", awx.base_url + "/")
            monkeypatch.setenv("AFK_AWX_TOKEN", AWX_TOKEN)
            app = create_app(clock=lambda: FIXED_NOW)
            response = post_investigation(app)
            assert response.status_code == 200
            body = response.json()
            assert validate_document(body) == "response"
            assert body["decision"]["category"] == "no_failure_detected"
            assert len(awx.requests) == 1
            assert awx.requests[0]["method"] == "GET"
            assert awx.requests[0]["path"] == (
                "/api/v2/jobs/?afk_run_id={}".format(RUN_ID)
            )
            assert awx.requests[0]["headers"]["authorization"] == "Bearer {}".format(
                AWX_TOKEN
            )
            assert AWX_TOKEN not in response.text
            assert GATEWAY_TOKEN not in response.text


def test_absent_awx_config_omits_awx_source_and_partial_config_fails_closed(monkeypatch):
    monkeypatch.delenv("AFK_AWX_BASE_URL", raising=False)
    monkeypatch.delenv("AFK_AWX_TOKEN", raising=False)
    with StubSource(gateway_responder("run_success.json")) as gw:
        app = create_app(
            config=GatewayConfig(base_url=gw.base_url, token=GATEWAY_TOKEN),
            clock=lambda: FIXED_NOW,
        )
        response = post_investigation(app)
        body = response.json()
        assert validate_document(body) == "response"
        assert body["source_states"] == [
            {"source": "gateway", "status": "answered_with_match"}
        ]
        assert "awx" not in response.text.lower()

    with StubSource(gateway_responder("run_success.json")) as gw:
        app = create_app(
            config=GatewayConfig(base_url=gw.base_url, token=GATEWAY_TOKEN),
            awx_config=AwxConfig(base_url="http://127.0.0.1:9", token=None),
            clock=lambda: FIXED_NOW,
        )
        response = post_investigation(app)
        body = response.json()
        assert validate_document(body) == "response"
        assert body["source_states"][1] == {
            "source": "awx",
            "status": "failed",
            "detail": "AWX credentials are not configured.",
        }
        assert body["decision"]["rule_id"] == "source.unavailable"


def test_paginated_awx_later_page_failure_is_detected_not_healthy():
    page_one = {
        "count": 2,
        "next": "/api/v2/jobs/?afk_run_id={}&page=2".format(RUN_ID),
        "results": [
            {
                "id": "job-101",
                "status": "successful",
                "afk_run_id": RUN_ID,
                "execution_id": "exec-1",
                "session_id": None,
                "started": "2026-12-18T03:36:40Z",
                "finished": "2026-12-18T03:36:59Z",
            }
        ],
    }
    page_two = {
        "count": 2,
        "next": None,
        "results": [
            {
                "id": "job-202",
                "status": "failed",
                "afk_run_id": RUN_ID,
                "execution_id": "exec-2",
                "session_id": None,
                "started": "2026-12-18T03:39:00Z",
                "finished": "2026-12-18T03:39:45Z",
            }
        ],
    }

    def awx_responder(record: Dict[str, Any]):
        if "page=2" in record["path"]:
            return (200, page_two)
        return (200, page_one)

    with StubSource(
        gateway_responder("run_success.json")
    ) as gw:
        with StubSource(awx_responder) as awx:
            response = post_investigation(make_app(gw, awx))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["source_states"] == [
        {"source": "gateway", "status": "answered_with_match"},
        {"source": "awx", "status": "answered_with_match"},
    ]
    assert body["decision"]["category"] == "failure_detected"
    assert body["decision"]["recommended_action"] == "inspect_failure"
    assert body["decision"]["rule_id"] == "failure.detected"
    evidence = {item["evidence_id"]: item for item in body["evidence"]}
    assert evidence["ev-awx-job-job-101"]["fact_value"] == "succeeded"
    assert evidence["ev-awx-job-job-202"]["fact_value"] == "failed"
    assert len(awx.requests) == 2
    assert [request["path"] for request in awx.requests] == [
        "/api/v2/jobs/?afk_run_id={}".format(RUN_ID),
        "/api/v2/jobs/?afk_run_id={}&page=2".format(RUN_ID),
    ]
    assert all(request["method"] == "GET" for request in awx.requests)
    assert all(
        request["headers"]["authorization"] == "Bearer {}".format(AWX_TOKEN)
        for request in awx.requests
    )
    assert AWX_TOKEN not in response.text
    assert GATEWAY_TOKEN not in response.text
