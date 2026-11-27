import json

import sqlalchemy
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.models import AuditEvent, User


async def _login_admin(client: AsyncClient) -> str:
    await client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "AdminPassword123!"},
    )
    csrf = client.cookies["dshp_csrf"]
    response = await client.post(
        "/api/auth/reauth",
        headers={"X-CSRF-Token": csrf},
        json={"password": "AdminPassword123!"},
    )
    assert response.status_code == 204
    return csrf


async def test_privileged_mutations_are_audited(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login_admin(client)
    await client.post(
        "/api/admin/groups",
        headers={"X-CSRF-Token": csrf},
        json={"name": "auditors"},
    )
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "alice", "password": "AlicePassword123!"},
    )
    await client.patch(
        f"/api/admin/users/{created.json()['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled"},
    )
    await client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})

    async with session_factory() as db:
        actions = set((await db.execute(sqlalchemy.select(AuditEvent.action))).scalars().all())
    assert {
        "auth.login",
        "group.create",
        "user.create",
        "user.update",
        "auth.logout",
    } <= actions


async def test_audit_rows_carry_the_actor(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login_admin(client)
    await client.post(
        "/api/admin/groups", headers={"X-CSRF-Token": csrf}, json={"name": "auditors"}
    )
    async with session_factory() as db:
        row = (
            await db.execute(
                sqlalchemy.select(AuditEvent).where(AuditEvent.action == "group.create")
            )
        ).scalar_one()
        assert row.actor_id == admin_user.id
        assert row.actor_type == "user"
        assert row.target_type == "group"


async def test_no_secret_reaches_the_audit_table(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login_admin(client)
    password = "AlicePassword123!"
    await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "alice", "password": password},
    )
    # A failed login records a row too; its detail must not leak the attempt.
    await client.post(
        "/api/auth/login", json={"username": "alice", "password": "wrong-password-value"}
    )

    async with session_factory() as db:
        rows = (await db.execute(sqlalchemy.select(AuditEvent))).scalars().all()

    serialized = json.dumps([row.detail for row in rows])
    assert password not in serialized
    assert "wrong-password-value" not in serialized
    session_cookie = client.cookies.get("dshp_session", "")
    csrf_cookie = client.cookies.get("dshp_csrf", "")
    assert session_cookie and csrf_cookie
    assert session_cookie not in serialized
    assert csrf_cookie not in serialized


async def test_every_admin_mutation_is_audited(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login_admin(client)
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "alice", "password": "AlicePassword123!"},
    )
    user_id = created.json()["id"]

    await client.patch(
        f"/api/admin/users/{user_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled"},
    )
    await client.post(
        f"/api/admin/users/{user_id}/reset-password",
        headers={"X-CSRF-Token": csrf},
        json={"password": "AlicePassword456!"},
    )
    await client.post(f"/api/admin/users/{user_id}/unlock", headers={"X-CSRF-Token": csrf})

    group = await client.post(
        "/api/admin/groups", headers={"X-CSRF-Token": csrf}, json={"name": "auditors"}
    )
    group_id = group.json()["id"]
    await client.patch(
        f"/api/admin/groups/{group_id}",
        headers={"X-CSRF-Token": csrf},
        json={"description": "Audit group"},
    )
    await client.put(
        f"/api/admin/groups/{group_id}/members",
        headers={"X-CSRF-Token": csrf},
        json={"user_ids": [user_id]},
    )
    await client.delete(f"/api/admin/groups/{group_id}", headers={"X-CSRF-Token": csrf})
    await client.delete(f"/api/admin/users/{user_id}", headers={"X-CSRF-Token": csrf})

    async with session_factory() as db:
        actions = set((await db.execute(sqlalchemy.select(AuditEvent.action))).scalars().all())
    assert {
        "user.create",
        "user.update",
        "user.reset_password",
        "user.unlock",
        "user.delete",
        "group.create",
        "group.update",
        "group.members_replaced",
        "group.delete",
        "auth.reauth",
    } <= actions


async def test_updates_record_before_and_after(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login_admin(client)
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "alice", "password": "AlicePassword123!"},
    )
    await client.patch(
        f"/api/admin/users/{created.json()['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled"},
    )
    async with session_factory() as db:
        row = (
            await db.execute(
                sqlalchemy.select(AuditEvent).where(AuditEvent.action == "user.update")
            )
        ).scalar_one()
    assert row.detail["changes"]["status"] == {"before": "active", "after": "disabled"}
