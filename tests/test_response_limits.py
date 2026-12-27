from __future__ import annotations

import asyncio
import json

import httpx

from afk_investigator.awx import AwxClient, AwxConfig, AwxInspectionError
from afk_investigator.gateway import (
    DEFAULT_MAX_RESPONSE_BYTES,
    GatewayClient,
    GatewayConfig,
)

RUN_ID = "run-2026-001"
FIXED_NOW = "2026-12-18T03:37:00Z"
TOKEN = "test-token-not-a-live-credential"
BASE = "https://source.example.invalid"
CLUSTER_CONTEXT = "cluster-1"


class SyncChunks(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.yielded = 0
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            self.yielded += 1
            yield chunk

    def close(self):
        self.closed = True


class AsyncChunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.yielded = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.yielded += 1
            yield chunk

    async def aclose(self):
        self.closed = True


class SlowAsyncChunks(httpx.AsyncByteStream):
    async def __aiter__(self):
        await asyncio.sleep(0.2)
        yield b"{}"

    async def aclose(self):
        pass


def split_chunks(body: bytes, size: int = 16):
    return [body[i : i + size] for i in range(0, len(body), size)]


def gateway_payload(padding_len: int = 200) -> bytes:
    return json.dumps(
        {
            "status": "ok",
            "data": {
                "run": {
                    "afk_run_id": RUN_ID,
                    "outcome_status": "merged",
                    "finished_at": "2026-12-18T03:36:58Z",
                },
                "padding": TOKEN + "x" * padding_len,
            },
        }
    ).encode()


def gateway_bindings_payload(padding_len: int = 200) -> bytes:
    return json.dumps(
        {
            "status": "ok",
            "data": [],
            "padding": TOKEN + "x" * padding_len,
        }
    ).encode()


def awx_payload(padding_len: int = 200) -> bytes:
    return json.dumps(
        {
            "count": 1,
            "results": [
                {
                    "id": "job-1",
                    "status": "successful",
                    "extra_vars": json.dumps({"afk_run_id": RUN_ID}),
                }
            ],
            "padding": TOKEN + "x" * padding_len,
        }
    ).encode()


AWX_BINDINGS = [
    {"binding_id": "exec-1", "job_id": "job-1", "session_id": None}
]


def inspection_payload() -> bytes:
    return json.dumps(
        {
            "id": "42",
            "status": "successful",
            "padding": TOKEN + "x" * 200,
        }
    ).encode()


def sync_response(chunks, declared_length=None):
    headers = {}
    if declared_length is not None:
        headers["Content-Length"] = str(declared_length)
    return httpx.Response(200, headers=headers, stream=SyncChunks(chunks))


def async_response(chunks, declared_length=None):
    headers = {}
    if declared_length is not None:
        headers["Content-Length"] = str(declared_length)
    return httpx.Response(200, headers=headers, stream=AsyncChunks(chunks))


def test_response_byte_limit_config_defaults_and_environment():
    assert DEFAULT_MAX_RESPONSE_BYTES > 0
    default_gateway = GatewayConfig.from_env({})
    assert default_gateway.max_response_bytes == DEFAULT_MAX_RESPONSE_BYTES
    gateway_env = GatewayConfig.from_env(
        {
            "AFK_GATEWAY_BASE_URL": BASE,
            "AFK_GATEWAY_TOKEN": TOKEN,
            "AFK_GATEWAY_MAX_RESPONSE_BYTES": "4096",
        }
    )
    assert gateway_env.max_response_bytes == 4096
    invalid_gateway = GatewayConfig.from_env(
        {
            "AFK_GATEWAY_BASE_URL": BASE,
            "AFK_GATEWAY_TOKEN": TOKEN,
            "AFK_GATEWAY_MAX_RESPONSE_BYTES": "not-a-number",
        }
    )
    assert invalid_gateway.max_response_bytes == DEFAULT_MAX_RESPONSE_BYTES

    default_awx = AwxConfig.from_env({})
    assert default_awx.max_response_bytes == DEFAULT_MAX_RESPONSE_BYTES
    awx_env = AwxConfig.from_env(
        {
            "AFK_AWX_BASE_URL": BASE,
            "AFK_AWX_TOKEN": TOKEN,
            "AFK_AWX_MAX_RESPONSE_BYTES": "8192",
        }
    )
    assert awx_env.max_response_bytes == 8192
    invalid_awx = AwxConfig.from_env(
        {
            "AFK_AWX_BASE_URL": BASE,
            "AFK_AWX_TOKEN": TOKEN,
            "AFK_AWX_MAX_RESPONSE_BYTES": "0",
        }
    )
    assert invalid_awx.max_response_bytes == DEFAULT_MAX_RESPONSE_BYTES


def test_gateway_normal_responses_within_limit_succeed_sync_and_async():
    body = gateway_payload(0)
    bindings_body = gateway_bindings_payload(0)

    def handler(request):
        if "/api/v1/afk/executions/runs/" in request.url.path:
            return httpx.Response(200, content=bindings_body)
        return httpx.Response(200, content=body)

    sync_client = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN, max_response_bytes=4096),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    sync_result = sync_client.fetch_run(RUN_ID)
    assert sync_result.source_state["status"] == "answered_with_match"
    assert sync_result.evidence[0]["fact_kind"] == "run_outcome"
    assert sync_result.evidence[0]["fact_value"] == "merged"

    async_client = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN, max_response_bytes=4096),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    async_result = asyncio.run(async_client.fetch_run_async(RUN_ID))
    assert async_result.source_state["status"] == "answered_with_match"
    assert async_result.evidence[0]["fact_kind"] == "run_outcome"
    assert async_result.evidence[0]["fact_value"] == "merged"


