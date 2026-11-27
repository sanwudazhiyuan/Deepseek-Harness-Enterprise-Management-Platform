"""User-facing portal APIs.

The portal is the same data as the admin console seen through a narrower lens:
a user may read only projects whose authorization groups they belong to. When
several of a user's groups grant the same project, the highest weight wins
(ties broken by group id) so the effective concurrency budget is stable.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.deps import CurrentUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_api.services.quota import snapshot
from platform_core.errors import ApiError
from platform_core.models import (
    Conversation,
    Instance,
    Project,
    ProjectGroup,
    UsageRecord,
    User,
    UserGroup,
)

router = APIRouter(prefix="/api/portal", tags=["portal"])

#: Queue state is decoration on the status page: never make the user wait on
#: it, and never let a hung gateway hold the request open.
_QUEUE_STATE_TIMEOUT = 2.0


async def accessible_projects(db: AsyncSession, user: User) -> list[tuple[Project, ProjectGroup]]:
    """Return each project the user may use, with its strongest group edge."""
    group_ids = (
        (await db.execute(select(UserGroup.group_id).where(UserGroup.user_id == user.id)))
        .scalars()
        .all()
    )
    if not group_ids:
        return []
    rows = (
        await db.execute(
            select(Project, ProjectGroup)
            .join(ProjectGroup, ProjectGroup.project_id == Project.id)
            .where(
                ProjectGroup.group_id.in_(group_ids),
                Project.status == "active",
            )
        )
    ).all()
    selected: dict[uuid.UUID, tuple[Project, ProjectGroup]] = {}
    for project, edge in rows:
        current = selected.get(project.id)
        if (
            current is None
            or edge.weight > current[1].weight
            or (edge.weight == current[1].weight and str(edge.group_id) < str(current[1].group_id))
        ):
            selected[project.id] = (project, edge)
    return sorted(selected.values(), key=lambda item: item[0].key)


async def require_project_access(
    db: AsyncSession, user: User, project_id: uuid.UUID
) -> tuple[Project, ProjectGroup]:
    for project, edge in await accessible_projects(db, user):
        if project.id == project_id:
            return project, edge
    raise ApiError(403, "project_forbidden")


@router.get("/projects")
async def list_projects(db: DbSession, user: CurrentUser) -> dict[str, object]:
    items: list[dict[str, Any]] = []
    for project, edge in await accessible_projects(db, user):
        quota = await snapshot(db, project)
        items.append(
            {
                "id": str(project.id),
                "key": project.key,
                "name": project.name,
                "description": project.description,
                "group": {"id": str(edge.group_id), "weight": edge.weight},
                "quota": {
                    "period_start": quota.period_start.isoformat(),
                    "token_limit": quota.token_limit,
                    "token_used": quota.token_used,
                    "reset_at": quota.reset_at.isoformat(),
                    "exhausted": quota.exhausted,
                },
            }
        )
    return {"items": items}


@router.get("/usage")
async def usage_summary(db: DbSession, user: CurrentUser) -> dict[str, object]:
    rows = (
        await db.execute(
            select(
                UsageRecord.project_id,
                func.sum(UsageRecord.quota_tokens),
                func.count(UsageRecord.id),
            )
            .where(UsageRecord.user_id == user.id)
            .group_by(UsageRecord.project_id)
        )
    ).all()
    projects = {project.id: project for project, _ in await accessible_projects(db, user)}
    items = []
    for project_id, tokens, requests in rows:
        project = projects.get(project_id)
        if project is None:
            continue
        items.append(
            {
                "project_id": str(project_id),
                "project_key": project.key,
                "project_name": project.name,
                "quota_tokens": int(tokens or 0),
                "requests": int(requests or 0),
            }
        )
    return {"items": items}


@router.get("/sessions")
async def recent_sessions(db: DbSession, user: CurrentUser) -> dict[str, object]:
    project_ids = [project.id for project, _ in await accessible_projects(db, user)]
    if not project_ids:
        return {"items": []}
    rows = (
        (
            await db.execute(
                select(Conversation)
                .where(
                    Conversation.user_id == user.id,
                    Conversation.project_id.in_(project_ids),
                )
                .order_by(Conversation.last_event_at.desc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "id": str(row.id),
                "project_id": str(row.project_id),
                "title": row.title,
                "last_event_at": row.last_event_at.isoformat(),
                "token_total": row.token_total,
            }
            for row in rows
        ]
    }


@router.post("/projects/{project_id}/open")
async def open_project(
    project_id: uuid.UUID,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> JSONResponse:
    project, _edge = await require_project_access(db, user, project_id)
    result = await request.app.state.instance_service.open(user, project)
    payload: dict[str, object] = {
        "public_id": result.public_id,
        "state": result.state,
        "status_url": result.status_url,
    }
    if result.status_code == 200:
        payload["url"] = result.url
    return JSONResponse(status_code=result.status_code, content=payload)


@router.post("/instances/{public_id}/stop", status_code=202)
async def stop_instance(
    public_id: uuid.UUID,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> dict[str, object]:
    """Owner-initiated stop, used by the in-dsh "return to portal" action.

    Mirrors the admin stop but scoped to the caller's own instance: stopping
    someone else's instance is a 403 rather than a silent no-op.
    """
    instance = await db.scalar(select(Instance).where(Instance.public_id == public_id))
    if instance is None:
        raise ApiError(404, "instance_not_found")
    if instance.user_id != user.id:
        raise ApiError(403, "instance_forbidden")
    await request.app.state.instance_service.stop(instance)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="instance.stop",
        actor_id=user.id,
        target_type="instance",
        target_id=str(instance.id),
        detail={"public_id": str(instance.public_id), "by": "owner"},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return {"public_id": str(instance.public_id), "state": "stopping"}


@router.get("/instances/{public_id}/status")
async def instance_status(
    public_id: uuid.UUID,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> dict[str, object]:
    instance = await db.scalar(select(Instance).where(Instance.public_id == public_id))
    if instance is None:
        raise ApiError(404, "instance_not_found")
    if instance.user_id != user.id:
        raise ApiError(403, "instance_forbidden")
    project = await db.get(Project, instance.project_id)
    if project is None:
        raise ApiError(404, "project_not_found")
    quota = await snapshot(db, project)
    gateway_state = await _queue_state(request, instance)
    return {
        "public_id": str(instance.public_id),
        "project": {"id": str(project.id), "key": project.key, "name": project.name},
        "quota": {
            "period_start": quota.period_start.isoformat(),
            "token_limit": quota.token_limit,
            "token_used": quota.token_used,
            "reset_at": quota.reset_at.isoformat(),
        },
        "queue": gateway_state,
        "instance": {
            "state": instance.state,
            "started_at": instance.started_at.isoformat() if instance.started_at else None,
            "error": (
                {"code": instance.error_code, "detail": instance.error_detail}
                if instance.state == "error"
                else None
            ),
        },
        "links": {"portal": "/", "open": f"/dsh/{instance.public_id}/"},
    }


async def _queue_state(request: Request, instance: Instance) -> dict[str, object]:
    """Ask the gateway for this instance's queue position (spec §9.7).

    The scheduler owns queue order, so the platform API cannot derive it from
    the database. An unreachable or unhappy gateway is reported as ``unknown``
    rather than as a stale position: the UI shows "未知", which is honest,
    while ``none`` would claim the instance is idle.
    """

    config = request.app.state.config
    try:
        async with httpx.AsyncClient(timeout=_QUEUE_STATE_TIMEOUT) as client:
            response = await client.get(
                f"{config.gateway_internal_url.rstrip('/')}/internal/queue/state",
                params={"instance_id": str(instance.id)},
                headers={"X-Platform-Service-Token": config.service_token},
            )
        if response.status_code == 200:
            payload = response.json()
            return {
                "state": str(payload.get("state", "unknown")),
                "position": payload.get("position"),
            }
    except (httpx.HTTPError, ValueError):
        pass
    return {"state": "unknown", "position": None}
