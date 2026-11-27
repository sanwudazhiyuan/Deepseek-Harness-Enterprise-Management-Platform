from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.ids import uuid7
from platform_core.models import (
    Group,
    Instance,
    InstanceApiKey,
    InstanceEvent,
    Lease,
    Project,
    User,
    VirtualKey,
)


async def _instance(session: AsyncSession) -> Instance:
    user = User(username=f"u-{uuid.uuid4()}", password_hash="x")
    project = Project(key=f"p-{uuid.uuid4()}", name="P")
    group = Group(name=f"g-{uuid.uuid4()}")
    session.add_all([user, project, group])
    await session.flush()
    instance = Instance(
        public_id=uuid7(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
    )
    session.add(instance)
    await session.commit()
    return instance


def _lease(instance: Instance, **overrides: object) -> Lease:
    values: dict[str, object] = {
        "user_id": instance.user_id,
        "project_id": instance.project_id,
        "group_id": instance.group_id,
        "session_id": "s1",
        "instance_id": instance.id,
        "state": "running",
    }
    values.update(overrides)
    return Lease(**values)


@pytest.mark.asyncio
async def test_public_id_is_unique(async_session: AsyncSession):
    instance = await _instance(async_session)
    # The owner must differ too: reusing (user_id, project_id) would trip
    # uq_instances_owner first and mask a missing public_id unique index.
    other_user = User(username=f"u-{uuid.uuid4()}", password_hash="x")
    other_project = Project(key=f"p-{uuid.uuid4()}", name="P")
    async_session.add_all([other_user, other_project])
    await async_session.flush()
    duplicate = Instance(
        public_id=instance.public_id,
        user_id=other_user.id,
        project_id=other_project.id,
        group_id=instance.group_id,
    )
    async_session.add(duplicate)
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_one_instance_per_user_and_project(async_session: AsyncSession):
    instance = await _instance(async_session)
    duplicate = Instance(
        public_id=uuid7(),
        user_id=instance.user_id,
        project_id=instance.project_id,
        group_id=instance.group_id,
    )
    async_session.add(duplicate)
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_same_user_can_own_instance_in_another_project(async_session: AsyncSession):
    instance = await _instance(async_session)
    other_project = Project(key=f"p-{uuid.uuid4()}", name="P")
    async_session.add(other_project)
    await async_session.flush()

    async_session.add(
        Instance(
            public_id=uuid7(),
            user_id=instance.user_id,
            project_id=other_project.id,
            group_id=instance.group_id,
        )
    )
    await async_session.commit()


@pytest.mark.asyncio
async def test_another_user_can_own_instance_in_same_project(async_session: AsyncSession):
    instance = await _instance(async_session)
    other_user = User(username=f"u-{uuid.uuid4()}", password_hash="x")
    async_session.add(other_user)
    await async_session.flush()

    async_session.add(
        Instance(
            public_id=uuid7(),
            user_id=other_user.id,
            project_id=instance.project_id,
            group_id=instance.group_id,
        )
    )
    await async_session.commit()


@pytest.mark.asyncio
async def test_active_lease_is_unique(async_session: AsyncSession):
    instance = await _instance(async_session)
    async_session.add(_lease(instance, state="running"))
    await async_session.commit()

    async_session.add(_lease(instance, state="queued"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_lease_can_be_recreated_after_release(async_session: AsyncSession):
    instance = await _instance(async_session)
    first = _lease(instance, state="running")
    async_session.add(first)
    await async_session.commit()
    first_id = first.id
    instance_id = instance.id

    async_session.add(_lease(instance, state="queued"))
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()

    instance = await async_session.get(Instance, instance_id)
    assert instance is not None
    released = await async_session.get(Lease, first_id)
    assert released is not None
    released.state = "released"
    await async_session.commit()

    async_session.add(_lease(instance, state="queued"))
    await async_session.commit()

    count = await async_session.scalar(select(func.count()).select_from(Lease))
    assert count == 2


@pytest.mark.asyncio
async def test_lease_rejects_unknown_state(async_session: AsyncSession):
    instance = await _instance(async_session)
    async_session.add(_lease(instance, state="cancelled"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_active_virtual_key_is_unique_per_instance(async_session: AsyncSession):
    instance = await _instance(async_session)
    async_session.add(VirtualKey(instance_id=instance.id, key_prefix="vk-first", key_hash="h1"))
    await async_session.commit()

    async_session.add(VirtualKey(instance_id=instance.id, key_prefix="vk-second", key_hash="h2"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_virtual_key_can_be_recreated_after_revocation(async_session: AsyncSession):
    instance = await _instance(async_session)
    first = VirtualKey(instance_id=instance.id, key_prefix="vk-first", key_hash="h1")
    async_session.add(first)
    await async_session.commit()
    first_id = first.id
    instance_id = instance.id

    async_session.add(VirtualKey(instance_id=instance.id, key_prefix="vk-second", key_hash="h2"))
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()

    revoked = await async_session.get(VirtualKey, first_id)
    assert revoked is not None
    revoked.status = "revoked"
    await async_session.commit()

    async_session.add(VirtualKey(instance_id=instance_id, key_prefix="vk-third", key_hash="h3"))
    await async_session.commit()

    count = await async_session.scalar(select(func.count()).select_from(VirtualKey))
    assert count == 2


@pytest.mark.asyncio
async def test_virtual_key_rejects_unknown_status(async_session: AsyncSession):
    instance = await _instance(async_session)
    async_session.add(
        VirtualKey(
            instance_id=instance.id,
            key_prefix="vk-expired",
            key_hash="h",
            status="expired",
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_instance_rejects_unknown_state(async_session: AsyncSession):
    instance = await _instance(async_session)
    instance.state = "bogus"
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_deleting_owner_is_blocked_by_instance(async_session: AsyncSession):
    instance = await _instance(async_session)
    user = await async_session.get(User, instance.user_id)
    assert user is not None

    await async_session.delete(user)
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_instance_api_key_rejects_unknown_status(async_session: AsyncSession):
    instance = await _instance(async_session)
    async_session.add(
        InstanceApiKey(
            instance_id=instance.id,
            key_prefix="iak-first",
            bearer_hash="bearer",
            hmac_secret_encrypted="secret",
            status="expired",
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_instance_event_detail_defaults_are_per_instance(async_session: AsyncSession):
    instance = await _instance(async_session)
    first = InstanceEvent(instance_id=instance.id, event_type="started")
    second = InstanceEvent(instance_id=instance.id, event_type="stopped")
    async_session.add_all([first, second])
    await async_session.commit()

    assert first.detail == {}
    assert second.detail == {}
    assert first.detail is not second.detail

    first.detail["reason"] = "manual"
    assert second.detail == {}


@pytest.mark.asyncio
async def test_runtime_timestamps_are_timezone_aware_utc(async_session: AsyncSession):
    instance = await _instance(async_session)
    lease = _lease(instance, state="running")
    async_session.add(lease)
    await async_session.commit()

    for value in (instance.created_at, instance.updated_at, lease.enqueued_at):
        assert value.tzinfo is not None
        assert value.utcoffset() == timedelta(0)
