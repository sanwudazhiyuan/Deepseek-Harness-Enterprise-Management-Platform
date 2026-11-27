import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.entitlements import (
    can_access_project,
    effective_requirements_sources,
    resolve_entitlement,
)
from platform_api.services.plugin_probe import deterministic_plugin_id
from platform_api.services.python_packages import effective_requirements, find_pin_conflicts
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
    User,
    UserGroup,
)


async def _seed(session: AsyncSession) -> tuple[User, Project]:
    user = User(username="u", password_hash="x", max_active_turns=None)
    high = Group(name="high", max_active_turns=5)
    low = Group(name="low", max_active_turns=2)
    project = Project(key="p", name="P", approval_policy={"mode": "ask"})
    skill = Skill(name="s", version="1.0.0", storage_path="/data/skills/s/1.0.0")
    route = ModelRoute(
        key="r",
        display_name="R",
        protocol="anthropic-messages",
        upstream_base_url="https://example.com",
        upstream_model_id="r",
        context_window=1000,
        max_output_tokens=100,
    )
    session.add_all([user, high, low, project, skill, route])
    await session.flush()
    session.add_all(
        [
            UserGroup(user_id=user.id, group_id=low.id),
            UserGroup(user_id=user.id, group_id=high.id),
        ]
    )
    session.add_all(
        [
            ProjectGroup(project_id=project.id, group_id=low.id, weight=1),
            ProjectGroup(project_id=project.id, group_id=high.id, weight=4),
            ProjectSkill(project_id=project.id, skill_id=skill.id, enabled=True),
            ProjectModel(project_id=project.id, model_route_id=route.id, enabled=True),
        ]
    )
    await session.commit()
    return user, project


def _route(key: str) -> ModelRoute:
    return ModelRoute(
        key=key,
        display_name=key,
        protocol="anthropic-messages",
        upstream_base_url="https://example.com",
        upstream_model_id=key,
        context_window=1000,
        max_output_tokens=100,
    )


@pytest.mark.asyncio
async def test_highest_weight_edge_selects_group_cap(async_session: AsyncSession):
    user, project = await _seed(async_session)
    resolved = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert resolved.weight == 4
    assert resolved.max_active_turns == 5
    assert resolved.entitlement.skills[0].path == "/data/skills/s/1.0.0"
    assert resolved.entitlement.anthropic_routes[0].key == "r"
    assert len(resolved.entitlement.openai_routes) == 0


@pytest.mark.asyncio
async def test_user_override_wins(async_session: AsyncSession):
    user, project = await _seed(async_session)
    user.max_active_turns = 7
    await async_session.commit()
    resolved = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert resolved.max_active_turns == 7


@pytest.mark.asyncio
async def test_missing_edge_forbids(async_session: AsyncSession):
    user, project = await _seed(async_session)
    await async_session.execute(delete(ProjectGroup))
    await async_session.commit()
    with pytest.raises(PermissionError):
        await resolve_entitlement(
            async_session, user, project, default_max_active_turns=3, dsh_image="img"
        )


@pytest.mark.asyncio
async def test_display_order_drives_route_order_and_hash(async_session: AsyncSession):
    user, project = await _seed(async_session)
    # Replace the seeded link with two routes whose display order is the
    # reverse of their key order.
    await async_session.execute(delete(ProjectModel))
    a_route = _route("a-route")
    z_route = _route("z-route")
    async_session.add_all([a_route, z_route])
    await async_session.flush()
    a_link = ProjectModel(
        project_id=project.id, model_route_id=a_route.id, enabled=True, display_order=2
    )
    z_link = ProjectModel(
        project_id=project.id, model_route_id=z_route.id, enabled=True, display_order=1
    )
    async_session.add_all([a_link, z_link])
    await async_session.commit()

    resolved = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert [r.key for r in resolved.entitlement.anthropic_routes] == ["z-route", "a-route"]
    # The order must travel on the RouteRef itself: the overlay re-sorts by
    # (display_order, key), so a dropped value degrades rendering to key order.
    assert [r.display_order for r in resolved.entitlement.anthropic_routes] == [1, 2]

    # Swapping the display order must flip the rendered order and the hash,
    # so an admin reorder marks running instances stale.
    a_link.display_order, z_link.display_order = 1, 2
    await async_session.commit()
    reordered = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert [r.key for r in reordered.entitlement.anthropic_routes] == ["a-route", "z-route"]
    assert reordered.config_hash != resolved.config_hash


