"""HTTP edge for the gateway apps: request ids and protocol error envelopes.

Every response carries a server-generated ``x-platform-request-id``; the
client header is never read, because the persisted
``usage_records.request_id`` is globally unique and must not be choosable by
callers. Error bodies follow spec 8.4: the Anthropic and OpenAI native
shapes, each carrying a stable machine code so the admin console and the
plugin client can render either. Messages are generic and secret-free.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from platform_core.errors import REQUEST_ID_HEADER, ApiError

logger = logging.getLogger("gateway.errors")

#: Protocol-appropriate error envelopes (spec 8.4). The stable machine code
#: rides alongside the protocol's native type so clients can render either.
_ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "invalid_request_error",
    429: "rate_limit_error",
}
_OPENAI_CODE_MAP = {"authentication_error": "invalid_api_key"}


def request_id_of(request: Request) -> str:
    """Return the server-generated id for this request, creating it once.

    uuid4 hex is 32 characters, within the String(64) column. The
    client-supplied header is deliberately never read.
    """
    existing: str | None = getattr(request.state, "platform_request_id", None)
    if existing is None:
        existing = uuid.uuid4().hex
        request.state.platform_request_id = existing
    return existing


def protocol_for(path: str) -> str:
    return "anthropic-messages" if path.startswith("/gw/anthropic/") else "openai-chat"


def error_response(exc: ApiError, protocol: str, request_id: str) -> JSONResponse:
    if protocol == "anthropic-messages":
        content: dict[str, Any] = {
            "type": "error",
            "error": {
                "type": _ANTHROPIC_ERROR_TYPES.get(exc.status_code, "api_error"),
                "message": exc.message,
                "code": exc.code,
            },
            "request_id": request_id,
        }
    else:
        code = _OPENAI_CODE_MAP.get(exc.code, exc.code)
        content = {
            "error": {"message": exc.message, "type": code, "code": code},
            "request_id": request_id,
        }
    return JSONResponse(status_code=exc.status_code, content=content)


def install_edge(app: FastAPI) -> None:
    """Wire the request-id middleware and the protocol error handlers."""

    @app.middleware("http")
    async def request_id_middleware(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # Server-generated on every request; the client header is ignored.
        request.state.platform_request_id = uuid.uuid4().hex
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request.state.platform_request_id
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc, protocol_for(request.url.path), request_id_of(request))

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "not_found" if exc.status_code == 404 else "http_error"
        return error_response(
            ApiError(exc.status_code, code), protocol_for(request.url.path), request_id_of(request)
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        # Redacted: the exception type only; traces never reach the client.
        request_id = request_id_of(request)
        logger.error(
            "unhandled gateway error request_id=%s error=%s", request_id, type(exc).__name__
        )
        response = error_response(
            ApiError(502, "api_error", "internal gateway error"),
            protocol_for(request.url.path),
            request_id,
        )
        # ServerErrorMiddleware sits outside the request-id middleware, so
        # this response bypasses header injection; set it explicitly.
        response.headers[REQUEST_ID_HEADER] = request_id
        return response
