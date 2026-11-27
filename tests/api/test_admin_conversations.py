"""Admin conversation list and audited timeline (spec §11.1–§11.3).

The property under test is not "the timeline renders" but "a timeline is never
served without a recorded reason": no reason is a 400, and a successful read
leaves both a view row and an audit event behind.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.models import (
    AuditEvent,
    Conversation,
    ConversationEvent,
    ConversationView,
    Group,
    Instance,
    Project,
    User,
)


async def _conversation(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as db:
        user = User(username="owner", password_hash="x")
        project = Project(key="p-conv", name="P")
        group = Group(name="g-conv")
        db.add_all([user, project, group])
        await db.flush()
        instance = Instance(
            public_id=uuid.UUID("01990000-0000-7000-8000-000000000001"),
            user_id=user.id,
            project_id=project.id,
            group_id=group.id,
            state="running",
        )
        db.add(instance)
        await db.flush()
        conversation = Conversation(
            project_id=project.id,
            user_id=user.id,
            instance_id=instance.id,
            dsh_session_id="s1",
            title="Contract review",
        )
        db.add(conversation)
        await db.flush()
        db.add(
            ConversationEvent(
                conversation_id=conversation.id,
                seq=1,
                event_type="user/message",
                role="user",
                content={"role": "user", "content": "hello"},
            )
        )
        await db.commit()
        return str(conversation.id)


@pytest_asyncio.fixture
async def logged_in(client: Any, admin_user: User) -> Any:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "AdminPassword123!"}
    )
    assert response.status_code in (200, 204)
    return client


async def test_list_conversations(
    logged_in: Any, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _conversation(session_factory)

    response = await logged_in.get("/api/admin/conversations")

    assert response.status_code == 200
    items = response.json()["items"]
    assert items[0]["title"] == "Contract review"
    assert items[0]["project"]["key"] == "p-conv"


async def test_timeline_requires_a_reason(
    logged_in: Any, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    conversation_id = await _conversation(session_factory)

    response = await logged_in.get(f"/api/admin/conversations/{conversation_id}")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "reason_required"


async def test_a_blank_reason_is_not_a_reason(
    logged_in: Any, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    conversation_id = await _conversation(session_factory)

    response = await logged_in.get(
        f"/api/admin/conversations/{conversation_id}", params={"reason": "   "}
    )

    assert response.status_code == 400


async def test_view_is_recorded_before_the_timeline(
    logged_in: Any, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    conversation_id = await _conversation(session_factory)

    response = await logged_in.get(
        f"/api/admin/conversations/{conversation_id}",
        params={"reason": "investigating a complaint"},
    )

    assert response.status_code == 200
    assert response.json()["timeline"][0]["seq"] == 1
    assert response.json()["view_recorded"] is True

    async with session_factory() as db:
        views = (await db.execute(select(ConversationView))).scalars().all()
        audits = (
            (await db.execute(select(AuditEvent).where(AuditEvent.action == "conversation.view")))
            .scalars()
            .all()
        )
    assert len(views) == 1
    assert views[0].reason == "investigating a complaint"
    assert len(audits) == 1
    assert audits[0].target_id == conversation_id


async def test_missing_conversation_is_a_404_and_records_nothing(
    logged_in: Any, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    response = await logged_in.get(
        f"/api/admin/conversations/{uuid.uuid4()}", params={"reason": "checking"}
    )

    assert response.status_code == 404
    async with session_factory() as db:
        assert (await db.execute(select(ConversationView))).scalars().all() == []


async def test_listing_requires_admin(
    client: Any, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _conversation(session_factory)

    response = await client.get("/api/admin/conversations")

    assert response.status_code == 401
