from __future__ import annotations

import logging
import threading
import time
from typing import Any, List

from fastapi.testclient import TestClient

from afk_investigator.admission import AdmissionConfig
from afk_investigator.api import create_app
from afk_investigator.validate import validate_document

API_SECRET = "test-api-admission-token-not-a-live-credential"
RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"


class RecordingGateway:
    def __init__(self, *, fail: bool = True) -> None:
        self.calls = 0
        self._fail = fail

    def fetch_run(self, afk_run_id: str, *, budget: Any = None) -> Any:
        self.calls += 1
        if self._fail:
            raise RuntimeError("gateway boom")
        raise AssertionError("RecordingGateway must not be called")


class BlockingGateway:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def fetch_run(self, afk_run_id: str, *, budget: Any = None) -> Any:
        self.calls += 1
        self.started.set()
        if not self.release.wait(timeout=5):
            raise RuntimeError("test gateway was not released")
        raise RuntimeError("gateway boom")


def auth_headers(token: str = API_SECRET) -> dict:
    return {"Authorization": "Bearer {}".format(token)}


def test_unauthorized_request_is_rejected_before_sources_and_never_leaks_credentials(
    caplog,
):
    gateway = RecordingGateway()
    awx = RecordingGateway()
    app = create_app(
        client=gateway,
        awx_client=awx,
        admission_config=AdmissionConfig(auth_token=API_SECRET),
        clock=lambda: FIXED_NOW,
    )
    supplied = "supplied-wrong-token-not-a-live-credential"
    with caplog.at_level(logging.DEBUG):
        with TestClient(app) as client:
            responses = [
                client.post("/v1/investigations", json={"afk_run_id": RUN_ID}),
                client.post(
                    "/v1/investigations",
                    json={"afk_run_id": RUN_ID},
                    headers=auth_headers(supplied),
                ),
                client.post(
                    "/v1/investigations",
                    json={"afk_run_id": RUN_ID},
                    headers={"Authorization": "Basic {}".format(API_SECRET)},
                ),
                client.post(
                    "/v1/investigations",
                    json={"afk_run_id": RUN_ID},
                    headers={"Authorization": "Bearer "},
                ),
                client.post(
                    "/v1/investigations",
                    content=b"{not json",
                    headers={
                        "content-type": "application/json",
                        "Authorization": "Bearer {}".format(supplied),
                    },
                ),
                client.post(
                    "/v1/investigations",
                    content=b"x" * (65 * 1024),
                    headers={
                        "content-type": "application/json",
                        "Authorization": "Bearer {}".format(supplied),
                    },
                ),
            ]

    for response in responses:
        assert response.status_code == 401
        assert response.headers.get("www-authenticate") == "Bearer"
        assert len(response.content) <= 512
        body = response.json()
        assert validate_document(body) == "error"
        assert body["error"]["code"] == "invalid_request"
        assert body["error"]["kind"] == "rejection"
        assert body["error"]["message"] == "Authentication required."
        assert API_SECRET not in response.text
        assert supplied not in response.text
    assert API_SECRET not in caplog.text
    assert supplied not in caplog.text
    assert gateway.calls == 0
    assert awx.calls == 0


def test_valid_bearer_token_reaches_sources_without_echoing_credentials():
    gateway = RecordingGateway()
    app = create_app(
        client=gateway,
        admission_config=AdmissionConfig(auth_token=API_SECRET),
        clock=lambda: FIXED_NOW,
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/investigations",
            json={"afk_run_id": RUN_ID},
            headers=auth_headers(),
        )
    assert response.status_code == 200
    assert gateway.calls == 1
    assert API_SECRET not in response.text
    assert "Bearer" not in response.text


