from __future__ import annotations

import asyncio
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.ids import uuid7
from platform_core.models import (
    Conversation,
    ConversationEvent,
    ConversationView,
    Group,
    Instance,
    Job,
    ModelRoute,
    Project,
    ProjectQuotaPeriod,
    Setting,
    UsageRecord,
    User,
)

EntitySet = tuple[User, Group, Project, Instance, ModelRoute]


async def _seed(session: AsyncSession) -> EntitySet:
    """Create real parent rows so foreign keys are satisfied on SQLite."""
    user = User(username=f"u-{uuid.uuid4()}", password_hash="x")
    group = Group(name=f"g-{uuid.uuid4()}")
    project = Project(key=f"p-{uuid.uuid4().hex}", name="Project")
    route = ModelRoute(
        key=f"r-{uuid.uuid4()}",
        display_name="Route",
        protocol="anthropic-messages",
        upstream_base_url="https://api.example.com",
        upstream_model_id="deepseek-v4",
        context_window=128000,
        max_output_tokens=8192,
    )
    session.add_all([user, group, project, route])
    await session.flush()
    instance = Instance(
        public_id=uuid7(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
    )
    session.add(instance)
    await session.commit()
    return user, group, project, instance, route


def _usage(seed: EntitySet, request_id: str, **overrides: object) -> UsageRecord:
    user, group, project, _instance, route = seed
    values: dict[str, object] = {
        "request_id": request_id,
        "instance_id": _instance.id,
        "user_id": user.id,
        "project_id": project.id,
        "group_id": group.id,
        "model_route_id": route.id,
        "model_id": "deepseek-v4",
    }
    values.update(overrides)
    return UsageRecord(**values)


def _conversation(seed: EntitySet, session_id: str, **overrides: object) -> Conversation:
    user, _group, project, instance, _route = seed
    values: dict[str, object] = {
        "project_id": project.id,
        "user_id": user.id,
        "instance_id": instance.id,
        "dsh_session_id": session_id,
    }
    values.update(overrides)
    return Conversation(**values)


async def _other_owner_instance(session: AsyncSession, seed: EntitySet) -> Instance:
    """Create an instance in the same project owned by a different user."""
    _user, group, project, _instance, _route = seed
    user = User(username=f"u-{uuid.uuid4()}", password_hash="x")
    session.add(user)
    await session.flush()
    instance = Instance(
        public_id=uuid7(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
    )
    session.add(instance)
    await session.commit()
    return instance


@pytest.mark.asyncio
async def test_usage_request_id_is_unique(async_session: AsyncSession):
    seed = await _seed(async_session)
    async_session.add(_usage(seed, "req-1"))
    await async_session.commit()

    async_session.add(_usage(seed, "req-1"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_usage_defaults(async_session: AsyncSession):
    seed = await _seed(async_session)
    record = _usage(seed, "req-defaults")
    async_session.add(record)
    await async_session.commit()

    assert record.input_tokens == 0
    assert record.output_tokens == 0
    assert record.cache_read_tokens == 0
    assert record.cache_write_tokens == 0
    assert record.quota_tokens == 0
    assert record.usage_complete is True
    assert record.http_status == 200
    assert record.status == "ok"


@pytest.mark.asyncio
async def test_usage_rejects_unknown_status(async_session: AsyncSession):
    seed = await _seed(async_session)
    async_session.add(_usage(seed, "req-bogus-status", status="bogus"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.parametrize(
    "field",
    ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "quota_tokens"],
)
@pytest.mark.asyncio
async def test_usage_rejects_negative_token_counters(async_session: AsyncSession, field: str):
    seed = await _seed(async_session)
    async_session.add(_usage(seed, f"req-negative-{field}", **{field: -1}))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.parametrize("field", ["first_token_ms", "latency_ms"])
@pytest.mark.asyncio
async def test_usage_rejects_negative_latencies(async_session: AsyncSession, field: str):
    seed = await _seed(async_session)
    async_session.add(_usage(seed, f"req-negative-{field}", **{field: -1}))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_usage_allows_null_session_id(async_session: AsyncSession):
    seed = await _seed(async_session)
    record = _usage(seed, "req-null-session", session_id=None)
    async_session.add(record)
    await async_session.commit()

    assert record.session_id is None


@pytest.mark.asyncio
async def test_usage_session_id_round_trips(async_session: AsyncSession):
    seed = await _seed(async_session)
    record = _usage(seed, "req-session", session_id="session-abc")
    async_session.add(record)
    await async_session.commit()
    record_id = record.id

    async_session.expunge_all()
    loaded = await async_session.get(UsageRecord, record_id)
    assert loaded is not None
    assert loaded.session_id == "session-abc"


@pytest.mark.asyncio
async def test_quota_period_duplicate_rejected_per_project(async_session: AsyncSession):
    seed = await _seed(async_session)
    project_id = seed[2].id
    period = date(2026, 11, 1)

    async_session.add(ProjectQuotaPeriod(project_id=project_id, period_start=period))
    await async_session.commit()

    async_session.add(ProjectQuotaPeriod(project_id=project_id, period_start=period))
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()

    other_project = Project(key=f"p-{uuid.uuid4().hex}", name="Other")
    async_session.add(other_project)
    await async_session.flush()
    async_session.add(ProjectQuotaPeriod(project_id=other_project.id, period_start=period))
    await async_session.commit()

    count = await async_session.scalar(select(func.count()).select_from(ProjectQuotaPeriod))
    assert count == 2


@pytest.mark.asyncio
async def test_quota_period_rejects_negative_token_used(async_session: AsyncSession):
    seed = await _seed(async_session)
    async_session.add(
        ProjectQuotaPeriod(
            project_id=seed[2].id,
            period_start=date(2026, 11, 1),
            token_used=-1,
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_quota_period_rejects_negative_token_limit(async_session: AsyncSession):
    seed = await _seed(async_session)
    async_session.add(
        ProjectQuotaPeriod(
            project_id=seed[2].id,
            period_start=date(2026, 11, 1),
            token_limit=-1,
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_quota_period_updated_at_advances(async_session: AsyncSession):
    seed = await _seed(async_session)
    period = ProjectQuotaPeriod(
        project_id=seed[2].id,
        period_start=date(2026, 11, 1),
        token_used=10,
    )
    async_session.add(period)
    await async_session.commit()
    # Refresh so the assertion runs on a value read back from the database;
    # SQLite would otherwise hide a timezone-dropping column type.
    await async_session.refresh(period)
    first_updated_at = period.updated_at
    assert first_updated_at.tzinfo is not None
    assert first_updated_at.utcoffset() == timedelta(0)

    await asyncio.sleep(0.001)
    period.token_used = 11
    await async_session.commit()
    await async_session.refresh(period)

    assert period.updated_at > first_updated_at


@pytest.mark.asyncio
async def test_conversation_instance_session_is_unique(async_session: AsyncSession):
    seed = await _seed(async_session)
    async_session.add(_conversation(seed, "session-1"))
    await async_session.commit()

    async_session.add(_conversation(seed, "session-1"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_conversation_session_id_allowed_under_different_instance(
    async_session: AsyncSession,
):
    seed = await _seed(async_session)
    async_session.add(_conversation(seed, "shared-session"))
    await async_session.commit()

    other_instance = await _other_owner_instance(async_session, seed)
    async_session.add(
        _conversation(
            seed,
            "shared-session",
            instance_id=other_instance.id,
            user_id=other_instance.user_id,
        )
    )
    await async_session.commit()

    count = await async_session.scalar(select(func.count()).select_from(Conversation))
    assert count == 2


@pytest.mark.asyncio
async def test_conversation_event_seq_is_unique(async_session: AsyncSession):
    seed = await _seed(async_session)
    conversation = _conversation(seed, "session-seq")
    async_session.add(conversation)
    await async_session.flush()
    conversation_id = conversation.id

    async_session.add(
        ConversationEvent(
            conversation_id=conversation_id,
            seq=1,
            event_type="user/message",
        )
    )
    await async_session.commit()

    async_session.add(
        ConversationEvent(
            conversation_id=conversation_id,
            seq=1,
            event_type="user/message",
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_conversation_event_rejects_negative_seq(async_session: AsyncSession):
    seed = await _seed(async_session)
    conversation = _conversation(seed, "session-negative-seq")
    async_session.add(conversation)
    await async_session.flush()

    async_session.add(
        ConversationEvent(
            conversation_id=conversation.id,
            seq=-1,
            event_type="user/message",
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_conversation_event_seq_allowed_across_conversations(
    async_session: AsyncSession,
):
    seed = await _seed(async_session)
    first_conversation = _conversation(seed, "session-a")
    second_conversation = _conversation(seed, "session-b")
    async_session.add_all([first_conversation, second_conversation])
    await async_session.flush()

    async_session.add_all(
        [
            ConversationEvent(
                conversation_id=first_conversation.id,
                seq=1,
                event_type="user/message",
            ),
            ConversationEvent(
                conversation_id=second_conversation.id,
                seq=1,
                event_type="user/message",
            ),
        ]
    )
    await async_session.commit()

    count = await async_session.scalar(select(func.count()).select_from(ConversationEvent))
    assert count == 2


@pytest.mark.asyncio
async def test_deleting_conversation_cascades_events(async_session: AsyncSession):
    seed = await _seed(async_session)
    conversation = _conversation(seed, "session-cascade")
    async_session.add(conversation)
    await async_session.flush()
    conversation_id = conversation.id
    async_session.add_all(
        [
            ConversationEvent(conversation_id=conversation_id, seq=1, event_type="user/message"),
            ConversationEvent(
                conversation_id=conversation_id, seq=2, event_type="assistant/message"
            ),
        ]
    )
    await async_session.commit()

    await async_session.delete(conversation)
    await async_session.commit()

    count = await async_session.scalar(
        select(func.count())
        .select_from(ConversationEvent)
        .where(ConversationEvent.conversation_id == conversation_id)
    )
    assert count == 0


@pytest.mark.asyncio
async def test_deleting_conversation_cascades_views(async_session: AsyncSession):
    seed = await _seed(async_session)
    conversation = _conversation(seed, "session-view-cascade")
    async_session.add(conversation)
    await async_session.flush()
    conversation_id = conversation.id
    async_session.add(
        ConversationView(
            admin_id=seed[0].id,
            conversation_id=conversation_id,
            reason="audit",
        )
    )
    await async_session.commit()

    await async_session.delete(conversation)
    await async_session.commit()

    count = await async_session.scalar(
        select(func.count())
        .select_from(ConversationView)
        .where(ConversationView.conversation_id == conversation_id)
    )
    assert count == 0


@pytest.mark.asyncio
async def test_conversation_event_ids_increase(async_session: AsyncSession):
    seed = await _seed(async_session)
    conversation = _conversation(seed, "session-autoincrement")
    async_session.add(conversation)
    await async_session.flush()

    first = ConversationEvent(conversation_id=conversation.id, seq=1, event_type="user/message")
    second = ConversationEvent(
        conversation_id=conversation.id, seq=2, event_type="assistant/message"
    )
    async_session.add_all([first, second])
    await async_session.commit()

    assert isinstance(first.id, int)
    assert isinstance(second.id, int)
    assert second.id > first.id


@pytest.mark.asyncio
async def test_conversation_view_ids_increase(async_session: AsyncSession):
    seed = await _seed(async_session)
    conversation = _conversation(seed, "session-views")
    async_session.add(conversation)
    await async_session.flush()

    first = ConversationView(admin_id=seed[0].id, conversation_id=conversation.id, reason="audit")
    second = ConversationView(admin_id=seed[0].id, conversation_id=conversation.id, reason="audit")
    async_session.add_all([first, second])
    await async_session.commit()

    assert isinstance(first.id, int)
    assert isinstance(second.id, int)
    assert second.id > first.id


@pytest.mark.parametrize("field", ["message_count", "token_total"])
@pytest.mark.asyncio
async def test_conversation_rejects_negative_counters(async_session: AsyncSession, field: str):
    seed = await _seed(async_session)
    async_session.add(_conversation(seed, f"session-{field}", **{field: -1}))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_setting_round_trips_scalar(async_session: AsyncSession):
    async_session.add(Setting(key="scheduler.total_slots", value=20))
    await async_session.commit()

    async_session.expunge_all()
    loaded = await async_session.get(Setting, "scheduler.total_slots")
    assert loaded is not None
    assert loaded.value == 20


@pytest.mark.asyncio
async def test_setting_round_trips_nested_structure(async_session: AsyncSession):
    value = {"limits": {"daily": 1000, "burst": [10, 20]}, "enabled": True}
    async_session.add(Setting(key="quota.policy", value=value))
    await async_session.commit()

    async_session.expunge_all()
    loaded = await async_session.get(Setting, "quota.policy")
    assert loaded is not None
    assert loaded.value == value


@pytest.mark.asyncio
async def test_setting_updated_at_advances(async_session: AsyncSession):
    setting = Setting(key="retention.hot_days", value=7)
    async_session.add(setting)
    await async_session.commit()
    first_updated_at = setting.updated_at

    await asyncio.sleep(0.001)
    setting.value = 14
    await async_session.commit()
    await async_session.refresh(setting)

    assert setting.updated_at > first_updated_at


@pytest.mark.asyncio
async def test_job_defaults(async_session: AsyncSession):
    job = Job(type="archive")
    async_session.add(job)
    await async_session.commit()

    assert job.status == "pending"
    assert job.attempts == 0
    assert job.payload == {}
    assert job.last_error is None


@pytest.mark.asyncio
async def test_job_rejects_unknown_status(async_session: AsyncSession):
    async_session.add(Job(type="archive", status="cancelled"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_job_rejects_unknown_type(async_session: AsyncSession):
    async_session.add(Job(type="cleanup"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_job_rejects_negative_attempts(async_session: AsyncSession):
    async_session.add(Job(type="archive", attempts=-1))
    with pytest.raises(IntegrityError):
        await async_session.commit()
