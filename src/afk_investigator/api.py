"""FastAPI service exposing one read-only AFK run investigation endpoint."""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .admission import AdmissionConfig, RequestAdmissionGuard
from .awx import AwxClient, AwxConfig
from .budget import (
    DEFAULT_GRAPH_DEADLINE_SECONDS,
    RequestBudget,
    deadline_seconds_from_env,
    graph_deadline_seconds_from_env,
    normalize_deadline_seconds,
)
from .explanations import (
    ExplanationConfig,
    ExplanationGenerator,
    explanation_env_present,
)
from .gateway import GatewayClient, GatewayConfig
from .service import (
    DEFAULT_REJECTION_MESSAGE,
    InvalidInvestigationRequest,
    InvestigationService,
    build_error_document,
    build_unexpected_query_details,
)
from .validate import ContractValidationError

logger = logging.getLogger(__name__)
MAX_REQUEST_BODY_BYTES = 64 * 1024


class _BodyError(ValueError):
    def __init__(self, message: str, issue: str) -> None:
        super().__init__(message)
        self.message = message
        self.issue = issue


class _DuplicateKeyError(ValueError):
    pass


class _BodyTooLargeError(Exception):
    pass


def _reject_constant(value: str) -> Any:
    raise ValueError("Invalid JSON constant: {}".format(value))


def _no_duplicate_keys(pairs: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(key)
        result[key] = value
    return result


def _parse_json_body(raw_body: bytes) -> Any:
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        raise _BodyError("Request body must be valid UTF-8 JSON.", "invalid_json")
    try:
        return json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_no_duplicate_keys,
        )
    except _DuplicateKeyError:
        raise _BodyError(
            "Request body must be valid JSON without duplicate object keys.",
            "duplicate_key",
        )
    except ValueError:
        raise _BodyError("Request body must be valid JSON.", "invalid_json")


async def _read_request_body(request: Request, max_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError:
            declared_length = None
        if declared_length is not None and declared_length > max_bytes:
            raise _BodyTooLargeError()
    chunks: List[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise _BodyTooLargeError()
        chunks.append(chunk)
    return b"".join(chunks)


def _internal_error_response() -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content=build_error_document(
            "internal_error", "error", "Internal server error."
        ),
    )


_SAFE_ERROR_HEADER_NAMES = frozenset({"allow"})


def _safe_error_headers(headers: Optional[Any]) -> Dict[str, str]:
    if not headers:
        return {}
    safe: Dict[str, str] = {}
    for name, value in headers.items():
        if str(name).lower() in _SAFE_ERROR_HEADER_NAMES:
            safe[str(name)] = str(value)
    return safe


def _unauthorized_response() -> JSONResponse:
    return JSONResponse(
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
        content=build_error_document(
            "invalid_request",
            "rejection",
            "Authentication required.",
            details=[{"field": "authorization", "issue": "unauthorized"}],
        ),
    )


def _too_many_requests_response(
    message: str, issue: str, retry_after: int
) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(retry_after)},
        content=build_error_document(
            "invalid_request",
            "rejection",
            message,
            details=[{"field": "request", "issue": issue}],
        ),
    )


def _http_error_response(
    status_code: int, headers: Optional[Dict[str, str]] = None
) -> JSONResponse:
    safe_headers = _safe_error_headers(headers)
    if status_code == 404:
        return JSONResponse(
            status_code=404,
            headers=safe_headers or None,
            content=build_error_document(
                "not_found", "error", "Resource not found."
            ),
        )
    if status_code == 405:
        if not any(name.lower() == "allow" for name in safe_headers):
            safe_headers["Allow"] = "GET, POST"
        return JSONResponse(
            status_code=405,
            headers=safe_headers,
            content=build_error_document(
                "invalid_request",
                "rejection",
                "Method not allowed.",
                details=[{"field": "method", "issue": "method_not_allowed"}],
            ),
        )
    if status_code >= 500:
        return JSONResponse(
            status_code=status_code,
            headers=safe_headers or None,
            content=build_error_document(
                "internal_error", "error", "Internal server error."
            ),
        )
    return JSONResponse(
        status_code=status_code,
        headers=safe_headers or None,
        content=build_error_document(
            "invalid_request",
            "rejection",
            "Request could not be processed.",
            details=[{"field": "request", "issue": "rejected"}],
        ),
    )


