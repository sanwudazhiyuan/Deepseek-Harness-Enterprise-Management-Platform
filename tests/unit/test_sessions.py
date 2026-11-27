from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.security.sessions import (
    issue_session,
    load_session,
    revoke_session,
    session_cookie_expiry,
)
from platform_core.models import User
from platform_core.timeutil import utcnow


async def _user(session: AsyncSession) -> User:
    user = User(username="alice", password_hash="x")
    session.add(user)
    await session.flush()
    return user


async def test_issue_and_load_session(async_session: AsyncSession):
    user = await _user(async_session)
    issued = issue_session(user.id, ip="127.0.0.1", user_agent="pytest")
    async_session.add(issued.row)
    await async_session.commit()
    loaded = await load_session(async_session, issued.token)
    assert loaded is not None and loaded.user_id == user.id


async def test_revoked_session_does_not_load(async_session: AsyncSession):
    user = await _user(async_session)
    issued = issue_session(user.id, ip="", user_agent="")
    async_session.add(issued.row)
    await async_session.commit()
    await revoke_session(async_session, issued.row)
    await async_session.commit()
    assert await load_session(async_session, issued.token) is None


async def test_expired_session_does_not_load(async_session: AsyncSession):
    user = await _user(async_session)
    issued = issue_session(user.id, ip="", user_agent="")
    issued.row.idle_expires_at = utcnow() - timedelta(seconds=1)
    async_session.add(issued.row)
    await async_session.commit()
    assert await load_session(async_session, issued.token) is None


def test_cookie_expiry_is_bounded():
    assert session_cookie_expiry() > utcnow()


async def test_absolutely_expired_session_does_not_load(async_session: AsyncSession):
    user = await _user(async_session)
    issued = issue_session(user.id, ip="", user_agent="")
    issued.row.expires_at = utcnow() - timedelta(seconds=1)
    async_session.add(issued.row)
    await async_session.commit()
    assert await load_session(async_session, issued.token) is None


async def test_a_quiet_session_refreshes_its_idle_deadline(async_session: AsyncSession):
    user = await _user(async_session)
    issued = issue_session(user.id, ip="", user_agent="")
    issued.row.last_seen_at = utcnow() - timedelta(minutes=5)
    issued.row.idle_expires_at = utcnow() + timedelta(minutes=1)
    async_session.add(issued.row)
    await async_session.commit()

    loaded = await load_session(async_session, issued.token)
    assert loaded is not None
    assert loaded.idle_expires_at > utcnow() + timedelta(hours=7)


async def test_a_fresh_session_is_not_rewritten_on_every_request(async_session: AsyncSession):
    user = await _user(async_session)
    issued = issue_session(user.id, ip="", user_agent="")
    async_session.add(issued.row)
    await async_session.commit()
    before = issued.row.idle_expires_at

    loaded = await load_session(async_session, issued.token)
    assert loaded is not None
    assert loaded.idle_expires_at == before
