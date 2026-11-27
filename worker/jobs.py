"""Job queue helpers (spec §12.1).

Rows in ``jobs`` are the durable form of a worker task. Claiming uses
``FOR UPDATE SKIP LOCKED`` so two workers never take the same row (SQLite
ignores the clause, which is fine: unit tests run one worker).

Retries are bounded and spaced: attempt *n* schedules the next run 30*n
seconds out. An integration failure is usually transient (a bind mount not yet
written, a database blip), and a tight retry loop against a broken dependency
is how a worker turns one problem into an outage. After ``MAX_ATTEMPTS`` the
job is ``failed`` and visible, not silently retried forever.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Job
from platform_core.timeutil import utcnow

MAX_ATTEMPTS = 3
#: Longest error text kept on the job; the column is TEXT but a traceback
#: pasted whole is noise in an admin list.
MAX_ERROR_CHARS = 2000


async def enqueue(
    db: AsyncSession,
    job_type: str,
    *,
    payload: dict[str, Any] | None = None,
    run_at: datetime | None = None,
) -> Job:
    job = Job(
        type=job_type,
        payload=payload or {},
        run_at=run_at or utcnow(),
        status="pending",
    )
    db.add(job)
    await db.flush()
    return job


async def claim_job(db: AsyncSession) -> Job | None:
    job = await db.scalar(
        select(Job)
        .where(Job.status == "pending", Job.run_at <= utcnow())
        .order_by(Job.run_at, Job.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if job is None:
        return None
    job.status = "running"
    job.attempts = int(job.attempts or 0) + 1
    return job


async def mark_done(db: AsyncSession, job: Job) -> None:
    job.status = "done"
    job.last_error = None


async def mark_failed(db: AsyncSession, job: Job, error: str) -> None:
    job.last_error = error[:MAX_ERROR_CHARS]
    if int(job.attempts or 0) >= MAX_ATTEMPTS:
        job.status = "failed"
        return
    job.status = "pending"
    job.run_at = utcnow() + timedelta(seconds=30 * int(job.attempts or 1))
