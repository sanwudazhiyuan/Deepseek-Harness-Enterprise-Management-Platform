from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import ModelRoute, Plugin, Skill
from platform_core.models.catalog import PACKAGE_NAME_MAX_LENGTH


def _new_route(**overrides: object) -> ModelRoute:
    values: dict[str, object] = {
        "key": "deepseek-v4",
        "display_name": "DeepSeek V4",
        "protocol": "anthropic-messages",
        "upstream_base_url": "https://api.example.com",
        "upstream_model_id": "deepseek-v4",
        "context_window": 128000,
        "max_output_tokens": 8192,
    }
    values.update(overrides)
    return ModelRoute(**values)


@pytest.mark.asyncio
async def test_skill_name_is_unique(async_session: AsyncSession):
    async_session.add(Skill(name="contract-review", version="1.0.0", storage_path="/data/skills/a"))
    await async_session.commit()
    async_session.add(Skill(name="contract-review", version="1.0.1", storage_path="/data/skills/b"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_model_route_defaults(async_session: AsyncSession):
    route = ModelRoute(
        key="deepseek-v4",
        display_name="DeepSeek V4",
        protocol="anthropic-messages",
        upstream_base_url="https://api.example.com",
        upstream_model_id="deepseek-v4",
        context_window=128000,
        max_output_tokens=8192,
    )
    async_session.add(route)
    await async_session.commit()
    assert route.status == "active"
    assert route.max_concurrency is None


@pytest.mark.asyncio
async def test_plugin_package_name_is_unique(async_session: AsyncSession):
    async_session.add(Plugin(package_name="@acme/plugin-a", display_name="A", version="1.0.0"))
    await async_session.commit()
    async_session.add(Plugin(package_name="@acme/plugin-a", display_name="A2", version="1.0.1"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_plugin_acquisition_defaults(async_session: AsyncSession):
    """The per-column defaults, which are placeholders rather than a resting state.

    ``builtin`` + ``pending`` is not a combination the state machine settles in:
    a builtin plugin is ``ready`` at registration and ``pending`` belongs to the
    non-builtin sources. A real row must set the source/state pair explicitly,
    as ``register_plugin`` does.
    """
    plugin = Plugin(package_name="@acme/acq", display_name="Acq", version="1.0.0")
    async_session.add(plugin)
    await async_session.commit()
    await async_session.refresh(plugin)

    assert plugin.source_type == "builtin"
    assert plugin.registry_url is None
    assert plugin.registry_token_encrypted == ""
    assert plugin.storage_path == ""
    assert plugin.bundle_entry == ""
    assert plugin.checksum == ""
    assert plugin.acquisition_state == "pending"
    assert plugin.acquisition_stage == ""
    assert plugin.acquisition_log == ""
    assert plugin.error_detail == ""
    assert plugin.acquisition_attempts == 0
    assert plugin.acquisition_started_at is None
    assert plugin.pending_version is None
    assert plugin.staging_path is None


@pytest.mark.asyncio
async def test_plugin_source_type_check(async_session: AsyncSession):
    async_session.add(
        Plugin(
            package_name="@acme/bad-source",
            display_name="Bad",
            version="1.0.0",
            source_type="ftp",
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_plugin_acquisition_state_check(async_session: AsyncSession):
    async_session.add(
        Plugin(
            package_name="@acme/bad-state",
            display_name="Bad",
            version="1.0.0",
            acquisition_state="fetching",
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_skill_dependency_defaults(async_session: AsyncSession):
    """A skill without a requirements.txt starts with empty, resolved-by-default state."""
    skill = Skill(name="deps-skill", version="1.0.0", storage_path="/data/skills/deps")
    async_session.add(skill)
    await async_session.commit()
    await async_session.refresh(skill)

    assert skill.requirements == ""
    assert skill.deps_state == "none"
    assert skill.deps_stage == ""
    assert skill.deps_log == ""
    assert skill.deps_attempts == 0
    assert skill.deps_started_at is None


@pytest.mark.asyncio
async def test_skill_deps_state_check(async_session: AsyncSession):
    async_session.add(
        Skill(
            name="bad-deps",
            version="1.0.0",
            storage_path="/data/skills/bad",
            deps_state="resolving",
        )
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_skill_source_type_check(async_session: AsyncSession):
    async_session.add(
        Skill(name="bad-source", version="1.0.0", storage_path="/data/skills/x", source_type="ftp")
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_model_route_protocol_check(async_session: AsyncSession):
    async_session.add(_new_route(protocol="grpc"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_model_route_max_concurrency_check(async_session: AsyncSession):
    async_session.add(_new_route(max_concurrency=0))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_catalog_timestamps_roundtrip_as_utc(async_session: AsyncSession):
    skill = Skill(name="utc-skill", version="1.0.0", storage_path="/data/skills/utc")
    route = _new_route(key="utc-route")
    async_session.add_all([skill, route])
    await async_session.commit()
    await async_session.refresh(skill)
    await async_session.refresh(route)

    for value in (skill.created_at, route.updated_at):
        assert value.tzinfo is not None
        assert value.utcoffset() == timedelta(0)


@pytest.mark.asyncio
async def test_plugin_package_name_allows_npm_max_length(async_session: AsyncSession):
    name = "@acme/" + "a" * (PACKAGE_NAME_MAX_LENGTH - len("@acme/"))
    assert len(name) == 214

    async_session.add(Plugin(package_name=name, display_name="Max", version="1.0.0"))
    await async_session.commit()
    async_session.add(Plugin(package_name=name, display_name="Max 2", version="1.0.1"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_model_route_key_is_unique(async_session: AsyncSession):
    async_session.add(_new_route(key="duplicate-route"))
    await async_session.commit()
    async_session.add(_new_route(key="duplicate-route"))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.asyncio
async def test_model_route_updated_at_changes_on_update(async_session: AsyncSession):
    route = _new_route(key="updated-route")
    async_session.add(route)
    await async_session.commit()
    created_at = route.created_at

    await asyncio.sleep(0.001)
    route.display_name = "Renamed"
    await async_session.commit()
    await async_session.refresh(route)

    assert route.created_at == created_at
    assert route.updated_at > created_at


@pytest.mark.asyncio
async def test_plugin_json_defaults_are_per_instance(async_session: AsyncSession):
    first = Plugin(package_name="@acme/one", display_name="One", version="1.0.0")
    second = Plugin(package_name="@acme/two", display_name="Two", version="1.0.0")
    async_session.add_all([first, second])
    await async_session.commit()

    assert first.bundle_patch is not second.bundle_patch
    assert first.row_ids is not second.row_ids
    first.bundle_patch["patched"] = True
    first.row_ids.append("row-1")
    assert second.bundle_patch == {}
    assert second.row_ids == []


@pytest.mark.parametrize("context_window", [0, -1])
@pytest.mark.asyncio
async def test_model_route_context_window_must_be_positive(
    async_session: AsyncSession, context_window: int
):
    async_session.add(_new_route(key=f"context-{context_window}", context_window=context_window))
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.parametrize("max_output_tokens", [0, -1])
@pytest.mark.asyncio
async def test_model_route_max_output_tokens_must_be_positive(
    async_session: AsyncSession, max_output_tokens: int
):
    async_session.add(
        _new_route(key=f"output-{max_output_tokens}", max_output_tokens=max_output_tokens)
    )
    with pytest.raises(IntegrityError):
        await async_session.commit()


@pytest.mark.parametrize(
    "factory",
    [
        lambda status: Skill(
            name="archived-skill", version="1.0.0", storage_path="/data/s", status=status
        ),
        lambda status: Plugin(
            package_name="@acme/archived", display_name="Archived", version="1.0.0", status=status
        ),
        lambda status: _new_route(key="archived-route", status=status),
    ],
    ids=["skill", "plugin", "model-route"],
)
@pytest.mark.asyncio
async def test_status_check_rejects_unknown_value(async_session: AsyncSession, factory):
    async_session.add(factory("archived"))
    with pytest.raises(IntegrityError):
        await async_session.commit()
