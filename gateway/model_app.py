"""Public model gateway router: auth, allowlist, quota, passthrough, metering.

Request path (spec 8.3): authenticate -> allowlist -> quota admission ->
forward -> parse usage -> persist usage_records -> charge the quota ledger.
The gateway enforces the allowlist itself; the dsh UI is not a security
boundary (spec 8.2). Sibling modules own the rest: HTTP edge (request ids,
error envelopes) in :mod:`gateway.errors`; capped IO, usage-safe parsing,
and the streaming lifecycle in :mod:`gateway.streaming`; request builders in
:mod:`gateway.upstream`; the guarded metering transaction in
:mod:`gateway.metering`. M3b's queue/lease logic wraps admission around the
streaming session without changing this request path.

Trust boundaries: ``request_id`` is always server-generated (a client value
reaches neither metering nor logs); ``session_id`` is client metadata only,
truncated to the column length, while attribution comes from the key
context; the upstream key is decrypted only to build the upstream request
and is never logged, persisted, or returned.

Failure behavior (spec 8.7): metering never blocks or breaks the response —
malformed usage, storage outages, and the finalize race are absorbed with a
redacted warning while the client still receives the upstream bytes.
Admission storage failures fail closed (503).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast
from urllib.parse import quote

import httpx
from anyio import CancelScope
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI, Request
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError

from gateway.admission import AdmissionHandle, StreamingWait
from gateway.auth import KeyContext, authenticate_key, extract_presented_key
from gateway.config import get_config
from gateway.errors import install_edge, request_id_of
from gateway.leases import LeaseStore
from gateway.metering import finalize_guarded, record_rejection
from gateway.quota_gate import check_quota
from gateway.routes import allowed_models, resolve_route
from gateway.scheduler import RunningLease, Scheduler
from gateway.services import GatewayServices, build_gateway_services
from gateway.streaming import (
    RESPONSE_LIMIT,
    GuardedStreamResponse,
    MeteredParser,
    ResponseTooLarge,
    StreamSession,
    passthrough,
    read_capped,
    read_limited,
    upstream_response_headers,
)
from gateway.upstream import build_anthropic_request, build_openai_request, files_request
from gateway.usage import AnthropicUsageParser, OpenAIUsageParser, Usage
from platform_api.services.audit import record as audit_record
from platform_core.config import PlatformConfig
from platform_core.errors import ApiError
from platform_core.models import ModelRoute, Project
from platform_core.settings import SettingsService

logger = logging.getLogger("gateway.model_app")

_SESSION_ID_HEADER = "x-deepseek-harness-session-id"
_SESSION_ID_MAX = 128
#: How often the lifespan asks the scheduler to expire stale running leases
#: and mirrors that into the durable rows (spec §9.2).
_SCHEDULER_SWEEP_SECONDS = 15.0


def _session_id(request: Request) -> str | None:
    value = request.headers.get(_SESSION_ID_HEADER)
    if value is None:
        return None
    # SQLite does not enforce column lengths; truncate at the edge so an
    # oversize header cannot fail only in production (String(128)).
    return value[:_SESSION_ID_MAX] or None


#: Storage failures that must fail closed. Under SQLAlchemy 2.1 + asyncpg,
#: connection-level problems (DNS failure, refused connection, timeout) surface
#: as raw ``OSError`` subclasses -- ``socket.gaierror``, ``ConnectionRefusedError``,
#: ``TimeoutError`` -- not as ``SQLAlchemyError``. Catching only the latter leaks
#: a stopped Postgres through as the generic 502 envelope.
_STORAGE_ERRORS = (SQLAlchemyError, OSError)


def _storage_unavailable(request: Request, exc: Exception) -> ApiError:
    """Build the fail-closed 503 for any storage-layer failure.

    One shape for every call site so an outage never depends on which layer
    noticed it. Redacted: only the server request id and the exception type
    are logged, never the statement, table, DSN, or password.
    """
    logger.warning(
        "storage unavailable request_id=%s error=%s",
        request_id_of(request),
        type(exc).__name__,
    )
    return ApiError(503, "api_error", "platform storage is unavailable")


class _InFlightHandle:
    """Admission handle wrapper that closes the in-flight window on release."""

    def __init__(self, inner: AdmissionHandle, scheduler: Scheduler, lease_id: uuid.UUID) -> None:
        self._inner = inner
        self._scheduler = scheduler
        self.lease_id = lease_id

    async def heartbeat(self) -> None:
        await self._inner.heartbeat()

    async def release(self, reason: str = "turn_end") -> None:
        self._scheduler.end_request(self.lease_id)
        await self._inner.release(reason)


def sse_error(exc: ApiError, *, protocol: str) -> bytes:
    """Render an error that happened after a 200 was already committed.

    The client is mid-stream in its own protocol, so the error has to use that
    protocol's event shape; a bare HTTP error would never reach it.
    """

    if protocol == "anthropic-messages":
        payload = {
            "type": "error",
            "error": {
                "type": "rate_limit_error" if exc.status_code == 429 else "api_error",
                "message": exc.message,
                "code": exc.code,
            },
        }
        return f"event: error\ndata: {json.dumps(payload)}\n\n".encode()
    payload = {
        "error": {
            "message": exc.message,
            "type": "insufficient_quota" if exc.status_code == 429 else "api_error",
            "code": exc.code,
        }
    }
    return f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode()


def create_model_app(services: GatewayServices) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        scheduler = services.scheduler
        sweep_task: asyncio.Task[None] | None = None
        if scheduler is not None:
            # The settings row is runtime-authoritative (spec §14.2); the
            # config value only seeds the scheduler before this read.
            async with services.sessionmaker() as db:
                slots = await SettingsService(db).get(
                    "scheduler.total_slots", services.config.scheduler_total_slots
                )
            scheduler.set_total_slots(int(slots))
            # Running leases outlive a restart (spec §9.3): re-register them
            # before serving so their slots are counted and their stale
            # heartbeats still expire. Queued requests are deliberately lost.
            async with services.sessionmaker() as db:
                recovered = await LeaseStore(db).recover_running()
            for lease in recovered:
                scheduler.restore_running(
                    RunningLease(
                        lease_id=lease.id,
                        user_id=str(lease.user_id),
                        project_id=str(lease.project_id),
                        group_id=str(lease.group_id),
                        session_id=lease.session_id,
                        route_id=str(lease.model_route_id or ""),
                        weight=1,
                        started_at=time.monotonic(),
                        last_heartbeat=time.monotonic(),
                    )
                )

            async def sweep_expired_leases() -> None:
                while True:
                    await asyncio.sleep(_SCHEDULER_SWEEP_SECONDS)
                    expired = scheduler.expire_stale()
                    if not expired:
                        continue
                    async with services.sessionmaker() as db:
                        store = LeaseStore(db)
                        for lease_id in expired:
                            await store.mark_expired(lease_id)
                        await db.commit()

            sweep_task = asyncio.create_task(sweep_expired_leases())
        try:
            yield
        finally:
            if sweep_task is not None:
                sweep_task.cancel()
                await asyncio.gather(sweep_task, return_exceptions=True)
            await services.http.aclose()
            if services.owns_engine:
                await services.engine.dispose()

    app = FastAPI(title="DSH Model Gateway", lifespan=lifespan)
    install_edge(app)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/gw/v1/models")
    @app.get("/gw/openai/v1/models")
    async def list_models(request: Request) -> dict[str, object]:
        raw = extract_presented_key(dict(request.headers))
        try:
            async with services.sessionmaker() as db:
                context = await authenticate_key(db, raw)
                routes = await allowed_models(db, context.project_id)
        except _STORAGE_ERRORS as exc:
            # Same fail-closed shape as _prepare: a storage outage or bad
            # credentials must not surface as the generic 502 envelope.
            raise _storage_unavailable(request, exc) from exc
        # Project only safe fields: the ORM rows carry the encrypted upstream
        # key and base URL, which must never be serialized wholesale.
        return {
            "object": "list",
            "data": [
                {
                    "id": route.key,
                    "object": "model",
                    "owned_by": "platform",
                    "context_window": route.context_window,
                }
                for route in routes
            ],
        }

    async def _prepare(
        request: Request, body: bytes
    ) -> tuple[KeyContext, ModelRoute, dict[str, Any]]:
        raw = extract_presented_key(dict(request.headers))
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise ApiError(400, "invalid_request_error", "body must be JSON") from exc
        if not isinstance(payload, dict):
            raise ApiError(400, "invalid_request_error", "body must be a JSON object")
        model = payload.get("model")
        if not isinstance(model, str) or not model:
            raise ApiError(400, "invalid_request_error", "model is required")
        try:
            async with services.sessionmaker() as db:
                context = await authenticate_key(db, raw)
                route = await resolve_route(db, context.project_id, model)
                project = await db.get(Project, context.project_id)
                if project is None:
                    raise ApiError(403, "permission_error")
                decision = await check_quota(db, project)
                if not decision.allowed:
                    await record_rejection(
                        db,
                        request_id=request_id_of(request),
                        instance_id=context.instance_id,
                        user_id=context.user_id,
                        project_id=context.project_id,
                        group_id=context.group_id,
                        session_id=_session_id(request),
                        model_route=route,
                        status="quota_rejected",
                        http_status=429,
                        reason="quota_exhausted",
                    )
                    await db.commit()
                    decision.reject()
        except _STORAGE_ERRORS as exc:
            # Fail closed: no request forwards without resolved key and
            # quota state (spec 8.7).
            raise _storage_unavailable(request, exc) from exc
        return context, route, payload

    def _upstream_key(route: ModelRoute) -> str | None:
        # An empty key is an explicit operator choice: internal upstreams
        # (local vLLM/SGLang) take no credentials, so forward without one.
        # A stored-but-unreadable key still fails closed.
        if not route.upstream_api_key_encrypted:
            return None
        try:
            return services.box.decrypt(route.upstream_api_key_encrypted)
        except (ValueError, InvalidTag) as exc:
            # Corruption or a wrong master key: generic message, no detail.
            raise ApiError(502, "api_error", "upstream key is not usable") from exc

    async def _finalize(
        context: KeyContext,
        route: ModelRoute,
        usage: Usage,
        *,
        request_id: str,
        session_id: str | None,
        status: str,
        http_status: int,
        first_token_ms: float | None,
        latency_ms: float | None,
    ) -> None:
        # The guarded wrapper owns the session, the race savepoint, and the
        # never-break-the-response failure handling (spec 8.7).
        await finalize_guarded(
            services.sessionmaker,
            context,
            route,
            usage,
            request_id=request_id,
            session_id=session_id,
            status=status,
            http_status=http_status,
            first_token_ms=first_token_ms,
            latency_ms=latency_ms,
        )

    async def _recheck_quota(
        context: KeyContext,
        route: ModelRoute,
        request_id: str,
        session_id: str | None,
    ) -> None:
        """Re-check quota after the queue wait (spec §9.6).

        A turn can sit in the queue for minutes and another request can spend
        the month's budget meanwhile, so the pre-check that admitted the
        request is not the last word.
        """

        async with services.sessionmaker() as db:
            project = await db.get(Project, context.project_id)
            if project is None:
                raise ApiError(403, "permission_error", "project is not active")
            if (await check_quota(db, project)).snapshot.exhausted:
                await record_rejection(
                    db,
                    request_id=request_id,
                    instance_id=context.instance_id,
                    user_id=context.user_id,
                    project_id=context.project_id,
                    group_id=context.group_id,
                    session_id=session_id,
                    model_route=route,
                    status="quota_rejected",
                    http_status=429,
                    reason="quota_exhausted_while_queued",
                )
                await db.commit()
                raise ApiError(429, "insufficient_quota", "quota exhausted while queued")

    def _track_in_flight(handle: AdmissionHandle) -> AdmissionHandle:
        """Mark the lease as having a request in flight while it is held.

        A running lease expires only when its heartbeat is stale *and* no
        request is in flight (spec §9.3), so this window is what stops a slow
        upstream from having its own slot expired underneath it.
        """

        scheduler = services.scheduler
        lease_id = getattr(handle, "lease_id", None)
        if scheduler is None or not isinstance(lease_id, uuid.UUID):
            return handle
        scheduler.begin_request(lease_id)
        return _InFlightHandle(handle, scheduler, lease_id)

    async def _relay_stream(
        upstream_request: httpx.Request,
        *,
        metered: MeteredParser,
        handle: AdmissionHandle,
        context: KeyContext,
        route: ModelRoute,
        request_id: str,
        session_id: str | None,
        started: float,
        total_timeout: float,
    ) -> Response:
        """Relay an already-admitted streaming turn.

        The status is the upstream's, because nothing has been committed yet:
        a connect failure is still an ordinary 502 here.
        """

        try:
            upstream = await services.http.send(upstream_request, stream=True)
        except httpx.HTTPError:
            await handle.release()
            await _finalize(
                context,
                route,
                Usage(),
                request_id=request_id,
                session_id=session_id,
                status="error",
                http_status=502,
                first_token_ms=None,
                latency_ms=(time.monotonic() - started) * 1000,
            )
            raise ApiError(502, "api_error", "upstream request failed") from None
        except BaseException:
            # Any other send failure (internal error, cancellation): release
            # the slot and let the error propagate; the session owns the
            # handle only once send succeeds.
            with CancelScope(shield=True):
                await handle.release()
            raise

        status = "ok" if upstream.status_code < 400 else "error"
        session = StreamSession(
            upstream,
            metered,
            finalize=_finalize,
            handle=handle,
            context=context,
            route=route,
            request_id=request_id,
            session_id=session_id,
            started=started,
            status=status,
            total_timeout=total_timeout,
        )
        headers = upstream_response_headers(upstream, request_id, "text/event-stream")
        headers["cache-control"] = "no-cache"
        return GuardedStreamResponse(
            session.relay(),
            cleanup=session.fallback,
            status_code=upstream.status_code,
            headers=headers,
        )

    def _queued_stream(
        admitted: StreamingWait,
        *,
        request: Request,
        upstream_request: httpx.Request,
        metered: MeteredParser,
        context: KeyContext,
        route: ModelRoute,
        protocol: str,
        request_id: str,
        session_id: str | None,
        started: float,
        total_timeout: float,
    ) -> Response:
        """Answer 200 immediately, keep the queued client alive, then relay.

        Once the first keepalive byte is out the status is committed, so every
        later failure (queue timeout, quota re-check, upstream connect) has to
        travel in-band as a protocol error event (§8.5). A queue timeout has
        already written its single ``queue_timeout`` usage row inside
        admission, so this path must not finalize again.
        """

        state: dict[str, Any] = {"session": None, "released": False}

        async def body() -> AsyncIterator[bytes]:
            handle: AdmissionHandle | None = None
            try:
                async for kind, value in admitted:
                    if kind == "keepalive":
                        yield cast("bytes", value)
                        continue
                    handle = cast("AdmissionHandle", value)
                assert handle is not None
                handle = _track_in_flight(handle)
                await _recheck_quota(context, route, request_id, session_id)
                upstream = await services.http.send(upstream_request, stream=True)
            except ApiError as exc:
                yield sse_error(exc, protocol=protocol)
                if handle is not None:
                    state["released"] = True
                    await handle.release(reason="queued_turn_rejected")
                return
            except httpx.HTTPError:
                await _finalize(
                    context,
                    route,
                    Usage(),
                    request_id=request_id,
                    session_id=session_id,
                    status="error",
                    http_status=502,
                    first_token_ms=None,
                    latency_ms=(time.monotonic() - started) * 1000,
                )
                if handle is not None:
                    state["released"] = True
                    await handle.release(reason="upstream_send_failed")
                yield sse_error(
                    ApiError(502, "api_error", "upstream request failed"), protocol=protocol
                )
                return
            except BaseException:
                if handle is not None:
                    state["released"] = True
                    await handle.release(reason="queued_turn_cancelled")
                raise

            status = "ok" if upstream.status_code < 400 else "error"
            session = StreamSession(
                upstream,
                metered,
                finalize=_finalize,
                handle=handle,
                context=context,
                route=route,
                request_id=request_id,
                session_id=session_id,
                started=started,
                status=status,
                total_timeout=total_timeout,
            )
            state["session"] = session
            async for chunk in session.relay():
                yield chunk

        async def cleanup() -> None:
            session: StreamSession | None = state["session"]
            if session is not None:
                # Normal end, timeout, or disconnect: the session owns the
                # upstream, the usage row, and the handle.
                await session.fallback()
                return
            if state["released"]:
                return
            # The relay never started: the turn may still be queued. Cancel
            # the wait so admission's cancellation path releases the lease
            # instead of holding a slot nobody will use.
            state["released"] = True
            await admitted.cancel()

        return GuardedStreamResponse(
            body(),
            cleanup=cleanup,
            status_code=200,
            headers={
                "content-type": "text/event-stream",
                "cache-control": "no-cache",
                "x-platform-request-id": request_id,
            },
        )

    async def _forward(
        request: Request,
        body: bytes,
        payload: dict[str, Any],
        context: KeyContext,
        route: ModelRoute,
        protocol: str,
    ) -> Response:
        request_id = request_id_of(request)
        session_id = _session_id(request)
        # Build the upstream request before admission. A route whose key cannot
        # be decrypted is a 502 that needs no slot; failing here also keeps the
        # queued-stream path from having to unwind a response that already
        # sent 200 and keepalives.
        parser: AnthropicUsageParser | OpenAIUsageParser
        if protocol == "anthropic-messages":
            parser = AnthropicUsageParser()
            upstream_request = build_anthropic_request(
                base_url=route.upstream_base_url,
                upstream_key=_upstream_key(route),
                body=body,
                incoming_headers=dict(request.headers),
                request_id=request_id,
            )
        else:
            parser = OpenAIUsageParser()
            upstream_request = build_openai_request(
                base_url=route.upstream_base_url,
                upstream_key=_upstream_key(route),
                body=body,
                request_id=request_id,
            )
        metered = MeteredParser(parser, request_id)
        started = time.monotonic()
        total_timeout = services.config.upstream_total_timeout_seconds

        streaming = bool(payload.get("stream"))
        admitted = await services.admission.acquire(
            context,
            session_id,
            route,
            streaming=streaming,
            request_id=request_id,
        )
        handle: AdmissionHandle
        if isinstance(admitted, StreamingWait):
            # The turn is queued. Give the scheduler one keepalive interval to
            # admit it before committing to a 200: a request that starts
            # immediately keeps its real status code and error path, and only
            # a turn that actually waits switches to in-band keepalives.
            fast = await admitted.result_within(services.config.queue_keepalive_seconds)
            if fast is None:
                return _queued_stream(
                    admitted,
                    request=request,
                    upstream_request=upstream_request,
                    metered=metered,
                    context=context,
                    route=route,
                    protocol=protocol,
                    request_id=request_id,
                    session_id=session_id,
                    started=started,
                    total_timeout=total_timeout,
                )
            handle = fast
        else:
            handle = admitted
        handle = _track_in_flight(handle)

        if streaming:
            return await _relay_stream(
                upstream_request,
                metered=metered,
                handle=handle,
                context=context,
                route=route,
                request_id=request_id,
                session_id=session_id,
                started=started,
                total_timeout=total_timeout,
            )
        try:
            try:
                async with asyncio.timeout(total_timeout):
                    upstream = await services.http.send(upstream_request, stream=True)
                    try:
                        content = await read_capped(upstream, RESPONSE_LIMIT)
                    finally:
                        with CancelScope(shield=True):
                            await upstream.aclose()
            except ResponseTooLarge:
                await _finalize(
                    context,
                    route,
                    Usage(),
                    request_id=request_id,
                    session_id=session_id,
                    status="error",
                    http_status=502,
                    first_token_ms=None,
                    latency_ms=(time.monotonic() - started) * 1000,
                )
                raise ApiError(502, "api_error", "upstream response too large") from None
            except (httpx.HTTPError, TimeoutError):
                await _finalize(
                    context,
                    route,
                    Usage(),
                    request_id=request_id,
                    session_id=session_id,
                    status="error",
                    http_status=502,
                    first_token_ms=None,
                    latency_ms=(time.monotonic() - started) * 1000,
                )
                raise ApiError(502, "api_error", "upstream request failed") from None
            metered.feed(content)
            usage = metered.finish()
            status = "ok" if upstream.status_code < 400 else "error"
            await _finalize(
                context,
                route,
                usage,
                request_id=request_id,
                session_id=session_id,
                status=status,
                http_status=upstream.status_code,
                first_token_ms=None,
                latency_ms=(time.monotonic() - started) * 1000,
            )
            return Response(
                content=content,
                status_code=upstream.status_code,
                headers=upstream_response_headers(upstream, request_id, "application/json"),
            )
        finally:
            await handle.release()

    @app.post("/gw/anthropic/v1/messages")
    async def anthropic_messages(request: Request) -> Response:
        body = await read_limited(request)
        context, route, payload = await _prepare(request, body)
        return await _forward(request, body, payload, context, route, "anthropic-messages")

    @app.post("/gw/openai/v1/chat/completions")
    async def openai_chat(request: Request) -> Response:
        body = await read_limited(request)
        context, route, payload = await _prepare(request, body)
        return await _forward(request, body, payload, context, route, "openai-chat")

    @app.post("/gw/anthropic/v1/files")
    @app.get("/gw/anthropic/v1/files/{file_id}")
    async def anthropic_files(request: Request) -> Response:
        # Read the path param directly so the POST route does not expose it
        # as a query parameter.
        file_id: str | None = request.path_params.get("file_id")
        request_id = request_id_of(request)
        raw = extract_presented_key(dict(request.headers))
        content = await read_limited(request) if request.method == "POST" else None
        suffix = f"/files/{quote(file_id, safe='')}" if file_id else "/files"
        try:
            async with services.sessionmaker() as db:
                context = await authenticate_key(db, raw)
                requested = request.headers.get("x-platform-model", "").strip()
                if requested:
                    route = await resolve_route(db, context.project_id, requested)
                else:
                    candidates = [
                        item
                        for item in await allowed_models(db, context.project_id)
                        if item.protocol == "anthropic-messages"
                    ]
                    if not candidates:
                        raise ApiError(403, "model_not_allowed", "project has no Anthropic route")
                    route = candidates[0]
                # Files consume no model tokens: an audit/metadata event only
                # (spec 8.1), never a usage row.
                await audit_record(
                    db,
                    action="gateway.files",
                    actor_type="system",
                    target_type="project",
                    target_id=str(context.project_id),
                    detail={
                        "request_id": request_id,
                        "model": route.key,
                        "method": request.method,
                        "file_id": file_id or "",
                    },
                )
                await db.commit()
        except _STORAGE_ERRORS as exc:
            raise _storage_unavailable(request, exc) from exc
        upstream_request = files_request(
            request.method,
            route.upstream_base_url,
            suffix,
            upstream_key=_upstream_key(route),
            incoming_headers=dict(request.headers),
            request_id=request_id,
            content=content,
        )
        started = time.monotonic()
        try:
            upstream = await services.http.send(upstream_request, stream=True)
        except httpx.HTTPError:
            raise ApiError(502, "api_error", "upstream request failed") from None

        async def _files_cleanup() -> None:
            if not upstream.is_closed:
                with CancelScope(shield=True):
                    await upstream.aclose()

        return GuardedStreamResponse(
            passthrough(
                upstream,
                started=started,
                total_timeout=services.config.upstream_total_timeout_seconds,
                request_id=request_id,
            ),
            cleanup=_files_cleanup,
            status_code=upstream.status_code,
            headers=upstream_response_headers(upstream, request_id, "application/octet-stream"),
        )

    return app


def build_scheduler(config: PlatformConfig) -> Scheduler:
    """Seed the in-process scheduler from configuration.

    The slot count is only a seed: the lifespan overwrites it from the
    settings row, which is runtime-authoritative (spec §14.2).
    """

    return Scheduler(
        total_slots=config.scheduler_total_slots,
        default_cap=config.scheduler_default_cap,
    )


def model_app() -> FastAPI:
    """Uvicorn factory for the public gateway listener."""

    config = get_config()
    return create_model_app(build_gateway_services(config, scheduler=build_scheduler(config)))
