from __future__ import annotations

import uuid

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.deps import (
    AdminUser,
    DbSession,
    SessionDep,
    request_meta,
    require_recent_reauth,
)
from platform_api.security.passwords import hash_password_async, validate_password
from platform_api.security.sessions import revoke_all_for_user
from platform_api.services.audit import record
from platform_api.services.purge import purge_user
from platform_core.errors import ApiError
from platform_core.models import (
    AuditEvent,
    Conversation,
    ConversationView,
    Group,
    Instance,
    ProjectServiceUser,
    UsageRecord,
    User,
    UserGroup,
)
from platform_core.timeutil import utcnow

router = APIRouter(prefix="/api/admin/users", tags=["admin-users"])

ROLES = {"admin", "user"}
STATUSES = {"active", "disabled"}


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    password: str
    display_name: str = Field(default="", max_length=128)
    role: str = "user"


class UserPatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=128)
    role: str | None = None
    status: str | None = None
    max_active_turns: int | None = Field(default=None, ge=1, le=50)


class ResetPassword(BaseModel):
    password: str


def _view(user: User) -> dict[str, object]:
    return {
        "id": str(user.id),
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "status": user.status,
        "must_change_password": user.must_change_password,
        "max_active_turns": user.max_active_turns,
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
        "locked_until": user.locked_until.isoformat() if user.locked_until else None,
    }


async def _active_admin_ids(db: AsyncSession) -> list[uuid.UUID]:
    """Return active admin ids, locking the set for the rest of the transaction.

    Locking every active admin (not just the target) is what makes the
    last-admin invariant hold under concurrency: two admins demoting each other
    both need the same rows, so the second statement runs only after the first
    commits and sees the new state. The explicit order avoids a lock-order
    deadlock between the two.
    """
    statement = (
        select(User.id)
        .where(User.role == "admin", User.status == "active")
        .order_by(User.id)
        .with_for_update()
    )
    return list((await db.execute(statement)).scalars().all())


async def _ensure_admin_remains(db: AsyncSession, user: User) -> None:
    """Refuse a change that would leave the platform without an active admin.

    Self-demotion and self-disable are already rejected, so the only way to
    reach zero admins is two admins acting on each other; the row locks make
    that pair serialize into a reject.
    """
    admin_ids = await _active_admin_ids(db)
    if len(admin_ids) <= 1 and user.id in admin_ids:
        raise ApiError(409, "last_active_admin")


async def _reject_service_account(db: AsyncSession, user: User) -> None:
    """Refuse human management of a project's synthetic service account.

    Service accounts are filtered out of the list, which makes their ids
    invisible but not unreachable: every id-keyed mutation must reject them
    explicitly. Resetting their password or changing their status would break
    the M2M entry, and deleting the row would orphan the project's keys.
    """
    exists = await db.scalar(
        select(ProjectServiceUser.project_id).where(ProjectServiceUser.user_id == user.id)
    )
    if exists is not None:
        raise ApiError(409, "service_account")


@router.get("")
async def list_users(db: DbSession, _admin: AdminUser) -> dict[str, object]:
    service_ids = select(ProjectServiceUser.user_id)
    rows = (
        (
            await db.execute(
                select(User).where(User.id.notin_(service_ids)).order_by(User.username)
            )
        )
        .scalars()
        .all()
    )
    return {"items": [_view(row) for row in rows]}