def test_gateway_declared_oversized_response_is_rejected_without_reading_body():
    body = gateway_payload()
    stream = SyncChunks(split_chunks(body))
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(body))},
            stream=stream,
        )

    client = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN, max_response_bytes=64),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run(RUN_ID)

    assert len(seen) == 1
    assert stream.yielded == 0
    assert result.source_state == {
        "source": "gateway",
        "status": "failed",
        "detail": "Gateway response exceeded the configured size limit.",
    }
    assert result.evidence == []
    assert result.execution_bindings == []
    assert result.uncertainties == []
    assert TOKEN not in repr(result)


def test_gateway_chunked_oversized_response_aborts_stream_and_fails_closed():
    body = gateway_payload()
    chunks = split_chunks(body)
    stream = SyncChunks(chunks)

    def handler(request):
        return httpx.Response(200, stream=stream)

    client = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN, max_response_bytes=64),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run(RUN_ID)

    assert 0 < stream.yielded < len(chunks)
    assert result.source_state["status"] == "failed"
    assert "size limit" in result.source_state["detail"]
    assert result.evidence == []
    assert result.execution_bindings == []
    assert result.uncertainties == []
    assert TOKEN not in repr(result)


def test_gateway_async_chunked_oversized_response_aborts_stream_and_fails_closed():
    body = gateway_payload()
    chunks = split_chunks(body)
    stream = AsyncChunks(chunks)

    def handler(request):
        return httpx.Response(200, stream=stream)

    client = GatewayClient(
        GatewayConfig(base_url=BASE, token=TOKEN, max_response_bytes=64),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = asyncio.run(client.fetch_run_async(RUN_ID))

    assert 0 < stream.yielded < len(chunks)
    assert result.source_state["status"] == "failed"
    assert "size limit" in result.source_state["detail"]
    assert result.evidence == []
    assert TOKEN not in repr(result)


def test_awx_baseline_declared_oversized_response_is_rejected_without_reading_body():
    body = awx_payload()
    stream = SyncChunks(split_chunks(body))

    def handler(request):
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(body))},
            stream=stream,
        )

    client = AwxClient(
        AwxConfig(base_url=BASE, token=TOKEN, max_response_bytes=64),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run(RUN_ID, bindings=AWX_BINDINGS)

    assert stream.yielded == 0
    assert result.source_state == {
        "source": "awx",
        "status": "failed",
        "detail": "AWX response exceeded the configured size limit.",
    }
    assert result.evidence == []
    assert result.execution_bindings == []
    assert result.uncertainties == []
    assert TOKEN not in repr(result)


def test_awx_baseline_chunked_oversized_response_aborts_stream_and_fails_closed():
    body = awx_payload()
    chunks = split_chunks(body)
    stream = SyncChunks(chunks)

    def handler(request):
        return httpx.Response(200, stream=stream)

    client = AwxClient(
        AwxConfig(base_url=BASE, token=TOKEN, max_response_bytes=64),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = client.fetch_run(RUN_ID, bindings=AWX_BINDINGS)

    assert 0 < stream.yielded < len(chunks)
    assert result.source_state["status"] == "failed"
    assert "size limit" in result.source_state["detail"]
    assert result.evidence == []
    assert TOKEN not in repr(result)


def test_awx_async_chunked_oversized_response_aborts_stream_and_fails_closed():
    body = awx_payload()
    chunks = split_chunks(body)
    stream = AsyncChunks(chunks)

    def handler(request):
        return httpx.Response(200, stream=stream)

    client = AwxClient(
        AwxConfig(base_url=BASE, token=TOKEN, max_response_bytes=64),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = asyncio.run(
        client.fetch_run_async(RUN_ID, bindings=AWX_BINDINGS)
    )

    assert 0 < stream.yielded < len(chunks)
    assert result.source_state["status"] == "failed"
    assert "size limit" in result.source_state["detail"]
    assert result.evidence == []
    assert TOKEN not in repr(result)


def test_awx_inspection_declared_oversized_response_fails_closed():
    body = inspection_payload()
    stream = AsyncChunks(split_chunks(body))

    def handler(request):
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(body))},
            stream=stream,
        )

    client = AwxClient(
        AwxConfig(base_url=BASE, token=TOKEN, max_response_bytes=64),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )

    async def exercise():
        try:
            await client.fetch_job_status("42")
        except AwxInspectionError as exc:
            return exc
        raise AssertionError("expected AwxInspectionError")

    exc = asyncio.run(exercise())
    assert stream.yielded == 0
    assert exc.code == "malformed_response"
    assert TOKEN not in str(exc)
    assert TOKEN not in repr(exc)


