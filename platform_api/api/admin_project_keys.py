"""Admin management of project API keys (the external/M2M entry).

Keys are shown in full exactly once, in the creation response. Every later
read returns only the stored prefix, label, status, and timestamps, and the
audit detail never carries the plaintext, so a key cannot be recovered from
the platform after issuance — a lost key is revoked and replaced.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_api.services.project_keys import issue_key, revoke_key
from platform_core.crypto import sha256_hex
from platform_core.errors import ApiError
from platform_core.models import Project, ProjectApiKey

router = APIRouter(prefix="/api/admin/projects", tags=["admin-project-keys"])


class KeyCreate(BaseModel):
    label: str = Field(default="", max_length=128)


def _view(key: ProjectApiKey) -> dict[str, object]:
    return {
        "id": str(key.id),
        "label": key.label,
        "key_prefix": key.key_prefix,
        "status": key.status,
        "created_by": str(key.created_by) if key.created_by else None,
        "created_at": key.created_at.isoformat(),
        "revoked_at": key.revoked_at.isoformat() if key.revoked_at else None,
        "last_used_at": key.last_used_at.isoformat() if key.last_used_at else None,
    }


async def _require_project(db: DbSession, project_id: uuid.UUID) -> Project:
    project = await db.get(Project, project_id)
    if project is None:
        raise ApiError(404, "project_not_found")
    return project


@router.get("/{project_id}/api-keys")
async def list_keys(
    project_id: uuid.UUID,
    db: DbSession,
    _admin: AdminUser,
) -> dict[str, object]:
    await _require_project(db, project_id)
    rows = (
        (
            await db.execute(
                select(ProjectApiKey)
                .where(ProjectApiKey.project_id == project_id)
                .order_by(ProjectApiKey.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return {"items": [_view(row) for row in rows]}


@router.post("/{project_id}/api-keys", status_code=201)
async def create_key(
    project_id: uuid.UUID,
    payload: KeyCreate,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    project = await _require_project(db, project_id)
    plaintext = await issue_key(db, project, actor_id=admin.id, label=payload.label)
    key = await db.scalar(
        select(ProjectApiKey).where(ProjectApiKey.key_hash == sha256_hex(plaintext))
    )
    if key is None:  # pragma: no cover - the row was just flushed in this session
        raise ApiError(500, "api_key_not_stored")
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.api_key.create",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={"key_id": str(key.id), "label": key.label, "key_prefix": key.key_prefix},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return {"key": plaintext, "item": _view(key)}


@router.post("/{project_id}/api-keys/{key_id}/revoke")
async def revoke(
    project_id: uuid.UUID,
    key_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    await _require_project(db, project_id)
    key = await db.get(ProjectApiKey, key_id)
    # A key id from another project is indistinguishable from an unknown one:
    # the route is project-scoped, so the mismatch is a 404, not a hint.
    if key is None or key.project_id != project_id:
        raise ApiError(404, "api_key_not_found")
    await revoke_key(db, key)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.api_key.revoke",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project_id),
        detail={"key_id": str(key.id), "key_prefix": key.key_prefix},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return {"item": _view(key)}