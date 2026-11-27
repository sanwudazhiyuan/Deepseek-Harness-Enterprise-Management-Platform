from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.crypto import generate_token, sha256_hex
from platform_core.models import Session as SessionRow
from platform_core.timeutil import utcnow

SESSION_COOKIE = "dshp_session"
CSRF_COOKIE = "dshp_csrf"
IDLE_TIMEOUT = timedelta(hours=8)
ABSOLUTE_TIMEOUT = timedelta(days=7)


@dataclass(frozen=True)
class IssuedSession:
    token: str
    csrf_token: str
    row: SessionRow


def session_cookie_expiry(now: datetime | None = None) -> datetime:
    return (now or utcnow()) + ABSOLUTE_TIMEOUT


def issue_session(
    user_id: uuid.UUID,
    *,
    ip: str,
    user_agent: str,
    now: datetime | None = None,
) -> IssuedSession:
    moment = now or utcnow()
    token = generate_token()
    csrf_token = generate_token(24)
    row = SessionRow(
        user_id=user_id,
        token_hash=sha256_hex(token),
        created_at=moment,
        last_seen_at=moment,
        expires_at=moment + ABSOLUTE_TIMEOUT,
        idle_expires_at=moment + IDLE_TIMEOUT,
        ip=ip[:64],
        user_agent=user_agent[:512],
    )
    return IssuedSession(token=token, csrf_token=csrf_token, row=row)


async def load_session(
    db: AsyncSession,
    token: str,
    *,
    now: datetime | None = None,
) -> SessionRow | None:
    if not token:
        return None
    moment = now or utcnow()
    row = await db.scalar(select(SessionRow).where(SessionRow.token_hash == sha256_hex(token)))
    if row is None or row.revoked_at is not None:
        return None
    if row.expires_at <= moment or row.idle_expires_at <= moment:
        return None
    if moment - row.last_seen_at > timedelta(seconds=60):
        row.last_seen_at = moment
        row.idle_expires_at = moment + IDLE_TIMEOUT
    return row


async def revoke_session(
    db: AsyncSession,
    row: SessionRow,
    *,
    now: datetime | None = None,
) -> None:
    if row.revoked_at is None:
        row.revoked_at = now or utcnow()


async def revoke_all_for_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    except_session_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> int:
    rows = (
        (
            await db.execute(
                select(SessionRow).where(
                    SessionRow.user_id == user_id,
                    SessionRow.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    count = 0
    for row in rows:
        if except_session_id is not None and row.id == except_session_id:
            continue
        row.revoked_at = now or utcnow()
        count += 1
    return count