@pytest.mark.asyncio
async def test_equal_weight_tie_breaks_on_smaller_group_id(async_session: AsyncSession):
    user, project = await _seed(async_session)
    await async_session.execute(update(ProjectGroup).values(weight=3))
    await async_session.commit()
    groups = (await async_session.execute(select(Group))).scalars().all()
    expected = min(groups, key=lambda g: str(g.id))
    resolved = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert resolved.weight == 3
    assert resolved.group_id == str(expected.id)
    assert resolved.max_active_turns == expected.max_active_turns


@pytest.mark.asyncio
async def test_default_cap_when_user_and_group_unset(async_session: AsyncSession):
    user, project = await _seed(async_session)
    await async_session.execute(update(Group).values(max_active_turns=None))
    await async_session.commit()
    resolved = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert user.max_active_turns is None
    assert resolved.max_active_turns == 3


@pytest.mark.asyncio
async def test_row_map_change_flips_config_hash(async_session: AsyncSession):
    user, project = await _seed(async_session)
    map_a = {"skill-filesystem": "row-a", "llm-deepseek": "row-b"}
    map_b = {"skill-filesystem": "row-x", "llm-deepseek": "row-y"}
    resolved_a = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img", row_map=map_a
    )
    resolved_b = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img", row_map=map_b
    )
    # A dsh upgrade that renames rows must mark running instances stale even
    # though nothing the entitlement stores has changed (item 4a).
    assert resolved_a.config_hash != resolved_b.config_hash
    # The same map is stable across calls.
    resolved_a_again = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img", row_map=map_a
    )
    assert resolved_a_again.config_hash == resolved_a.config_hash
    # Omitting the map hashes differently from supplying one, so callers must
    # pass the map they render with.
    resolved_none = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert resolved_none.config_hash != resolved_a.config_hash


@pytest.mark.asyncio
async def test_requirements_change_flips_config_hash(async_session: AsyncSession):
    user, project = await _seed(async_session)
    base = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert base.python_requirements == ""
    pinned = await resolve_entitlement(
        async_session,
        user,
        project,
        default_max_active_turns=3,
        dsh_image="img",
        python_requirements="six==1.17.0",
    )
    # The effective requirements travel on the result and flip the rollout
    # hash even though the overlay document itself is unchanged (M6 Task 5).
    assert pinned.python_requirements == "six==1.17.0"
    assert pinned.config_hash != base.config_hash
    same = await resolve_entitlement(
        async_session,
        user,
        project,
        default_max_active_turns=3,
        dsh_image="img",
        python_requirements="six==1.17.0",
    )
    assert same.config_hash == pinned.config_hash
    changed = await resolve_entitlement(
        async_session,
        user,
        project,
        default_max_active_turns=3,
        dsh_image="img",
        python_requirements="six==1.16.0",
    )
    assert changed.config_hash != pinned.config_hash


@pytest.mark.asyncio
async def test_can_access_project_true_for_active_edge(async_session: AsyncSession):
    user, project = await _seed(async_session)
    assert await can_access_project(async_session, user, project.id) is True


@pytest.mark.asyncio
async def test_can_access_project_false_without_edge(async_session: AsyncSession):
    user, project = await _seed(async_session)
    await async_session.execute(delete(ProjectGroup))
    await async_session.commit()
    assert await can_access_project(async_session, user, project.id) is False


@pytest.mark.asyncio
async def test_can_access_project_false_when_archived(async_session: AsyncSession):
    user, project = await _seed(async_session)
    project.status = "archived"
    await async_session.commit()
    assert await can_access_project(async_session, user, project.id) is False


# ---------------------------------------------------------------------------
# Catalog A5: effective requirements = manual ∪ enabled active skills whose
# deps_state is none/ready. The sources snapshot feeds both the union and the
# start-time conflict gate, so it must label every contributing skill.
# ---------------------------------------------------------------------------


