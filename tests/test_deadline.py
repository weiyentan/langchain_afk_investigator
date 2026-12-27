from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from fastapi.testclient import TestClient

from afk_investigator.api import create_app
from afk_investigator.awx import AwxClient, AwxConfig
from afk_investigator.budget import (
    DEFAULT_DEADLINE_SECONDS,
    RequestBudget,
    deadline_seconds_from_env,
)
from afk_investigator.gateway import GatewayClient, GatewayConfig
from afk_investigator.service import InvestigationService
from afk_investigator.validate import validate_document, validation_errors

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GATEWAY_FIXTURES = FIXTURES / "gateway"
AWX_FIXTURES = FIXTURES / "awx"
RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
AWX_TOKEN = "test-awx-token-not-a-live-credential"


GATEWAY_BINDINGS = {
    "run_success.json": "bindings_success.json",
    "run_empty_evidence.json": "bindings_empty.json",
}


def fixture(directory: Path, name: str) -> Any:
    return json.loads((directory / name).read_text(encoding="utf-8"))


def gateway_responder(run_name: str = "run_success.json", delay: float = 0.0):
    run_payload = fixture(GATEWAY_FIXTURES, run_name)
    bindings_payload = fixture(GATEWAY_FIXTURES, GATEWAY_BINDINGS[run_name])

    def respond(record: Dict[str, Any]) -> Tuple[Any, ...]:
        if "/api/v1/afk/executions/runs/" in record["path"]:
            payload = bindings_payload
        else:
            payload = run_payload
        if delay:
            return 200, payload, delay
        return 200, payload

    return respond


class _StubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class StubSource:
    """Local fake HTTP source with optional per-response delay."""

    def __init__(
        self,
        responder: Callable[[Dict[str, Any]], Tuple[Any, ...]],
    ) -> None:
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
                response = outer.responder(record)
                status, payload = response[0], response[1]
                delay = response[2] if len(response) > 2 else 0.0
                if delay:
                    time.sleep(float(delay))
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
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_PATCH = _handle
            do_DELETE = _handle

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = _StubServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="deadline-stub-source", daemon=True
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


def make_app(gw: StubSource, awx: StubSource = None, **kwargs: Any):
    return create_app(
        config=GatewayConfig(base_url=gw.base_url, token=GATEWAY_TOKEN),
        awx_config=(
            AwxConfig(base_url=awx.base_url, token=AWX_TOKEN)
            if awx is not None
            else None
        ),
        clock=lambda: FIXED_NOW,
        **kwargs,
    )


def post_investigation(app: Any) -> Tuple[Any, float]:
    started = time.monotonic()
    with TestClient(app) as client:
        response = client.post("/v1/investigations", json={"afk_run_id": RUN_ID})
    return response, time.monotonic() - started


def assert_redacted(response: Any, caplog_text: str = "") -> None:
    assert GATEWAY_TOKEN not in response.text
    assert AWX_TOKEN not in response.text
    assert "Traceback" not in response.text
    assert "rejected token" not in response.text
    assert GATEWAY_TOKEN not in caplog_text
    assert AWX_TOKEN not in caplog_text


def test_request_budget_defaults_env_and_injected_monotonic_clock():
    assert DEFAULT_DEADLINE_SECONDS == 60.0
    assert deadline_seconds_from_env({}) == 60.0
    assert (
        deadline_seconds_from_env({"AFK_INVESTIGATION_DEADLINE_SECONDS": "12.5"})
        == 12.5
    )
    assert (
        deadline_seconds_from_env({"AFK_INVESTIGATION_DEADLINE_SECONDS": "0"}) == 60.0
    )
    assert (
        deadline_seconds_from_env({"AFK_INVESTIGATION_DEADLINE_SECONDS": "x"}) == 60.0
    )

    now = [100.0]
    budget = RequestBudget(10.0, clock=lambda: now[0])
    assert budget.remaining_seconds() == 10.0
    assert budget.expired() is False
    now[0] = 106.0
    assert budget.remaining_seconds() == 4.0
    assert budget.expired() is False
    assert budget.timeout_for(2.0) == 2.0
    assert budget.timeout_for(9.0) == 4.0
    now[0] = 110.0
    assert budget.remaining_seconds() == 0.0
    assert budget.expired() is True
    assert RequestBudget(-5.0).deadline_seconds == 60.0