def test_healthz_stays_open_when_authentication_is_configured():
    app = create_app(
        client=RecordingGateway(),
        admission_config=AdmissionConfig(
            auth_token=API_SECRET,
            rate_limit_requests=1,
            rate_limit_window_seconds=60.0,
            max_concurrent_requests=1,
        ),
        clock=lambda: FIXED_NOW,
        monotonic_clock=lambda: 100.0,
    )
    with TestClient(app) as client:
        for _ in range(5):
            health = client.get("/healthz")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}
        unauthorized = client.post(
            "/v1/investigations", json={"afk_run_id": RUN_ID}
        )
        assert unauthorized.status_code == 401
        assert client.get("/healthz").json() == {"status": "ok"}


def test_admission_config_from_env_defaults_and_hides_token_in_repr():
    defaults = AdmissionConfig.from_env({})
    assert defaults.auth_token is None
    assert defaults.rate_limit_requests == 60
    assert defaults.rate_limit_window_seconds == 60.0
    assert defaults.max_concurrent_requests == 4
    assert defaults.queue_timeout_seconds == 0.0

    configured = AdmissionConfig.from_env(
        {
            "AFK_API_AUTH_TOKEN": API_SECRET,
            "AFK_API_RATE_LIMIT_REQUESTS": "7",
            "AFK_API_RATE_LIMIT_WINDOW_SECONDS": "15",
            "AFK_API_MAX_CONCURRENT_REQUESTS": "2",
            "AFK_API_QUEUE_TIMEOUT_SECONDS": "0.25",
        }
    )
    assert configured.auth_token == API_SECRET
    assert configured.rate_limit_requests == 7
    assert configured.rate_limit_window_seconds == 15.0
    assert configured.max_concurrent_requests == 2
    assert configured.queue_timeout_seconds == 0.25
    assert API_SECRET not in repr(configured)


def test_create_app_reads_admission_configuration_from_environment(monkeypatch):
    monkeypatch.setenv("AFK_API_AUTH_TOKEN", API_SECRET)
    monkeypatch.setenv("AFK_API_RATE_LIMIT_REQUESTS", "1")
    monkeypatch.setenv("AFK_API_RATE_LIMIT_WINDOW_SECONDS", "30")
    monkeypatch.setenv("AFK_API_MAX_CONCURRENT_REQUESTS", "1")
    monkeypatch.setenv("AFK_API_QUEUE_TIMEOUT_SECONDS", "0")

    gateway = RecordingGateway()
    app = create_app(
        client=gateway,
        clock=lambda: FIXED_NOW,
        monotonic_clock=lambda: 100.0,
    )
    with TestClient(app) as client:
        unauthorized = client.post(
            "/v1/investigations", json={"afk_run_id": RUN_ID}
        )
        authorized = client.post(
            "/v1/investigations",
            json={"afk_run_id": RUN_ID},
            headers=auth_headers(),
        )
        rate_limited = client.post(
            "/v1/investigations",
            json={"afk_run_id": RUN_ID},
            headers=auth_headers(),
        )

    assert unauthorized.status_code == 401
    assert authorized.status_code == 200
    assert rate_limited.status_code == 429
    assert rate_limited.headers.get("retry-after") == "30"
    assert gateway.calls == 1
    assert API_SECRET not in authorized.text
    assert API_SECRET not in rate_limited.text