async def _grant_skill(
    session: AsyncSession,
    project: Project,
    name: str,
    *,
    requirements: str = "",
    deps_state: str = "none",
    status: str = "active",
    enabled: bool = True,
) -> Skill:
    skill = Skill(
        name=name,
        version="1.0.0",
        storage_path=f"/data/skills/{name}/1.0.0",
        requirements=requirements,
        deps_state=deps_state,
        status=status,
    )
    session.add(skill)
    await session.flush()
    session.add(ProjectSkill(project_id=project.id, skill_id=skill.id, enabled=enabled))
    await session.commit()
    return skill


def _union_text(sources: dict[str, str]) -> str:
    return effective_requirements(
        sources["project"], [text for label, text in sources.items() if label != "project"]
    )


@pytest.mark.asyncio
async def test_effective_union_manual_and_ready_skill_dedupes(async_session: AsyncSession):
    user, project = await _seed(async_session)
    project.python_requirements = "six==1.17.0"
    await async_session.commit()
    # The skill repeats the manual six pin (identical after normalisation) and
    # adds a differently-spelled Foo_Bar pin.
    await _grant_skill(
        async_session,
        project,
        "alpha",
        requirements="Foo_Bar==2.0\nsix==1.17.0",
        deps_state="ready",
    )
    sources = await effective_requirements_sources(async_session, project)
    assert sources["project"] == "six==1.17.0"
    assert sources["skill:alpha"] == "Foo_Bar==2.0\nsix==1.17.0"
    # Identical pins collapse; names are PEP 503 normalised; output is sorted.
    assert _union_text(sources) == "foo-bar==2.0\nsix==1.17.0"


@pytest.mark.asyncio
async def test_effective_skill_only_project(async_session: AsyncSession):
    user, project = await _seed(async_session)
    assert project.python_requirements == ""
    await _grant_skill(
        async_session, project, "solo", requirements="six==1.17.0", deps_state="ready"
    )
    sources = await effective_requirements_sources(async_session, project)
    assert sources["project"] == ""
    assert _union_text(sources) == "six==1.17.0"


@pytest.mark.asyncio
async def test_effective_none_skill_contributes_nothing(async_session: AsyncSession):
    user, project = await _seed(async_session)
    project.python_requirements = "six==1.17.0"
    await async_session.commit()
    await _grant_skill(async_session, project, "plain", requirements="", deps_state="none")
    sources = await effective_requirements_sources(async_session, project)
    # A none skill has no pins, so it adds no source and no line.
    assert "skill:plain" not in sources
    assert _union_text(sources) == "six==1.17.0"


@pytest.mark.asyncio
@pytest.mark.parametrize("deps_state", ["pending", "error"])
async def test_effective_excludes_pending_and_error_skills(
    async_session: AsyncSession, deps_state: str
):
    user, project = await _seed(async_session)
    # A ready skill that was retried keeps its stored pins but is pending again;
    # it must drop out of the effective set until it resolves.
    await _grant_skill(
        async_session, project, "busy", requirements="six==1.17.0", deps_state=deps_state
    )
    sources = await effective_requirements_sources(async_session, project)
    assert "skill:busy" not in sources
    assert _union_text(sources) == ""


@pytest.mark.asyncio
async def test_effective_excludes_disabled_skill(async_session: AsyncSession):
    user, project = await _seed(async_session)
    await _grant_skill(
        async_session, project, "off", requirements="six==1.17.0", deps_state="ready", enabled=False
    )
    sources = await effective_requirements_sources(async_session, project)
    assert "skill:off" not in sources
    assert _union_text(sources) == ""


@pytest.mark.asyncio
async def test_effective_excludes_inactive_skill(async_session: AsyncSession):
    user, project = await _seed(async_session)
    await _grant_skill(
        async_session,
        project,
        "retired",
        requirements="six==1.17.0",
        deps_state="ready",
        status="disabled",
    )
    sources = await effective_requirements_sources(async_session, project)
    assert "skill:retired" not in sources
    assert _union_text(sources) == ""