def test_gateway_failure_reports_structured_failure_and_skips_awx(caplog):
    echoed = {
        "error": "bad gateway {}".format(GATEWAY_TOKEN),
        "trace": "Traceback: rejected token {}".format(GATEWAY_TOKEN),
    }
    with StubSource(lambda r: (502, echoed)) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"))
        ) as awx:
            with caplog.at_level(logging.DEBUG):
                response, _ = post_investigation(make_app(gw, awx))

    assert response.status_code == 200
    body = response.json()
    assert validation_errors(body) == []
    assert validate_document(body) == "response"
    assert body["source_states"] == [
        {"source": "gateway", "status": "failed", "detail": "Gateway returned HTTP 502."},
        {
            "source": "awx",
            "status": "failed",
            "detail": (
                "AWX lookup skipped because the Gateway "
                "lookup failed."
            ),
        },
    ]
    assert [item for item in body["evidence"] if item["source"] == "awx"] == []
    assert [item for item in body["evidence"] if item["source"] == "gateway"] == []
    assert awx.requests == []
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["recommended_action"] == "collect_missing_evidence"
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert body["decision"]["advisory_only"] is True
    assert body["decision"]["authorizes_action"] is False
    topics = {(item["topic"], item["state"]) for item in body["uncertainties"]}
    assert ("evidence", "not_established") in topics
    assert ("failure_stage", "unknown") in topics
    assert ("decision_category", "unknown") in topics
    assert_redacted(response, caplog.text)


def test_gateway_bindings_failure_preserves_run_evidence_and_fails_closed():
    run_payload = fixture(GATEWAY_FIXTURES, "run_success.json")

    def responder(record):
        if "/api/v1/afk/executions/runs/" in record["path"]:
            return 502, {"status": "error"}
        return 200, run_payload

    with StubSource(responder) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"))
        ) as awx:
            response, _ = post_investigation(make_app(gw, awx))

    assert response.status_code == 200
    body = response.json()
    assert validation_errors(body) == []
    assert validate_document(body) == "response"
    assert body["source_states"] == [
        {"source": "gateway", "status": "failed", "detail": "Gateway returned HTTP 502."},
        {
            "source": "awx",
            "status": "failed",
            "detail": (
                "AWX lookup skipped because the Gateway "
                "lookup failed."
            ),
        },
    ]
    gateway_evidence = [
        item for item in body["evidence"] if item["source"] == "gateway"
    ]
    assert [(item["evidence_id"], item["fact_kind"], item["fact_value"]) for item in gateway_evidence] == [
        ("ev-gw-run", "run_outcome", "merged")
    ]
    assert [item for item in body["evidence"] if item["source"] == "awx"] == []
    assert awx.requests == []
    assert body["execution_bindings"] == []
    uncertainties = {
        (item["topic"], item["state"], item.get("detail")) for item in body["uncertainties"]
    }
    assert (
        "execution_binding",
        "missing",
        "Gateway execution-binding lookup failed: Gateway returned HTTP 502.",
    ) in uncertainties
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["recommended_action"] == "collect_missing_evidence"
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert body["failure_stage"]["status"] == "unknown"
    assert_redacted(response)


def test_gateway_timeout_before_deadline_skips_awx_with_timed_out_state():
    with StubSource(
        gateway_responder("run_success.json", delay=2.0)
    ) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"))
        ) as awx:
            response, _ = post_investigation(
                create_app(
                    config=GatewayConfig(
                        base_url=gw.base_url,
                        token=GATEWAY_TOKEN,
                        timeout_seconds=0.1,
                    ),
                    awx_config=AwxConfig(base_url=awx.base_url, token=AWX_TOKEN),
                    clock=lambda: FIXED_NOW,
                    deadline_seconds=5.0,
                )
            )

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["source_states"] == [
        {
            "source": "gateway",
            "status": "timed_out",
            "detail": "Gateway request timed out.",
        },
        {
            "source": "awx",
            "status": "timed_out",
            "detail": (
                "AWX lookup skipped because the Gateway "
                "lookup timed out."
            ),
        },
    ]
    assert awx.requests == []
    assert body["evidence"] == []
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["rule_id"] == "source.unavailable"


def test_gateway_answered_no_match_still_maps_to_awx_answered_no_match():
    with StubSource(lambda r: (404, {"detail": "not found"})) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"))
        ) as awx:
            response, _ = post_investigation(make_app(gw, awx))

    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["source_states"] == [
        {
            "source": "gateway",
            "status": "answered_no_match",
            "detail": (
                "Gateway reported that the AFK run was not found (HTTP 404)."
            ),
        },
        {
            "source": "awx",
            "status": "answered_no_match",
            "detail": "AWX returned no job evidence matching the AFK run.",
        },
    ]
    assert awx.requests == []
    assert body["evidence"] == []
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["rule_id"] == "source.no_match"


