from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from platform_core.models import User

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}


async def _login_admin(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return client.cookies["dshp_csrf"]


async def _create_user(client: AsyncClient, csrf: str, username: str) -> str:
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": username, "password": "SomePassword123!", "role": "user"},
    )
    assert created.status_code == 201
    return created.json()["id"]


async def test_create_group_and_replace_members(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    group = await client.post(
        "/api/admin/groups",
        headers={"X-CSRF-Token": csrf},
        json={"name": "reviewers", "description": "Review group", "max_active_turns": 4},
    )
    assert group.status_code == 201
    group_id = group.json()["id"]

    dave = await _create_user(client, csrf, "dave")
    erin = await _create_user(client, csrf, "erin")

    replaced = await client.put(
        f"/api/admin/groups/{group_id}/members",
        headers={"X-CSRF-Token": csrf},
        json={"user_ids": [dave, erin]},
    )
    assert replaced.status_code == 200
    assert sorted(replaced.json()["member_ids"]) == sorted([dave, erin])

    # Replacing is authoritative: the old membership does not survive.
    replaced = await client.put(
        f"/api/admin/groups/{group_id}/members",
        headers={"X-CSRF-Token": csrf},
        json={"user_ids": [erin]},
    )
    assert replaced.json()["member_ids"] == [erin]

    listed = await client.get("/api/admin/groups")
    row = next(item for item in listed.json()["items"] if item["id"] == group_id)
    assert row["member_ids"] == [erin]


async def test_duplicate_and_renamed_group_name_is_rejected(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    await client.post(
        "/api/admin/groups", headers={"X-CSRF-Token": csrf}, json={"name": "reviewers"}
    )
    duplicate = await client.post(
        "/api/admin/groups", headers={"X-CSRF-Token": csrf}, json={"name": "reviewers"}
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "group_name_exists"

    other = await client.post(
        "/api/admin/groups", headers={"X-CSRF-Token": csrf}, json={"name": "ops"}
    )
    rename = await client.patch(
        f"/api/admin/groups/{other.json()['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"name": "reviewers"},
    )
    assert rename.status_code == 409


async def test_group_crud(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    group = await client.post(
        "/api/admin/groups", headers={"X-CSRF-Token": csrf}, json={"name": "ops"}
    )
    group_id = group.json()["id"]

    patched = await client.patch(
        f"/api/admin/groups/{group_id}",
        headers={"X-CSRF-Token": csrf},
        json={"description": "Operations", "max_active_turns": 3},
    )
    assert patched.status_code == 200
    assert patched.json()["description"] == "Operations"
    assert patched.json()["max_active_turns"] == 3

    cleared = await client.patch(
        f"/api/admin/groups/{group_id}",
        headers={"X-CSRF-Token": csrf},
        json={"max_active_turns": None},
    )
    assert cleared.json()["max_active_turns"] is None

    deleted = await client.delete(f"/api/admin/groups/{group_id}", headers={"X-CSRF-Token": csrf})
    assert deleted.status_code == 204
    listed = await client.get("/api/admin/groups")
    assert all(item["id"] != group_id for item in listed.json()["items"])


async def test_members_must_exist(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    group = await client.post(
        "/api/admin/groups", headers={"X-CSRF-Token": csrf}, json={"name": "ops"}
    )
    response = await client.put(
        f"/api/admin/groups/{group.json()['id']}/members",
        headers={"X-CSRF-Token": csrf},
        json={"user_ids": ["00000000-0000-0000-0000-000000000000"]},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_user"


async def test_non_admin_cannot_manage_groups(app: FastAPI, client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    await _create_user(client, csrf, "bob")

    bob = AsyncClient(transport=ASGITransport(app=app), base_url="https://dsh.example.com")
    async with bob:
        await bob.post("/api/auth/login", json={"username": "bob", "password": "SomePassword123!"})
        bob_csrf = bob.cookies["dshp_csrf"]
        assert (await bob.get("/api/admin/groups")).status_code == 403
        created = await bob.post(
            "/api/admin/groups",
            headers={"X-CSRF-Token": bob_csrf},
            json={"name": "sneaky"},
        )
        assert created.status_code == 403
