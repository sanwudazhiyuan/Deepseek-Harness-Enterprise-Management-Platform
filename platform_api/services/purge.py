"""Whole-record deletion for users, groups and projects.

Implements the order from
``docs/superpowers/specs/2026-11-26-whole-record-deletion.md``: everything a
deleted record owns goes with it, audit events survive with ``actor_id`` set
to NULL, and instance containers are stopped before their rows are removed so
no container is orphaned.

Postgres enforces these foreign keys immediately and SQLAlchemy's unit of work
does not order deletes across mappers that have no relationship, so every
dependent deletion is issued (and flushed) before its parent. Callers own the
transaction; the endpoint commits once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import delete, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import (
    AuditEvent,
    Conversation,
    ConversationView,
    Group,
    Instance,
    InstanceApiKey,
    InstanceEvent,
    Lease,
    LoginEvent,
    Project,
    ProjectApiKey,
    ProjectServiceUser,
    Setting,
    UsageRecord,
    User,
    VirtualKey,
)

logger = logging.getLogger(__name__)


def _affected(result: object) -> int:
    """Rows touched by a DELETE/UPDATE (``Result`` has no typed ``rowcount``)."""
    return int(getattr(cast(CursorResult[Any], result), "rowcount", 0) or 0)


@dataclass
class PurgeCounts:
    """How many rows of each kind went with the deleted record."""

    counts: dict[str, int] = field(default_factory=dict)

    def add(self, name: str, value: int) -> None:
        if value:
            self.counts[name] = value

    def as_detail(self) -> dict[str, object]:
        return {"deleted": dict(sorted(self.counts.items()))}


async def _purge_instances(db: AsyncSession, runtime: object | None, **where: Any) -> int:
    """Stop matching instance containers, then delete their children and rows."""
    rows = (await db.execute(select(Instance).filter_by(**where))).scalars().all()
    ids = [instance.id for instance in rows]
    for instance in rows:
        if instance.container_id and runtime is not None:
            stop = getattr(runtime, "stop", None)
            if stop is not None:
                try:
                    await stop(instance.container_id, grace_seconds=5)
                except Exception:  # noqa: BLE001 - a gone container must not block the purge
                    logger.warning(
                        "purge: instance %s container stop failed; removing the row anyway",
                        instance.id,
                    )
    if ids:
        # Everything that names an instance is NO ACTION, so it must be removed
        # before the instance rows: keys/events/virtual keys, plus the leases,
        # usage rows and conversations that point at it (conversation children
        # cascade).
        await db.execute(delete(Conversation).where(Conversation.instance_id.in_(ids)))
        await db.execute(delete(Lease).where(Lease.instance_id.in_(ids)))
        await db.execute(delete(UsageRecord).where(UsageRecord.instance_id.in_(ids)))
        for model in (InstanceApiKey, InstanceEvent, VirtualKey):
            await db.execute(delete(model).where(model.instance_id.in_(ids)))
        await db.execute(delete(Instance).where(Instance.id.in_(ids)))
    await db.flush()
    return len(rows)


async def purge_user(db: AsyncSession, user: User, *, runtime: object | None = None) -> PurgeCounts:
    """Delete a user and everything it owns; audit events keep an empty actor.

    The caller has already enforced the gates (not in any group, not self, not
    the last active administrator, not a service account, recent re-auth).
    """
    counts = PurgeCounts()
    counts.add("instances", await _purge_instances(db, runtime, user_id=user.id))
    counts.add(
        "conversation_views",
        _affected(
            await db.execute(delete(ConversationView).where(ConversationView.admin_id == user.id))
        ),
    )
    counts.add(
        "conversations",
        _affected(await db.execute(delete(Conversation).where(Conversation.user_id == user.id))),
    )
    counts.add("leases", _affected(await db.execute(delete(Lease).where(Lease.user_id == user.id))))
    counts.add(
        "usage_records",
        _affected(await db.execute(delete(UsageRecord).where(UsageRecord.user_id == user.id))),
    )
    await db.flush()

    # The audit trail stays, anonymised: migration 0009 narrows the
    # append-only guard to allow exactly this transition (actor_id -> NULL and
    # nothing else), so the event survives without the deleted person's id.
    counts.add(
        "audit_events_anonymised",
        _affected(
            await db.execute(
                update(AuditEvent).where(AuditEvent.actor_id == user.id).values(actor_id=None)
            )
        ),
    )
    await db.execute(update(LoginEvent).where(LoginEvent.user_id == user.id).values(user_id=None))
    await db.execute(
        update(ProjectApiKey).where(ProjectApiKey.created_by == user.id).values(created_by=None)
    )
    await db.execute(update(Setting).where(Setting.updated_by == user.id).values(updated_by=None))
    await db.flush()

    await db.delete(user)
    return counts


async def purge_group(
    db: AsyncSession, group: Group, *, runtime: object | None = None
) -> PurgeCounts:
    """Delete a group and its memberships/usage; the caller gated on projects."""
    counts = PurgeCounts()
    counts.add("instances", await _purge_instances(db, runtime, group_id=group.id))
    counts.add(
        "leases", _affected(await db.execute(delete(Lease).where(Lease.group_id == group.id)))
    )
    counts.add(
        "usage_records",
        _affected(await db.execute(delete(UsageRecord).where(UsageRecord.group_id == group.id))),
    )
    await db.flush()
    await db.delete(group)  # user_groups and project_groups cascade
    return counts


async def purge_project(
    db: AsyncSession, project: Project, *, runtime: object | None = None
) -> PurgeCounts:
    """Delete a project and everything it owns; grants and quota periods cascade."""
    counts = PurgeCounts()
    counts.add("instances", await _purge_instances(db, runtime, project_id=project.id))
    counts.add(
        "conversations",
        _affected(
            await db.execute(delete(Conversation).where(Conversation.project_id == project.id))
        ),
    )
    counts.add(
        "leases", _affected(await db.execute(delete(Lease).where(Lease.project_id == project.id)))
    )
    counts.add(
        "usage_records",
        _affected(
            await db.execute(delete(UsageRecord).where(UsageRecord.project_id == project.id))
        ),
    )
    counts.add(
        "project_api_keys",
        _affected(
            await db.execute(delete(ProjectApiKey).where(ProjectApiKey.project_id == project.id))
        ),
    )
    counts.add(
        "project_service_users",
        _affected(
            await db.execute(
                delete(ProjectServiceUser).where(ProjectServiceUser.project_id == project.id)
            )
        ),
    )
    await db.flush()
    await db.delete(project)
    return counts