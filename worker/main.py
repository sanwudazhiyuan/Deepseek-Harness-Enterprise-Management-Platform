"""Worker process: claim jobs, run them, reschedule the recurring ones.

One job at a time in this process. The claim query uses ``SKIP LOCKED``, so
running several workers is safe; the sequential loop is simply the smallest
thing that satisfies phase 1.

Recurring work is modelled as ordinary rows: when an archive job finishes it
enqueues the next one 24 hours out, and the rollover job does the same hourly.
A job that crashes is retried by :func:`worker.jobs.mark_failed` and, once out
of attempts, stays ``failed`` for an operator to see instead of looping.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.config import PlatformConfig, get_config
from platform_core.db import make_engine, make_sessionmaker
from platform_core.models import Job
from platform_core.timeutil import utcnow
from worker.archive import archive_all
from worker.jobs import claim_job, enqueue, mark_done, mark_failed
from worker.quota import rollover_all

logger = logging.getLogger("worker")

#: How long an idle worker waits before looking for work again.
IDLE_SLEEP_SECONDS = 5.0
ARCHIVE_INTERVAL = timedelta(hours=24)
ROLLOVER_INTERVAL = timedelta(hours=1)


async def ensure_recurring_jobs(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    """Make sure each recurring job type has at most one live row."""

    async with sessionmaker() as db:
        for job_type in ("archive", "quota_rollover"):
            exists = await db.scalar(
                select(Job.id).where(
                    Job.type == job_type,
                    Job.status.in_(["pending", "running"]),
                )
            )
            if exists is None:
                await enqueue(db, job_type)
        await db.commit()


async def run_job(
    job: Job,
    sessionmaker: async_sessionmaker[AsyncSession],
    config: PlatformConfig,
) -> None:
    async with sessionmaker() as db:
        fresh = await db.get(Job, job.id)
        if fresh is None:
            return
        if fresh.type == "archive":
            await archive_all(db, config.data_root)
            await enqueue(db, "archive", run_at=utcnow() + ARCHIVE_INTERVAL)
        elif fresh.type == "quota_rollover":
            await rollover_all(db)
            await enqueue(db, "quota_rollover", run_at=utcnow() + ROLLOVER_INTERVAL)
        else:
            raise ValueError(f"unknown job type {fresh.type}")
        await mark_done(db, fresh)
        await db.commit()


async def run_once(sessionmaker: async_sessionmaker[AsyncSession], config: PlatformConfig) -> bool:
    """Claim and run at most one job; returns whether work was found."""

    async with sessionmaker() as db:
        job = await claim_job(db)
        await db.commit()
    if job is None:
        return False
    try:
        await run_job(job, sessionmaker, config)
    except Exception as exc:  # noqa: BLE001 - a job failure must not kill the worker
        logger.exception("job %s (%s) failed", job.id, job.type)
        async with sessionmaker() as db:
            fresh = await db.get(Job, job.id)
            if fresh is not None:
                await mark_failed(db, fresh, str(exc))
                await db.commit()
    return True


async def main() -> None:
    config = get_config()
    engine = make_engine(config.database_url)
    try:
        sessionmaker = make_sessionmaker(engine)
        await ensure_recurring_jobs(sessionmaker)
        while True:
            if not await run_once(sessionmaker, config):
                await asyncio.sleep(IDLE_SLEEP_SECONDS)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
