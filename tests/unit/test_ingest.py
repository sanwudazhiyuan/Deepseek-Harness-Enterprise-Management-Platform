"""Conversation ingest: idempotency, redaction, and derived fields."""

from __future__ import annotations

import gzip
import json
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.ingest import MAX_EVENTS, IngestService, decode_envelope
from platform_core.models import Conversation, ConversationEvent, Group, Instance, Project, User


async def _instance(session: AsyncSession) -> Instance:
    user = User(username="u", password_hash="x")
    project = Project(key="p", name="P", redaction_patterns=["sk-[A-Za-z0-9]+"])
    group = Group(name="g")
    session.add_all([user, project, group])
    await session.flush()
    instance = Instance(
        public_id=uuid.uuid4(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
        state="running",
    )
    session.add(instance)
    await session.commit()
    return instance


def _event(seq: int, type_: str, data: dict, ts: str = "2026-11-10T10:00:00.000Z") -> dict:
    return {"seq": seq, "type": type_, "ts": ts, "data": data}


def _envelope(*events: dict, session_id: str = "s1", batch_id: str = "b1") -> dict:
    return {
        "schema_version": 1,
        "session_id": session_id,
        "batch_id": batch_id,
        "events": list(events),
    }


async def test_first_user_message_sets_title_and_events_persist(
    async_session: AsyncSession,
) -> None:
    instance = await _instance(async_session)
    service = IngestService(async_session, instance)

    result = await service.ingest(
        _envelope(
            _event(
                1,
                "user/message",
                {"role": "user", "content": [{"type": "text", "text": "请审查这份合同 sk-abc123"}]},
            ),
            _event(2, "assistant/message", {"role": "assistant", "content": []}),
        )
    )
    await async_session.commit()

    assert result.accepted == 2
    conversation = (await async_session.execute(select(Conversation))).scalar_one()
    assert conversation.title.startswith("请审查这份合同")
    assert conversation.message_count == 2
    events = (
        (await async_session.execute(select(ConversationEvent).order_by(ConversationEvent.seq)))
        .scalars()
        .all()
    )
    assert len(events) == 2
    # Redaction happens on the server too: the plugin's snapshot may be stale.
    assert "sk-abc123" not in str(events[0].content)
    assert "***" in str(events[0].content)


async def test_duplicate_seq_is_ignored(async_session: AsyncSession) -> None:
    instance = await _instance(async_session)
    service = IngestService(async_session, instance)
    payload = _envelope(_event(1, "user/message", {"role": "user", "content": "hi"}))

    await service.ingest(payload)
    result = await service.ingest({**payload, "batch_id": "b2"})
    await async_session.commit()

    assert result.accepted == 0
    assert result.duplicates == 1
    rows = (await async_session.execute(select(ConversationEvent))).scalars().all()
    assert len(rows) == 1


async def test_schema_version_mismatch_is_rejected(async_session: AsyncSession) -> None:
    instance = await _instance(async_session)
    service = IngestService(async_session, instance)

    with pytest.raises(ValueError, match="schema_version"):
        await service.ingest({"schema_version": 99, "session_id": "s1", "events": []})


async def test_too_many_events_is_rejected(async_session: AsyncSession) -> None:
    instance = await _instance(async_session)
    service = IngestService(async_session, instance)

    with pytest.raises(ValueError, match="at most"):
        await service.ingest(
            _envelope(*(_event(index, "turn/start", {}) for index in range(MAX_EVENTS + 1)))
        )


async def test_token_total_and_last_event_at_follow_the_batch(
    async_session: AsyncSession,
) -> None:
    instance = await _instance(async_session)
    service = IngestService(async_session, instance)

    await service.ingest(
        _envelope(
            _event(
                1,
                "assistant/message",
                {
                    "role": "assistant",
                    "content": [],
                    "usage": {"inputTokens": 10, "outputTokens": 5},
                },
                ts="2026-11-10T10:00:00Z",
            ),
            _event(2, "turn/end", {}, ts="2026-11-10T10:05:00Z"),
        )
    )
    await async_session.commit()

    conversation = (await async_session.execute(select(Conversation))).scalar_one()
    assert conversation.token_total == 15
    assert conversation.last_event_at.isoformat().startswith("2026-11-10T10:05")


async def test_a_naive_timestamp_is_not_guessed(async_session: AsyncSession) -> None:
    instance = await _instance(async_session)
    service = IngestService(async_session, instance)

    await service.ingest(_envelope(_event(1, "turn/start", {}, ts="2026-11-10T10:00:00")))
    await async_session.commit()

    event = (await async_session.execute(select(ConversationEvent))).scalar_one()
    assert event.event_ts is None


def test_decode_envelope_decompresses_and_bounds() -> None:
    payload = {"schema_version": 1, "session_id": "s", "events": []}
    raw = json.dumps(payload).encode()

    assert decode_envelope(raw, "") == payload
    assert decode_envelope(gzip.compress(raw), "gzip") == payload

    with pytest.raises(ValueError, match="gzip"):
        decode_envelope(b"not gzip", "gzip")
    with pytest.raises(ValueError, match="JSON"):
        decode_envelope(b"{nope", "")
    with pytest.raises(ValueError, match="object"):
        decode_envelope(b"[]", "")
