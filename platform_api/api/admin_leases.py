"""Admin lease visibility and expiry (spec §9.5).

The database tells an admin *what* is running and for how long; it cannot say
in what order the scheduler will admit the next turn. That is why the list
shows enqueue age rather than a queue position: only the gateway knows the
latter, and inventing one from a timestamp would be a confident lie.

Expiry goes through the gateway, never through the row. The gateway's
in-memory scheduler is the only owner of slots: marking a lease expired in the
database while the slot stays held would leak capacity with no trace. An
unreachable gateway is a 503 and the row is left for the heartbeat expiry.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_core.errors import ApiError
from platform_core.models import Lease

router = APIRouter(prefix="/api/admin/leases", tags=["admin-leases"])

#: Admin expiry is an interactive action; a gateway that has not answered by
#: then is down as far as this route is concerned.
_GATEWAY_TIMEOUT = 5.0

#: Newest first, bounded: the list is a snapshot, not an export.
_LIST_LIMIT = 200


@router.get("")
async def list_leases(
    db: DbSession,
    admin: AdminUser,
    state: str | None = Query(default=None),
) -> dict[str, Any]:
    del admin
    query = select(Lease).order_by(Lease.enqueued_at.desc()).limit(_LIST_LIMIT)
    if state:
        query = query.where(Lease.state == state)
    rows = (await db.execute(query)).scalars().all()
    return {
        "items": [
            {
                "id": str(row.id),
                "user_id": str(row.user_id),
                "project_id": str(row.project_id),
                "group_id": str(row.group_id),
                "instance_id": str(row.instance_id),
                "session_id": row.session_id,
                "state": row.state,
                "enqueued_at": row.enqueued_at.isoformat(),
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "ended_at": row.ended_at.isoformat() if row.ended_at else None,
            }
            for row in rows
        ]
    }


@router.delete("/{lease_id}", status_code=204)
async def expire_lease(
    lease_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    config = request.app.state.config
    url = f"{config.gateway_internal_url.rstrip('/')}/internal/admin/leases/{lease_id}/expire"
    try:
        async with httpx.AsyncClient(timeout=_GATEWAY_TIMEOUT) as client:
            response = await client.post(
                url, headers={"X-Platform-Service-Token": config.service_token}
            )
    except httpx.HTTPError as exc:
        # The error text is not echoed: it can carry an internal address.
        raise ApiError(503, "gateway_unavailable", "gateway is unreachable") from exc
    if response.status_code != 200:
        raise ApiError(503, "lease_expiry_failed", "gateway rejected the expiry")

    ip, user_agent = request_meta(request)
    await record(
        db,
        action="lease.expire",
        actor_id=admin.id,
        target_type="lease",
        target_id=str(lease_id),
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
