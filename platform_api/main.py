"""Application factories for the two network-isolated API listeners.

The public app (portal, admin, forward-auth, supervisor) and the internal
app (M3 control-route skeleton) are built from a shared :class:`Services`
graph and served as separate uvicorn processes by :mod:`platform_api.serve`.
``create_app`` remains as the backward-compatible single-app entry point.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from platform_api.api import (
    admin_audit,
    admin_catalog,
    admin_conversations,
    admin_groups,
    admin_instances,
    admin_leases,
    admin_project_keys,
    admin_project_runtime,
    admin_projects,
    admin_skill_deps,
    admin_usage,
    admin_users,
    admin_wheels,
    auth,
    integration,
    internal_public,
    portal,
)
from platform_api.api import internal_app as internal_routes
from platform_api.security.csrf import CSRFMiddleware
from platform_api.security.passwords import hash_password
from platform_api.security.ratelimit import SlidingWindowLimiter
from platform_api.services.activity import ActivityStore
from platform_api.services.audit import record
from platform_api.services.docker_runtime import DockerRuntime
from platform_api.services.instances import InstanceService, OpenResult
from platform_api.services.plugin_probe import (
    PluginProbe,
    plugin_acquisition_sweep,
    plugin_acquisition_watchdog,
)
from platform_api.services.skill_deps import skill_deps_sweep, skill_deps_watchdog
from platform_api.services.supervisor import InstanceSupervisor
from platform_api.services.tasks import TaskRegistry
from platform_api.services.traefik import write_shared
from platform_core.config import PlatformConfig, get_config, load_platform_yaml
from platform_core.crypto import SecretBox
from platform_core.db import make_engine, make_sessionmaker
from platform_core.errors import REQUEST_ID_HEADER, ApiError, error_body
from platform_core.models import Instance, Project, User
from platform_core.settings import SettingsService

# The image copies the built SPA next to this module; local runs point at the
# workspace build instead so the served bundle is never stale.
STATIC_DIR = Path(os.environ.get("DSHP_STATIC_DIR") or Path(__file__).parent / "static")
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")


def _request_id(raw: str | None) -> str:
    """Accept a caller-supplied correlation id only if it is safe to echo.

    The value goes into a response header and into logs, so an unvalidated one
    would allow header or log injection. Anything unsafe is replaced.
    """
    if raw is not None and _REQUEST_ID_RE.fullmatch(raw):
        return raw
    return uuid.uuid4().hex


async def seed_admin(
    config: PlatformConfig,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    if not config.admin_password:
        return
    async with sessionmaker() as db:
        existing = await db.scalar(select(User).where(User.username == config.admin_username))
        if existing is not None:
            return
        user = User(
            username=config.admin_username,
            display_name="Administrator",
            password_hash=hash_password(config.admin_password),
            role="admin",
            must_change_password=config.admin_force_password_change,
        )
        db.add(user)
        await db.flush()
        await record(
            db,
            action="user.bootstrap_admin",
            actor_type="system",
            target_type="user",
            target_id=str(user.id),
            detail={"username": user.username},
        )
        await db.commit()


class _UnavailableInstanceService:
    """Returned when Docker is unreachable; instance controls yield 503."""

    async def open(self, user: User, project: Project) -> OpenResult:
        raise ApiError(503, "docker_unavailable")

    async def stop(self, instance: Instance, *, revoke_keys: bool = True) -> None:
        raise ApiError(503, "docker_unavailable")


@dataclass
class Services:
    """The shared service graph, built once per process before the app exists."""

    config: PlatformConfig
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    secret_box: SecretBox
    activity: ActivityStore
    tasks: TaskRegistry
    http: httpx.AsyncClient
    docker: DockerRuntime | None
    instance_service: InstanceService | _UnavailableInstanceService
    plugin_probe: PluginProbe | None
    owns_engine: bool


def build_services(
    config: PlatformConfig,
    engine: AsyncEngine | None = None,
    *,
    with_docker: bool = True,
) -> Services:
    owns_engine = engine is None
    app_engine = engine or make_engine(config.database_url)
    sessionmaker = make_sessionmaker(app_engine)
    box = SecretBox(config.master_key)
    activity = ActivityStore(redis=None)
    tasks = TaskRegistry()
    http = httpx.AsyncClient()
    runtime: DockerRuntime | None = None
    probe: PluginProbe | None = None
    if with_docker:
        try:
            import docker

            client = docker.from_env()
            runtime = DockerRuntime(client)
            # The probe owns its own throwaway-container run path; it only
            # shares the client. docker.from_env() reads local config and does
            # NOT ping, so an unreachable daemon is detected on the probe's
            # first API call and recorded as a retryable probe_unavailable
            # error by the acquisition task.
            probe = PluginProbe(client, config)
        except Exception:
            runtime = None
            probe = None
    service: InstanceService | _UnavailableInstanceService
    if runtime is None:
        service = _UnavailableInstanceService()
    else:
        service = InstanceService(
            sessionmaker=sessionmaker,
            engine=app_engine,
            config=config,
            docker=runtime,
            tasks=tasks,
            http_client=http,
            box=box,
            traefik_dir=Path(config.traefik_dynamic_dir),
        )
    return Services(
        config=config,
        engine=app_engine,
        sessionmaker=sessionmaker,
        secret_box=box,
        activity=activity,
        tasks=tasks,
        http=http,
        docker=runtime,
        instance_service=service,
        plugin_probe=probe,
        owns_engine=owns_engine,
    )


PLUGIN_WATCHDOG_TASK_NAME = "plugin-acquisition-watchdog"


async def start_plugin_durability(services: Services) -> asyncio.Task[None] | None:
    """Run startup recovery and start the plugin watchdog (catalog §5.6).

    Gated on a constructed probe: acquisition needs the container runtime, and
    this also keeps the sweep and watchdog out of test apps built without
    Docker. Returns the watchdog task for :func:`stop_plugin_durability`
    (``None`` when durability is not enabled).
    """
    if services.plugin_probe is None:
        return None
    await plugin_acquisition_sweep(
        services.sessionmaker,
        services.tasks,
        services.config,
        services.secret_box,
        services.http,
        services.plugin_probe,
    )
    return asyncio.create_task(
        plugin_acquisition_watchdog(services.sessionmaker, services.tasks),
        name=PLUGIN_WATCHDOG_TASK_NAME,
    )


async def stop_plugin_durability(task: asyncio.Task[None] | None) -> None:
    """Cancel the plugin watchdog and wait for it to unwind cleanly."""
    if task is None:
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _install_common(app: FastAPI, services: Services) -> None:
    """Wire state, security middleware, error envelopes, and the health probe."""
    app.state.services = services
    app.state.config = services.config
    app.state.engine = services.engine
    app.state.sessionmaker = services.sessionmaker
    app.state.secret_box = services.secret_box
    app.state.activity = services.activity
    app.state.tasks = services.tasks
    app.state.http_client = services.http
    app.state.docker = services.docker
    app.state.instance_service = services.instance_service
    app.state.plugin_probe = services.plugin_probe
    # Login is limited per client address and per username, as the spec requires.
    app.state.login_ip_limiter = SlidingWindowLimiter(limit=20, window_seconds=60)
    app.state.login_user_limiter = SlidingWindowLimiter(limit=10, window_seconds=60)
    # Password confirmation is limited per user so a stolen session cannot
    # brute-force the current password.
    app.state.reauth_limiter = SlidingWindowLimiter(limit=5, window_seconds=60)
    app.add_middleware(CSRFMiddleware, public_authority=services.config.public_authority)

    @app.middleware("http")
    async def plugin_upload_size_middleware(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # Reject on Content-Length BEFORE the route's UploadFile dependency
        # spools the body (finding 8). Registered inside request_id_middleware
        # so the rejection body carries the request id.
        rejected = admin_catalog.reject_oversized_plugin_upload(request)
        if rejected is not None:
            return rejected
        return await call_next(request)

    @app.middleware("http")
    async def request_id_middleware(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request.state.request_id = _request_id(request.headers.get(REQUEST_ID_HEADER))
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request.state.request_id
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(exc, getattr(request.state, "request_id", "")),
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if request.url.path.startswith(("/api/", "/internal/")):
            code = "not_found" if exc.status_code == 404 else "http_error"
            return JSONResponse(
                status_code=exc.status_code,
                content=error_body(
                    ApiError(exc.status_code, code, str(exc.detail)),
                    getattr(request.state, "request_id", ""),
                ),
            )
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "request validation failed",
                    "request_id": getattr(request.state, "request_id", ""),
                    "fields": [
                        {"loc": list(item["loc"]), "type": item["type"], "msg": item["msg"]}
                        for item in exc.errors()
                    ],
                }
            },
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}


def _install_static(app: FastAPI) -> None:
    # Read the module global at call time so tests (and any embedder) can point
    # the SPA at a different directory before the app is built.
    static_dir = Path(globals()["STATIC_DIR"])
    if not static_dir.joinpath("index.html").exists():
        return
    assets = static_dir / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/admin/{path:path}", include_in_schema=False)
    async def admin_spa(path: str) -> FileResponse:
        return FileResponse(static_dir / "index.html")

    @app.get("/{path:path}", include_in_schema=False)
    async def portal_spa(path: str) -> FileResponse:
        # Match the first segment so bare "/api" and "/internal" 404 too,
        # and so a missing assets mount cannot answer a script request
        # with HTML.
        if path.split("/", 1)[0] in {"api", "internal", "assets"}:
            raise ApiError(404, "not_found")
        return FileResponse(static_dir / "index.html")


def create_public_app(services: Services) -> FastAPI:
    cfg = services.config

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # The shared Traefik file is already written at construction time;
        # repeating blocking file I/O here would stall the event loop.
        seed = load_platform_yaml(cfg.platform_yaml).get("settings", {})
        async with services.sessionmaker() as db:
            await SettingsService(db).seed(seed)
            await db.commit()
        await seed_admin(cfg, services.sessionmaker)
        # Skill deps durability (catalog §5.6): recover stranded pending rows
        # at startup, then watch for attempts that exceed the fetch horizon.
        # Independent of Docker — wheel resolution needs no container runtime.
        await skill_deps_sweep(services.sessionmaker, services.tasks, cfg)
        deps_watchdog = asyncio.create_task(
            skill_deps_watchdog(services.sessionmaker), name="skill-deps-watchdog"
        )
        # Plugin acquisition durability (catalog §5.6). `start_plugin_durability`
        # is gated on a constructed probe, so a test app built without Docker
        # runs neither the sweep nor the watchdog.
        plugin_watchdog = await start_plugin_durability(services)
        supervisor: InstanceSupervisor | None = None
        if services.docker is not None:
            # A reachable Docker implies build_services constructed the real
            # InstanceService, so the union narrows safely here.
            supervisor = InstanceSupervisor(
                instance_service=cast(InstanceService, services.instance_service),
                sessionmaker=services.sessionmaker,
                activity=services.activity,
                docker=services.docker,
                tasks=services.tasks,
                idle_timeout_seconds=int(seed.get("scheduler.idle_timeout_seconds", 1800)),
                stuck_seconds=cfg.instance_stuck_seconds,
            )
            await supervisor.start()
        yield
        deps_watchdog.cancel()
        await asyncio.gather(deps_watchdog, return_exceptions=True)
        await stop_plugin_durability(plugin_watchdog)
        if supervisor is not None:
            await supervisor.stop()
        await services.tasks.cancel_all()
        await services.http.aclose()
        if services.owns_engine:
            await services.engine.dispose()

    # The interactive API surface is a development convenience; a production
    # deployment must not publish the admin API schema to anonymous callers.
    public_docs = cfg.environment != "production"
    app = FastAPI(
        title="DSH Platform",
        lifespan=lifespan,
        docs_url="/docs" if public_docs else None,
        redoc_url="/redoc" if public_docs else None,
        openapi_url="/openapi.json" if public_docs else None,
    )
    _install_common(app, services)
    app.include_router(auth.router)
    app.include_router(admin_users.router)
    app.include_router(admin_groups.router)
    app.include_router(admin_projects.router)
    app.include_router(admin_project_keys.router)
    app.include_router(admin_project_runtime.router)
    app.include_router(admin_catalog.router)
    app.include_router(admin_skill_deps.router)
    app.include_router(admin_wheels.router)
    app.include_router(admin_usage.router)
    app.include_router(admin_instances.router)
    app.include_router(admin_leases.router)
    app.include_router(admin_conversations.router)
    app.include_router(admin_audit.router)
    app.include_router(portal.router)
    # The machine entry is public-app only: the internal listener never carries
    # lifecycle routes, and the integration path must be reachable from the
    # edge with a Bearer key.
    app.include_router(integration.router)
    # Forward-auth stays public: Traefik's write_shared routes it here.
    app.include_router(internal_public.router)
    _install_static(app)
    # Traefik picks up the shared routing file at construction time so the
    # config exists even when the ASGI lifespan never runs (e.g. in tests).
    Path(cfg.traefik_dynamic_dir).mkdir(parents=True, exist_ok=True)
    write_shared(Path(cfg.traefik_dynamic_dir), public_host=cfg.public_bind)
    return app


def create_internal_app(services: Services) -> FastAPI:
    """Internal control listener, network-isolated from the public app.

    Carries the instance-facing control routes (policy snapshot, event ingest,
    plugin status) and the health probe. No CSRF middleware: callers are
    same-network services, not browsers, and they authenticate with an
    instance bearer plus a body signature. Production config forbids wildcard
    binds, so this port never faces an untrusted network.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield

    app = FastAPI(
        title="DSH Platform Internal",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.services = services
    app.state.config = services.config
    app.state.sessionmaker = services.sessionmaker
    app.state.secret_box = services.secret_box

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        # No request-id middleware on this app; the inbound header value (or
        # the empty "no id available" sentinel) goes into the JSON body only,
        # never into a response header, so it cannot inject headers or logs.
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(exc, request.headers.get(REQUEST_ID_HEADER, "")),
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(internal_routes.router)
    return app


def create_app(
    config: PlatformConfig | None = None,
    engine: AsyncEngine | None = None,
) -> FastAPI:
    """Backward-compatible entry point: the public app over a fresh service graph."""
    return create_public_app(build_services(config or get_config(), engine))


def public_app() -> FastAPI:
    """Uvicorn factory for the public listener (portal/admin/forward-auth)."""
    return create_public_app(build_services(get_config(), with_docker=True))


def internal_app() -> FastAPI:
    """Uvicorn factory for the internal listener (M3 control routes)."""
    return create_internal_app(build_services(get_config(), with_docker=False))
