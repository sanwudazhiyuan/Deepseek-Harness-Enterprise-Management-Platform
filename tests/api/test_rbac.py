import sqlalchemy
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.security.passwords import hash_password
from platform_core.models import User


async def test_disabled_user_session_is_rejected(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
):
    async with session_factory() as db:
        db.add(User(username="eve", password_hash=hash_password("EvePassword123!"), role="user"))
        await db.commit()
    await client.post("/api/auth/login", json={"username": "eve", "password": "EvePassword123!"})
    assert (await client.get("/api/auth/me")).status_code == 200

    async with session_factory() as db:
        eve = (await db.execute(sqlalchemy.select(User).where(User.username == "eve"))).scalar_one()
        eve.status = "disabled"
        await db.commit()

    # The session row is still valid, but the account is not.
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_disabled_user_cannot_log_in(client: AsyncClient, admin_user: User):
    csrf = await _login(client, "admin", "AdminPassword123!")
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "eve", "password": "EvePassword123!"},
    )
    await client.post(
        "/api/auth/reauth",
        headers={"X-CSRF-Token": csrf},
        json={"password": "AdminPassword123!"},
    )
    await client.patch(
        f"/api/admin/users/{created.json()['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled"},
    )
    await client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})

    response = await client.post(
        "/api/auth/login", json={"username": "eve", "password": "EvePassword123!"}
    )
    assert response.status_code == 401


async def test_admin_routes_reject_anonymous(client: AsyncClient):
    for path in ("/api/admin/users", "/api/admin/groups"):
        response = await client.get(path)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "authentication_required"


async def test_every_mutation_requires_a_csrf_pair(client: AsyncClient):
    for method, path in (
        ("POST", "/api/admin/users"),
        ("DELETE", "/api/admin/users/00000000-0000-0000-0000-000000000000"),
        ("POST", "/api/admin/groups"),
        ("PUT", "/api/admin/groups/00000000-0000-0000-0000-000000000000/members"),
        ("POST", "/api/auth/logout"),
    ):
        response = await client.request(method, path, json={})
        assert response.status_code == 403, path
        assert response.json()["error"]["code"] == "csrf_failed"


async def _login(client: AsyncClient, username: str, password: str) -> str:
    await client.post("/api/auth/login", json={"username": username, "password": password})
    return client.cookies["dshp_csrf"]


async def test_non_admin_is_refused_on_every_admin_route(
    app: FastAPI,
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
):
    async with session_factory() as db:
        db.add(
            User(
                username="bob",
                password_hash=hash_password("BobPassword123!"),
                role="user",
                must_change_password=False,
            )
        )
        await db.commit()

    missing = "00000000-0000-0000-0000-000000000000"
    calls = [
        ("GET", "/api/admin/users", None),
        ("POST", "/api/admin/users", {"username": "x", "password": "XPassword12345!"}),
        ("PATCH", f"/api/admin/users/{missing}", {"display_name": "x"}),
        ("DELETE", f"/api/admin/users/{missing}", None),
        ("POST", f"/api/admin/users/{missing}/reset-password", {"password": "XPassword12345!"}),
        ("POST", f"/api/admin/users/{missing}/unlock", None),
        ("PATCH", f"/api/admin/users/{missing}/limits", {"max_active_turns": 2}),
        ("GET", "/api/admin/groups", None),
        ("POST", "/api/admin/groups", {"name": "x"}),
        ("PATCH", f"/api/admin/groups/{missing}", {"description": "x"}),
        ("DELETE", f"/api/admin/groups/{missing}", None),
        ("PUT", f"/api/admin/groups/{missing}/members", {"user_ids": []}),
    ]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://dsh.example.com"
    ) as bob:
        await bob.post("/api/auth/login", json={"username": "bob", "password": "BobPassword123!"})
        csrf = bob.cookies["dshp_csrf"]
        for method, path, payload in calls:
            response = await bob.request(method, path, headers={"X-CSRF-Token": csrf}, json=payload)
            assert response.status_code == 403, (method, path)
            assert response.json()["error"]["code"] == "admin_required", (method, path)


async def test_re_enabling_does_not_revive_revoked_sessions(
    app: FastAPI,
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    async with session_factory() as db:
        db.add(
            User(
                username="eve",
                password_hash=hash_password("EvePassword123!"),
                role="user",
                must_change_password=False,
            )
        )
        await db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://dsh.example.com"
    ) as eve:
        await eve.post("/api/auth/login", json={"username": "eve", "password": "EvePassword123!"})
        assert (await eve.get("/api/auth/me")).status_code == 200

        csrf = await _login(client, "admin", "AdminPassword123!")
        await _reauth(client, csrf)

        async with session_factory() as db:
            user_id = (
                await db.execute(sqlalchemy.select(User.id).where(User.username == "eve"))
            ).scalar_one()

        disabled = await client.patch(
            f"/api/admin/users/{user_id}",
            headers={"X-CSRF-Token": csrf},
            json={"status": "disabled"},
        )
        assert disabled.status_code == 200
        assert (await eve.get("/api/auth/me")).status_code == 401

        enabled = await client.patch(
            f"/api/admin/users/{user_id}",
            headers={"X-CSRF-Token": csrf},
            json={"status": "active"},
        )
        assert enabled.status_code == 200
        # The session was revoked, not paused; re-enabling must not restore it.
        assert (await eve.get("/api/auth/me")).status_code == 401


async def _reauth(client: AsyncClient, csrf: str) -> None:
    response = await client.post(
        "/api/auth/reauth",
        headers={"X-CSRF-Token": csrf},
        json={"password": "AdminPassword123!"},
    )
    assert response.status_code == 204
