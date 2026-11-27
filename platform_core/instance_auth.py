"""Instance authentication shared by every internal listener (spec §10.5).

Two processes accept instance credentials — the gateway's lease listener on
``:8002`` and the platform API's internal listener on ``:8001`` — and they must
agree exactly on what counts as a valid instance. The credentials live in one
place for that reason: a divergence here would be a security bug in one half
of the system only.

An instance presents a bearer (``instance_api_keys``, stored as a SHA-256
hash) and, for state-changing calls, an HMAC-SHA256 of the exact request body
signed with a secret that is stored encrypted under the platform master key.
Neither is recoverable from the database alone.

Signature-free calls exist (the policy GET). They are authenticated by the
bearer alone, so the caller must opt in explicitly; the default is to require
a signature.
"""

from __future__ import annotations

import hmac

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.crypto import SecretBox, sha256_hex, verify_hmac
from platform_core.errors import ApiError
from platform_core.models import Instance, InstanceApiKey
from platform_core.timeutil import utcnow

#: Length of the indexed bearer prefix. The column is ``String(32)``; 16 keeps
#: the prefix short while the hash comparison does the real work.
KEY_PREFIX_LENGTH = 16


async def authenticate_instance(
    db: AsyncSession,
    *,
    token: str,
    body: bytes,
    signature: str,
    box: SecretBox,
    require_signature: bool = True,
) -> Instance:
    """Return the instance behind ``token``, checking the body signature.

    Never commits: the caller owns the transaction, so a rejected request
    leaves no ``last_used_at`` write behind.
    """

    if not token:
        raise ApiError(401, "authentication_error", "invalid instance token")
    key = await db.scalar(
        select(InstanceApiKey).where(
            InstanceApiKey.key_prefix == token[:KEY_PREFIX_LENGTH],
            InstanceApiKey.status == "active",
        )
    )
    if key is None or not hmac.compare_digest(key.bearer_hash, sha256_hex(token)):
        raise ApiError(401, "authentication_error", "invalid instance token")
    if require_signature:
        secret = box.decrypt(key.hmac_secret_encrypted)
        if not signature or not verify_hmac(secret, body, signature):
            raise ApiError(401, "authentication_error", "invalid signature")
    instance = await db.get(Instance, key.instance_id)
    if instance is None:
        raise ApiError(401, "authentication_error", "instance not found")
    key.last_used_at = utcnow()
    return instance
