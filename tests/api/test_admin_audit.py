"""Admin audit list (spec §11.3): filters, ordering, and admin-only access."""

from __future__ import annotations

from typing import Any

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.models import AuditEvent, User


@pytest_asyncio.fixture
async def seeded_audit(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as db:
        db.add_all(
            [
                AuditEvent(
                    actor_type="system",
                    action="quota.rejected",
                    target_type="project",
                    target_id="p1",
                    detail={"reason": "quota"},
                ),
                AuditEvent(
                    actor_type="system",
                    action="other.event",
                    target_type="project",
                    target_id="p1",
                    detail={},
                ),
            ]
        )
        await db.commit()


@pytest_asyncio.fixture
async def logged_in(client: Any, admin_user: User) -> Any:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "AdminPassword123!"}
    )
    assert response.status_code in (200, 204)
    return client


async def test_audit_list_filters_by_action(logged_in: Any, seeded_audit: None) -> None:
    response = await logged_in.get("/api/admin/audit", params={"action": "quota.rejected"})

    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["action"] == "quota.rejected"


async def test_audit_list_returns_both_without_a_filter(logged_in: Any, seeded_audit: None) -> None:
    response = await logged_in.get("/api/admin/audit")

    assert {item["action"] for item in response.json()["items"]} >= {
        "quota.rejected",
        "other.event",
    }


async def test_audit_list_rejects_a_malformed_actor_id(logged_in: Any, seeded_audit: None) -> None:
    response = await logged_in.get("/api/admin/audit", params={"actor_id": "not-a-uuid"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_actor_id"


async def test_audit_list_filters_by_actor(
    logged_in: Any,
    seeded_audit: None,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as db:
        db.add(
            AuditEvent(
                actor_id=admin_user.id,
                actor_type="user",
                action="admin.login",
                target_type="user",
                target_id=str(admin_user.id),
            )
        )
        await db.commit()

    response = await logged_in.get(
        "/api/admin/audit",
        params={"actor_id": str(admin_user.id), "action": "admin.login"},
    )

    items = response.json()["items"]
    # The login that opened this session is itself audited, under the same
    # actor, which is why the action filter is part of the query.
    assert [item["action"] for item in items] == ["admin.login"]


async def test_audit_list_is_admin_only(client: Any, seeded_audit: None) -> None:
    response = await client.get("/api/admin/audit")
    assert response.status_code == 401


async def test_audit_list_paginates(logged_in: Any, seeded_audit: None) -> None:
    first = await logged_in.get("/api/admin/audit", params={"limit": 1})
    second = await logged_in.get("/api/admin/audit", params={"limit": 1, "offset": 1})

    assert len(first.json()["items"]) == 1
    assert len(second.json()["items"]) == 1
    # audit_events uses a bigint primary key, not a UUID.
    assert isinstance(first.json()["items"][0]["id"], int)
    assert first.json()["items"][0]["id"] != second.json()["items"][0]["id"]
