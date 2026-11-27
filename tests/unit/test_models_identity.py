import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Group, Session, User, UserGroup


def _new_session(user_id: uuid.UUID, token_hash: str) -> Session:
    now = datetime.now(UTC)
    return Session(
        user_id=user_id,
        token_hash=token_hash,
        expires_at=now + timedelta(hours=1),
        idle_expires_at=now + timedelta(minutes=30),
    )


@pytest.mark.asyncio
async def test_username_is_unique(async_session: AsyncSession):
    async_session.add(User(username="alice", password_hash="x"))
    await async_session.commit()
    async_session.add(User(username="alice", password_hash="y"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_user_group_membership_is_unique(async_session: AsyncSession):
    user = User(username="bob", password_hash="x")
    group = Group(name="reviewers")
    async_session.add_all([user, group])
    await async_session.flush()
    async_session.add(UserGroup(user_id=user.id, group_id=group.id))
    await async_session.commit()
    async_session.add(UserGroup(user_id=user.id, group_id=group.id))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_user_defaults(async_session: AsyncSession):
    user = User(username="carol", password_hash="x")
    async_session.add(user)
    await async_session.flush()
    assert isinstance(user.id, uuid.UUID)
    assert user.role == "user"
    assert user.status == "active"


@pytest.mark.asyncio
async def test_token_hash_is_unique(async_session: AsyncSession):
    user = User(username="dave", password_hash="x")
    async_session.add(user)
    await async_session.flush()
    async_session.add(_new_session(user.id, "token-1"))
    await async_session.commit()
    async_session.add(_new_session(user.id, "token-1"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_session_requires_existing_user(async_session: AsyncSession):
    async_session.add(_new_session(uuid.uuid4(), "orphan-token"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_role_and_status_checks(async_session: AsyncSession):
    async_session.add(User(username="erin", password_hash="x", role="Admin"))
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()

    async_session.add(User(username="frank", password_hash="x", status="actve"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_timestamps_roundtrip_as_utc(async_session: AsyncSession):
    user = User(username="grace", password_hash="x")
    async_session.add(user)
    await async_session.commit()
    await async_session.refresh(user)
    assert user.created_at.tzinfo is not None
    assert user.created_at.utcoffset() == timedelta(0)