def create_app(
    config: Optional[GatewayConfig] = None,
    *,
    client: Optional[Any] = None,
    awx_config: Optional[AwxConfig] = None,
    awx_client: Optional[Any] = None,
    clock: Optional[Callable[[], str]] = None,
    transport: Optional[Any] = None,
    awx_transport: Optional[Any] = None,
    deadline_seconds: Optional[float] = None,
    monotonic_clock: Optional[Callable[[], float]] = None,
    budget_factory: Optional[Callable[[], RequestBudget]] = None,
    explanation_config: Optional[ExplanationConfig] = None,
    explanation_generator: Optional[Any] = None,
    investigation_model: Optional[Any] = None,
    graph_deadline_seconds: Optional[float] = None,
    cluster_context: Optional[str] = None,
    opencode_database_path: Optional[str] = None,
    fastapi_gateway_url: Optional[str] = None,
    fastapi_gateway_namespace: Optional[str] = None,
    fastapi_gateway_pod: Optional[str] = None,
    fastapi_gateway_template_id: Optional[int] = None,
    admission_config: Optional[AdmissionConfig] = None,
) -> FastAPI:
    """Create the service application with runtime Gateway and AWX configuration."""
    if client is None:
        resolved_config = config if config is not None else GatewayConfig.from_env()
        gateway_client = GatewayClient(resolved_config, transport=transport, now=clock)
    else:
        gateway_client = client

    if awx_client is not None:
        resolved_awx_client = awx_client
    else:
        resolved_awx_config = (
            awx_config if awx_config is not None else AwxConfig.from_env()
        )
        resolved_awx_client = (
            AwxClient(resolved_awx_config, transport=awx_transport, now=clock)
            if resolved_awx_config.is_configured
            else None
        )

    if explanation_generator is not None:
        resolved_explanation_generator = explanation_generator
    elif explanation_config is not None:
        resolved_explanation_generator = ExplanationGenerator(explanation_config)
    elif explanation_env_present():
        resolved_explanation_generator = ExplanationGenerator(
            ExplanationConfig.from_env()
        )
    else:
        resolved_explanation_generator = None

    resolved_deadline_seconds = (
        normalize_deadline_seconds(deadline_seconds)
        if deadline_seconds is not None
        else deadline_seconds_from_env()
    )
    resolved_graph_deadline_seconds = (
        normalize_deadline_seconds(
            graph_deadline_seconds, default=DEFAULT_GRAPH_DEADLINE_SECONDS
        )
        if graph_deadline_seconds is not None
        else graph_deadline_seconds_from_env()
    )
    resolved_admission_config = (
        admission_config
        if admission_config is not None
        else AdmissionConfig.from_env()
    )
    admission_guard = RequestAdmissionGuard(
        resolved_admission_config, monotonic_clock=monotonic_clock
    )
    service = InvestigationService(
        gateway_client,
        awx_client=resolved_awx_client,
        deadline_seconds=resolved_deadline_seconds,
        monotonic_clock=monotonic_clock,
        budget_factory=budget_factory,
        explanation_generator=resolved_explanation_generator,
        investigation_model=investigation_model,
        graph_deadline_seconds=resolved_graph_deadline_seconds,
        cluster_context=cluster_context,
        opencode_database_path=opencode_database_path,
        fastapi_gateway_url=fastapi_gateway_url,
        fastapi_gateway_namespace=fastapi_gateway_namespace,
        fastapi_gateway_pod=fastapi_gateway_pod,
        fastapi_gateway_template_id=fastapi_gateway_template_id,
    )
    app = FastAPI(
        title="AFK Investigator",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.investigation_service = service
    app.state.deadline_seconds = resolved_deadline_seconds
    app.state.graph_deadline_seconds = resolved_graph_deadline_seconds
    app.state.cluster_context = cluster_context
    app.state.opencode_database_path = opencode_database_path
    app.state.fastapi_gateway_url = fastapi_gateway_url
    app.state.fastapi_gateway_namespace = fastapi_gateway_namespace
    app.state.fastapi_gateway_pod = fastapi_gateway_pod
    app.state.fastapi_gateway_template_id = fastapi_gateway_template_id
    app.state.admission_guard = admission_guard

    @app.middleware("http")
    async def admission_middleware(request: Request, call_next: Any) -> Any:
        if request.method != "POST" or request.url.path != "/v1/investigations":
            return await call_next(request)
        if not admission_guard.authenticate(
            request.headers.get("authorization")
        ):
            return _unauthorized_response()
        rate_retry_after = admission_guard.check_rate_limit()
        if rate_retry_after is not None:
            return _too_many_requests_response(
                "Rate limit exceeded.", "rate_limited", rate_retry_after
            )
        if not await admission_guard.acquire():
            return _too_many_requests_response(
                "Too many concurrent requests.",
                "concurrency_limited",
                admission_guard.concurrency_retry_after(),
            )
        try:
            return await call_next(request)
        finally:
            admission_guard.release()

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        return _http_error_response(exc.status_code, exc.headers)

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.warning("Unhandled request error")
        return _internal_error_response()

    @app.get("/healthz")
    async def healthz() -> Dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/investigations")
    async def create_investigation(request: Request) -> JSONResponse:
        budget = service.create_budget()
        if request.query_params:
            details = build_unexpected_query_details(request.query_params.keys())
            return JSONResponse(
                status_code=422,
                content=build_error_document(
                    "invalid_request",
                    "rejection",
                    DEFAULT_REJECTION_MESSAGE,
                    details=details,
                ),
            )
        try:
            raw_body = await _read_request_body(request, MAX_REQUEST_BODY_BYTES)
        except _BodyTooLargeError:
            return JSONResponse(
                status_code=413,
                content=build_error_document(
                    "invalid_request",
                    "rejection",
                    "Request body must not exceed {} bytes.".format(
                        MAX_REQUEST_BODY_BYTES
                    ),
                    details=[{"field": "body", "issue": "body_too_large"}],
                ),
            )
        except Exception:
            return JSONResponse(
                status_code=400,
                content=build_error_document(
                    "invalid_request",
                    "rejection",
                    "Request body must be valid JSON.",
                    details=[{"field": "body", "issue": "invalid_json"}],
                ),
            )
        try:
            payload = _parse_json_body(raw_body)
        except _BodyError as exc:
            return JSONResponse(
                status_code=400,
                content=build_error_document(
                    "invalid_request",
                    "rejection",
                    exc.message,
                    details=[{"field": "body", "issue": exc.issue}],
                ),
            )
        try:
            context = await service.investigate_with_context(payload, budget=budget)
            response = context.response
        except InvalidInvestigationRequest as exc:
            return JSONResponse(status_code=exc.status_code, content=exc.error_document)
        except ContractValidationError:
            logger.warning("Investigation response failed contract validation")
            return _internal_error_response()
        except Exception:
            logger.warning("Investigation request failed unexpectedly")
            return _internal_error_response()
        return JSONResponse(status_code=200, content=response)

    return app


app = create_app()


def main() -> None:
    import uvicorn

    host = os.environ.get("AFK_INVESTIGATOR_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("AFK_INVESTIGATOR_PORT", "8000"))
    except ValueError:
        port = 8000
    uvicorn.run(create_app(), host=host, port=port)


if __name__ == "__main__":
    main()
