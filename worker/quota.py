"""Monthly quota rollover (spec §12.1).

A period row is created lazily on first use, which is enough for correctness
but leaves a project that nobody touches without a row for the new month.
This job materializes the current period for every active project so the
admin view, the portal, and the policy snapshot all agree on the reset
boundary without anyone having to open a project first.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.quota import ensure_period
from platform_core.models import Project


async def rollover_all(db: AsyncSession) -> int:
    projects = (await db.execute(select(Project).where(Project.status == "active"))).scalars().all()
    for project in projects:
        await ensure_period(db, project)
    return len(projects)
