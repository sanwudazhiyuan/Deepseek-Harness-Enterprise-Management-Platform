"""Admin controls for runtime instances and per-user workspaces.

Every endpoint here is admin-only. Container logs are never returned raw:
the runtime redacts them with the instance's recoverable secrets before the
text leaves the Docker layer. Workspace reset destroys user data, so it
requires an explicit ``confirm`` flag and stops the instance first.
"""

from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Request
from pydantic import BaseModel
from sqlalchemy import select

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_api.services.credentials import recover_redaction_secrets
from platform_api.services.workspace import reset_workspace
from platform_core.errors import ApiError
from platform_core.models import Instance, Project, User
from platform_core.timeutil import utcnow

router = APIRouter(prefix="/api/admin", tags=["admin-instances"])


class ResetRequest(BaseModel):
    confirm: bool = False


def _view(instance: Instance, user: User | None, project: Project | None) -> dict[str, object]:
    return {
        "id": str(instance.id),
        "public_id": str(instance.public_id),
        "user": {"id": str(instance.user_id), "username": user.username if user else ""},
        "project": {"id": str(instance.project_id), "key": project.key if project else ""},
        "state": instance.state,
        "config_hash": instance.config_hash,
        "image_version": instance.image_version,
        "container_id": instance.container_id,
        "started_at": instance.started_at.isoformat() if instance.started_at else None,
        "updated_at": instance.updated_at.isoformat(),
        "error_code": instance.error_code,
        # error_detail is redacted at write time, so it is safe to show admins.
        "error_detail": instance.error_detail,
    }


@router.get("/instances")
async def list_instances(db: DbSession, _admin: AdminUser) -> dict[str, object]:
    instances = (
        (await db.execute(select(Instance).order_by(Instance.updated_at.desc()))).scalars().all()
    )
    items: list[dict[str, object]] = []
    for instance in instances:
        user = await db.get(User, instance.user_id)
        project = await db.get(Project, instance.project_id)
        items.append(_view(instance, user, project))
    return {"items": items}


@router.post("/instances/{instance_id}/start", status_code=202)
async def start_instance(
    instance_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    instance = await db.get(Instance, instance_id)
    if instance is None:
        raise ApiError(404, "instance_not_found")
    owner = await db.get(User, instance.user_id)
    project = await db.get(Project, instance.project_id)
    if owner is None or project is None:
        raise ApiError(404, "instance_owner_missing")
    try:
        result = await request.app.state.instance_service.open(owner, project)
    except PermissionError as exc:
        # The owner lost their group authorization since the instance was
        # created; an admin start cannot resolve an entitlement. Report a
        # clear conflict instead of a 500 from the uncaught error.
        raise ApiError(409, "instance_owner_unauthorized", str(exc)) from exc
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="instance.start",
        actor_id=admin.id,
        target_type="instance",
        target_id=str(instance.id),
        detail={"public_id": str(instance.public_id)},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return {
        "public_id": result.public_id,
        "state": result.state,
        "status_url": result.status_url,
    }


@router.post("/instances/{instance_id}/stop", status_code=202)
async def stop_instance(
    instance_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    instance = await db.get(Instance, instance_id)
    if instance is None:
        raise ApiError(404, "instance_not_found")
    await request.app.state.instance_service.stop(instance)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="instance.stop",
        actor_id=admin.id,
        target_type="instance",
        target_id=str(instance.id),
        detail={"public_id": str(instance.public_id)},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return {"state": "stopping"}


@router.get("/instances/{instance_id}/logs")
async def instance_logs(
    instance_id: uuid.UUID,
    request: Request,
    db: DbSession,
    _admin: AdminUser,
) -> dict[str, object]:
    instance = await db.get(Instance, instance_id)
    if instance is None:
        raise ApiError(404, "instance_not_found")
    if not instance.container_id:
        return {"lines": ""}
    docker = getattr(request.app.state, "docker", None)
    if docker is None:
        raise ApiError(503, "docker_unavailable")
    # Recover the instance's plaintext secrets so the runtime can scrub them
    # from the log text (shared with InstanceService.mark_error). Bearer tokens
    # and virtual keys are stored hash-only and cannot be recovered; the
    # built-in token=/dsh-auth-* patterns cover the launch URL token and the
    # auth cookie in that case.
    secrets = await recover_redaction_secrets(db, instance, request.app.state.secret_box)
    return {"lines": await docker.logs(instance.container_id, secrets, tail=200)}


@router.post("/projects/{project_id}/workspaces/{user_id}/reset", status_code=202)
async def reset_user_workspace(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: ResetRequest,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    if not payload.confirm:
        raise ApiError(400, "confirm_required")
    project = await db.get(Project, project_id)
    owner = await db.get(User, user_id)
    if project is None or owner is None:
        raise ApiError(404, "project_or_user_not_found")
    instance = await db.scalar(
        select(Instance).where(
            Instance.user_id == user_id,
            Instance.project_id == project_id,
        )
    )
    if instance is not None:
        # Stop before resetting so no container keeps writing into the
        # workspace while its contents are being replaced.
        try:
            await request.app.state.instance_service.stop(instance)
        except ApiError as exc:
            if exc.status_code != 503:
                raise
            # Docker is unavailable, so no container can be live; the workspace
            # reset needs no Docker and may proceed. The stale instance row is
            # reconciled on the next open or by a process restart with Docker
            # available.
    path = await asyncio.to_thread(
        reset_workspace,
        request.app.state.config.data_root,
        str(user_id),
        str(project_id),
        template=project.workspace_template,
        branch=project.workspace_branch,
        confirm=True,
    )
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="workspace.reset",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project_id),
        detail={"user_id": str(user_id), "path": str(path)},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return {"workspace": str(path), "reset_at": utcnow().isoformat()}
