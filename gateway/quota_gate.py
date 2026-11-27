"""Quota admission for the model gateway.

Admission is a read-only decision over the project's current quota snapshot;
charging happens later in the metering path. An exhausted project is rejected
with 429 and the period's reset time so clients know when to retry.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.quota import QuotaSnapshot, snapshot
from platform_core.errors import ApiError
from platform_core.models import Project


@dataclass(frozen=True)
class QuotaDecision:
    snapshot: QuotaSnapshot
    allowed: bool

    def reject(self) -> None:
        """Raise 429 when the project's quota is exhausted; no-op otherwise."""
        if not self.allowed:
            raise ApiError(
                429,
                "insufficient_quota",
                f"quota exhausted; resets at {self.snapshot.reset_at.isoformat()}",
            )


async def check_quota(db: AsyncSession, project: Project) -> QuotaDecision:
    """Snapshot the project's quota without writing and decide admission."""
    current = await snapshot(db, project)
    return QuotaDecision(snapshot=current, allowed=not current.exhausted)
