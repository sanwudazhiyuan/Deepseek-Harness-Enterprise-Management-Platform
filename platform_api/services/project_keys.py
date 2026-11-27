"""Project-scoped machine credentials and the service account behind them.

The M2M entry (spec §7.1, External integration) reuses the ordinary instance
model: a project's external callers act as one synthetic service account, so
entitlement resolution, quota, and the concurrency cap need no M2M-specific
branches. This module owns that account's lifecycle and the hashed project API
keys that authenticate a caller as it.

The service account is **never looked up by username** — only through
``project_service_users`` — because its derived name could otherwise match a
real human account and adopt it. Its group membership is re-synchronised on
every call (issuance, integration open, ForwardAuth), not only at creation:
``PUT /api/admin/groups/{id}/members`` replaces membership wholesale, and a
group-edge change must not silently strand M2M traffic.

Calls flush but never commit; the caller owns the transaction boundary. That
matters for ForwardAuth, which runs on every asset request: membership
re-sync writes only when the set actually changed, and ``resolve_key`` writes
``last_used_at`` only when ``touch=True`` (the integration ``open`` path).
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.crypto import generate_token, sha256_hex
from platform_core.models import (
    Project,
    ProjectApiKey,
    ProjectGroup,
    ProjectServiceUser,
    User,
    UserGroup,
)
from platform_core.timeutil import utcnow

KEY_PREFIX = "pkp_"
#: Length of the stored, human-recognizable key prefix. Short enough that the
#: remaining secret cannot be reconstructed, long enough to tell keys apart.
DISPLAY_PREFIX_LENGTH = 16
MAX_USERNAME_LENGTH = 64


def service_username(project: Project) -> str:
    """Derive a deterministic, length-capped username for the service account.

    ``users.username`` is ``String(64)``; a 64-character project key would
    overflow it once the ``svc-`` prefix and a collision-avoiding suffix are
    added, so the key part is truncated before the digest is appended.
    """
    digest = sha256_hex(f"svc:{project.id}")[:8]
    base = f"svc-{project.key}"[: MAX_USERNAME_LENGTH - len(digest) - 1]
    return f"{base}-{digest}"


async def _authorizing_group_id(db: AsyncSession, project_id: uuid.UUID) -> uuid.UUID | None:
    """Return the project's highest-weight group, ties broken like the resolver.

    ``resolve_entitlement`` breaks weight ties by the group id, so the service
    account joins the same edge a human with a single group would resolve to.
    """
    return await db.scalar(
        select(ProjectGroup.group_id)
        .where(ProjectGroup.project_id == project_id)
        .order_by(ProjectGroup.weight.desc(), ProjectGroup.group_id)
        .limit(1)
    )


async def _sync_membership(db: AsyncSession, user: User, project_id: uuid.UUID) -> None:
    target = await _authorizing_group_id(db, project_id)
    current = set(
        (
            await db.execute(select(UserGroup.group_id).where(UserGroup.user_id == user.id))
        )
        .scalars()
        .all()
    )
    desired = {target} if target is not None else set()
    if current == desired:
        return
    # The platform owns this account outright, so replacing its whole set is
    # correct: a stale edge from a previous group would otherwise keep
    # resolving an entitlement the project no longer grants.
    await db.execute(delete(UserGroup).where(UserGroup.user_id == user.id))
    if target is not None:
        db.add(UserGroup(user_id=user.id, group_id=target))
    await db.flush()


async def ensure_service_user(db: AsyncSession, project: Project) -> User:
    """Return the project's service account, creating or repairing it.

    Idempotent and safe to call on every integration request. ``password_hash``
    is the unusable sentinel ``"!"``: every login attempt fails verification,
    so the account cannot be used interactively.
    """
    link = await db.get(ProjectServiceUser, project.id)
    user = await db.get(User, link.user_id) if link is not None else None
    if user is None:
        user = User(
            username=service_username(project),
            display_name=f"{project.name} (integration)",
            password_hash="!",
            role="user",
            status="active",
            must_change_password=False,
        )
        db.add(user)
        await db.flush()
        if link is None:
            db.add(ProjectServiceUser(project_id=project.id, user_id=user.id))
        else:
            link.user_id = user.id
        await db.flush()
    await _sync_membership(db, user, project.id)
    return user


async def issue_key(
    db: AsyncSession,
    project: Project,
    *,
    actor_id: uuid.UUID | None,
    label: str = "",
) -> str:
    """Issue a new project API key and return its plaintext (shown once)."""
    service_user = await ensure_service_user(db, project)
    plaintext = f"{KEY_PREFIX}{generate_token(32)}"
    db.add(
        ProjectApiKey(
            project_id=project.id,
            service_user_id=service_user.id,
            label=label,
            key_prefix=plaintext[:DISPLAY_PREFIX_LENGTH],
            key_hash=sha256_hex(plaintext),
            status="active",
            created_by=actor_id,
        )
    )
    await db.flush()
    return plaintext


async def revoke_key(db: AsyncSession, key: ProjectApiKey) -> None:
    if key.status == "revoked":
        return
    key.status = "revoked"
    key.revoked_at = utcnow()
    await db.flush()


async def resolve_key(
    db: AsyncSession,
    raw: str,
    *,
    touch: bool = False,
) -> tuple[ProjectApiKey, Project, User] | None:
    """Resolve a plaintext key to its row, project, and service user.

    Returns ``None`` only when the key is unknown or revoked. The project is
    returned regardless of its status: whether an archived project may be used
    is the caller's policy (403 at the API edge), not the credential's.
    """
    if not raw:
        return None
    key = await db.scalar(
        select(ProjectApiKey).where(
            ProjectApiKey.key_hash == sha256_hex(raw),
            ProjectApiKey.status == "active",
        )
    )
    if key is None:
        return None
    project = await db.get(Project, key.project_id)
    user = await db.get(User, key.service_user_id)
    if project is None or user is None:
        return None
    if touch:
        key.last_used_at = utcnow()
        await db.flush()
    return key, project, user