def test_awx_failure_retains_gateway_evidence_and_reports_structured_failure(caplog):
    echoed = {
        "detail": "rejected token {} and {}".format(AWX_TOKEN, GATEWAY_TOKEN),
        "trace": "Traceback rejected token",
    }
    with StubSource(
        gateway_responder("run_success.json")
    ) as gw:
        with StubSource(lambda r: (401, echoed)) as awx:
            with caplog.at_level(logging.DEBUG):
                response, _ = post_investigation(make_app(gw, awx))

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
    gateway_evidence = [item for item in body["evidence"] if item["source"] == "gateway"]
    assert len(gateway_evidence) == 2
    assert [item for item in body["evidence"] if item["source"] == "awx"] == []
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert body["decision"]["authorizes_action"] is False
    assert ("evidence", "not_established") in {
        (item["topic"], item["state"]) for item in body["uncertainties"]
    }
    assert_redacted(response, caplog.text)


def test_gateway_delay_past_deadline_reports_both_sources_timed_out_within_budget(caplog):
    deadline = 0.35
    with StubSource(
        gateway_responder("run_success.json", delay=2.0)
    ) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"))
        ) as awx:
            with caplog.at_level(logging.DEBUG):
                response, elapsed = post_investigation(
                    make_app(gw, awx, deadline_seconds=deadline)
                )

    assert elapsed < deadline + 0.55, elapsed
    assert response.status_code == 200
    body = response.json()
    assert validate_document(body) == "response"
    assert body["source_states"][0] == {
        "source": "gateway",
        "status": "timed_out",
        "detail": "Gateway request timed out.",
    }
    assert body["source_states"][1] == {
        "source": "awx",
        "status": "timed_out",
        "detail": (
            "AWX lookup skipped because the Gateway "
            "lookup timed out."
        ),
    }
    assert body["evidence"] == []
    assert body["decision"]["category"] == "insufficient_evidence"
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert ("evidence", "not_established") in {
        (item["topic"], item["state"]) for item in body["uncertainties"]
    }
    assert_redacted(response, caplog.text)


def test_awx_delay_past_deadline_returns_gateway_evidence_within_budget(caplog):
    deadline = 0.35
    with StubSource(
        gateway_responder("run_success.json")
    ) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"), 2.0)
        ) as awx:
            with caplog.at_level(logging.DEBUG):
                response, elapsed = post_investigation(
                    make_app(gw, awx, deadline_seconds=deadline)
                )

    assert elapsed < deadline + 0.55, elapsed
    body = response.json()
    assert validate_document(body) == "response"
    assert body["source_states"] == [
        {"source": "gateway", "status": "answered_with_match"},
        {"source": "awx", "status": "timed_out", "detail": "AWX request timed out."},
    ]
    assert len([item for item in body["evidence"] if item["source"] == "gateway"]) == 2
    assert [item for item in body["evidence"] if item["source"] == "awx"] == []
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert body["decision"]["authorizes_action"] is False
    assert_redacted(response, caplog.text)


def test_both_sources_delayed_share_one_deadline_and_report_both_failures(caplog):
    deadline = 0.5
    with StubSource(
        gateway_responder("run_success.json", delay=3.0)
    ) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"), 3.0)
        ) as awx:
            with caplog.at_level(logging.DEBUG):
                response, elapsed = post_investigation(
                    make_app(gw, awx, deadline_seconds=deadline)
                )

    # A per-source sequential timer would need at least 2 * deadline.
    assert elapsed < deadline + 0.35, elapsed
    body = response.json()
    assert validate_document(body) == "response"
    assert body["evidence"] == []
    assert body["source_states"] == [
        {"source": "gateway", "status": "timed_out", "detail": "Gateway request timed out."},
        {
            "source": "awx",
            "status": "timed_out",
            "detail": (
                "AWX lookup skipped because the Gateway "
                "lookup timed out."
            ),
        },
    ]
    assert body["failure_stage"] == {
        "status": "unknown",
        "value": None,
        "evidence_ids": [],
    }
    assert body["decision"] == {
        "category": "insufficient_evidence",
        "recommended_action": "collect_missing_evidence",
        "advisory_only": True,
        "authorizes_action": False,
        "rule_id": "source.unavailable",
        "basis_evidence_ids": [],
    }
    topic_states = {(item["topic"], item["state"]) for item in body["uncertainties"]}
    assert ("evidence", "not_established") in topic_states
    assert ("failure_stage", "unknown") in topic_states
    assert ("decision_category", "unknown") in topic_states
    assert_redacted(response, caplog.text)


