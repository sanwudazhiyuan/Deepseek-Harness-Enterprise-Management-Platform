from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import AuditEvent

SECRET_KEYS = {
    "password",
    "password_hash",
    "current_password",
    "new_password",
    "password_confirmation",
    "token",
    "token_hash",
    "access_token",
    "refresh_token",
    "csrf_token",
    "api_key",
    "api-key",
    "x-api-key",
    "upstream_api_key",
    "authorization",
    "cookie",
    "set-cookie",
    "set_cookie",
    "dshp_session",
    "dshp_csrf",
    "secret",
    "hmac_secret",
    "launch_token",
    "service_token",
    "private_key",
}
BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
COOKIE_PAIR = re.compile(r"(?i)\b(dsh-auth-[^=;\s]+|dshp_session|dshp_csrf)=([^;\s]+)")
TOKEN_PARAM = re.compile(r"(?i)\b(token|api[_-]?key|secret)=([^&\s;]+)")


def _redact_string(value: str) -> str:
    # An authorization value is replaced as a whole: keeping the scheme and a
    # partial token would still leak length and prefix information.
    if BEARER.search(value):
        return "***"
    value = COOKIE_PAIR.sub(r"\1=***", value)
    return TOKEN_PARAM.sub(r"\1=***", value)


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "***" if str(key).lower() in SECRET_KEYS else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _redact_string(value)
    return value


async def record(
    db: AsyncSession,
    *,
    action: str,
    actor_id: uuid.UUID | None = None,
    actor_type: str = "user",
    target_type: str = "",
    target_id: str = "",
    detail: dict[str, Any] | None = None,
    ip: str = "",
    user_agent: str = "",
) -> AuditEvent:
    row = AuditEvent(
        actor_id=actor_id,
        actor_type=actor_type,
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=redact(detail or {}),
        ip=ip,
        user_agent=user_agent,
    )
    db.add(row)
    await db.flush()
    return row
