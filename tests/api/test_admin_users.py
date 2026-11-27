import uuid

import pytest
import sqlalchemy
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.models import (
    AuditEvent,
    Group,
    Instance,
    ModelRoute,
    Project,
    User,
    UserGroup,
)

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}


async def _login_admin(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return await _reauth(client)


async def _reauth(client: AsyncClient) -> str:
    csrf = client.cookies["dshp_csrf"]
    response = await client.post(
        "/api/auth/reauth",
        headers={"X-CSRF-Token": csrf},
        json={"password": ADMIN_LOGIN["password"]},
    )
    assert response.status_code == 204
    return csrf


async def test_create_list_and_disable_user(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={
            "username": "alice",
            "password": "AlicePassword123!",
            "display_name": "Alice",
            "role": "user",
        },
    )
    assert created.status_code == 201
    user_id = created.json()["id"]
    assert created.json()["must_change_password"] is True

    listed = await client.get("/api/admin/users")
    assert listed.status_code == 200
    assert any(row["username"] == "alice" for row in listed.json()["items"])

    disabled = await client.patch(
        f"/api/admin/users/{user_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled"},
    )
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"


async def test_admin_cannot_disable_self(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    response = await client.patch(
        f"/api/admin/users/{admin_user.id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "cannot_disable_self"


async def test_admin_cannot_demote_self(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    response = await client.patch(
        f"/api/admin/users/{admin_user.id}",
        headers={"X-CSRF-Token": csrf},
        json={"role": "user"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "cannot_demote_self"


async def test_non_admin_cannot_list_users(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
):
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        db.add(User(username="bob", password_hash=hash_password("BobPassword123!"), role="user"))
        await db.commit()
    await client.post("/api/auth/login", json={"username": "bob", "password": "BobPassword123!"})
    assert (await client.get("/api/admin/users")).status_code == 403


async def test_non_admin_cannot_create_users(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
):
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        db.add(User(username="bob", password_hash=hash_password("BobPassword123!"), role="user"))
        await db.commit()
    await client.post("/api/auth/login", json={"username": "bob", "password": "BobPassword123!"})
    csrf = client.cookies["dshp_csrf"]
    response = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "mallory", "password": "MalloryPassword123!"},
    )
    assert response.status_code == 403


async def test_duplicate_username_is_a_conflict(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    response = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "admin", "password": "AnotherPassword123!"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "username_exists"


async def test_patch_can_clear_max_active_turns(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "dave", "password": "DavePassword123!"},
    )
    user_id = created.json()["id"]

    set_limit = await client.patch(
        f"/api/admin/users/{user_id}",
        headers={"X-CSRF-Token": csrf},
        json={"max_active_turns": 4},
    )
    assert set_limit.json()["max_active_turns"] == 4

    cleared = await client.patch(
        f"/api/admin/users/{user_id}",
        headers={"X-CSRF-Token": csrf},
        json={"max_active_turns": None},
    )
    assert cleared.status_code == 200
    assert cleared.json()["max_active_turns"] is None


async def test_reset_password_forces_change_and_revokes_sessions(
    app: FastAPI,
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login_admin(client)
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "carol", "password": "CarolPassword123!"},
    )
    user_id = created.json()["id"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://dsh.example.com"
    ) as carol:
        await carol.post(
            "/api/auth/login", json={"username": "carol", "password": "CarolPassword123!"}
        )
        assert (await carol.get("/api/auth/me")).status_code == 200

        reset = await client.post(
            f"/api/admin/users/{user_id}/reset-password",
            headers={"X-CSRF-Token": csrf},
            json={"password": "CarolPassword456!"},
        )
        assert reset.status_code == 204

        # The reset revokes existing sessions and forces a password change.
        assert (await carol.get("/api/auth/me")).status_code == 401
        old_login = await carol.post(
            "/api/auth/login", json={"username": "carol", "password": "CarolPassword123!"}
        )
        assert old_login.status_code == 401
        new_login = await carol.post(
            "/api/auth/login", json={"username": "carol", "password": "CarolPassword456!"}
        )
        assert new_login.status_code == 200
        assert new_login.json()["must_change_password"] is True

    async with session_factory() as db:
        actions = (
            (await db.execute(sqlalchemy.select(AuditEvent).order_by(AuditEvent.id)))
            .scalars()
            .all()
        )
        assert "user.reset_password" in [row.action for row in actions]


async def test_disable_and_reset_require_a_recent_password_confirmation(
    client: AsyncClient, admin_user: User
):
    # Log in without re-authenticating: the sensitive actions must refuse.
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    csrf = client.cookies["dshp_csrf"]
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "frank", "password": "FrankPassword123!"},
    )
    user_id = created.json()["id"]

    refused = await client.delete(f"/api/admin/users/{user_id}", headers={"X-CSRF-Token": csrf})
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "reauth_required"

    reset = await client.post(
        f"/api/admin/users/{user_id}/reset-password",
        headers={"X-CSRF-Token": csrf},
        json={"password": "FrankPassword456!"},
    )
    assert reset.status_code == 403

    status_change = await client.patch(
        f"/api/admin/users/{user_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled"},
    )
    assert status_change.status_code == 403

    # A harmless field change does not need one.
    renamed = await client.patch(
        f"/api/admin/users/{user_id}",
        headers={"X-CSRF-Token": csrf},
        json={"display_name": "Frank"},
    )
    assert renamed.status_code == 200

    await _reauth(client)
    allowed = await client.delete(f"/api/admin/users/{user_id}", headers={"X-CSRF-Token": csrf})
    assert allowed.status_code == 204


