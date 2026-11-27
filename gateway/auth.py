"""Virtual-key authentication for the model gateway.

A presented key ``dshp_<key_id>_<secret>`` is looked up by its prefix and
verified against the stored SHA-256 hash of the full key. Only active keys
on servable instances of active projects resolve to a :class:`KeyContext`.
Error messages are generic: key material must never appear in them.
"""

from __future__ import annotations

import hmac
import re
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.crypto import sha256_hex
from platform_core.errors import ApiError
from platform_core.models import Instance, Project, VirtualKey

KEY_PATTERN = re.compile(r"^dshp_([A-Za-z0-9]{8})_(.+)$")
#: Keep in sync with ``platform_api.services.instances.SERVABLE_STATES``.
#: The gateway must not import the web stack, so the constant is duplicated
#: here rather than shared; a change to either list must update both.
SERVABLE_STATES = {"running", "stale"}


@dataclass(frozen=True)
class KeyContext:
    instance_id: uuid.UUID
    user_id: uuid.UUID
    project_id: uuid.UUID
    group_id: uuid.UUID
    project_key: str
    project_name: str
    instance_public_id: str


def parse_virtual_key(raw: str) -> tuple[str, str]:
    """Split a presented key into its lookup prefix and the full key text."""
    match = KEY_PATTERN.match(raw.strip())
    if match is None:
        raise ApiError(401, "authentication_error", "invalid virtual key")
    key_id, secret = match.group(1), match.group(2)
    if not secret:
        raise ApiError(401, "authentication_error", "invalid virtual key")
    return f"dshp_{key_id}_", raw.strip()


def extract_presented_key(headers: dict[str, str]) -> str:
    """Read the key from ``x-api-key`` or an ``Authorization: Bearer`` header.

    Header names must be lowercase, as produced by ``dict(request.headers)``.
    """
    api_key = headers.get("x-api-key", "")
    if api_key:
        return api_key
    authorization = headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    raise ApiError(401, "authentication_error", "missing API key")


async def authenticate_key(db: AsyncSession, raw: str) -> KeyContext:
    prefix, full = parse_virtual_key(raw)
    key = await db.scalar(select(VirtualKey).where(VirtualKey.key_prefix == prefix))
    if (
        key is None
        or key.status != "active"
        or not hmac.compare_digest(key.key_hash.encode("utf-8"), sha256_hex(full).encode("utf-8"))
    ):
        raise ApiError(401, "authentication_error", "invalid virtual key")
    instance = await db.get(Instance, key.instance_id)
    if instance is None or instance.state not in SERVABLE_STATES:
        raise ApiError(403, "permission_error", "instance is not serving")
    project = await db.get(Project, instance.project_id)
    if project is None or project.status != "active":
        raise ApiError(403, "permission_error", "project is not active")
    return KeyContext(
        instance_id=instance.id,
        user_id=instance.user_id,
        project_id=instance.project_id,
        group_id=instance.group_id,
        project_key=project.key,
        project_name=project.name,
        instance_public_id=str(instance.public_id),
    )
