from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.security.sessions import SESSION_COOKIE, load_session
from platform_core.errors import ApiError
from platform_core.models import Session as SessionRow
from platform_core.models import User
from platform_core.timeutil import utcnow

#: Paths a user with ``must_change_password`` may still reach: the password
#: change itself, its re-authentication, the identity read, and sign-out.
PASSWORD_CHANGE_ALLOWED = frozenset(
    {
        "/api/auth/me",
        "/api/auth/change-password",
        "/api/auth/reauth",
        "/api/auth/logout",
    }
)


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    factory = request.app.state.sessionmaker
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_session_row(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SessionRow:
    token = request.cookies.get(SESSION_COOKIE, "")
    row = await load_session(db, token)
    if row is None:
        raise ApiError(401, "authentication_required")
    return row


async def get_current_user(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    session_row: Annotated[SessionRow, Depends(get_session_row)],
) -> User:
    user = await db.get(User, session_row.user_id)
    if user is None or user.status != "active":
        raise ApiError(401, "authentication_required")
    if user.must_change_password and request.url.path not in PASSWORD_CHANGE_ALLOWED:
        raise ApiError(403, "password_change_required")
    return user


async def require_admin(user: Annotated[User, Depends(get_current_user)]) -> User:
    if user.role != "admin":
        raise ApiError(403, "admin_required")
    return user


def require_recent_reauth(session_row: SessionRow) -> None:
    moment = session_row.reauth_at
    if moment is None or utcnow() - moment > timedelta(minutes=10):
        raise ApiError(403, "reauth_required")


def client_ip(request: Request) -> str:
    """Return the client address, trusting forwarded headers only when configured.

    An untrusted caller can send any ``X-Forwarded-For`` value, so using it by
    default would let an attacker pick both the rate-limit identity and the IP
    recorded in the audit trail. Behind a proxy the *last* entry is the address
    that proxy saw, which is the only one a client cannot forge.
    """
    if getattr(request.app.state.config, "trust_forwarded_headers", False):
        forwarded = request.headers.get("x-forwarded-for", "")
        hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
        if hops:
            return hops[-1][:64]
    if request.client is not None:
        return request.client.host[:64]
    return ""


def request_meta(request: Request) -> tuple[str, str]:
    return client_ip(request), request.headers.get("user-agent", "")[:512]


#: Reusable dependency annotations. Routers take ``db: DbSession`` instead of
#: writing ``= Depends(...)`` defaults, which ruff's B008 forbids.
DbSession = Annotated[AsyncSession, Depends(get_db)]
SessionDep = Annotated[SessionRow, Depends(get_session_row)]
CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[User, Depends(require_admin)]