def test_both_failing_and_empty_responses_stay_contract_valid_and_distinct(caplog):
    with StubSource(
        lambda r: (500, {"error": "boom {}".format(GATEWAY_TOKEN), "trace": "Traceback"})
    ) as gw:
        with StubSource(
            lambda r: (503, {"detail": AWX_TOKEN, "trace": "Traceback"})
        ) as awx:
            with caplog.at_level(logging.DEBUG):
                failed_response, _ = post_investigation(make_app(gw, awx))
    failed = failed_response.json()
    assert validate_document(failed) == "response"
    assert failed["evidence"] == []
    assert [state["status"] for state in failed["source_states"]] == [
        "failed",
        "failed",
    ]
    assert awx.requests == []
    assert failed["decision"]["category"] == "insufficient_evidence"
    assert failed["decision"]["recommended_action"] == "collect_missing_evidence"
    assert failed["decision"]["rule_id"] == "source.unavailable"
    assert failed["decision"]["category"] != "failure_detected"
    assert failed["decision"]["authorizes_action"] is False
    assert failed["failure_stage"] == {
        "status": "unknown",
        "value": None,
        "evidence_ids": [],
    }
    assert_redacted(failed_response, caplog.text)

    with StubSource(gateway_responder("run_empty_evidence.json")) as gw:
        with StubSource(lambda r: (200, fixture(AWX_FIXTURES, "jobs_empty.json"))) as awx:
            empty_response, _ = post_investigation(make_app(gw, awx))
    empty = empty_response.json()
    assert validate_document(empty) == "response"
    assert [state["status"] for state in empty["source_states"]] == [
        "answered_with_match",
        "answered_no_match",
    ]
    assert awx.requests == []
    assert len(empty["evidence"]) == 1
    assert empty["evidence"][0]["fact_state"] == "not_established"
    assert empty["evidence"][0]["fact_value"] is None
    assert empty["decision"]["category"] == "unknown"
    assert empty["decision"]["category"] != "failure_detected"
    assert empty["failure_stage"]["status"] == "unknown"
    assert empty["uncertainties"]
    assert_redacted(empty_response, caplog.text)


def test_credential_rejection_is_structured_and_redacted_while_other_source_succeeds(
    caplog,
):
    echoed = {
        "detail": "rejected token {}".format(GATEWAY_TOKEN),
        "trace": "Traceback Authorization: Bearer {}".format(GATEWAY_TOKEN),
    }
    with StubSource(lambda r: (401, echoed)) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"))
        ) as awx:
            with caplog.at_level(logging.DEBUG):
                response, _ = post_investigation(make_app(gw, awx))

    body = response.json()
    assert validate_document(body) == "response"
    assert body["source_states"][0] == {
        "source": "gateway",
        "status": "failed",
        "detail": "Gateway rejected the configured credentials (HTTP 401).",
    }
    assert body["source_states"][1] == {
        "source": "awx",
        "status": "failed",
        "detail": (
            "AWX lookup skipped because the Gateway "
            "lookup failed."
        ),
    }
    assert awx.requests == []
    assert body["evidence"] == []
    assert body["decision"]["rule_id"] == "source.unavailable"
    assert_redacted(response, caplog.text)


def test_create_app_reads_deadline_from_runtime_environment(monkeypatch):
    monkeypatch.setenv("AFK_INVESTIGATION_DEADLINE_SECONDS", "0.4")
    with StubSource(gateway_responder("run_success.json")) as gw:
        app = create_app(
            config=GatewayConfig(base_url=gw.base_url, token=GATEWAY_TOKEN),
            clock=lambda: FIXED_NOW,
        )
    assert app.state.deadline_seconds == 0.4


def test_service_exposes_remaining_shared_budget_for_later_optional_step():
    with StubSource(
        gateway_responder("run_success.json")
    ) as gw:
        with StubSource(
            lambda r: (200, fixture(AWX_FIXTURES, "jobs_success.json"))
        ) as awx:
            service = InvestigationService(
                GatewayClient(
                    GatewayConfig(base_url=gw.base_url, token=GATEWAY_TOKEN),
                    now=lambda: FIXED_NOW,
                ),
                AwxClient(
                    AwxConfig(base_url=awx.base_url, token=AWX_TOKEN),
                    now=lambda: FIXED_NOW,
                ),
                deadline_seconds=2.5,
            )

            async def scenario() -> float:
                budget = service.create_budget()
                context = await service.investigate_with_context(
                    {"afk_run_id": RUN_ID}, budget=budget
                )
                assert context.budget is budget
                assert validate_document(context.response) == "response"
                assert context.response["decision"]["category"] == "no_failure_detected"
                remaining = context.remaining_seconds()
                assert 0.0 < remaining <= budget.deadline_seconds
                assert 0.0 < context.remaining_budget_seconds <= budget.deadline_seconds
                # A later step using only the remaining budget cannot extend the total.
                await asyncio.wait_for(asyncio.sleep(0.05), timeout=remaining)
                assert budget.elapsed_seconds() <= budget.deadline_seconds
                return budget.elapsed_seconds()

            elapsed = asyncio.run(scenario())
            assert elapsed <= 2.5
