"""Job claim, retry, and terminal states (spec §12.1)."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Job
from platform_core.timeutil import utcnow
from worker.jobs import MAX_ATTEMPTS, claim_job, enqueue, mark_done, mark_failed


async def test_claim_only_due_pending_jobs(async_session: AsyncSession) -> None:
    async_session.add(Job(type="archive", run_at=utcnow() - timedelta(seconds=1), status="pending"))
    async_session.add(Job(type="archive", run_at=utcnow() + timedelta(hours=1), status="pending"))
    await async_session.commit()

    job = await claim_job(async_session)
    await async_session.commit()

    assert job is not None
    assert job.status == "running"
    assert job.attempts == 1


async def test_claim_returns_none_when_empty(async_session: AsyncSession) -> None:
    assert await claim_job(async_session) is None


async def test_claim_prefers_the_oldest_due_job(async_session: AsyncSession) -> None:
    older = await enqueue(async_session, "archive", run_at=utcnow() - timedelta(minutes=5))
    await enqueue(async_session, "quota_rollover", run_at=utcnow() - timedelta(minutes=1))
    await async_session.commit()

    claimed = await claim_job(async_session)

    assert claimed is not None and claimed.id == older.id


async def test_failure_retries_then_fails(async_session: AsyncSession) -> None:
    job = await enqueue(async_session, "archive", payload={})
    await async_session.commit()

    for _ in range(MAX_ATTEMPTS):
        claimed = await claim_job(async_session)
        assert claimed is not None and claimed.id == job.id
        await mark_failed(async_session, claimed, "boom")
        claimed.run_at = utcnow()
        await async_session.commit()

    assert job.status == "failed"
    assert job.last_error == "boom"
    assert await claim_job(async_session) is None


async def test_a_retry_is_scheduled_not_immediate(async_session: AsyncSession) -> None:
    job = await enqueue(async_session, "archive")
    await async_session.commit()
    claimed = await claim_job(async_session)

    await mark_failed(async_session, claimed, "boom")
    await async_session.commit()

    assert job.status == "pending"
    # Spaced out: an immediate retry against a broken dependency is a loop.
    assert job.run_at > utcnow() + timedelta(seconds=20)
    assert await claim_job(async_session) is None


async def test_done_is_terminal(async_session: AsyncSession) -> None:
    job = await enqueue(async_session, "archive", payload={})
    await async_session.commit()

    await mark_done(async_session, job)
    await async_session.commit()

    assert job.status == "done"
    assert job.last_error is None
    assert await claim_job(async_session) is None


async def test_error_text_is_bounded(async_session: AsyncSession) -> None:
    job = await enqueue(async_session, "archive")
    await async_session.commit()
    claimed = await claim_job(async_session)

    await mark_failed(async_session, claimed, "x" * 5000)

    assert job.last_error is not None and len(job.last_error) == 2000
    rows = (await async_session.execute(select(Job))).scalars().all()
    assert len(rows) == 1
