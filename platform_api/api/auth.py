from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import case, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.deps import CurrentUser, DbSession, SessionDep, request_meta
from platform_api.security.passwords import (
    dummy_hash,
    hash_password_async,
    needs_rehash,
    validate_password,
    verify_password_async,
)
from platform_api.security.sessions import (
    ABSOLUTE_TIMEOUT,
    CSRF_COOKIE,
    SESSION_COOKIE,
    issue_session,
    revoke_all_for_user,
    revoke_session,
)
from platform_api.services.audit import record
from platform_core.errors import ApiError
from platform_core.models import LoginEvent, User
from platform_core.timeutil import utcnow

router = APIRouter(prefix="/api/auth", tags=["auth"])

LOCKOUT_THRESHOLD = 5
LOCKOUT_WINDOW = timedelta(minutes=15)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class ReauthRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class UserView(BaseModel):
    id: str
    username: str
    display_name: str
    role: str
    must_change_password: bool


def _user_view(user: User) -> UserView:
    return UserView(
        id=str(user.id),
        username=user.username,
        display_name=user.display_name,
        role=user.role,
        must_change_password=user.must_change_password,
    )


def _set_auth_cookies(response: Response, request: Request, token: str, csrf: str) -> None:
    secure = request.app.state.config.public_authority.startswith("https://")
    max_age = int(ABSOLUTE_TIMEOUT.total_seconds())
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        max_age=max_age,
        httponly=False,
        secure=secure,
        samesite="lax",
        path="/",
    )


async def _allow(state: object, attribute: str, key: str) -> bool:
    limiter = getattr(state, attribute, None)
    if limiter is None:
        return True
    return bool(await limiter.allow(key))


async def _record_failure(db: AsyncSession, user_id: uuid.UUID, moment: datetime) -> int:
    """Increment the failure streak atomically and return the new count.

    A streak older than the lockout window starts over, so the counter is a
    function of the database row alone: a reset on success, unlock, or password
    reset cannot be undone by history, and concurrent attempts cannot collapse
    into a single increment.
    """
    cutoff = moment - LOCKOUT_WINDOW
    stale = or_(User.failed_since.is_(None), User.failed_since <= cutoff)
    statement = (
        update(User)
        .where(User.id == user_id)
        .values(
            failed_attempts=case((stale, 1), else_=User.failed_attempts + 1),
            failed_since=case((stale, moment), else_=User.failed_since),
        )
        .returning(User.failed_attempts)
        .execution_options(synchronize_session=False)
    )
    return int((await db.execute(statement)).scalar_one())


@router.post("/login")
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: DbSession,
) -> dict[str, object]:
    ip, user_agent = request_meta(request)
    if not await _allow(request.app.state, "login_ip_limiter", ip or "unknown"):
        raise ApiError(429, "login_rate_limited")
    if not await _allow(request.app.state, "login_user_limiter", payload.username):
        raise ApiError(429, "login_rate_limited")

    user = await db.scalar(select(User).where(User.username == payload.username))
    moment = utcnow()

    if user is None:
        # Release the pooled connection before the slow password check: the
        # hashing semaphore can queue, and a waiting request must not hold a
        # database connection while it waits.
        await db.commit()
        # Verify against a throwaway hash so an unknown username costs the same
        # as a wrong password and cannot be identified by timing.
        await verify_password_async(dummy_hash(), payload.password)
        db.add(
            LoginEvent(
                username=payload.username, event_type="login_failed", ip=ip, user_agent=user_agent
            )
        )
        await record(
            db,
            action="auth.login_failed",
            actor_type="system",
            target_type="user",
            target_id=payload.username,
            detail={"reason": "unknown_user"},
            ip=ip,
            user_agent=user_agent,
        )
        await db.commit()
        raise ApiError(401, "invalid_credentials")

    if user.locked_until is not None and user.locked_until > moment:
        db.add(
            LoginEvent(
                username=payload.username,
                user_id=user.id,
                event_type="locked",
                ip=ip,
                user_agent=user_agent,
            )
        )
        await record(
            db,
            action="auth.login_locked",
            actor_type="system",
            target_type="user",
            target_id=str(user.id),
            ip=ip,
            user_agent=user_agent,
        )
        await db.commit()
        raise ApiError(423, "account_locked")

    user_id = user.id
    password_hash = user.password_hash
    status = user.status
    # End the read transaction so the pooled connection goes back before the
    # deliberate, slow verification below. ``expire_on_commit=False`` keeps the
    # loaded attributes (and the object's identity) usable afterwards.
    await db.commit()

    # A disabled account is verified anyway, so its response time matches.
    password_ok = await verify_password_async(password_hash, payload.password)
    if status != "active" or not password_ok:
        db.add(
            LoginEvent(
                username=payload.username,
                user_id=user_id,
                event_type="login_failed",
                ip=ip,
                user_agent=user_agent,
            )
        )
        # The counter is incremented by the statement itself; assigning its
        # result to ``user.failed_attempts`` would let a concurrent increment
        # be overwritten by this session's flush.
        failures = await _record_failure(db, user_id, moment)
        if failures >= LOCKOUT_THRESHOLD:
            user.locked_until = moment + LOCKOUT_WINDOW
        await record(
            db,
            action="auth.login_failed",
            actor_type="system",
            target_type="user",
            target_id=str(user.id),
            detail={"failed_attempts": failures},
            ip=ip,
            user_agent=user_agent,
        )
        await db.commit()
        raise ApiError(401, "invalid_credentials")

    if needs_rehash(password_hash):
        user.password_hash = await hash_password_async(payload.password)
    user.failed_attempts = 0
    user.failed_since = None
    user.locked_until = None
    user.last_login_at = moment

    issued = issue_session(user.id, ip=ip, user_agent=user_agent, now=moment)
    db.add(issued.row)
    db.add(
        LoginEvent(
            username=user.username,
            user_id=user.id,
            event_type="login",
            ip=ip,
            user_agent=user_agent,
        )
    )
    await record(
        db,
        action="auth.login",
        actor_id=user.id,
        target_type="user",
        target_id=str(user.id),
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()

    _set_auth_cookies(response, request, issued.token, issued.csrf_token)
    return {
        "user": _user_view(user).model_dump(),
        "csrf_token": issued.csrf_token,
        "must_change_password": user.must_change_password,
    }


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    response: Response,
    db: DbSession,
    session_row: SessionDep,
) -> Response:
    await revoke_session(db, session_row)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="auth.logout",
        actor_id=session_row.user_id,
        target_type="session",
        target_id=str(session_row.id),
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    response.status_code = 204
    return response


