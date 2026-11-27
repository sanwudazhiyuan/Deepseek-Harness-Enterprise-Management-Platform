"""Admin audit list (spec §11.3).

Read-only and append-only by construction: the table cannot be updated or
deleted (a database trigger enforces it), so this route only ever selects.
Filters are exact matches on the columns an investigation starts from; the
detail payload is returned verbatim and is already redacted at write time.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Query
from sqlalchemy import select

from platform_api.deps import AdminUser, DbSession
from platform_core.errors import ApiError
from platform_core.models import AuditEvent

router = APIRouter(prefix="/api/admin/audit", tags=["admin-audit"])


@router.get("")
async def list_audit(
    db: DbSession,
    admin: AdminUser,
    action: str | None = None,
    actor_id: str | None = None,
    target_type: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    del admin
    query = select(AuditEvent).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
    if action:
        query = query.where(AuditEvent.action == action)
    if actor_id:
        try:
            actor_uuid = uuid.UUID(actor_id)
        except ValueError as exc:
            raise ApiError(400, "invalid_actor_id") from exc
        query = query.where(AuditEvent.actor_id == actor_uuid)
    if target_type:
        query = query.where(AuditEvent.target_type == target_type)
    rows = (await db.execute(query.limit(limit).offset(offset))).scalars().all()
    return {
        "items": [
            {
                "id": row.id,
                "actor_id": str(row.actor_id) if row.actor_id is not None else None,
                "actor_type": row.actor_type,
                "action": row.action,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "detail": row.detail,
                "ip": row.ip,
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ]
    }