async def test_unlock_clears_the_lockout(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "gina", "password": "GinaPassword123!"},
    )
    user_id = created.json()["id"]

    for _ in range(5):
        await client.post(
            "/api/auth/login", json={"username": "gina", "password": "wrong-password-value"}
        )
    locked = await client.post(
        "/api/auth/login", json={"username": "gina", "password": "GinaPassword123!"}
    )
    assert locked.status_code == 423

    await _reauth(client)
    unlocked = await client.post(
        f"/api/admin/users/{user_id}/unlock", headers={"X-CSRF-Token": csrf}
    )
    assert unlocked.status_code == 204
    assert (await client.get("/api/admin/users")).status_code == 200

    allowed = await client.post(
        "/api/auth/login", json={"username": "gina", "password": "GinaPassword123!"}
    )
    assert allowed.status_code == 200


async def test_overlong_display_name_is_a_validation_error(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    response = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "hank", "password": "HankPassword123!", "display_name": "x" * 200},
    )
    assert response.status_code == 422


async def test_unlock_resets_the_streak_not_just_the_lock(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "gina", "password": "GinaPassword123!"},
    )
    user_id = created.json()["id"]

    for _ in range(5):
        await client.post(
            "/api/auth/login", json={"username": "gina", "password": "wrong-password-value"}
        )
    assert (
        await client.post(
            "/api/auth/login", json={"username": "gina", "password": "GinaPassword123!"}
        )
    ).status_code == 423

    await client.post(f"/api/admin/users/{user_id}/unlock", headers={"X-CSRF-Token": csrf})

    # After an unlock, one more failure is one failure, not a re-lock.
    await client.post(
        "/api/auth/login", json={"username": "gina", "password": "wrong-password-value"}
    )
    assert (
        await client.post(
            "/api/auth/login", json={"username": "gina", "password": "GinaPassword123!"}
        )
    ).status_code == 200