@pytest.mark.asyncio
async def test_effective_conflict_sources_name_manual_and_skill(async_session: AsyncSession):
    user, project = await _seed(async_session)
    project.python_requirements = "foo==1.0"
    await async_session.commit()
    await _grant_skill(async_session, project, "alpha", requirements="foo==2.0", deps_state="ready")
    sources = await effective_requirements_sources(async_session, project)
    conflicts = find_pin_conflicts(sources)
    assert len(conflicts) == 1
    assert conflicts[0].name == "foo"
    assert {pin.source for pin in conflicts[0].pins} == {"project", "skill:alpha"}


@pytest.mark.asyncio
async def test_effective_identical_pin_across_skills_is_not_a_conflict(async_session: AsyncSession):
    user, project = await _seed(async_session)
    await _grant_skill(async_session, project, "a", requirements="Foo==1.0", deps_state="ready")
    await _grant_skill(async_session, project, "b", requirements="foo==1.0", deps_state="ready")
    sources = await effective_requirements_sources(async_session, project)
    assert find_pin_conflicts(sources) == []
    assert _union_text(sources) == "foo==1.0"


@pytest.mark.asyncio
async def test_skill_dependency_change_flips_config_hash(async_session: AsyncSession):
    user, project = await _seed(async_session)
    # The skill stays enabled+active throughout, so entitlement.skills (the
    # overlay's skill list) is fixed; only its deps_state — and thus its
    # requirements contribution — varies. Any hash flip therefore isolates the
    # python_requirements input, not a change to the hashed skill set.
    skill = await _grant_skill(
        async_session, project, "dep", requirements="six==1.17.0", deps_state="ready"
    )

    async def _resolve():
        sources = await effective_requirements_sources(async_session, project)
        return await resolve_entitlement(
            async_session,
            user,
            project,
            default_max_active_turns=3,
            dsh_image="img",
            python_requirements=_union_text(sources),
        )

    ready = await _resolve()
    assert ready.python_requirements == "six==1.17.0"
    # Dropping the SAME enabled skill to pending removes its pins from the
    # effective set while the overlay still mounts it (catalog §4.3 rollout).
    skill.deps_state = "pending"
    await async_session.commit()
    pending = await _resolve()
    assert pending.python_requirements == ""
    assert [s.id for s in pending.entitlement.skills] == [s.id for s in ready.entitlement.skills]
    assert pending.config_hash != ready.config_hash
    # Restoring ready restores the contribution and the original hash.
    skill.deps_state = "ready"
    await async_session.commit()
    assert (await _resolve()).config_hash == ready.config_hash


# ---------------------------------------------------------------------------
# M6-B B4: only a ready (or upgrade-staged, still-serving) plugin is usable.
# ---------------------------------------------------------------------------


async def _grant_plugin(
    session: AsyncSession, project: Project, **overrides
) -> Plugin:
    values: dict = {
        "package_name": "@acme/demo",
        "display_name": "Demo",
        "version": "1.0.0",
        "description": "",
        "source_type": "registry",
        "status": "active",
        "acquisition_state": "ready",
        "acquisition_stage": "ready",
        "storage_path": "/opt/dsh-plugins/@acme/demo/1.0.0",
        "bundle_entry": "lib/index.js",
        "checksum": "c" * 64,
    }
    values.update(overrides)
    package_name = values["package_name"]
    plugin = Plugin(row_ids=[deterministic_plugin_id(package_name)], **values)
    session.add(plugin)
    await session.flush()
    session.add(
        ProjectPlugin(project_id=project.id, plugin_id=plugin.id, enabled=True, config={})
    )
    await session.commit()
    return plugin


