"""Monthly token quota ledger.

A project accumulates usage in ``ProjectQuotaPeriod`` rows keyed by the first
day of the month in the project's own timezone. The row for the current month
is created together with the project, so ordinary reads never write. A row can
still be missing when a project predates that rule, or when a new month starts
before anyone charges tokens; :func:`snapshot` and :func:`ensure_period` cover
both cases, and the charging paths create the row on demand.
``token_limit`` is copied from the project on creation and refreshed on every
``ensure_period`` call, which keeps the ledger's snapshot of the limit
consistent with the project even when an administrator changes it mid-period.

Concurrent first reads can both decide the period is missing, so creation runs
inside a savepoint and treats a duplicate-key error as "someone else won the
race": the row is then re-read instead of failing the request.

``add_tokens_atomic`` exists for the gateway: it advances the counter with a
single ``UPDATE ... SET token_used = token_used + n`` so concurrent requests
cannot lose charges. When the period does not exist yet it creates it and
retries the increment once.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Project, ProjectQuotaPeriod
from platform_core.timeutil import period_reset_at, period_start


@dataclass(frozen=True)
class QuotaSnapshot:
    """Point-in-time view of a project's current quota period."""

    period_start: date
    token_limit: int | None
    token_used: int
    reset_at: datetime

    @property
    def exhausted(self) -> bool:
        return self.token_limit is not None and self.token_used >= self.token_limit

    @property
    def ratio(self) -> float:
        if self.token_limit is None or self.token_limit <= 0:
            return 0.0
        return self.token_used / self.token_limit


async def _get_period(
    db: AsyncSession,
    project_id: uuid.UUID,
    start: date,
    *,
    refresh: bool = False,
) -> ProjectQuotaPeriod | None:
    # ``refresh`` is used only after losing the insert race: the identity map
    # may still hold the rolled-back transient row. A plain get otherwise, so
    # an unflushed in-memory increment is not discarded.
    return await db.get(ProjectQuotaPeriod, (project_id, start), populate_existing=refresh)


async def _period_for(db: AsyncSession, project: Project, start: date) -> ProjectQuotaPeriod:
    """Return the period row for ``start``, creating it exactly once."""
    row = await _get_period(db, project.id, start)
    if row is None:
        try:
            async with db.begin_nested():
                db.add(
                    ProjectQuotaPeriod(
                        project_id=project.id,
                        period_start=start,
                        token_limit=project.token_quota_monthly,
                        token_used=0,
                    )
                )
                await db.flush()
        except IntegrityError:
            # A concurrent request created the row first; the savepoint rollback
            # keeps the outer transaction usable.
            pass
        row = await _get_period(db, project.id, start, refresh=True)
        if row is None:
            raise RuntimeError("quota period row disappeared after a concurrent insert")
    # Applies on both paths: the winner of a creation race may have written a
    # limit that predates this request's view of the project.
    if row.token_limit != project.token_quota_monthly:
        row.token_limit = project.token_quota_monthly
    return row


async def ensure_period(
    db: AsyncSession,
    project: Project,
    *,
    at: datetime | None = None,
) -> ProjectQuotaPeriod:
    """Return the current period row, creating it when it does not exist."""
    return await _period_for(db, project, period_start(project.quota_timezone, at))


async def snapshot(
    db: AsyncSession,
    project: Project,
    *,
    at: datetime | None = None,
) -> QuotaSnapshot:
    """Return the current quota view without writing anything.

    A missing row means the project has not been charged in this period yet, so
    the zero-usage view is synthesized from the project rather than inserted.
    Read endpoints must stay read-only; a lazy insert would turn every list
    request into a write transaction.
    """
    start = period_start(project.quota_timezone, at)
    row = await _get_period(db, project.id, start)
    if row is None:
        return QuotaSnapshot(
            period_start=start,
            token_limit=project.token_quota_monthly,
            token_used=0,
            reset_at=period_reset_at(project.quota_timezone, start),
        )
    return QuotaSnapshot(
        period_start=row.period_start,
        token_limit=row.token_limit,
        token_used=row.token_used,
        reset_at=period_reset_at(project.quota_timezone, row.period_start),
    )


async def add_tokens(
    db: AsyncSession,
    project: Project,
    tokens: int,
    *,
    at: datetime | None = None,
) -> ProjectQuotaPeriod:
    """Charge ``tokens`` to the current period (in-memory, not atomic).

    Serial callers such as the worker use this; the gateway must use
    :func:`add_tokens_atomic` so concurrent requests cannot lose an update.
    """
    row = await ensure_period(db, project, at=at)
    if tokens > 0:
        row.token_used += tokens
    return row


async def _increment(
    db: AsyncSession, project_id: uuid.UUID, start: date, tokens: int
) -> int | None:
    result = await db.execute(
        update(ProjectQuotaPeriod)
        .where(
            ProjectQuotaPeriod.project_id == project_id,
            ProjectQuotaPeriod.period_start == start,
        )
        .values(token_used=ProjectQuotaPeriod.token_used + tokens)
        .returning(ProjectQuotaPeriod.token_used)
    )
    total = result.scalar_one_or_none()
    return int(total) if total is not None else None


async def add_tokens_atomic(
    db: AsyncSession,
    project_id: uuid.UUID,
    start: date,
    tokens: int,
) -> int:
    """Advance the period counter atomically and return the new total.

    ``start`` must be the first day of the period in the project's timezone.
    A missing period is created with the project's current limit, then the
    increment is retried once.
    """
    if tokens <= 0:
        row = await _get_period(db, project_id, start)
        return row.token_used if row else 0

    # ``add_tokens`` mutates the ORM row in memory; the UPDATE below would
    # refresh that row from the database and silently drop the pending charge.
    await db.flush()
    total = await _increment(db, project_id, start, tokens)
    if total is not None:
        return total

    project = await db.get(Project, project_id)
    if project is None:
        return 0
    await _period_for(db, project, start)
    total = await _increment(db, project_id, start, tokens)
    if total is None:
        raise RuntimeError("quota period row vanished during an atomic increment")
    return total


async def set_limit(
    db: AsyncSession,
    project: Project,
    token_limit: int | None,
    *,
    at: datetime | None = None,
) -> ProjectQuotaPeriod:
    """Change the project's monthly limit and the current period's snapshot."""
    project.token_quota_monthly = token_limit
    row = await ensure_period(db, project, at=at)
    row.token_limit = token_limit
    return row
