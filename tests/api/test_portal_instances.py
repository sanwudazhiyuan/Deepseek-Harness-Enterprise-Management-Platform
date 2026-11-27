import uuid

import pytest
from httpx import AsyncClient

from platform_core.models import Group, Instance, Project, ProjectGroup, User, UserGroup


async def _seed(session_factory):
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        user = User(
            username="judy",
            password_hash=hash_password("JudyPassword123!"),
            role="user",
            must_change_password=False,
        )
        group = Group(name="g")
        project = Project(key="p", name="P")
        db.add_all([user, group, project])
        await db.flush()
        db.add_all(
            [
                UserGroup(user_id=user.id, group_id=group.id),
                ProjectGroup(project_id=project.id, group_id=group.id, weight=1),
            ]
        )
        db.add(
            Instance(
                public_id=uuid.UUID("01990000-0000-7000-8000-000000000001"),
                user_id=user.id,
                project_id=project.id,
                group_id=group.id,
                state="provisioning",
            )
        )
        await db.commit()
        return str(project.id)


@pytest.mark.asyncio
async def test_open_returns_202_then_status(client: AsyncClient, session_factory):
    project_id = await _seed(session_factory)
    await client.post("/api/auth/login", json={"username": "judy", "password": "JudyPassword123!"})
    headers = {"X-CSRF-Token": client.cookies["dshp_csrf"]}
    opened = await client.post(f"/api/portal/projects/{project_id}/open", headers=headers)
    assert opened.status_code in (200, 202)
    body = opened.json()
    public_id = body["public_id"] if "public_id" in body else body["url"].split("/")[2]
    status = await client.get(f"/api/portal/instances/{public_id}/status")
    assert status.status_code == 200
    assert status.json()["public_id"] == public_id


@pytest.mark.asyncio
async def test_status_rejects_other_user(client: AsyncClient, session_factory):
    project_id = await _seed(session_factory)
    await client.post("/api/auth/login", json={"username": "judy", "password": "JudyPassword123!"})
    headers = {"X-CSRF-Token": client.cookies["dshp_csrf"]}
    opened = await client.post(f"/api/portal/projects/{project_id}/open", headers=headers)
    body = opened.json()
    public_id = body["public_id"] if "public_id" in body else body["url"].split("/")[2]

    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        db.add(
            User(
                username="kate",
                password_hash=hash_password("KatePassword123!"),
                role="user",
                must_change_password=False,
            )
        )
        await db.commit()
    await client.post("/api/auth/logout", headers={"X-CSRF-Token": client.cookies["dshp_csrf"]})
    await client.post("/api/auth/login", json={"username": "kate", "password": "KatePassword123!"})
    assert (await client.get(f"/api/portal/instances/{public_id}/status")).status_code == 403


@pytest.mark.asyncio
async def test_owner_stop_transitions_and_audits(app, client: AsyncClient, session_factory):
    await _seed(session_factory)
    await client.post("/api/auth/login", json={"username": "judy", "password": "JudyPassword123!"})
    headers = {"X-CSRF-Token": client.cookies["dshp_csrf"]}
    public_id = "01990000-0000-7000-8000-000000000001"
    stopped = await client.post(f"/api/portal/instances/{public_id}/stop", headers=headers)
    assert stopped.status_code == 202
    assert stopped.json()["state"] == "stopping"
    assert app.state.instance_service.stopped == [public_id]

    from sqlalchemy import select

    from platform_core.models import AuditEvent

    async with session_factory() as db:
        rows = (
            (await db.execute(select(AuditEvent).where(AuditEvent.action == "instance.stop")))
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].detail["by"] == "owner"


@pytest.mark.asyncio
async def test_stop_rejects_other_user(client: AsyncClient, session_factory):
    await _seed(session_factory)
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        db.add(
            User(
                username="kate",
                password_hash=hash_password("KatePassword123!"),
                role="user",
                must_change_password=False,
            )
        )
        await db.commit()
    await client.post("/api/auth/login", json={"username": "kate", "password": "KatePassword123!"})
    headers = {"X-CSRF-Token": client.cookies["dshp_csrf"]}
    response = await client.post(
        "/api/portal/instances/01990000-0000-7000-8000-000000000001/stop", headers=headers
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_stop_unknown_instance_is_404(client: AsyncClient, session_factory):
    await _seed(session_factory)
    await client.post("/api/auth/login", json={"username": "judy", "password": "JudyPassword123!"})
    headers = {"X-CSRF-Token": client.cookies["dshp_csrf"]}
    response = await client.post(
        "/api/portal/instances/01990000-0000-7000-8000-00000000ffff/stop", headers=headers
    )
    assert response.status_code == 404