async def _resolve_plugins(session: AsyncSession, user: User, project: Project):
    resolved = await resolve_entitlement(
        session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    return resolved.entitlement.plugins


@pytest.mark.asyncio
async def test_plugin_is_enabled_only_when_ready(async_session: AsyncSession):
    user, project = await _seed(async_session)
    await _grant_plugin(async_session, project)
    plugins = await _resolve_plugins(async_session, user, project)
    assert plugins[0].enabled is True
    assert plugins[0].insert_id == deterministic_plugin_id("@acme/demo")
    assert plugins[0].insert_path == "/opt/dsh-plugins/@acme/demo/1.0.0/lib/index.js"
    assert plugins[0].checksum == "c" * 64


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "pending_version", "storage_path"),
    [
        ("pending", None, "/opt/dsh-plugins/@acme/demo/1.0.0"),
        ("error", None, "/opt/dsh-plugins/@acme/demo/1.0.0"),
        # A staged upgrade with no stored bundle has nothing to serve.
        ("pending", "2.0.0", ""),
    ],
)
async def test_not_ready_plugin_is_not_enabled(
    async_session: AsyncSession,
    state: str,
    pending_version: str | None,
    storage_path: str,
):
    user, project = await _seed(async_session)
    await _grant_plugin(
        async_session,
        project,
        acquisition_state=state,
        acquisition_stage=state,
        pending_version=pending_version,
        storage_path=storage_path,
        bundle_entry="lib/index.js" if storage_path else "",
    )
    plugins = await _resolve_plugins(async_session, user, project)
    assert plugins[0].enabled is False
    # The identity exists only when a stored bundle does; whether it LOADS is
    # the enabled flag (the renderer's loads_bundle predicate).
    expected_insert_id = deterministic_plugin_id("@acme/demo") if storage_path else ""
    assert plugins[0].insert_id == expected_insert_id
    assert plugins[0].loads_bundle is False


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "error"])
async def test_staged_upgrade_keeps_the_old_bundle_serving(
    async_session: AsyncSession, state: str
):
    user, project = await _seed(async_session)
    await _grant_plugin(
        async_session,
        project,
        acquisition_state=state,
        acquisition_stage=state,
        pending_version="2.0.0",
        staging_path="/opt/dsh-plugins/@acme/demo/2.0.0",
    )
    plugins = await _resolve_plugins(async_session, user, project)
    # §5.5: the previous ready version keeps serving mid-upgrade (and after a
    # failed upgrade); the insert still points at the OLD tree.
    assert plugins[0].enabled is True
    assert plugins[0].version == "1.0.0"
    assert plugins[0].storage_path == "/opt/dsh-plugins/@acme/demo/1.0.0"


@pytest.mark.asyncio
async def test_disabled_status_or_link_drops_the_plugin_and_flips_the_hash(
    async_session: AsyncSession,
):
    user, project = await _seed(async_session)
    plugin = await _grant_plugin(async_session, project, status="active")
    active = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    plugin.status = "disabled"
    await async_session.commit()
    disabled = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert disabled.entitlement.plugins[0].enabled is False
    # A status toggle rolls instances out through config_hash (§5.5).
    assert disabled.config_hash != active.config_hash

    plugin.status = "active"
    await async_session.execute(
        update(ProjectPlugin).where(ProjectPlugin.plugin_id == plugin.id).values(enabled=False)
    )
    await async_session.commit()
    unlinked = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert unlinked.entitlement.plugins[0].enabled is False
    assert unlinked.config_hash == disabled.config_hash


@pytest.mark.asyncio
async def test_plugin_bundle_fields_flip_the_hash_but_metadata_does_not(
    async_session: AsyncSession,
):
    user, project = await _seed(async_session)
    plugin = await _grant_plugin(async_session, project)
    baseline = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    # display_name/description are admin-facing metadata only: no rollout.
    plugin.display_name = "Renamed"
    plugin.description = "A new description"
    await async_session.commit()
    renamed = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert renamed.config_hash == baseline.config_hash

    # Every serving field changes the hash (an upgrade/re-fetch rolls out).
    plugin.checksum = "d" * 64
    await async_session.commit()
    checksum_changed = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert checksum_changed.config_hash != baseline.config_hash

    plugin.version = "2.0.0"
    plugin.storage_path = "/opt/dsh-plugins/@acme/demo/2.0.0"
    await async_session.commit()
    version_changed = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert version_changed.config_hash != checksum_changed.config_hash

    plugin.row_ids = [deterministic_plugin_id("@acme/demo"), "row-extra"]
    await async_session.commit()
    rows_changed = await resolve_entitlement(
        async_session, user, project, default_max_active_turns=3, dsh_image="img"
    )
    assert rows_changed.config_hash != version_changed.config_hash
