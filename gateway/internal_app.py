"""Internal gateway listener: lease heartbeat/release and queue state.

Spec §9.7/§10.5: the scheduler owns the slots, so the endpoints that touch a
slot must run in the process that holds it. ``gateway.serve`` therefore runs
this app and the model app in one process over one :class:`GatewayServices`
graph, each on its own bind. Running them as separate processes would leave
this listener with an empty scheduler and make release/expiry advisory at
best.

Authentication is per route (§10.5): instances authenticate with their
bearer plus a body HMAC (``gateway.internal_auth``), while the platform API
uses the shared ``X-Platform-Service-Token`` for admin expiry and queue
state. Nothing here creates a lease — heartbeats are advisory and a turn
without a model call reserves no slot (§9.3).

Responses are plain JSON because only first-party processes consume them.
Errors use the platform envelope so the caller can surface the request id.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from gateway.config import get_config
from gateway.internal_auth import authenticate_instance, require_service_token
from gateway.leases import LeaseStore
from gateway.model_app import build_scheduler
from gateway.services import GatewayServices, build_gateway_services
from platform_core.errors import REQUEST_ID_HEADER, ApiError, error_body
from platform_core.models import Lease

_SIGNATURE_HEADER = "x-platform-signature"
_SERVICE_TOKEN_HEADER = "x-platform-service-token"


def _instance_token(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise ApiError(401, "authentication_error", "missing instance token")
    return value.strip()


async def _signed_payload(request: Request) -> tuple[bytes, dict[str, Any]]:
    body = await request.body()
    try:
        payload = json.loads(body or b"{}")
    except ValueError as exc:
        raise ApiError(400, "invalid_request", "body must be JSON") from exc
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid_request", "body must be a JSON object")
    return body, payload


def _session_id_of(payload: dict[str, Any]) -> str:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise ApiError(400, "session_required", "session_id is required")
    return session_id


def _state_payload(lease: Lease | None, state: str, position: int | None) -> dict[str, Any]:
    return {
        "ok": True,
        "lease_state": state,
        "queue_position": position if state == "queued" else (0 if state == "running" else None),
        "expires_at": (
            lease.expires_at.isoformat() if lease is not None and lease.expires_at else None
        ),
    }


def create_internal_app(services: GatewayServices, *, owns_services: bool = True) -> FastAPI:
    """Build the control listener over ``services``.

    ``owns_services`` is ``False`` when ``gateway.serve`` mounts this app on
    the same graph as the model app: the model app's lifespan closes the
    graph, and closing it twice would race the shutdown order.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        if not owns_services:
            return
        await services.http.aclose()
        if services.owns_engine:
            await services.engine.dispose()

    app = FastAPI(
        title="DSH Gateway Internal",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.services = services

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next: Any) -> Response:
        # Server-generated only: a client-chosen id must not be able to make
        # two requests indistinguishable in the logs.
        request.state.platform_request_id = uuid.uuid4().hex
        response: Response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request.state.platform_request_id
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(exc, getattr(request.state, "platform_request_id", "")),
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/internal/leases/heartbeat")
    async def heartbeat(request: Request) -> dict[str, Any]:
        body, payload = await _signed_payload(request)
        token = _instance_token(request)
        async with services.sessionmaker() as db:
            instance = await authenticate_instance(
                db,
                token=token,
                body=body,
                signature=request.headers.get(_SIGNATURE_HEADER, ""),
                box=services.box,
            )
            session_id = _session_id_of(payload)
            lease = await LeaseStore(db).find_active_for_instance(instance.id, session_id)
            state, position = (
                services.scheduler.position(lease.id)
                if lease is not None and services.scheduler is not None
                else ("none", None)
            )
            if lease is not None and lease.state == "running":
                # Refresh both views: the in-memory slot (expiry authority)
                # and the persisted heartbeat (restart recovery).
                if services.scheduler is not None:
                    services.scheduler.touch(lease.id)
                await LeaseStore(db).heartbeat(lease.id)
            await db.commit()
            return _state_payload(lease, state, position)

    @app.post("/internal/leases/release")
    async def release(request: Request) -> dict[str, Any]:
        body, payload = await _signed_payload(request)
        token = _instance_token(request)
        async with services.sessionmaker() as db:
            instance = await authenticate_instance(
                db,
                token=token,
                body=body,
                signature=request.headers.get(_SIGNATURE_HEADER, ""),
                box=services.box,
            )
            session_id = _session_id_of(payload)
            lease = await LeaseStore(db).find_active_for_instance(instance.id, session_id)
            if lease is None:
                # Idempotent: a repeated release is a success, not an error.
                await db.commit()
                return {"ok": True, "released": False}
            if services.scheduler is not None:
                await services.scheduler.release(lease.id)
            await LeaseStore(db).release(lease.id)
            await db.commit()
            return {"ok": True, "released": True}

    @app.post("/internal/admin/leases/{lease_id}/expire")
    async def expire_lease(lease_id: uuid.UUID, request: Request) -> dict[str, Any]:
        require_service_token(
            services.config.service_token,
            request.headers.get(_SERVICE_TOKEN_HEADER, ""),
        )
        async with services.sessionmaker() as db:
            if services.scheduler is not None:
                await services.scheduler.release(lease_id)
            await LeaseStore(db).mark_expired(lease_id)
            await db.commit()
        return {"ok": True}

    @app.get("/internal/queue/state")
    async def queue_state(
        request: Request, instance_id: uuid.UUID, session_id: str = ""
    ) -> dict[str, Any]:
        require_service_token(
            services.config.service_token,
            request.headers.get(_SERVICE_TOKEN_HEADER, ""),
        )
        async with services.sessionmaker() as db:
            lease = await LeaseStore(db).find_active_for_instance(instance_id, session_id or None)
        if lease is None:
            return {"state": "none", "position": None}
        state, position = (
            services.scheduler.position(lease.id)
            if services.scheduler is not None
            else ("none", None)
        )
        # The HTTP contract projects non-queued states to ``null`` (§9.5).
        return {"state": state, "position": position if state == "queued" else None}

    return app


def internal_app() -> FastAPI:
    """Uvicorn factory for the internal listener when run on its own.

    ``gateway.serve`` builds one graph and mounts both apps on it; this
    factory exists for development runs and tests that only need the control
    listener.
    """

    config = get_config()
    return create_internal_app(build_gateway_services(config, scheduler=build_scheduler(config)))