@router.get("/me")
async def me(user: CurrentUser) -> dict[str, object]:
    return {"user": _user_view(user).model_dump()}


@router.post("/reauth", status_code=204)
async def reauth(
    payload: ReauthRequest,
    request: Request,
    db: DbSession,
    user: CurrentUser,
    session_row: SessionDep,
) -> None:
    """Re-confirm the password for sensitive admin actions."""
    if not await _allow(request.app.state, "reauth_limiter", str(user.id)):
        raise ApiError(429, "reauth_rate_limited")
    ip, user_agent = request_meta(request)
    password_hash = user.password_hash
    # Release the pooled connection while the slow verification runs; the
    # session row's sliding last-seen update is safe to commit here.
    await db.commit()
    if not await verify_password_async(password_hash, payload.password):
        await record(
            db,
            action="auth.reauth_failed",
            actor_id=user.id,
            target_type="session",
            target_id=str(session_row.id),
            ip=ip,
            user_agent=user_agent,
        )
        await db.commit()
        raise ApiError(400, "current_password_invalid")
    session_row.reauth_at = utcnow()
    await record(
        db,
        action="auth.reauth",
        actor_id=user.id,
        target_type="session",
        target_id=str(session_row.id),
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()


@router.post("/change-password", status_code=204)
async def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    db: DbSession,
    user: CurrentUser,
    session_row: SessionDep,
) -> Response:
    if not await _allow(request.app.state, "reauth_limiter", str(user.id)):
        raise ApiError(429, "reauth_rate_limited")
    password_hash = user.password_hash
    # Release the pooled connection while the slow verification runs; the
    # session row's sliding last-seen update is safe to commit here.
    await db.commit()
    if not await verify_password_async(password_hash, payload.current_password):
        raise ApiError(400, "current_password_invalid")
    try:
        validate_password(payload.new_password)
    except ValueError as exc:
        raise ApiError(400, "weak_password", str(exc)) from exc

    user.password_hash = await hash_password_async(payload.new_password)
    user.must_change_password = False
    session_row.reauth_at = utcnow()
    # Keep the session that just proved both passwords; drop every other one.
    revoked = await revoke_all_for_user(db, user.id, except_session_id=session_row.id)
    ip, user_agent = request_meta(request)
    db.add(
        LoginEvent(
            username=user.username,
            user_id=user.id,
            event_type="password_changed",
            ip=ip,
            user_agent=user_agent,
        )
    )
    await record(
        db,
        action="auth.password_changed",
        actor_id=user.id,
        target_type="user",
        target_id=str(user.id),
        detail={"revoked_sessions": revoked},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return Response(status_code=204)
