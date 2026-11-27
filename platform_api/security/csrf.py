from __future__ import annotations

import hmac
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response
from starlette.types import ASGIApp

from platform_core.errors import ApiError, error_body

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
EXEMPT_PATHS = {"/api/auth/login"}
#: Bearer-only routes carry no ambient cookie, so the double-submit pair does
#: not apply. A prefix (not an exact path) is required: the middleware compares
#: exact paths, and the integration routes are several distinct POST paths.
EXEMPT_PREFIXES = ("/api/integration/",)


def _same_authority(url: str, authority: str) -> bool:
    """Compare the scheme and netloc of a full URL against the public authority."""
    parsed = urlsplit(url)
    if not parsed.scheme or not parsed.netloc:
        return False
    return f"{parsed.scheme}://{parsed.netloc}" == authority.rstrip("/")


def _tokens_match(cookie: str, header: str) -> bool:
    # compare_digest rejects non-ASCII str inputs by raising; an attacker-supplied
    # cookie must be a failed check, not a 500.
    try:
        return hmac.compare_digest(cookie.encode("utf-8"), header.encode("utf-8"))
    except (UnicodeEncodeError, TypeError):
        return False


class CSRFMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, *, public_authority: str) -> None:
        super().__init__(app)
        self._authority = public_authority

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        if (
            request.method in SAFE_METHODS
            or path in EXEMPT_PATHS
            or path.startswith(EXEMPT_PREFIXES)
        ):
            return await call_next(request)

        # Browsers send Origin on cross-origin writes. When it is absent, a
        # Referer is the next best signal; a client that sends neither is not a
        # browser, and the double-submit pair below is still required.
        origin = request.headers.get("origin")
        if origin is not None:
            if origin.rstrip("/") != self._authority:
                return self._reject(request, "csrf_origin_mismatch")
        else:
            referer = request.headers.get("referer")
            if referer is not None and not _same_authority(referer, self._authority):
                return self._reject(request, "csrf_origin_mismatch")

        cookie = request.cookies.get("dshp_csrf", "")
        header = request.headers.get("x-csrf-token", "")
        if not cookie or not header or not _tokens_match(cookie, header):
            return self._reject(request, "csrf_failed")
        return await call_next(request)

    @staticmethod
    def _reject(request: Request, code: str) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "")
        return JSONResponse(
            status_code=403,
            content=error_body(ApiError(403, code), request_id),
        )
