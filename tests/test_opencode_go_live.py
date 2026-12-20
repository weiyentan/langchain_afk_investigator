"""Gated live OpenCode Go verification and offline skip-path checks.

The live checks in this module are skipped by default. They run only when
``AFK_OPENCODE_GO_LIVE_TEST=1`` is set explicitly and the runtime environment
contains valid OpenCode Go configuration (and, for the investigation check,
live Gateway runtime configuration plus a run ID). No credential is printed or
persisted; failures report only fixed messages, HTTP status codes or fixed
contract failure codes.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

import pytest
from fastapi.testclient import TestClient

from afk_investigator.api import create_app
from afk_investigator.explanations import (
    ExplanationConfig,
    _resolve_explanation_config,
)
from afk_investigator.gateway import GatewayConfig, _valid_token, normalize_base_url
from afk_investigator.graph import _investigation_config_from_env
from afk_investigator.transport import (
    PROVIDER_OPENCODE_GO,
    application_user_agent,
    new_conversation_session_id,
    provider_request_headers,
    resolve_provider_base_url,
)
from afk_investigator.validate import validate_document

LIVE_TEST_ENABLE_ENV = "AFK_OPENCODE_GO_LIVE_TEST"
LIVE_RUN_ID_ENV = "AFK_LIVE_AFK_RUN_ID"
OPENCODE_GO_CANONICAL_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
LIVE_REQUEST_TIMEOUT_SECONDS = 30.0
MAX_LIVE_RESPONSE_BYTES = 1_000_000
MAX_RUN_ID_CHARS = 256
MODEL_NAME = "test-opencode-go-model"
FAKE_API_KEY = "test-opencode-go-key-not-a-live-credential"
GATEWAY_TOKEN = "test-gateway-token-not-a-live-credential"
RUN_ID = "run-2026-001"

_LIVE_REQUEST_SKIP_REASON = (
    "live OpenCode Go request verification is skipped: set "
    "AFK_OPENCODE_GO_LIVE_TEST=1 and configure runtime OpenCode Go credentials"
)
_LIVE_INVESTIGATION_SKIP_REASON = (
    "live OpenCode Go investigation verification is skipped: set "
    "AFK_OPENCODE_GO_LIVE_TEST=1, configure both OpenCode Go model paths plus "
    "live Gateway runtime settings and AFK_LIVE_AFK_RUN_ID"
)


def _resolved_opencode_go(config: ExplanationConfig) -> Optional[ExplanationConfig]:
    resolved, provider, _model, failure = _resolve_explanation_config(config)
    if failure is not None or resolved is None or provider != PROVIDER_OPENCODE_GO:
        return None
    return resolved


def _live_opencode_go_request_config(
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[ExplanationConfig]:
    env = os.environ if environ is None else environ
    if env.get(LIVE_TEST_ENABLE_ENV) != "1":
        return None
    resolved = _resolved_opencode_go(ExplanationConfig.from_env(env))
    if resolved is not None:
        return resolved
    return _resolved_opencode_go(_investigation_config_from_env(env))


def _live_opencode_go_request_enabled(
    environ: Optional[Mapping[str, str]] = None,
) -> bool:
    return _live_opencode_go_request_config(environ) is not None


def _valid_live_run_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= MAX_RUN_ID_CHARS
    )


def _live_opencode_go_investigation_enabled(
    environ: Optional[Mapping[str, str]] = None,
) -> bool:
    env = os.environ if environ is None else environ
    if env.get(LIVE_TEST_ENABLE_ENV) != "1":
        return False
    if _resolved_opencode_go(ExplanationConfig.from_env(env)) is None:
        return False
    if _resolved_opencode_go(_investigation_config_from_env(env)) is None:
        return False
    gateway = GatewayConfig.from_env(env)
    if normalize_base_url(gateway.base_url) is None or not _valid_token(gateway.token):
        return False
    return _valid_live_run_id(env.get(LIVE_RUN_ID_ENV))


def _assert_secret_not_in_text(secret: Optional[str], text: str, label: str) -> None:
    if isinstance(secret, str) and secret and secret in text:
        raise AssertionError("{} must not appear in live verification output".format(label))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_LIVE_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _build_opencode_go_chat_completion_request(
    config: ExplanationConfig,
) -> urllib.request.Request:
    base_url = resolve_provider_base_url(PROVIDER_OPENCODE_GO, config.base_url)
    if not isinstance(base_url, str) or not base_url.strip():
        raise AssertionError("OpenCode Go base URL is not configured")
    if not isinstance(config.model, str) or not config.model.strip():
        raise AssertionError("OpenCode Go model is not configured")
    if not isinstance(config.api_key, str) or not config.api_key:
        raise AssertionError("OpenCode Go API key is not configured")
    headers = {
        "Authorization": "Bearer {}".format(config.api_key),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    headers.update(
        provider_request_headers(
            PROVIDER_OPENCODE_GO,
            session_id=new_conversation_session_id(),
        )
    )
    payload = {
        "model": config.model,
        "messages": [
            {"role": "user", "content": "Reply with the single word ok."}
        ],
    }
    return urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )


def _post_opencode_go_chat_completion(
    config: ExplanationConfig,
    *,
    timeout_seconds: float = LIVE_REQUEST_TIMEOUT_SECONDS,
) -> Tuple[int, Any]:
    request = _build_opencode_go_chat_completion_request(config)
    try:
        with _LIVE_OPENER.open(request, timeout=timeout_seconds) as response:
            status = int(getattr(response, "status", response.getcode()))
            raw = response.read(MAX_LIVE_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        try:
            exc.close()
        except Exception:
            pass
        raise AssertionError(
            "OpenCode Go request returned HTTP {}".format(code)
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise AssertionError(
            "OpenCode Go request could not reach the provider"
        ) from None
    if len(raw) > MAX_LIVE_RESPONSE_BYTES:
        raise AssertionError("OpenCode Go returned an oversized response")
    if status != 200:
        raise AssertionError("OpenCode Go request returned HTTP {}".format(status))
    try:
        decoded = raw.decode("utf-8")
        body = json.loads(decoded)
    except (UnicodeDecodeError, ValueError):
        raise AssertionError("OpenCode Go returned a non-JSON response") from None
    _assert_secret_not_in_text(config.api_key, decoded, "OpenCode Go API key")
    return status, body


@contextlib.contextmanager
def _local_provider_stub(
    status: int, payload: Any
) -> Iterator[Tuple[str, List[Dict[str, Any]]]]:
    requests: List[Dict[str, Any]] = []
    encoded = json.dumps(payload).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            requests.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
            )
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            try:
                self.wfile.write(encoded)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:{}".format(server.server_address[1]), requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _offline_opencode_go_config(base_url: str) -> ExplanationConfig:
    return ExplanationConfig(
        provider=PROVIDER_OPENCODE_GO,
        model=MODEL_NAME,
        base_url=base_url,
        api_key=FAKE_API_KEY,
    )


def _valid_live_environment() -> Dict[str, str]:
    return {
        LIVE_TEST_ENABLE_ENV: "1",
        "AFK_EXPLANATION_PROVIDER": "opencode_go",
        "AFK_EXPLANATION_MODEL": MODEL_NAME,
        "AFK_INVESTIGATION_PROVIDER": "opencode_go",
        "AFK_INVESTIGATION_MODEL": MODEL_NAME,
        "OPENCODE_GO_API_KEY": FAKE_API_KEY,
        "AFK_GATEWAY_BASE_URL": "https://gateway.example.invalid",
        "AFK_GATEWAY_TOKEN": GATEWAY_TOKEN,
        LIVE_RUN_ID_ENV: RUN_ID,
    }


def test_live_request_gate_is_disabled_by_default_and_requires_explicit_enablement(
    capsys,
):
    assert _live_opencode_go_request_enabled({}) is False
    assert _live_opencode_go_request_enabled({LIVE_TEST_ENABLE_ENV: "yes"}) is False
    fake_config = {
        "AFK_EXPLANATION_PROVIDER": "opencode_go",
        "AFK_EXPLANATION_MODEL": MODEL_NAME,
        "OPENCODE_GO_API_KEY": FAKE_API_KEY,
    }
    snapshot = dict(fake_config)
    assert _live_opencode_go_request_enabled(fake_config) is False
    assert fake_config == snapshot
    assert _live_opencode_go_request_enabled({LIVE_TEST_ENABLE_ENV: "1"}) is False

    explanation_env = dict(fake_config)
    explanation_env[LIVE_TEST_ENABLE_ENV] = "1"
    assert _live_opencode_go_request_enabled(explanation_env) is True

    investigation_env = {
        LIVE_TEST_ENABLE_ENV: "1",
        "AFK_INVESTIGATION_PROVIDER": "opencode",
        "AFK_INVESTIGATION_MODEL": MODEL_NAME,
        "OPENCODE_GO_API_KEY": FAKE_API_KEY,
    }
    assert _live_opencode_go_request_enabled(investigation_env) is True

    missing_model = {
        LIVE_TEST_ENABLE_ENV: "1",
        "AFK_EXPLANATION_PROVIDER": "opencode_go",
        "OPENCODE_GO_API_KEY": FAKE_API_KEY,
    }
    assert _live_opencode_go_request_enabled(missing_model) is False

    invalid_base = dict(explanation_env)
    invalid_base["OPENCODE_GO_BASE_URL"] = (
        "https://user:secret@example.invalid/v1"
    )
    assert _live_opencode_go_request_enabled(invalid_base) is False

    other_provider = {
        LIVE_TEST_ENABLE_ENV: "1",
        "AFK_EXPLANATION_PROVIDER": "openai",
        "AFK_EXPLANATION_MODEL": MODEL_NAME,
        "OPENAI_BASE_URL": "https://openai.example.invalid/v1",
        "OPENAI_API_KEY": FAKE_API_KEY,
    }
    assert _live_opencode_go_request_enabled(other_provider) is False

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert FAKE_API_KEY not in output
    assert FAKE_API_KEY not in _LIVE_REQUEST_SKIP_REASON
    assert "secret@" not in _LIVE_REQUEST_SKIP_REASON


def test_live_investigation_gate_requires_both_paths_gateway_and_run_id(capsys):
    base = _valid_live_environment()
    snapshot = dict(base)
    assert _live_opencode_go_investigation_enabled(base) is True
    assert base == snapshot
    assert _live_opencode_go_investigation_enabled(_valid_live_environment()) is True

    variants: List[Dict[str, str]] = []

    missing_flag = dict(base)
    missing_flag.pop(LIVE_TEST_ENABLE_ENV)
    variants.append(missing_flag)

    missing_explanation = dict(base)
    missing_explanation.pop("AFK_EXPLANATION_PROVIDER")
    variants.append(missing_explanation)

    missing_investigation = dict(base)
    missing_investigation.pop("AFK_INVESTIGATION_PROVIDER")
    variants.append(missing_investigation)

    openai_explanation = dict(base)
    openai_explanation["AFK_EXPLANATION_PROVIDER"] = "openai"
    openai_explanation["OPENAI_BASE_URL"] = "https://openai.example.invalid/v1"
    openai_explanation["OPENAI_API_KEY"] = FAKE_API_KEY
    variants.append(openai_explanation)

    missing_gateway_url = dict(base)
    missing_gateway_url.pop("AFK_GATEWAY_BASE_URL")
    variants.append(missing_gateway_url)

    invalid_gateway_url = dict(base)
    invalid_gateway_url["AFK_GATEWAY_BASE_URL"] = (
        "https://user:secret@gateway.example.invalid"
    )
    variants.append(invalid_gateway_url)

    missing_gateway_token = dict(base)
    missing_gateway_token.pop("AFK_GATEWAY_TOKEN")
    variants.append(missing_gateway_token)

    missing_run_id = dict(base)
    missing_run_id.pop(LIVE_RUN_ID_ENV)
    variants.append(missing_run_id)

    blank_run_id = dict(base)
    blank_run_id[LIVE_RUN_ID_ENV] = "   "
    variants.append(blank_run_id)

    long_run_id = dict(base)
    long_run_id[LIVE_RUN_ID_ENV] = "x" * (MAX_RUN_ID_CHARS + 1)
    variants.append(long_run_id)

    for env in variants:
        assert _live_opencode_go_investigation_enabled(env) is False

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert FAKE_API_KEY not in output
    assert GATEWAY_TOKEN not in output
    assert "secret@" not in output
    assert FAKE_API_KEY not in _LIVE_INVESTIGATION_SKIP_REASON
    assert GATEWAY_TOKEN not in _LIVE_INVESTIGATION_SKIP_REASON


def test_live_request_builder_uses_required_headers_and_canonical_path():
    config = ExplanationConfig(
        provider=PROVIDER_OPENCODE_GO,
        model=MODEL_NAME,
        api_key=FAKE_API_KEY,
    )
    request = _build_opencode_go_chat_completion_request(config)
    assert request.full_url == (
        OPENCODE_GO_CANONICAL_BASE_URL + "/chat/completions"
    )
    assert request.get_method() == "POST"
    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers["authorization"] == "Bearer {}".format(FAKE_API_KEY)
    assert headers["user-agent"] == application_user_agent()
    assert headers["content-type"].startswith("application/json")
    session = headers.get("x-opencode-session")
    assert isinstance(session, str)
    assert re.fullmatch(r"[0-9a-f]{32}", session) is not None
    payload = json.loads(request.data.decode("utf-8"))
    assert payload["model"] == MODEL_NAME
    assert payload["messages"] == [
        {"role": "user", "content": "Reply with the single word ok."}
    ]


def test_live_request_helper_sends_required_headers_and_expects_http_200():
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
    }
    with _local_provider_stub(200, payload) as (base_url, requests):
        config = _offline_opencode_go_config(
            base_url + "/inference/go/openai/v1"
        )
        status, body = _post_opencode_go_chat_completion(
            config, timeout_seconds=5.0
        )
    assert status == 200
    assert body["choices"][0]["message"]["content"] == "ok"
    assert len(requests) == 1
    request = requests[0]
    assert request["path"] == "/inference/go/openai/v1/chat/completions"
    assert request["headers"]["authorization"] == "Bearer {}".format(FAKE_API_KEY)
    assert request["headers"]["user-agent"] == application_user_agent()
    assert (
        re.fullmatch(
            r"[0-9a-f]{32}", request["headers"].get("x-opencode-session", "")
        )
        is not None
    )
    assert json.loads(request["body"].decode("utf-8"))["model"] == MODEL_NAME


def test_live_request_helper_failure_is_sanitized_and_expects_http_200():
    error_payload = {
        "error": {"message": "invalid credential {}".format(FAKE_API_KEY)}
    }
    with _local_provider_stub(401, error_payload) as (base_url, requests):
        config = _offline_opencode_go_config(
            base_url + "/inference/go/openai/v1"
        )
        with pytest.raises(AssertionError) as excinfo:
            _post_opencode_go_chat_completion(config, timeout_seconds=5.0)
    message = str(excinfo.value)
    assert "HTTP 401" in message
    assert FAKE_API_KEY not in message
    assert "invalid credential" not in message
    assert len(requests) == 1


@pytest.mark.skipif(
    not _live_opencode_go_request_enabled(),
    reason=_LIVE_REQUEST_SKIP_REASON,
)
def test_live_opencode_go_chat_completions_request():
    config = _live_opencode_go_request_config(os.environ)
    assert config is not None, _LIVE_REQUEST_SKIP_REASON
    status, body = _post_opencode_go_chat_completion(config)
    assert status == 200
    if (
        not isinstance(body, dict)
        or not isinstance(body.get("choices"), list)
        or not body["choices"]
    ):
        raise AssertionError(
            "OpenCode Go returned an unexpected Chat Completions response shape"
        )
    _assert_secret_not_in_text(
        config.api_key, json.dumps(body), "OpenCode Go API key"
    )


def _live_state_failure_message(name: str, state: Any) -> str:
    if not isinstance(state, dict):
        return "live {} state was missing or malformed".format(name)
    status = state.get("status")
    status_text = (
        status
        if isinstance(status, str) and re.fullmatch(r"[a-z_]{1,20}", status)
        else "unknown"
    )
    failure = state.get("failure")
    code = failure.get("code") if isinstance(failure, dict) else None
    code_text = (
        code
        if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code)
        else None
    )
    if code_text:
        return "live {} status was {} ({})".format(name, status_text, code_text)
    return "live {} status was {}".format(name, status_text)


def _assert_no_mutation_report_fields(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            lowered = str(key).lower()
            if "remediation" in lowered or "development" in lowered:
                raise AssertionError(
                    "live investigation response reported a remediation or "
                    "development field"
                )
            _assert_no_mutation_report_fields(item)
    elif isinstance(value, list):
        for item in value:
            _assert_no_mutation_report_fields(item)


def _assert_no_live_credentials_in_text(
    text: str, config: ExplanationConfig
) -> None:
    for env_name, label in (
        ("OPENCODE_GO_API_KEY", "OpenCode Go API key"),
        ("AFK_GATEWAY_TOKEN", "Gateway token"),
        ("AFK_AWX_TOKEN", "AWX token"),
        ("AFK_API_AUTH_TOKEN", "API auth token"),
    ):
        value = os.environ.get(env_name)
        if isinstance(value, str) and value:
            _assert_secret_not_in_text(value, text, label)
    if config.base_url:
        _assert_secret_not_in_text(
            config.base_url.rstrip("/"), text, "OpenCode Go base URL"
        )


@pytest.mark.skipif(
    not _live_opencode_go_investigation_enabled(),
    reason=_LIVE_INVESTIGATION_SKIP_REASON,
)
def test_live_opencode_go_post_investigation():
    run_id = os.environ.get(LIVE_RUN_ID_ENV, "").strip()
    request_config = _resolved_opencode_go(ExplanationConfig.from_env())
    investigation_config = _resolved_opencode_go(
        _investigation_config_from_env()
    )
    assert request_config is not None and investigation_config is not None
    app = create_app()
    headers: Dict[str, str] = {}
    api_token = os.environ.get("AFK_API_AUTH_TOKEN")
    if isinstance(api_token, str) and api_token:
        headers["Authorization"] = "Bearer {}".format(api_token)
    with TestClient(app) as client:
        response = client.post(
            "/v1/investigations",
            json={"afk_run_id": run_id},
            headers=headers,
        )
    assert response.status_code == 200, (
        "live investigation returned HTTP {}".format(response.status_code)
    )
    try:
        body = response.json()
    except ValueError:
        raise AssertionError(
            "live investigation returned a non-JSON response"
        ) from None
    assert validate_document(body) == "response"
    explanation = body.get("explanation")
    summary = body.get("summary")
    if not isinstance(explanation, dict):
        raise AssertionError(
            "live investigation response is missing the explanation state"
        )
    if not isinstance(summary, dict):
        raise AssertionError(
            "live investigation response is missing the summary state"
        )
    assert explanation.get("provider") == PROVIDER_OPENCODE_GO
    assert explanation.get("status") == "ok", _live_state_failure_message(
        "explanation", explanation
    )
    assert (
        isinstance(explanation.get("text"), str)
        and explanation["text"].strip()
    )
    assert summary.get("version") == "1"
    assert summary.get("status") == "ok", _live_state_failure_message(
        "summary", summary
    )
    for field in ("findings", "hypotheses", "next_checks"):
        assert isinstance(summary.get(field), list)
    assert body["decision"]["advisory_only"] is True
    assert body["decision"]["authorizes_action"] is False
    _assert_no_mutation_report_fields(body)
    response_text = response.text
    _assert_no_live_credentials_in_text(response_text, request_config)
    _assert_no_live_credentials_in_text(response_text, investigation_config)
