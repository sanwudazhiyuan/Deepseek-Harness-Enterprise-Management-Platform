"""Metering: persist a usage record and charge the project quota exactly once.

``request_id`` is globally unique; finalizing the same request twice must be
idempotent and must never double-charge the quota. Incomplete usage and
non-ok statuses are recorded but never charged. Cache tokens are excluded
from the quota charge unless ``quota.include_cache_tokens`` is enabled.
"""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.metering import finalize_usage, record_rejection
from gateway.usage import OpenAIUsageParser, Usage
from platform_core.models import (
    AuditEvent,
    Group,
    Instance,
    ModelRoute,
    Project,
    ProjectQuotaPeriod,
    UsageRecord,
    User,
)
from platform_core.settings import SettingsService
from platform_core.timeutil import period_start


async def _seed(session: AsyncSession):
    user = User(username="u", password_hash="x")
    project = Project(key="p", name="P", token_quota_monthly=1000)
    group = Group(name="g")
    route = ModelRoute(
        key="r",
        display_name="R",
        protocol="anthropic-messages",
        upstream_base_url="https://x",
        upstream_model_id="r",
        context_window=1000,
        max_output_tokens=100,
    )
    session.add_all([user, project, group, route])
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
    return instance, project, route


async def _finalize(
    session: AsyncSession,
    instance: Instance,
    project: Project,
    route: ModelRoute,
    *,
    request_id: str = "req-1",
    usage: Usage | None = None,
    status: str = "ok",
    http_status: int = 200,
    include_cache_tokens: bool = False,
    session_id: str | None = "s1",
) -> UsageRecord:
    return await finalize_usage(
        session,
        request_id=request_id,
        instance_id=instance.id,
        user_id=instance.user_id,
        project_id=project.id,
        group_id=instance.group_id,
        session_id=session_id,
        model_route=route,
        usage=usage if usage is not None else Usage(),
        http_status=http_status,
        status=status,
        include_cache_tokens=include_cache_tokens,
        first_token_ms=10.0,
        latency_ms=100.0,
    )


async def _period(session: AsyncSession, project: Project) -> ProjectQuotaPeriod | None:
    return await session.get(ProjectQuotaPeriod, (project.id, period_start("Asia/Shanghai")))


