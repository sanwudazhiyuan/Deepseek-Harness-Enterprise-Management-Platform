"""Per-instance credentials.

An instance receives three secrets:

* a bearer token for the platform's internal APIs, stored as a SHA-256 hash;
* an HMAC secret for ingest signatures, stored encrypted because the platform
  must read it back to verify a signature;
* a virtual key for the model gateway, stored as a SHA-256 hash like the
  bearer token.

The plaintext values exist only in the returned object, which the caller puts
into the container environment. Issuing new credentials revokes whatever the
instance held before, so a restart never leaves an old key working.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.crypto import SecretBox, generate_token, sha256_hex
from platform_core.models import Instance, InstanceApiKey, VirtualKey
from platform_core.timeutil import utcnow


@dataclass(frozen=True)
class InstanceCredentials:
    bearer: str
    hmac_secret: str
    virtual_key: str


async def _revoke_existing(db: AsyncSession, instance_id: uuid.UUID) -> None:
    keys = (
        (
            await db.execute(
                select(InstanceApiKey).where(
                    InstanceApiKey.instance_id == instance_id,
                    InstanceApiKey.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    for key in keys:
        key.status = "revoked"
        key.revoked_at = utcnow()
    virtuals = (
        (
            await db.execute(
                select(VirtualKey).where(
                    VirtualKey.instance_id == instance_id,
                    VirtualKey.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    for virtual in virtuals:
        virtual.status = "revoked"
        virtual.revoked_at = utcnow()
    if keys or virtuals:
        # Release the partial unique indexes on active keys before inserting.
        await db.flush()


async def issue_instance_credentials(
    db: AsyncSession,
    instance: Instance,
    box: SecretBox,
) -> InstanceCredentials:
    await _revoke_existing(db, instance.id)

    bearer = "dshp_" + generate_token(32)
    hmac_secret = generate_token(32)
    db.add(
        InstanceApiKey(
            instance_id=instance.id,
            key_prefix=bearer[:16],
            bearer_hash=sha256_hex(bearer),
            hmac_secret_encrypted=box.encrypt(hmac_secret),
            status="active",
        )
    )

    key_id = uuid.uuid4().hex[:8]
    virtual_key = f"dshp_{key_id}_{generate_token(32)}"
    db.add(
        VirtualKey(
            instance_id=instance.id,
            key_prefix=f"dshp_{key_id}_",
            key_hash=sha256_hex(virtual_key),
            status="active",
        )
    )
    await db.flush()
    return InstanceCredentials(bearer=bearer, hmac_secret=hmac_secret, virtual_key=virtual_key)


async def recover_redaction_secrets(
    db: AsyncSession, instance: Instance, box: SecretBox
) -> list[str]:
    """Recover an instance's plaintext secrets so callers can redact them.

    Bearer tokens and virtual keys are stored hash-only and cannot be
    recovered; the runtime's built-in ``token=``/``dsh-auth-*`` patterns cover
    the launch URL token and the auth cookie in that case. The HMAC secret and
    the encrypted launch token / upstream cookie are recoverable, so they are
    returned for scrubbing from log text or error detail before it is persisted
    or shown. A corrupt or rotated payload is skipped: pattern redaction still
    applies, and a missing secret must never block recording an error.
    """
    secrets: list[str] = []
    for payload in (instance.launch_token_encrypted, instance.upstream_cookie_encrypted):
        if payload:
            try:
                secrets.append(box.decrypt(payload))
            except Exception:
                pass  # corrupt or rotated secret: rely on pattern redaction
    key = await db.scalar(
        select(InstanceApiKey).where(
            InstanceApiKey.instance_id == instance.id,
            InstanceApiKey.status == "active",
        )
    )
    if key is not None:
        try:
            secrets.append(box.decrypt(key.hmac_secret_encrypted))
        except Exception:
            pass  # corrupt or rotated secret: rely on pattern redaction
    return secrets
