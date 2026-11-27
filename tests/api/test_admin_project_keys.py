"""Admin API tests for project API keys and service-account guards."""

import uuid

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.models import AuditEvent, Project, ProjectServiceUser, User

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}


async def _login(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return client.cookies["dshp_csrf"]


async def _project(session_factory: async_sessionmaker[AsyncSession], key: str = "m2m") -> Project:
    async with session_factory() as db:
        project = Project(key=key, name=key.upper())
        db.add(project)
        await db.commit()
        await db.refresh(project)
        return project


async def test_create_lists_prefix_only_and_revokes(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    project = await _project(session_factory, "keys")
    csrf = await _login(client)

    created = await client.post(
        f"/api/admin/projects/{project.id}/api-keys",
        headers={"X-CSRF-Token": csrf},
        json={"label": "ci"},
    )
    assert created.status_code == 201
    body = created.json()
    plaintext = body["key"]
    assert plaintext.startswith("pkp_")
    assert body["item"]["key_prefix"] == plaintext[:16]
    assert body["item"]["label"] == "ci"
    assert body["item"]["status"] == "active"
    key_id = body["item"]["id"]

    listed = await client.get(f"/api/admin/projects/{project.id}/api-keys")
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert len(items) == 1
    assert items[0]["key_prefix"] == plaintext[:16]
    assert plaintext not in listed.text

    # The creation audit records the prefix only, never the secret.
    async with session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(AuditEvent).where(AuditEvent.action == "project.api_key.create")
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert plaintext not in str(rows[0].detail)

    revoked = await client.post(
        f"/api/admin/projects/{project.id}/api-keys/{key_id}/revoke",
        headers={"X-CSRF-Token": csrf},
    )
    assert revoked.status_code == 200
    assert revoked.json()["item"]["status"] == "revoked"
    assert revoked.json()["item"]["revoked_at"] is not None

    # Revoking twice is a no-op, not an error.
    again = await client.post(
        f"/api/admin/projects/{project.id}/api-keys/{key_id}/revoke",
        headers={"X-CSRF-Token": csrf},
    )
    assert again.status_code == 200


async def test_revoke_rejects_a_foreign_key(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    first = await _project(session_factory, "one")
    second = await _project(session_factory, "two")
    csrf = await _login(client)
    created = await client.post(
        f"/api/admin/projects/{first.id}/api-keys",
        headers={"X-CSRF-Token": csrf},
        json={"label": ""},
    )
    key_id = created.json()["item"]["id"]

    response = await client.post(
        f"/api/admin/projects/{second.id}/api-keys/{key_id}/revoke",
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "api_key_not_found"


async def test_unknown_project_is_404(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/projects/{uuid.uuid4()}/api-keys",
        headers={"X-CSRF-Token": csrf},
        json={"label": ""},
    )
    assert response.status_code == 404


async def test_user_list_hides_only_service_accounts(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    project = await _project(session_factory, "hidden")
    async with session_factory() as db:
        human = User(
            username="human",
            password_hash="!",
            role="user",
            must_change_password=False,
        )
        db.add(human)
        await db.commit()
    csrf = await _login(client)
    await client.post(
        f"/api/admin/projects/{project.id}/api-keys",
        headers={"X-CSRF-Token": csrf},
        json={"label": ""},
    )

    users = (await client.get("/api/admin/users")).json()["items"]
    usernames = {item["username"] for item in users}
    assert "human" in usernames
    assert usernames == {"admin", "human"}

    async with session_factory() as db:
        link = await db.scalar(
            select(ProjectServiceUser).where(ProjectServiceUser.project_id == project.id)
        )
        assert link is not None
        service_id = link.user_id

    # Every id-keyed mutation rejects the hidden account.
    for method, path, payload in (
        ("patch", f"/api/admin/users/{service_id}", {"status": "disabled"}),
        ("post", f"/api/admin/users/{service_id}/reset-password", {"password": "AnotherPass123!"}),
        ("post", f"/api/admin/users/{service_id}/unlock", None),
        ("patch", f"/api/admin/users/{service_id}/limits", {"max_active_turns": 9}),
        ("delete", f"/api/admin/users/{service_id}", None),
    ):
        response = await getattr(client, method)(
            path,
            headers={"X-CSRF-Token": csrf},
            **({"json": payload} if payload is not None else {}),
        )
        assert response.status_code == 409, (method, path, response.text)
        assert response.json()["error"]["code"] == "service_account"