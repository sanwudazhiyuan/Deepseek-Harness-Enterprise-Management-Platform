from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import Text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import AuditEvent, User


async def _user(session: AsyncSession) -> User:
    user = User(username=f"u-{uuid.uuid4()}", password_hash="x")
    session.add(user)
    await session.commit()
    return user


@pytest.mark.asyncio
async def test_audit_event_rejects_unknown_actor_type(async_session: AsyncSession):
    async_session.add(AuditEvent(actor_type="bogus", action="user.login"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_audit_event_allows_system_actor_without_actor_id(async_session: AsyncSession):
    event = AuditEvent(actor_type="system", action="quota.rejected")
    async_session.add(event)
    await async_session.commit()
    event_id = event.id

    async_session.expunge_all()
    loaded = await async_session.get(AuditEvent, event_id)
    assert loaded is not None
    assert loaded.actor_id is None
    assert loaded.actor_type == "system"


@pytest.mark.asyncio
async def test_audit_event_persists_structured_detail(async_session: AsyncSession):
    user = await _user(async_session)
    event = AuditEvent(
        actor_id=user.id,
        action="quota.rejected",
        target_type="project",
        target_id="contract-review",
        detail={"limit": 1000, "used": 1200, "reasons": ["monthly", "burst"]},
    )
    async_session.add(event)
    await async_session.commit()
    event_id = event.id

    async_session.expunge_all()
    loaded = await async_session.get(AuditEvent, event_id)
    assert loaded is not None
    assert loaded.detail["used"] == 1200
    assert loaded.detail["reasons"] == ["monthly", "burst"]
    assert loaded.actor_id == user.id


def test_audit_event_user_agent_column_is_text():
    # SQLite does not enforce VARCHAR lengths, so a 600-character round-trip
    # alone cannot prove the column is unbounded. Assert the compiled type.
    assert isinstance(AuditEvent.__table__.c.user_agent.type, Text)


@pytest.mark.asyncio
async def test_audit_event_user_agent_persists_full_length(async_session: AsyncSession):
    user_agent = "u" * 600
    event = AuditEvent(action="user.login", user_agent=user_agent)
    async_session.add(event)
    await async_session.commit()
    event_id = event.id

    async_session.expunge_all()
    loaded = await async_session.get(AuditEvent, event_id)
    assert loaded is not None
    assert len(loaded.user_agent) == 600
    assert loaded.user_agent == user_agent


@pytest.mark.asyncio
async def test_audit_event_created_at_is_utc(async_session: AsyncSession):
    event = AuditEvent(action="user.login")
    async_session.add(event)
    await async_session.commit()
    # Refresh so the assertion runs on a value read back from the database;
    # the in-memory default stays aware even if the column type drops the zone.
    await async_session.refresh(event)

    assert event.created_at.tzinfo is not None
    assert event.created_at.utcoffset() == timedelta(0)


@pytest.mark.asyncio
async def test_audit_event_ids_increase(async_session: AsyncSession):
    first = AuditEvent(action="user.login")
    second = AuditEvent(action="user.logout")
    async_session.add_all([first, second])
    await async_session.commit()

    assert isinstance(first.id, int)
    assert isinstance(second.id, int)
    assert second.id > first.id
