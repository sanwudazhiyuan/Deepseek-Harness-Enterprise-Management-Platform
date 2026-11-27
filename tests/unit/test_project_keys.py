"""Tests for the project key service (spec §7.1, External integration)."""

import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.project_keys import (
    DISPLAY_PREFIX_LENGTH,
    ensure_service_user,
    issue_key,
    resolve_key,
    revoke_key,
    service_username,
)
from platform_core.models import (
    Group,
    Project,
    ProjectApiKey,
    ProjectGroup,
    ProjectServiceUser,
    UserGroup,
)


async def _seed_project(
    session: AsyncSession,
    *,
    key: str = "m2m",
    weights: tuple[int, ...] = (1,),
) -> tuple[Project, list[Group]]:
    project = Project(key=key, name=key.upper())
    groups = [Group(name=f"{key}-g{i}") for i in range(len(weights))]
    session.add_all([project, *groups])
    await session.flush()
    for index, weight in enumerate(weights):
        session.add(ProjectGroup(project_id=project.id, group_id=groups[index].id, weight=weight))
    await session.commit()
    return project, groups


async def _memberships(session: AsyncSession, user_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        (await session.execute(select(UserGroup.group_id).where(UserGroup.user_id == user_id)))
        .scalars()
        .all()
    )


async def test_ensure_service_user_is_idempotent(async_session: AsyncSession) -> None:
    project, groups = await _seed_project(async_session, weights=(1,))

    first = await ensure_service_user(async_session, project)
    second = await ensure_service_user(async_session, project)
    await async_session.commit()

    assert first.id == second.id
    assert first.role == "user"
    assert first.must_change_password is False
    assert first.password_hash == "!"
    links = await async_session.scalar(select(func.count()).select_from(ProjectServiceUser))
    assert links == 1
    assert await _memberships(async_session, first.id) == {groups[0].id}


async def test_membership_follows_the_heaviest_group(async_session: AsyncSession) -> None:
    project, groups = await _seed_project(async_session, weights=(1, 5))
    service_user = await ensure_service_user(async_session, project)
    await async_session.commit()
    assert await _memberships(async_session, service_user.id) == {groups[1].id}

    # A later group edit promotes the other edge; the next call must move the
    # account instead of leaving it on the group that no longer wins.
    edge = await async_session.scalar(
        select(ProjectGroup).where(
            ProjectGroup.project_id == project.id, ProjectGroup.group_id == groups[1].id
        )
    )
    assert edge is not None
    edge.weight = 3
    other = await async_session.scalar(
        select(ProjectGroup).where(
            ProjectGroup.project_id == project.id, ProjectGroup.group_id == groups[0].id
        )
    )
    assert other is not None
    other.weight = 8
    await async_session.commit()

    await ensure_service_user(async_session, project)
    await async_session.commit()
    assert await _memberships(async_session, service_user.id) == {groups[0].id}


async def test_membership_is_repaired_after_a_wholesale_replacement(
    async_session: AsyncSession,
) -> None:
    project, groups = await _seed_project(async_session, weights=(1,))
    service_user = await ensure_service_user(async_session, project)
    await async_session.commit()

    # PUT /groups/{id}/members replaces membership wholesale and drops the
    # synthetic account; the next integration call must re-add it.
    await async_session.execute(delete(UserGroup).where(UserGroup.user_id == service_user.id))
    await async_session.commit()

    await ensure_service_user(async_session, project)
    await async_session.commit()
    assert await _memberships(async_session, service_user.id) == {groups[0].id}


async def test_issue_and_resolve_key(async_session: AsyncSession) -> None:
    project, _groups = await _seed_project(async_session)
    plaintext = await issue_key(async_session, project, actor_id=None, label="ci")
    await async_session.commit()

    assert plaintext.startswith("pkp_")
    stored = await async_session.scalar(select(ProjectApiKey))
    assert stored is not None
    assert stored.key_prefix == plaintext[:DISPLAY_PREFIX_LENGTH]
    assert stored.key_hash != plaintext
    assert stored.label == "ci"
    assert stored.last_used_at is None

    resolved = await resolve_key(async_session, plaintext)
    assert resolved is not None
    key, resolved_project, service_user = resolved
    assert key.id == stored.id
    assert resolved_project.id == project.id
    assert service_user.role == "user"


async def test_touch_updates_last_used(async_session: AsyncSession) -> None:
    project, _groups = await _seed_project(async_session)
    plaintext = await issue_key(async_session, project, actor_id=None)
    await async_session.commit()

    assert (await resolve_key(async_session, plaintext, touch=False)) is not None
    stored = await async_session.scalar(select(ProjectApiKey))
    assert stored is not None and stored.last_used_at is None

    assert (await resolve_key(async_session, plaintext, touch=True)) is not None
    await async_session.commit()
    await async_session.refresh(stored)
    assert stored.last_used_at is not None


async def test_revoked_and_unknown_keys_resolve_to_none(async_session: AsyncSession) -> None:
    project, _groups = await _seed_project(async_session)
    plaintext = await issue_key(async_session, project, actor_id=None)
    await async_session.commit()
    key = await async_session.scalar(select(ProjectApiKey))
    assert key is not None

    await revoke_key(async_session, key)
    await async_session.commit()
    await async_session.refresh(key)
    assert key.status == "revoked"
    assert key.revoked_at is not None
    assert await resolve_key(async_session, plaintext) is None
    assert await resolve_key(async_session, "pkp_not-a-real-key") is None
    assert await resolve_key(async_session, "") is None


async def test_archived_project_is_returned_to_the_caller(async_session: AsyncSession) -> None:
    project, _groups = await _seed_project(async_session)
    plaintext = await issue_key(async_session, project, actor_id=None)
    project.status = "archived"
    await async_session.commit()

    resolved = await resolve_key(async_session, plaintext)
    assert resolved is not None
    assert resolved[1].status == "archived"


def test_service_username_is_length_capped() -> None:
    project = Project(id=uuid.uuid4(), key="k" * 64, name="Long")
    name = service_username(project)
    assert len(name) <= 64
    assert name.startswith("svc-")
    # Deterministic for the same project.
    assert name == service_username(project)