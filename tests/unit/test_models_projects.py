from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import (
    Group,
    ModelRoute,
    Plugin,
    Project,
    ProjectGroup,
    ProjectModel,
    ProjectPlugin,
    ProjectSkill,
    Skill,
)


def _new_project(**overrides: object) -> Project:
    values: dict[str, object] = {"key": "contract-review", "name": "Contract Review"}
    values.update(overrides)
    return Project(**values)


async def _add_project_and_group(session: AsyncSession, key: str, group_name: str) -> tuple:
    project = Project(key=key, name=key)
    group = Group(name=group_name)
    session.add_all([project, group])
    await session.flush()
    return project, group


@pytest.mark.asyncio
async def test_project_key_is_unique(async_session: AsyncSession):
    async_session.add(Project(key="contract-review", name="Contract Review"))
    await async_session.commit()
    async_session.add(Project(key="contract-review", name="Other"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_project_group_weight_bounds(async_session: AsyncSession):
    project, group = await _add_project_and_group(async_session, "p1", "g1")
    async_session.add(ProjectGroup(project_id=project.id, group_id=group.id, weight=11))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_project_defaults(async_session: AsyncSession):
    project = Project(key="p2", name="P2")
    async_session.add(project)
    await async_session.commit()
    assert project.quota_timezone == "Asia/Shanghai"
    assert project.queue_timeout_seconds == 600
    assert project.status == "active"
    assert project.token_quota_monthly is None
    assert project.archive_system_prompts is False


@pytest.mark.asyncio
async def test_project_python_requirements_defaults_to_empty(async_session: AsyncSession):
    project = Project(key="runtime-project", name="Runtime")
    async_session.add(project)
    await async_session.commit()
    assert project.python_requirements == ""


@pytest.mark.asyncio
async def test_project_status_accepts_archived(async_session: AsyncSession):
    project = _new_project(key="archived-project", status="archived")
    async_session.add(project)
    await async_session.commit()
    assert project.status == "archived"


@pytest.mark.asyncio
async def test_project_status_rejects_unknown_value(async_session: AsyncSession):
    async_session.add(_new_project(key="bogus-project", status="bogus"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_project_token_quota_cannot_be_negative(async_session: AsyncSession):
    async_session.add(_new_project(key="negative-quota", token_quota_monthly=-1))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.parametrize("token_quota_monthly", [0, 1_000_000])
@pytest.mark.asyncio
async def test_project_token_quota_accepts_non_negative(
    async_session: AsyncSession, token_quota_monthly: int
):
    project = _new_project(
        key=f"quota-{token_quota_monthly}", token_quota_monthly=token_quota_monthly
    )
    async_session.add(project)
    await async_session.commit()
    assert project.token_quota_monthly == token_quota_monthly


@pytest.mark.asyncio
async def test_project_queue_timeout_must_be_positive(async_session: AsyncSession):
    async_session.add(_new_project(key="zero-timeout", queue_timeout_seconds=0))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_project_group_weight_zero_is_rejected(async_session: AsyncSession):
    project, group = await _add_project_and_group(async_session, "p-zero", "g-zero")
    async_session.add(ProjectGroup(project_id=project.id, group_id=group.id, weight=0))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.parametrize("weight", [1, 10])
@pytest.mark.asyncio
async def test_project_group_weight_accepts_bounds(async_session: AsyncSession, weight: int):
    project, group = await _add_project_and_group(async_session, f"p-{weight}", f"g-{weight}")
    async_session.add(ProjectGroup(project_id=project.id, group_id=group.id, weight=weight))
    await async_session.commit()


@pytest.mark.asyncio
async def test_project_model_display_order_cannot_be_negative(async_session: AsyncSession):
    project = Project(key="p-order", name="P Order")
    route = ModelRoute(
        key="order-route",
        display_name="Order Route",
        protocol="anthropic-messages",
        upstream_base_url="https://api.example.com",
        upstream_model_id="deepseek-v4",
        context_window=128000,
        max_output_tokens=8192,
    )
    async_session.add_all([project, route])
    await async_session.flush()
    async_session.add(
        ProjectModel(project_id=project.id, model_route_id=route.id, display_order=-1)
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_deleting_project_cascades_entitlements(async_session: AsyncSession):
    project = Project(key="cascade-project", name="Cascade")
    group = Group(name="cascade-group")
    skill = Skill(name="cascade-skill", version="1.0.0", storage_path="/data/skills/c")
    plugin = Plugin(package_name="@acme/cascade", display_name="Cascade", version="1.0.0")
    route = ModelRoute(
        key="cascade-route",
        display_name="Cascade Route",
        protocol="anthropic-messages",
        upstream_base_url="https://api.example.com",
        upstream_model_id="deepseek-v4",
        context_window=128000,
        max_output_tokens=8192,
    )
    async_session.add_all([project, group, skill, plugin, route])
    await async_session.flush()

    async_session.add_all(
        [
            ProjectGroup(project_id=project.id, group_id=group.id),
            ProjectSkill(project_id=project.id, skill_id=skill.id),
            ProjectPlugin(project_id=project.id, plugin_id=plugin.id),
            ProjectModel(project_id=project.id, model_route_id=route.id),
        ]
    )
    await async_session.commit()

    await async_session.delete(project)
    await async_session.commit()

    for model in (ProjectGroup, ProjectSkill, ProjectPlugin, ProjectModel):
        count = await async_session.scalar(select(func.count()).select_from(model))
        assert count == 0


@pytest.mark.asyncio
async def test_project_json_defaults_are_per_instance(async_session: AsyncSession):
    first = Project(key="json-one", name="One")
    second = Project(key="json-two", name="Two")
    async_session.add_all([first, second])
    await async_session.commit()

    assert first.approval_policy is not second.approval_policy
    assert first.tool_policy is not second.tool_policy
    assert first.redaction_patterns is not second.redaction_patterns

    first.approval_policy["mode"] = "strict"
    first.tool_policy["enabled"] = ["bash"]
    first.redaction_patterns.append("secret")
    assert second.approval_policy == {}
    assert second.tool_policy == {}
    assert second.redaction_patterns == []


@pytest.mark.asyncio
async def test_project_timestamps_are_utc_and_updated_at_advances(async_session: AsyncSession):
    project = Project(key="utc-project", name="UTC")
    async_session.add(project)
    await async_session.commit()

    for value in (project.created_at, project.updated_at):
        assert value.tzinfo is not None
        assert value.utcoffset() == timedelta(0)

    created_at = project.created_at
    await asyncio.sleep(0.001)
    project.name = "UTC Renamed"
    await async_session.commit()
    await async_session.refresh(project)

    assert project.created_at == created_at
    assert project.updated_at > created_at