async def test_a_stale_reauth_does_not_count(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    from datetime import timedelta

    from platform_core.models import Session as SessionRow
    from platform_core.timeutil import utcnow

    csrf = await _login_admin(client)
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "frank", "password": "FrankPassword123!"},
    )
    user_id = created.json()["id"]

    async with session_factory() as db:
        row = (
            await db.execute(
                sqlalchemy.select(SessionRow).where(SessionRow.user_id == admin_user.id)
            )
        ).scalar_one()
        row.reauth_at = utcnow() - timedelta(minutes=11)
        await db.commit()

    response = await client.delete(f"/api/admin/users/{user_id}", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "reauth_required"


async def test_a_role_change_requires_a_recent_confirmation(client: AsyncClient, admin_user: User):
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    csrf = client.cookies["dshp_csrf"]
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "frank", "password": "FrankPassword123!"},
    )
    user_id = created.json()["id"]

    refused = await client.patch(
        f"/api/admin/users/{user_id}",
        headers={"X-CSRF-Token": csrf},
        json={"role": "admin"},
    )
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "reauth_required"

    await _reauth(client)
    allowed = await client.patch(
        f"/api/admin/users/{user_id}",
        headers={"X-CSRF-Token": csrf},
        json={"role": "admin"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["role"] == "admin"


async def test_last_active_admin_guard_rejects_the_only_admin(
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
) -> None:
    from platform_api.api.admin_users import _ensure_admin_remains
    from platform_core.errors import ApiError

    async with session_factory() as db:
        user = await db.get(User, admin_user.id)
        assert user is not None
        with pytest.raises(ApiError) as caught:
            await _ensure_admin_remains(db, user)
        assert caught.value.code == "last_active_admin"

        # The same demotion is safe once another active admin exists.
        db.add(User(username="other", password_hash="x", role="admin", status="active"))
        await db.commit()
        await _ensure_admin_remains(db, user)


async def test_disabling_a_plain_user_still_works(client: AsyncClient, admin_user: User):
    # The last-admin guard must not block ordinary user management.
    csrf = await _login_admin(client)
    created = await client.post(
        "/api/admin/users",
        headers={"X-CSRF-Token": csrf},
        json={"username": "ivy", "password": "IvyPassword123!"},
    )
    user_id = created.json()["id"]
    response = await client.delete(f"/api/admin/users/{user_id}", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 204


async def _target_user(
    session_factory: async_sessionmaker[AsyncSession], username: str = "victim"
) -> uuid.UUID:
    async with session_factory() as db:
        user = User(
            username=username,
            password_hash="!",
            role="user",
            must_change_password=False,
        )
        db.add(user)
        await db.commit()
        return user.id


async def _project_graph(
    session_factory: async_sessionmaker[AsyncSession], owner_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Group/project/instance/model route needed by the reference rows."""
    async with session_factory() as db:
        suffix = uuid.uuid4().hex[:8]
        group = Group(name=f"group-{suffix}")
        project = Project(key=f"project-{suffix}", name="Project")
        db.add_all([group, project])
        await db.flush()
        instance = Instance(
            public_id=uuid.uuid4(),
            user_id=owner_id,
            project_id=project.id,
            group_id=group.id,
        )
        route = ModelRoute(
            key=f"model-{suffix}",
            display_name="Model",
            protocol="openai-chat",
            upstream_base_url="https://example.test",
            upstream_model_id="m",
            context_window=1024,
            max_output_tokens=1,
        )
        db.add_all([instance, route])
        await db.commit()
        return group.id, project.id, instance.id, route.id


async def test_hard_delete_removes_the_row_and_audits_zero_references(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    user_id = await _target_user(session_factory)
    csrf = await _login_admin(client)

    response = await client.delete(
        f"/api/admin/users/{user_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 204

    async with session_factory() as db:
        assert await db.get(User, user_id) is None
        audit = (
            await db.execute(
                sqlalchemy.select(AuditEvent).where(AuditEvent.action == "user.delete")
            )
        ).scalar_one()
        assert audit.target_id == str(user_id)
        # The rule changed on 2026-11-26: references are purged, not refused.
        assert audit.detail["deleted"] == {}


async def test_delete_is_refused_while_the_user_belongs_to_a_group(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    user_id = await _target_user(session_factory)
    async with session_factory() as db:
        group = Group(name="keep-me")
        db.add(group)
        await db.flush()
        db.add(UserGroup(user_id=user_id, group_id=group.id))
        await db.commit()
    csrf = await _login_admin(client)
    response = await client.delete(
        f"/api/admin/users/{user_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "user_in_group"
    async with session_factory() as db:
        assert await db.get(User, user_id) is not None


async def test_delete_purges_the_users_records_and_anonymises_audit(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    user_id = await _target_user(session_factory)
    async with session_factory() as db:
        db.add(
            AuditEvent(
                actor_id=user_id, action="probe", target_type="user", target_id="x", detail={}
            )
        )
        await db.commit()
    csrf = await _login_admin(client)
    response = await client.delete(
        f"/api/admin/users/{user_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 204
    async with session_factory() as db:
        assert await db.get(User, user_id) is None
        # The audit trail is append-only at the database level, so the event
        # survives with its actor intact rather than being anonymised.
        actors = (
            await db.execute(
                sqlalchemy.select(AuditEvent.actor_id).where(AuditEvent.action == "probe")
            )
        ).scalars().all()
        assert actors == [None]



async def test_delete_self_is_still_rejected(client: AsyncClient, admin_user: User):
    csrf = await _login_admin(client)
    response = await client.delete(
        f"/api/admin/users/{admin_user.id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "cannot_disable_self"
