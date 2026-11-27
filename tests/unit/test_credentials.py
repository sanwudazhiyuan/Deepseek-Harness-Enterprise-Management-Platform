import base64
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.credentials import issue_instance_credentials
from platform_core.crypto import SecretBox, sha256_hex
from platform_core.ids import uuid7
from platform_core.models import Group, Instance, InstanceApiKey, Project, User, VirtualKey


async def _instance(session: AsyncSession) -> Instance:
    user = User(username=f"u-{uuid.uuid4().hex[:8]}", password_hash="x")
    project = Project(key=f"p-{uuid.uuid4().hex[:8]}", name="P")
    group = Group(name=f"g-{uuid.uuid4().hex[:8]}")
    session.add_all([user, project, group])
    await session.flush()
    instance = Instance(
        public_id=uuid7(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
    )
    session.add(instance)
    await session.flush()
    return instance


def _box() -> SecretBox:
    return SecretBox(base64.b64encode(b"k" * 32).decode())


async def test_credentials_are_hashed_and_encrypted(async_session: AsyncSession):
    instance = await _instance(async_session)
    box = _box()
    issued = await issue_instance_credentials(async_session, instance, box)
    await async_session.commit()

    api_key = (
        await async_session.execute(
            select(InstanceApiKey).where(InstanceApiKey.instance_id == instance.id)
        )
    ).scalar_one()
    assert api_key.bearer_hash == sha256_hex(issued.bearer)
    assert api_key.key_prefix in issued.bearer
    assert box.decrypt(api_key.hmac_secret_encrypted) == issued.hmac_secret

    virtual = (
        await async_session.execute(select(VirtualKey).where(VirtualKey.instance_id == instance.id))
    ).scalar_one()
    assert virtual.key_hash == sha256_hex(issued.virtual_key)
    assert issued.virtual_key.startswith(virtual.key_prefix)


async def test_reissuing_revokes_the_previous_keys(async_session: AsyncSession):
    instance = await _instance(async_session)
    box = _box()
    first = await issue_instance_credentials(async_session, instance, box)
    await async_session.commit()
    second = await issue_instance_credentials(async_session, instance, box)
    await async_session.commit()

    api_keys = (
        (
            await async_session.execute(
                select(InstanceApiKey).where(InstanceApiKey.instance_id == instance.id)
            )
        )
        .scalars()
        .all()
    )
    assert sorted(key.status for key in api_keys) == ["active", "revoked"]
    active = next(key for key in api_keys if key.status == "active")
    assert active.bearer_hash == sha256_hex(second.bearer)
    retired = next(key for key in api_keys if key.status == "revoked")
    assert retired.bearer_hash == sha256_hex(first.bearer)
    assert retired.revoked_at is not None

    virtuals = (
        (
            await async_session.execute(
                select(VirtualKey).where(VirtualKey.instance_id == instance.id)
            )
        )
        .scalars()
        .all()
    )
    assert sorted(key.status for key in virtuals) == ["active", "revoked"]


async def test_a_second_active_bearer_is_rejected_by_the_database(
    async_session: AsyncSession,
):
    instance = await _instance(async_session)
    await issue_instance_credentials(async_session, instance, _box())
    await async_session.commit()
    async_session.add(
        InstanceApiKey(
            instance_id=instance.id,
            key_prefix="dup-prefix-0001",
            bearer_hash="h" * 64,
            hmac_secret_encrypted="encrypted",
            status="active",
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.flush()
    await async_session.rollback()
