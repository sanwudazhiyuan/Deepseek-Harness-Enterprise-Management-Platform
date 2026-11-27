"""Project-scoped machine entry for external systems (spec §7.2, Appendix A).

Every route here is Bearer-only: the caller presents a project API key and acts
as that project's service account. The session cookie is never read, so an
ambient browser session cannot authorize M2M traffic, and a key can only ever
address its own project's instance.

The caller then uses ``/dsh/<public-id>/`` with the same Bearer key. Traefik's
ForwardAuth accepts the key for that instance and injects the dsh cookie, so
the external system speaks dsh's own protocol; the platform only provisions,
authorizes, and manages the lifecycle.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.deps import DbSession, request_meta
from platform_api.services.audit import record
from platform_api.services.entitlements import can_access_project
from platform_api.services.project_keys import ensure_service_user, resolve_key
from platform_api.services.quota import snapshot
from platform_core.errors import ApiError
from platform_core.models import Instance, Project, ProjectApiKey, User
from platform_core.timeutil import utcnow

router = APIRouter(prefix="/api/integration", tags=["integration"])


async def require_project_key(
    request: Request,
    db: DbSession,
) -> tuple[ProjectApiKey, Project, User]:
    """Resolve ``Authorization: Bearer <project key>`` to its project and account.

    A revoked or unknown key is a 401; an archived or unauthorized project is a
    403. The service account's group membership is re-synchronised first, and
    the authorization is then checked here rather than left to the instance
    service, so a stranded service account produces a clean 403 instead of an
    unhandled entitlement failure.
    """
    scheme, _, raw = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not raw.strip():
        raise ApiError(401, "authentication_required")
    resolved = await resolve_key(db, raw.strip())
    if resolved is None:
        raise ApiError(401, "invalid_api_key")
    key, project, _service_user = resolved
    if project.status != "active":
        raise ApiError(403, "project_forbidden")
    service_user = await ensure_service_user(db, project)
    if not await can_access_project(db, service_user, project.id):
        raise ApiError(403, "project_forbidden")
    return key, project, service_user


async def _own_instance(
    db: AsyncSession, project: Project, service_user: User
) -> Instance | None:
    return await db.scalar(
        select(Instance).where(
            Instance.user_id == service_user.id,
            Instance.project_id == project.id,
        )
    )


@router.post("/open")
async def open_instance(
    request: Request,
    db: DbSession,
    auth: Annotated[tuple[ProjectApiKey, Project, User], Depends(require_project_key)],
) -> JSONResponse:
    key, project, service_user = auth
    result = await request.app.state.instance_service.open(service_user, project)
    key.last_used_at = utcnow()
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="instance.start",
        actor_type="system",
        target_type="project",
        target_id=str(project.id),
        detail={
            "public_id": result.public_id,
            "service_user_id": str(service_user.id),
            "by": "integration",
        },
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    payload: dict[str, object] = {
        "public_id": result.public_id,
        "state": result.state,
        # The portal status path requires a session cookie; M2M callers must
        # poll the Bearer-authenticated mirror instead.
        "status_url": "/api/integration/instance",
    }
    if result.status_code == 200:
        payload["url"] = result.url
    return JSONResponse(status_code=result.status_code, content=payload)


@router.get("/instance")
async def instance_state(
    db: DbSession,
    auth: Annotated[tuple[ProjectApiKey, Project, User], Depends(require_project_key)],
) -> dict[str, object]:
    _key, project, service_user = auth
    instance = await _own_instance(db, project, service_user)
    if instance is None:
        raise ApiError(404, "instance_not_found")
    quota = await snapshot(db, project)
    return {
        "public_id": str(instance.public_id),
        "project": {"id": str(project.id), "key": project.key, "name": project.name},
        "quota": {
            "period_start": quota.period_start.isoformat(),
            "token_limit": quota.token_limit,
            "token_used": quota.token_used,
            "reset_at": quota.reset_at.isoformat(),
            "exhausted": quota.exhausted,
        },
        "instance": {
            "state": instance.state,
            "started_at": instance.started_at.isoformat() if instance.started_at else None,
            "error": (
                {"code": instance.error_code, "detail": instance.error_detail}
                if instance.state == "error"
                else None
            ),
        },
        "links": {"open": f"/dsh/{instance.public_id}/"},
    }


@router.post("/stop", status_code=202)
async def stop_instance(
    request: Request,
    db: DbSession,
    auth: Annotated[tuple[ProjectApiKey, Project, User], Depends(require_project_key)],
) -> dict[str, object]:
    _key, project, service_user = auth
    instance = await _own_instance(db, project, service_user)
    if instance is None:
        raise ApiError(404, "instance_not_found")
    await request.app.state.instance_service.stop(instance)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="instance.stop",
        actor_type="system",
        target_type="project",
        target_id=str(project.id),
        detail={
            "public_id": str(instance.public_id),
            "service_user_id": str(service_user.id),
            "by": "integration",
        },
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return {"public_id": str(instance.public_id), "state": "stopping"}