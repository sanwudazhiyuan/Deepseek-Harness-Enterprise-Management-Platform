import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from platform_api.services.project_keys import ensure_service_user, issue_key
from platform_core.models import (
    Group,
    Instance,
    Project,
    ProjectApiKey,
    ProjectGroup,
    User,
    UserGroup,
)


async def _instance(session_factory, state: str = "running"):
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        user = User(username="henry", password_hash=hash_password("HenryPassword123!"), role="user")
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
        instance = Instance(
            public_id=uuid.UUID("01990000-0000-7000-8000-000000000001"),
            user_id=user.id,
            project_id=project.id,
            group_id=group.id,
            state=state,
        )
        db.add(instance)
        await db.commit()
        return instance


@pytest.mark.asyncio
async def test_forward_auth_requires_session(client: AsyncClient, session_factory):
    instance = await _instance(session_factory)
    response = await client.get(
        "/internal/forward-auth",
        headers={"X-Forwarded-Uri": f"/dsh/{instance.public_id}/"},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_forward_auth_allows_owner(client: AsyncClient, session_factory):
    instance = await _instance(session_factory)
    await client.post(
        "/api/auth/login", json={"username": "henry", "password": "HenryPassword123!"}
    )
    response = await client.get(
        "/internal/forward-auth",
        headers={"X-Forwarded-Uri": f"/dsh/{instance.public_id}/"},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_forward_auth_rejects_other_user(client: AsyncClient, session_factory):
    from platform_api.security.passwords import hash_password

    instance = await _instance(session_factory)
    async with session_factory() as db:
        other = User(username="ivy", password_hash=hash_password("IvyPassword123!"), role="user")
        db.add(other)
        await db.commit()
    await client.post("/api/auth/login", json={"username": "ivy", "password": "IvyPassword123!"})
    response = await client.get(
        "/internal/forward-auth",
        headers={"X-Forwarded-Uri": f"/dsh/{instance.public_id}/"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_forward_auth_rejects_group_member_who_is_not_owner(
    client: AsyncClient, session_factory
):
    from platform_api.security.passwords import hash_password

    instance = await _instance(session_factory)
    async with session_factory() as db:
        ivy = User(username="ivy", password_hash=hash_password("IvyPassword123!"), role="user")
        db.add(ivy)
        await db.flush()
        # Ivy shares Henry's group, so she holds a project entitlement edge;
        # only the ownership check may stop her from reaching his instance.
        db.add(UserGroup(user_id=ivy.id, group_id=instance.group_id))
        await db.commit()
    await client.post("/api/auth/login", json={"username": "ivy", "password": "IvyPassword123!"})
    response = await client.get(
        "/internal/forward-auth",
        headers={"X-Forwarded-Uri": f"/dsh/{instance.public_id}/"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_forward_auth_rejects_stopped_instance(client: AsyncClient, session_factory):
    instance = await _instance(session_factory, state="stopped")
    await client.post(
        "/api/auth/login", json={"username": "henry", "password": "HenryPassword123!"}
    )
    response = await client.get(
        "/internal/forward-auth",
        headers={"X-Forwarded-Uri": f"/dsh/{instance.public_id}/"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_forward_auth_returns_503_while_stopping(client: AsyncClient, session_factory):
    instance = await _instance(session_factory, state="stopping")
    await client.post(
        "/api/auth/login", json={"username": "henry", "password": "HenryPassword123!"}
    )
    response = await client.get(
        "/internal/forward-auth",
        headers={"X-Forwarded-Uri": f"/dsh/{instance.public_id}/"},
    )
    assert response.status_code == 503
    assert response.content == b"instance is restarting"


async def _service_instance(session_factory, key: str = "m2m"):
    """Seed a project, its service account, an active key, and its instance."""
    async with session_factory() as db:
        group = Group(name=f"{key}-g")
        project = Project(key=key, name=key.upper())
        db.add_all([group, project])
        await db.flush()
        db.add(ProjectGroup(project_id=project.id, group_id=group.id, weight=1))
        await db.flush()
        plaintext = await issue_key(db, project, actor_id=None)
        service_user = await ensure_service_user(db, project)
        public_id = uuid.uuid4()
        db.add(
            Instance(
                public_id=public_id,
                user_id=service_user.id,
                project_id=project.id,
                group_id=group.id,
                state="running",
            )
        )
        await db.commit()
        return public_id, plaintext


@pytest.mark.asyncio
async def test_forward_auth_accepts_bearer_for_its_own_instance(
    client: AsyncClient, session_factory
):
    public_id, plaintext = await _service_instance(session_factory)
    response = await client.get(
        "/internal/forward-auth",
        headers={
            "X-Forwarded-Uri": f"/dsh/{public_id}/",
            "Authorization": f"Bearer {plaintext}",
        },
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_forward_auth_bearer_does_not_touch_per_request(
    client: AsyncClient, session_factory
):
    public_id, plaintext = await _service_instance(session_factory)
    headers = {"X-Forwarded-Uri": f"/dsh/{public_id}/", "Authorization": f"Bearer {plaintext}"}
    assert (await client.get("/internal/forward-auth", headers=headers)).status_code == 200
    assert (await client.get("/internal/forward-auth", headers=headers)).status_code == 200

    async with session_factory() as db:
        key = await db.scalar(select(ProjectApiKey))
        assert key is not None
        assert key.last_used_at is None


@pytest.mark.asyncio
async def test_forward_auth_bearer_rejects_a_foreign_instance(
    client: AsyncClient, session_factory
):
    # A human-owned instance in an unrelated project; the key belongs to a
    # different project and must not reach it.
    human_instance = await _instance(session_factory)
    _public_id, plaintext = await _service_instance(session_factory)
    response = await client.get(
        "/internal/forward-auth",
        headers={
            "X-Forwarded-Uri": f"/dsh/{human_instance.public_id}/",
            "Authorization": f"Bearer {plaintext}",
        },
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_forward_auth_rejects_a_revoked_bearer(client: AsyncClient, session_factory):
    public_id, plaintext = await _service_instance(session_factory)
    async with session_factory() as db:
        key = await db.scalar(select(ProjectApiKey))
        assert key is not None
        key.status = "revoked"
        await db.commit()
    response = await client.get(
        "/internal/forward-auth",
        headers={
            "X-Forwarded-Uri": f"/dsh/{public_id}/",
            "Authorization": f"Bearer {plaintext}",
        },
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_forward_auth_session_still_wins_over_bearer(
    client: AsyncClient, session_factory
):
    instance = await _instance(session_factory)
    await client.post(
        "/api/auth/login", json={"username": "henry", "password": "HenryPassword123!"}
    )
    # A bogus key alongside a valid session must be ignored, not rejected.
    response = await client.get(
        "/internal/forward-auth",
        headers={
            "X-Forwarded-Uri": f"/dsh/{instance.public_id}/",
            "Authorization": "Bearer pkp_bogus",
        },
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_bearer_reaches_an_instance_owned_by_another_user(
    client: AsyncClient, session_factory
):
    """A key is authorized by project ownership, not by instance ownership.

    An instance provisioned from the admin console belongs to that admin, not
    to the key's service account. Requiring the two to match rejected every
    external caller with the same 403 an invalid key gets.
    """
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        owner = User(username="owner", password_hash=hash_password("OwnerPass123!"), role="user")
        group = Group(name="owner-g")
        project = Project(key="owned", name="OWNED")
        db.add_all([owner, group, project])
        await db.flush()
        db.add(ProjectGroup(project_id=project.id, group_id=group.id, weight=1))
        await db.flush()
        plaintext = await issue_key(db, project, actor_id=None)
        await ensure_service_user(db, project)
        public_id = uuid.uuid4()
        db.add(
            Instance(
                public_id=public_id,
                user_id=owner.id,
                project_id=project.id,
                group_id=group.id,
                state="running",
            )
        )
        await db.commit()

    response = await client.get(
        "/internal/forward-auth",
        headers={
            "X-Forwarded-Uri": f"/dsh/{public_id}/",
            "Authorization": f"Bearer {plaintext}",
        },
    )
    assert response.status_code == 200
