"""Model-level tests for the project machine-entry tables (spec §7.1)."""

import hashlib

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Project, ProjectApiKey, ProjectServiceUser, User


async def _project_and_service_user(session: AsyncSession) -> tuple[Project, User]:
    project = Project(key="m2m", name="M2M")
    service_user = User(
        username="svc-m2m",
        password_hash="!",
        role="user",
        must_change_password=False,
    )
    session.add_all([project, service_user])
    await session.flush()
    session.add(ProjectServiceUser(project_id=project.id, user_id=service_user.id))
    await session.commit()
    return project, service_user


def _key(project: Project, service_user: User, prefix: str = "pkp_abc") -> ProjectApiKey:
    return ProjectApiKey(
        project_id=project.id,
        service_user_id=service_user.id,
        label="ci",
        key_prefix=prefix,
        key_hash=hashlib.sha256(prefix.encode()).hexdigest(),
    )


async def test_service_user_binds_one_project(async_session: AsyncSession) -> None:
    project, service_user = await _project_and_service_user(async_session)
    row = await async_session.scalar(
        select(ProjectServiceUser).where(ProjectServiceUser.project_id == project.id)
    )
    assert row is not None
    assert row.user_id == service_user.id
    assert row.created_at is not None


async def test_api_key_round_trip(async_session: AsyncSession) -> None:
    project, service_user = await _project_and_service_user(async_session)
    key = _key(project, service_user)
    async_session.add(key)
    await async_session.commit()

    stored = await async_session.scalar(
        select(ProjectApiKey).where(ProjectApiKey.key_prefix == "pkp_abc")
    )
    assert stored is not None
    assert stored.status == "active"
    assert stored.revoked_at is None
    assert stored.last_used_at is None
    assert stored.key_hash == hashlib.sha256(b"pkp_abc").hexdigest()


async def test_key_prefix_is_unique(async_session: AsyncSession) -> None:
    project, service_user = await _project_and_service_user(async_session)
    async_session.add(_key(project, service_user))
    await async_session.commit()
    async_session.add(_key(project, service_user))
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()


async def test_status_check_constraint(async_session: AsyncSession) -> None:
    project, service_user = await _project_and_service_user(async_session)
    key = _key(project, service_user)
    key.status = "bogus"
    async_session.add(key)
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()