def test_awx_inspection_chunked_oversized_responses_fail_closed_across_endpoints():
    async def exercise(method_name):
        body = inspection_payload()
        chunks = split_chunks(body)
        stream = AsyncChunks(chunks)

        def handler(request):
            return httpx.Response(200, stream=stream)

        client = AwxClient(
            AwxConfig(
                base_url=BASE,
                token=TOKEN,
                cluster_context=CLUSTER_CONTEXT,
                max_response_bytes=64,
            ),
            transport=httpx.MockTransport(handler),
            now=lambda: FIXED_NOW,
        )
        if method_name == "launch":
            call = client.launch_approved_inspection_job(
                500,
                {
                    "query": "cluster_overview",
                    "cluster_context": CLUSTER_CONTEXT,
                },
            )
        elif method_name == "status":
            call = client.fetch_job_status("42")
        else:
            call = client.fetch_job_events("42")
        try:
            await call
        except AwxInspectionError as exc:
            return exc, stream, len(chunks)
        raise AssertionError("expected AwxInspectionError")

    for method_name in ("launch", "status", "events"):
        exc, stream, total_chunks = asyncio.run(exercise(method_name))
        assert exc.code == "malformed_response", method_name
        assert 0 < stream.yielded < total_chunks, method_name
        assert TOKEN not in str(exc), method_name


def test_upstream_response_limits_still_enforce_async_deadline():
    def handler(request):
        return httpx.Response(200, stream=SlowAsyncChunks())

    client = GatewayClient(
        GatewayConfig(
            base_url=BASE,
            token=TOKEN,
            timeout_seconds=0.05,
            max_response_bytes=1024,
        ),
        transport=httpx.MockTransport(handler),
        now=lambda: FIXED_NOW,
    )
    result = asyncio.run(client.fetch_run_async(RUN_ID))
    assert result.source_state == {
        "source": "gateway",
        "status": "timed_out",
        "detail": "Gateway request timed out.",
    }
    assert TOKEN not in repr(result)