def test_rate_limit_returns_bounded_429_with_retry_after_and_recovers():
    now = {"value": 100.0}
    gateway = RecordingGateway()
    app = create_app(
        client=gateway,
        admission_config=AdmissionConfig(
            auth_token=API_SECRET,
            rate_limit_requests=2,
            rate_limit_window_seconds=10.0,
        ),
        clock=lambda: FIXED_NOW,
        monotonic_clock=lambda: now["value"],
    )
    with TestClient(app) as client:
        unauthorized = client.post(
            "/v1/investigations", json={"afk_run_id": RUN_ID}
        )
        first = client.post(
            "/v1/investigations",
            json={"afk_run_id": RUN_ID},
            headers=auth_headers(),
        )
        second = client.post(
            "/v1/investigations",
            json={"afk_run_id": RUN_ID},
            headers=auth_headers(),
        )
        limited = client.post(
            "/v1/investigations",
            json={"afk_run_id": RUN_ID},
            headers=auth_headers(),
        )
        now["value"] += 10.0
        after_window = client.post(
            "/v1/investigations",
            json={"afk_run_id": RUN_ID},
            headers=auth_headers(),
        )

    assert unauthorized.status_code == 401
    assert first.status_code == 200
    assert second.status_code == 200
    assert limited.status_code == 429
    assert limited.headers.get("retry-after") == "10"
    assert len(limited.content) <= 512
    body = limited.json()
    assert validate_document(body) == "error"
    assert body["error"]["code"] == "invalid_request"
    assert body["error"]["kind"] == "rejection"
    assert body["error"]["message"] == "Rate limit exceeded."
    assert API_SECRET not in limited.text
    assert after_window.status_code == 200
    assert gateway.calls == 3


def test_concurrency_limit_returns_bounded_429_and_releases_slot():
    gateway = BlockingGateway()
    app = create_app(
        client=gateway,
        admission_config=AdmissionConfig(
            auth_token=API_SECRET,
            max_concurrent_requests=1,
            queue_timeout_seconds=0.0,
        ),
        clock=lambda: FIXED_NOW,
    )
    results: List[Any] = []

    def run_first() -> None:
        with TestClient(app) as first_client:
            results.append(
                first_client.post(
                    "/v1/investigations",
                    json={"afk_run_id": RUN_ID},
                    headers=auth_headers(),
                )
            )

    first_thread = threading.Thread(target=run_first)
    first_thread.start()
    assert gateway.started.wait(timeout=5)
    try:
        with TestClient(app) as second_client:
            limited = second_client.post(
                "/v1/investigations",
                json={"afk_run_id": RUN_ID},
                headers=auth_headers(),
            )
    finally:
        gateway.release.set()
        first_thread.join(timeout=10)

    assert limited.status_code == 429
    assert limited.headers.get("retry-after") == "1"
    assert len(limited.content) <= 512
    body = limited.json()
    assert validate_document(body) == "error"
    assert body["error"]["code"] == "invalid_request"
    assert body["error"]["kind"] == "rejection"
    assert body["error"]["message"] == "Too many concurrent requests."
    assert API_SECRET not in limited.text
    assert results and results[0].status_code == 200
    assert gateway.calls == 1

    with TestClient(app) as third_client:
        after = third_client.post(
            "/v1/investigations",
            json={"afk_run_id": RUN_ID},
            headers=auth_headers(),
        )
    assert after.status_code == 200
    assert gateway.calls == 2


def test_concurrency_queue_wait_is_bounded():
    gateway = BlockingGateway()
    app = create_app(
        client=gateway,
        admission_config=AdmissionConfig(
            auth_token=API_SECRET,
            max_concurrent_requests=1,
            queue_timeout_seconds=0.1,
        ),
        clock=lambda: FIXED_NOW,
    )
    results: List[Any] = []

    def run_first() -> None:
        with TestClient(app) as first_client:
            results.append(
                first_client.post(
                    "/v1/investigations",
                    json={"afk_run_id": RUN_ID},
                    headers=auth_headers(),
                )
            )

    first_thread = threading.Thread(target=run_first)
    first_thread.start()
    assert gateway.started.wait(timeout=5)
    try:
        started_at = time.monotonic()
        with TestClient(app) as second_client:
            limited = second_client.post(
                "/v1/investigations",
                json={"afk_run_id": RUN_ID},
                headers=auth_headers(),
            )
        elapsed = time.monotonic() - started_at
    finally:
        gateway.release.set()
        first_thread.join(timeout=10)

    assert limited.status_code == 429
    assert limited.headers.get("retry-after") == "1"
    assert limited.json()["error"]["message"] == "Too many concurrent requests."
    assert elapsed >= 0.05
    assert results and results[0].status_code == 200