@router.post("", status_code=201)
async def create_user(
    payload: UserCreate,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    if payload.role not in ROLES:
        raise ApiError(400, "invalid_role")
    if await db.scalar(select(User).where(User.username == payload.username)) is not None:
        raise ApiError(409, "username_exists")
    # Release the pooled connection before the slow hash; a queued hash must
    # not keep a database connection checked out.
    await db.commit()
    try:
        password_hash = await hash_password_async(payload.password)
    except ValueError as exc:
        raise ApiError(400, "weak_password", str(exc)) from exc
    user = User(
        username=payload.username,
        display_name=payload.display_name,
        password_hash=password_hash,
        role=payload.role,
        must_change_password=True,
    )
    db.add(user)
    await db.flush()
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="user.create",
        actor_id=admin.id,
        target_type="user",
        target_id=str(user.id),
        detail={"username": user.username, "role": user.role},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return _view(user)


@router.patch("/{user_id}")
async def patch_user(
    user_id: uuid.UUID,
    payload: UserPatch,
    request: Request,
    db: DbSession,
    admin: AdminUser,
    session_row: SessionDep,
) -> dict[str, object]:
    user = await db.get(User, user_id)
    if user is None:
        raise ApiError(404, "user_not_found")
    await _reject_service_account(db, user)

    # Validate the request and enforce the hard self-protection invariants
    # before asking for a re-authentication, so a forbidden request never
    # prompts for a password it could not act on anyway.
    if payload.role is not None:
        if payload.role not in ROLES:
            raise ApiError(400, "invalid_role")
        if user.id == admin.id and payload.role != "admin":
            raise ApiError(400, "cannot_demote_self")
    if payload.status is not None:
        if payload.status not in STATUSES:
            raise ApiError(400, "invalid_status")
        if user.id == admin.id and payload.status == "disabled":
            raise ApiError(400, "cannot_disable_self")
    removes_admin = (
        user.role == "admin"
        and user.status == "active"
        and (payload.role == "user" or payload.status == "disabled")
    )
    if removes_admin:
        await _ensure_admin_remains(db, user)
    if payload.role is not None or payload.status is not None:
        require_recent_reauth(session_row)

    changes: dict[str, object] = {}
    if payload.display_name is not None:
        changes["display_name"] = {"before": user.display_name, "after": payload.display_name}
        user.display_name = payload.display_name
    if payload.role is not None:
        changes["role"] = {"before": user.role, "after": payload.role}
        user.role = payload.role
    if payload.status is not None:
        changes["status"] = {"before": user.status, "after": payload.status}
        user.status = payload.status
        if payload.status == "disabled":
            await revoke_all_for_user(db, user.id, now=utcnow())
    # ``None`` clears the override; an absent key leaves it untouched.
    if "max_active_turns" in payload.model_fields_set:
        changes["max_active_turns"] = {
            "before": user.max_active_turns,
            "after": payload.max_active_turns,
        }
        user.max_active_turns = payload.max_active_turns

    ip, user_agent = request_meta(request)
    await record(
        db,
        action="user.update",
        actor_id=admin.id,
        target_type="user",
        target_id=str(user.id),
        detail={"changes": changes},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return _view(user)


async def _user_references(db: AsyncSession, user_id: uuid.UUID) -> dict[str, int]:
    """Count the non-cascading rows that block a hard delete.

    ``sessions``, ``user_groups`` and the project service-account binding are
    either cascading children or guarded separately, so they are not listed.
    ``external_identities`` does not exist in this schema. Other references
    that are intentionally out of this map (login_events, settings.updated_by,
    project_api_keys.created_by, leases.user_id) still refuse the delete via
    the database foreign key; the endpoint maps that to the same 409.
    """
    tables = {
        "conversations": select(func.count())
        .select_from(Conversation)
        .where(Conversation.user_id == user_id),
        "usage_records": select(func.count())
        .select_from(UsageRecord)
        .where(UsageRecord.user_id == user_id),
        "instances": select(func.count())
        .select_from(Instance)
        .where(Instance.user_id == user_id),
        "conversation_views": select(func.count())
        .select_from(ConversationView)
        .where(ConversationView.admin_id == user_id),
        "audit_events": select(func.count())
        .select_from(AuditEvent)
        .where(AuditEvent.actor_id == user_id),
    }
    return {table: int(await db.scalar(statement) or 0) for table, statement in tables.items()}


@router.delete("/{user_id}", status_code=204)
async def delete_user(
    user_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
    session_row: SessionDep,
) -> None:
    """Delete a user and everything it owns.

    Gate (user decision 2026-11-26): a user that belongs to a group is refused;
    remove it from its groups first. Audit events survive with a null actor.
    """
    user = await db.get(User, user_id)
    if user is None:
        raise ApiError(404, "user_not_found")
    await _reject_service_account(db, user)
    if user.id == admin.id:
        raise ApiError(400, "cannot_disable_self")
    if user.role == "admin" and user.status == "active":
        await _ensure_admin_remains(db, user)
    require_recent_reauth(session_row)
    groups = (
        await db.execute(
            select(Group.name)
            .join(UserGroup, UserGroup.group_id == Group.id)
            .where(UserGroup.user_id == user.id)
        )
    ).scalars().all()
    if groups:
        raise ApiError(
            409, "user_in_group", f"user belongs to group(s): {', '.join(sorted(groups))}"
        )
    counts = await purge_user(db, user, runtime=getattr(request.app.state, "docker", None))
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="user.delete",
        actor_id=admin.id,
        target_type="user",
        target_id=str(user_id),
        detail={"username": user.username, **counts.as_detail()},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()


@router.post("/{user_id}/reset-password", status_code=204)
async def reset_password(
    user_id: uuid.UUID,
    payload: ResetPassword,
    request: Request,
    db: DbSession,
    admin: AdminUser,
    session_row: SessionDep,
) -> None:
    user = await db.get(User, user_id)
    if user is None:
        raise ApiError(404, "user_not_found")
    await _reject_service_account(db, user)
    require_recent_reauth(session_row)
    try:
        validate_password(payload.password)
        # Release the pooled connection before the slow hash; a queued hash
        # must not keep a database connection checked out.
        await db.commit()
        new_hash = await hash_password_async(payload.password)
    except ValueError as exc:
        raise ApiError(400, "weak_password", str(exc)) from exc
    user.password_hash = new_hash
    user.must_change_password = True
    user.failed_attempts = 0
    user.failed_since = None
    user.locked_until = None
    revoked = await revoke_all_for_user(db, user.id)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="user.reset_password",
        actor_id=admin.id,
        target_type="user",
        target_id=str(user.id),
        detail={"revoked_sessions": revoked, "must_change_password": True},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()


@router.post("/{user_id}/unlock", status_code=204)
async def unlock_user(
    user_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    user = await db.get(User, user_id)
    if user is None:
        raise ApiError(404, "user_not_found")
    await _reject_service_account(db, user)
    before = {"failed_attempts": user.failed_attempts, "locked": user.locked_until is not None}
    user.failed_attempts = 0
    user.failed_since = None
    user.locked_until = None
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="user.unlock",
        actor_id=admin.id,
        target_type="user",
        target_id=str(user.id),
        detail={"before": before},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()


@router.patch("/{user_id}/limits")
async def set_user_limits(
    user_id: uuid.UUID,
    payload: UserPatch,
    request: Request,
    db: DbSession,
    admin: AdminUser,
    session_row: SessionDep,
) -> dict[str, object]:
    return await patch_user(user_id, payload, request, db, admin, session_row)
