import pytest
import sqlalchemy
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.security.passwords import verify_password
from platform_core.models import AuditEvent, LoginEvent, User

CREDENTIALS = {"username": "admin", "password": "AdminPassword123!"}


async def test_login_sets_cookies_and_returns_user(client: AsyncClient, admin_user: User):
    response = await client.post("/api/auth/login", json=CREDENTIALS)
    assert response.status_code == 200
    assert response.json()["user"]["username"] == "admin"
    assert "dshp_session" in response.cookies or "dshp_session" in client.cookies
    assert "dshp_csrf" in client.cookies
    session_cookie = response.headers.get("set-cookie", "")
    assert "httponly" in session_cookie.lower()


async def test_wrong_password_is_rejected_and_audited(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    response = await client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "wrong-password-value"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_credentials"

    async with session_factory() as db:
        event = (
            await db.execute(
                sqlalchemy.select(LoginEvent).where(LoginEvent.event_type == "login_failed")
            )
        ).scalar_one()
        assert event.username == "admin"
        stored = (await db.execute(sqlalchemy.select(AuditEvent))).scalars().all()
        assert [row.action for row in stored] == ["auth.login_failed"]
        assert stored[0].detail == {"failed_attempts": 1}


async def test_unknown_user_is_audited_without_leaking_existence(client: AsyncClient):
    response = await client.post(
        "/api/auth/login",
        json={"username": "nobody", "password": "whatever-password"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_credentials"


async def test_five_failures_lock_the_account(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    for _ in range(5):
        response = await client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "wrong-password-value"},
        )
        assert response.status_code == 401

    locked = await client.post("/api/auth/login", json=CREDENTIALS)
    assert locked.status_code == 423
    assert locked.json()["error"]["code"] == "account_locked"

    async with session_factory() as db:
        actions = set((await db.execute(sqlalchemy.select(AuditEvent.action))).scalars().all())
    assert actions == {"auth.login_failed", "auth.login_locked"}


async def test_me_requires_a_session(client: AsyncClient):
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_login_then_me_then_logout(client: AsyncClient, admin_user: User):
    await client.post("/api/auth/login", json=CREDENTIALS)
    me = await client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["role"] == "admin"

    csrf = client.cookies["dshp_csrf"]
    out = await client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert out.status_code == 204
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_change_password_revokes_other_sessions_and_keeps_the_current_one(
    app: FastAPI,
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    await client.post("/api/auth/login", json=CREDENTIALS)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://dsh.example.com"
    ) as other:
        await other.post("/api/auth/login", json=CREDENTIALS)
        assert (await other.get("/api/auth/me")).status_code == 200

        csrf = client.cookies["dshp_csrf"]
        response = await client.post(
            "/api/auth/change-password",
            headers={"X-CSRF-Token": csrf},
            json={
                "current_password": "AdminPassword123!",
                "new_password": "NewAdminPassword456!",
            },
        )
        assert response.status_code == 204

        # The session that proved both passwords stays; the other one is gone.
        assert (await client.get("/api/auth/me")).status_code == 200
        assert (await other.get("/api/auth/me")).status_code == 401

    async with session_factory() as db:
        user = (await db.execute(sqlalchemy.select(User))).scalar_one()
        assert verify_password(user.password_hash, "NewAdminPassword456!")
        assert not verify_password(user.password_hash, "AdminPassword123!")


async def test_change_password_rejects_a_weak_new_password(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    await client.post("/api/auth/login", json=CREDENTIALS)
    csrf = client.cookies["dshp_csrf"]
    response = await client.post(
        "/api/auth/change-password",
        headers={"X-CSRF-Token": csrf},
        json={"current_password": "AdminPassword123!", "new_password": "short"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "weak_password"

    async with session_factory() as db:
        user = (await db.execute(sqlalchemy.select(User))).scalar_one()
        assert verify_password(user.password_hash, "AdminPassword123!")


async def test_change_password_requires_csrf(client: AsyncClient, admin_user: User):
    await client.post("/api/auth/login", json=CREDENTIALS)
    response = await client.post(
        "/api/auth/change-password",
        json={"current_password": "AdminPassword123!", "new_password": "NewAdminPassword456!"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_failed"


async def test_wrong_current_password_is_rejected(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    await client.post("/api/auth/login", json=CREDENTIALS)
    csrf = client.cookies["dshp_csrf"]
    response = await client.post(
        "/api/auth/change-password",
        headers={"X-CSRF-Token": csrf},
        json={"current_password": "not-the-password", "new_password": "NewAdminPassword456!"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "current_password_invalid"

    async with session_factory() as db:
        user = (await db.execute(sqlalchemy.select(User))).scalar_one()
        assert verify_password(user.password_hash, "AdminPassword123!")


async def test_reauth_confirms_the_password(
    client: AsyncClient,
    admin_user: User,
):
    await client.post("/api/auth/login", json=CREDENTIALS)
    csrf = client.cookies["dshp_csrf"]

    wrong = await client.post(
        "/api/auth/reauth",
        headers={"X-CSRF-Token": csrf},
        json={"password": "not-the-password"},
    )
    assert wrong.status_code == 400

    right = await client.post(
        "/api/auth/reauth",
        headers={"X-CSRF-Token": csrf},
        json={"password": CREDENTIALS["password"]},
    )
    assert right.status_code == 204


async def test_must_change_password_blocks_everything_else(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
):
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        db.add(
            User(
                username="fresh",
                password_hash=hash_password("FreshPassword123!"),
                role="admin",
                must_change_password=True,
            )
        )
        await db.commit()

    await client.post(
        "/api/auth/login", json={"username": "fresh", "password": "FreshPassword123!"}
    )
    assert (await client.get("/api/auth/me")).status_code == 200

    blocked = await client.get("/api/admin/users")
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "password_change_required"

    csrf = client.cookies["dshp_csrf"]
    changed = await client.post(
        "/api/auth/change-password",
        headers={"X-CSRF-Token": csrf},
        json={"current_password": "FreshPassword123!", "new_password": "FreshPassword456!"},
    )
    assert changed.status_code == 204
    assert (await client.get("/api/admin/users")).status_code == 200


async def test_unknown_user_attempt_is_audited(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
):
    response = await client.post(
        "/api/auth/login", json={"username": "nobody", "password": "whatever-password"}
    )
    assert response.status_code == 401

    async with session_factory() as db:
        row = (
            await db.execute(
                sqlalchemy.select(AuditEvent).where(AuditEvent.action == "auth.login_failed")
            )
        ).scalar_one()
        assert row.actor_type == "system"
        assert row.target_id == "nobody"
        assert row.detail == {"reason": "unknown_user"}


async def test_login_is_rate_limited_per_username_even_with_rotating_forwarded_for(
    client: AsyncClient,
    admin_user: User,
):
    statuses = []
    for index in range(11):
        response = await client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "wrong-password-value"},
            headers={"X-Forwarded-For": f"203.0.113.{index}"},
        )
        statuses.append(response.status_code)

    assert statuses[-1] == 429
    assert response.json()["error"]["code"] == "login_rate_limited"


async def test_a_successful_login_resets_the_failure_streak(client: AsyncClient, admin_user: User):
    for _ in range(4):
        await client.post(
            "/api/auth/login", json={"username": "admin", "password": "wrong-password-value"}
        )
    assert (await client.post("/api/auth/login", json=CREDENTIALS)).status_code == 200

    # The streak restarted at the success, so one more failure must not lock.
    await client.post(
        "/api/auth/login", json={"username": "admin", "password": "wrong-password-value"}
    )
    assert (await client.post("/api/auth/login", json=CREDENTIALS)).status_code == 200


async def test_unknown_users_are_verified_against_a_dummy_hash(client: AsyncClient, monkeypatch):
    calls: list[tuple[str, str]] = []

    async def recording(password_hash: str, password: str) -> bool:
        calls.append((password_hash, password))
        return False

    monkeypatch.setattr("platform_api.api.auth.verify_password_async", recording)
    await client.post("/api/auth/login", json={"username": "nobody", "password": "guess"})

    from platform_api.security.passwords import dummy_hash

    assert calls == [(dummy_hash(), "guess")]


async def test_disabled_users_are_verified_before_the_status_check(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], monkeypatch
):
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        user = User(
            username="eve",
            password_hash=hash_password("EvePassword123!"),
            role="user",
            status="disabled",
            must_change_password=False,
        )
        db.add(user)
        await db.commit()
        eve_hash = user.password_hash

    calls: list[tuple[str, str]] = []

    async def recording(password_hash: str, password: str) -> bool:
        calls.append((password_hash, password))
        return password_hash == eve_hash and password == "EvePassword123!"

    monkeypatch.setattr("platform_api.api.auth.verify_password_async", recording)
    response = await client.post(
        "/api/auth/login", json={"username": "eve", "password": "EvePassword123!"}
    )
    assert response.status_code == 401
    assert calls == [(eve_hash, "EvePassword123!")]


async def test_the_address_limiter_applies_across_usernames(client: AsyncClient):
    statuses = []
    for index in range(21):
        response = await client.post(
            "/api/auth/login",
            json={"username": f"user{index}", "password": "wrong-password-value"},
        )
        statuses.append(response.status_code)
    assert statuses[-1] == 429


async def test_failures_older_than_the_window_start_the_streak_over(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
):
    from datetime import timedelta

    from platform_api.security.passwords import hash_password
    from platform_core.timeutil import utcnow

    async with session_factory() as db:
        db.add(
            User(
                username="alice",
                password_hash=hash_password("AlicePassword123!"),
                role="user",
                must_change_password=False,
                failed_attempts=4,
                failed_since=utcnow() - timedelta(minutes=16),
            )
        )
        await db.commit()

    response = await client.post(
        "/api/auth/login", json={"username": "alice", "password": "wrong-password-value"}
    )
    assert response.status_code == 401

    async with session_factory() as db:
        user = (await db.execute(sqlalchemy.select(User))).scalar_one()
        assert user.failed_attempts == 1
        assert user.locked_until is None


async def test_password_checks_do_not_hold_a_pooled_connection(
    client: AsyncClient,
    app_engine: AsyncEngine,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slow hash must run with no database connection checked out.

    The hash is queued behind a semaphore; a request that keeps its session
    connection while it waits turns a login burst into pool exhaustion.
    """
    import platform_api.api.auth as auth_module

    # Count live checkouts through pool events: the in-memory SQLite pool has
    # no ``checkedout()`` helper, but every checkout/checkin fires an event.
    outstanding = [0]

    def _checkout(*_args: object) -> None:
        outstanding[0] += 1

    def _checkin(*_args: object) -> None:
        outstanding[0] -= 1

    sqlalchemy.event.listen(app_engine.sync_engine, "checkout", _checkout)
    sqlalchemy.event.listen(app_engine.sync_engine, "checkin", _checkin)

    checked_out: list[int] = []
    real = auth_module.verify_password_async

    async def observing(password_hash: str, password: str) -> bool:
        checked_out.append(outstanding[0])
        return await real(password_hash, password)

    monkeypatch.setattr(auth_module, "verify_password_async", observing)

    assert (await client.post("/api/auth/login", json=CREDENTIALS)).status_code == 200
    assert (await client.post("/api/auth/login", json=CREDENTIALS)).status_code == 200
    # Unknown usernames take the same path through a throwaway hash.
    unknown = await client.post(
        "/api/auth/login", json={"username": "nobody", "password": "whatever-password"}
    )
    assert unknown.status_code == 401
    assert checked_out == [0, 0, 0]


async def test_reauth_is_rate_limited_per_user(client: AsyncClient, admin_user: User):
    # _allow() is fail-open when a limiter is missing, so this test pins the
    # reauth_limiter wiring: without it a stolen session could brute-force
    # the current password without limit.
    await client.post("/api/auth/login", json=CREDENTIALS)
    csrf = client.cookies["dshp_csrf"]
    statuses = []
    for _ in range(6):
        response = await client.post(
            "/api/auth/reauth",
            headers={"X-CSRF-Token": csrf},
            json={"password": "wrong-current-password"},
        )
        statuses.append(response.status_code)
    assert statuses[:5] == [400] * 5
    assert statuses[5] == 429
    assert response.json()["error"]["code"] == "reauth_rate_limited"


async def test_change_password_shares_the_reauth_limiter(client: AsyncClient, admin_user: User):
    # change-password consumes the same per-user reauth_limiter; deleting the
    # limiter from the app factory must fail this test too.
    await client.post("/api/auth/login", json=CREDENTIALS)
    csrf = client.cookies["dshp_csrf"]
    statuses = []
    for _ in range(6):
        response = await client.post(
            "/api/auth/change-password",
            headers={"X-CSRF-Token": csrf},
            json={
                "current_password": "wrong-current-password",
                "new_password": "NewAdminPassword456!",
            },
        )
        statuses.append(response.status_code)
    assert statuses[:5] == [400] * 5
    assert statuses[5] == 429
    assert response.json()["error"]["code"] == "reauth_rate_limited"