@pytest.mark.asyncio
async def test_finalize_writes_usage_and_increments_quota(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    usage = Usage(input_tokens=10, output_tokens=5, cache_read_tokens=100, cache_write_tokens=2)
    row = await _finalize(async_session, instance, project, route, usage=usage)
    await async_session.commit()
    assert row.quota_tokens == 15
    assert row.usage_complete is True
    assert row.model_id == route.key
    assert row.model_route_id == route.id
    assert row.session_id == "s1"
    assert row.http_status == 200
    assert row.status == "ok"
    assert row.first_token_ms == 10.0
    assert row.latency_ms == 100.0
    assert (row.cache_read_tokens, row.cache_write_tokens) == (100, 2)

    period = await _period(async_session, project)
    assert period is not None and period.token_used == 15


@pytest.mark.asyncio
async def test_duplicate_request_id_is_idempotent(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    usage = Usage(input_tokens=1, output_tokens=1)
    first = await _finalize(
        async_session, instance, project, route, request_id="req-2", usage=usage, session_id=None
    )
    second = await _finalize(
        async_session, instance, project, route, request_id="req-2", usage=usage, session_id=None
    )
    await async_session.commit()
    rows = (await async_session.execute(select(UsageRecord))).scalars().all()
    assert len(rows) == 1
    assert second.id == first.id
    # The quota must be charged exactly once, not once per finalize call.
    period = await _period(async_session, project)
    assert period is not None and period.token_used == 2


@pytest.mark.asyncio
async def test_include_cache_tokens_charges_cache(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    usage = Usage(input_tokens=10, output_tokens=5, cache_read_tokens=100, cache_write_tokens=2)
    row = await _finalize(
        async_session, instance, project, route, usage=usage, include_cache_tokens=True
    )
    await async_session.commit()
    assert row.quota_tokens == 117
    period = await _period(async_session, project)
    assert period is not None and period.token_used == 117


@pytest.mark.asyncio
async def test_include_cache_tokens_follows_the_setting(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    settings = SettingsService(async_session)
    usage = Usage(input_tokens=10, output_tokens=5, cache_read_tokens=100, cache_write_tokens=2)

    # Absent setting: the default excludes cache tokens.
    include = await settings.get("quota.include_cache_tokens", False)
    assert include is False
    row = await _finalize(
        async_session, instance, project, route, usage=usage, include_cache_tokens=include
    )
    assert row.quota_tokens == 15

    # Enabled setting: cache tokens join the charge.
    await settings.set("quota.include_cache_tokens", True, None)
    include = await settings.get("quota.include_cache_tokens", False)
    assert include is True
    row = await _finalize(
        async_session,
        instance,
        project,
        route,
        request_id="req-setting-on",
        usage=usage,
        include_cache_tokens=include,
    )
    await async_session.commit()
    assert row.quota_tokens == 117
    period = await _period(async_session, project)
    assert period is not None and period.token_used == 132


@pytest.mark.asyncio
async def test_incomplete_usage_is_recorded_but_not_charged(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    row = await _finalize(async_session, instance, project, route, usage=Usage())
    await async_session.commit()
    assert row.usage_complete is False
    assert row.quota_tokens == 0
    assert await _period(async_session, project) is None


@pytest.mark.asyncio
async def test_error_status_is_recorded_but_not_charged(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    usage = Usage(input_tokens=10, output_tokens=5)
    row = await _finalize(
        async_session, instance, project, route, usage=usage, status="error", http_status=502
    )
    await async_session.commit()
    assert row.status == "error" and row.http_status == 502
    assert row.usage_complete is True
    assert await _period(async_session, project) is None


@pytest.mark.asyncio
async def test_record_rejection_quota(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    row = await record_rejection(
        async_session,
        request_id="req-rej",
        instance_id=instance.id,
        user_id=instance.user_id,
        project_id=project.id,
        group_id=instance.group_id,
        session_id=None,
        model_route=route,
        status="quota_rejected",
        http_status=429,
        reason="quota exhausted",
    )
    await async_session.commit()
    assert row.status == "quota_rejected" and row.http_status == 429
    assert row.quota_tokens == 0 and row.usage_complete is False
    assert await _period(async_session, project) is None
    event = await async_session.scalar(
        select(AuditEvent).where(AuditEvent.action == "quota.rejected")
    )
    assert event is not None
    assert event.actor_type == "system"
    assert event.target_type == "project" and event.target_id == str(project.id)
    assert event.detail["request_id"] == "req-rej"
    assert event.detail["model"] == route.key
    assert event.detail["reason"] == "quota exhausted"


@pytest.mark.asyncio
async def test_record_rejection_queue_timeout(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    row = await record_rejection(
        async_session,
        request_id="req-qto",
        instance_id=instance.id,
        user_id=instance.user_id,
        project_id=project.id,
        group_id=instance.group_id,
        session_id=None,
        model_route=route,
        status="queue_timeout",
        http_status=429,
        reason="queue wait exceeded timeout",
    )
    await async_session.commit()
    assert row.status == "queue_timeout"
    event = await async_session.scalar(
        select(AuditEvent).where(AuditEvent.action == "queue.timeout")
    )
    assert event is not None
    assert event.detail["request_id"] == "req-qto"


@pytest.mark.asyncio
async def test_trailing_empty_usage_chunk_still_charges(async_session: AsyncSession):
    # Regression: a real OpenAI usage chunk followed by trailing empty/zero
    # usage chunks must stay complete and be charged end to end.
    instance, project, route = await _seed(async_session)
    parser = OpenAIUsageParser()
    parser.feed(b'data: {"usage":{"prompt_tokens":100,"completion_tokens":50}}\n\n')
    parser.feed(b'data: {"usage":{}}\n\n')
    parser.feed(b"data: [DONE]\n\n")
    parser.finish()
    usage = Usage(
        input_tokens=parser.input_tokens,
        output_tokens=parser.output_tokens,
        cache_read_tokens=parser.cache_read_tokens,
        cache_write_tokens=parser.cache_write_tokens,
    )
    row = await _finalize(async_session, instance, project, route, usage=usage)
    await async_session.commit()
    assert row.usage_complete is True
    assert row.quota_tokens == 150
    period = await _period(async_session, project)
    assert period is not None and period.token_used == 150


@pytest.mark.asyncio
async def test_record_rejection_unknown_status_raises(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    with pytest.raises(ValueError, match="unsupported rejection status"):
        await record_rejection(
            async_session,
            request_id="req-bad-status",
            instance_id=instance.id,
            user_id=instance.user_id,
            project_id=project.id,
            group_id=instance.group_id,
            session_id=None,
            model_route=route,
            status="error",
            http_status=502,
            reason="not a rejection",
        )
    await async_session.commit()
    rows = (await async_session.execute(select(UsageRecord))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_record_rejection_is_idempotent_on_usage_row(async_session: AsyncSession):
    instance, project, route = await _seed(async_session)
    kwargs = dict(
        request_id="req-rej-dup",
        instance_id=instance.id,
        user_id=instance.user_id,
        project_id=project.id,
        group_id=instance.group_id,
        session_id=None,
        model_route=route,
        status="quota_rejected",
        http_status=429,
        reason="quota exhausted",
    )
    first = await record_rejection(async_session, **kwargs)
    second = await record_rejection(async_session, **kwargs)
    await async_session.commit()
    assert second.id == first.id
    rows = (await async_session.execute(select(UsageRecord))).scalars().all()
    assert len(rows) == 1
