from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.quota import (
    add_tokens,
    add_tokens_atomic,
    ensure_period,
    set_limit,
    snapshot,
)
from platform_core.models import Project, ProjectQuotaPeriod
from platform_core.timeutil import period_start


async def _project(session: AsyncSession, limit: int | None = 1000) -> Project:
    project = Project(
        key="p1",
        name="P1",
        token_quota_monthly=limit,
        quota_timezone="Asia/Shanghai",
    )
    session.add(project)
    await session.flush()
    return project


async def test_period_uses_project_timezone(async_session: AsyncSession):
    project = await _project(async_session)
    at = datetime(2026, 10, 31, 17, 0, tzinfo=UTC)  # 2026-11-01 01:00 +08:00
    row = await ensure_period(async_session, project, at=at)
    assert row.period_start == date(2026, 11, 1)


async def test_snapshot_reports_exhaustion_and_ratio(async_session: AsyncSession):
    project = await _project(async_session, limit=100)
    await add_tokens(async_session, project, 80)
    now = await snapshot(async_session, project)
    assert now.token_used == 80 and now.exhausted is False and now.ratio == 0.8
    await add_tokens(async_session, project, 30)
    later = await snapshot(async_session, project)
    assert later.exhausted is True and later.ratio == 1.1


async def test_unlimited_project_never_exhausts(async_session: AsyncSession):
    project = await _project(async_session, limit=None)
    await add_tokens(async_session, project, 10_000_000)
    now = await snapshot(async_session, project)
    assert now.token_limit is None
    assert now.exhausted is False


async def test_set_limit_updates_current_snapshot(async_session: AsyncSession):
    project = await _project(async_session, limit=100)
    await set_limit(async_session, project, 500)
    now = await snapshot(async_session, project)
    assert now.token_limit == 500


async def test_snapshot_does_not_create_a_period_row(async_session: AsyncSession):
    project = await _project(async_session, limit=250)
    now = await snapshot(async_session, project)
    assert now.token_limit == 250
    assert now.token_used == 0
    count = await async_session.scalar(select(func.count()).select_from(ProjectQuotaPeriod))
    assert count == 0


async def test_reset_at_is_next_month_in_utc(async_session: AsyncSession):
    project = await _project(async_session)
    now = await snapshot(async_session, project, at=datetime(2026, 12, 15, tzinfo=UTC))
    # January 1 00:00 in Asia/Shanghai is December 31 16:00 UTC.
    assert now.reset_at == datetime(2026, 12, 31, 16, 0, tzinfo=UTC)


async def test_atomic_increment_keeps_a_pending_in_memory_charge(async_session: AsyncSession):
    project = await _project(async_session, limit=1000)
    await add_tokens(async_session, project, 80)
    start = period_start(project.quota_timezone)
    total = await add_tokens_atomic(async_session, project.id, start, 30)
    assert total == 110
    row = await async_session.get(ProjectQuotaPeriod, (project.id, start))
    assert row is not None and row.token_used == 110


async def test_atomic_increment_creates_a_missing_period(async_session: AsyncSession):
    project = await _project(async_session, limit=500)
    start = period_start(project.quota_timezone)
    total = await add_tokens_atomic(async_session, project.id, start, 25)
    assert total == 25
    row = await async_session.get(ProjectQuotaPeriod, (project.id, start))
    assert row is not None and row.token_limit == 500 and row.token_used == 25
