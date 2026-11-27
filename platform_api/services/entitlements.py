"""Resolve a (user, project) pair into an overlay entitlement and effective cap.

The resolver picks the highest-weight group edge shared by the user and the
project, gathers the project's enabled skills, plugins and model routes, and
computes the effective concurrency cap (user override, then group value, then
platform default). The resulting ``config_hash`` covers everything that changes
the rendered overlay or the scheduling, so ForwardAuth and the instance service
can detect stale instances by comparing hashes.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.services.overlay import (
    Entitlement,
    PluginEntitlement,
    RouteRef,
    SkillRef,
    config_hash,
)
from platform_api.services.plugin_probe import deterministic_plugin_id
from platform_api.services.python_packages import ENABLEABLE_DEPS_STATES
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

PLUGIN_VERSION = "1.0.0"


def plugin_is_usable(plugin: Plugin, *, enabled: bool) -> bool:
    """Whether a granted plugin may be rendered/enabled for an instance.

    A plugin is usable only when the project's link is enabled, the plugin is
    active, and the acquired bundle is ``ready`` (catalog §5.3/§5.4).

    Upgrade exception (§5.5): while a new version is staged, ``pending_version``
    and the previous ``storage_path``/``bundle_entry`` still describe the
    serving bundle, so an upgrade in flight (or one that failed and left the
    row ``error``) keeps the OLD ready version serving. A first acquisition
    never has ``pending_version``, so it stays gated until ``ready``.
    """
    if not enabled or plugin.status != "active":
        return False
    if plugin.acquisition_state == "ready":
        return True
    return bool(plugin.pending_version and plugin.storage_path and plugin.bundle_entry)


@dataclass(frozen=True)
class ResolvedEntitlement:
    entitlement: Entitlement
    group_id: str
    weight: int
    max_active_turns: int
    config_hash: str
    #: The exact effective requirements text the caller passed in (M6). It is
    #: not part of the overlay document — the entrypoint installs it from a
    #: separate read-only mount — but it travels here so the start path writes
    #: precisely what the hash covers.
    python_requirements: str = ""


async def resolve_entitlement(
    db: AsyncSession,
    user: User,
    project: Project,
    *,
    default_max_active_turns: int,
    dsh_image: str,
    row_map: dict[str, str] | None = None,
    python_requirements: str = "",
) -> ResolvedEntitlement:
    group_rows = (
        await db.execute(
            select(Group, ProjectGroup)
            .join(ProjectGroup, ProjectGroup.group_id == Group.id)
            .join(UserGroup, UserGroup.group_id == Group.id)
            .where(
                UserGroup.user_id == user.id,
                ProjectGroup.project_id == project.id,
            )
        )
    ).all()
    if not group_rows:
        raise PermissionError("project is not authorized for this user")
    group, edge = min(
        group_rows,
        key=lambda item: (-item[1].weight, str(item[1].group_id)),
    )

    skills = (
        (
            await db.execute(
                select(Skill)
                .join(ProjectSkill, ProjectSkill.skill_id == Skill.id)
                .where(
                    ProjectSkill.project_id == project.id,
                    ProjectSkill.enabled.is_(True),
                    Skill.status == "active",
                )
                .order_by(Skill.name)
            )
        )
        .scalars()
        .all()
    )

    plugin_rows = (
        await db.execute(
            select(Plugin, ProjectPlugin)
            .join(ProjectPlugin, ProjectPlugin.plugin_id == Plugin.id)
            .where(ProjectPlugin.project_id == project.id)
            .order_by(Plugin.package_name)
        )
    ).all()
    plugins = [
        PluginEntitlement(
            row_ids=[str(row) for row in plugin.row_ids],
            enabled=plugin_is_usable(plugin, enabled=link.enabled),
            config={str(row): link.config for row in plugin.row_ids},
            defaults=(
                plugin.bundle_patch.get("row_defaults", {})
                if isinstance(plugin.bundle_patch, dict)
                and isinstance(plugin.bundle_patch.get("row_defaults", {}), dict)
                else {}
            ),
            package_name=plugin.package_name,
            version=plugin.version,
            storage_path=plugin.storage_path,
            bundle_entry=plugin.bundle_entry,
            checksum=plugin.checksum,
            # Only a bundle-bearing plugin has an insert id; a builtin keeps the
            # pre-M6 payload (no insert) and its hash is unaffected by an
            # acquisition identity it does not have.
            insert_id=(
                deterministic_plugin_id(plugin.package_name)
                if plugin.storage_path and plugin.bundle_entry
                else ""
            ),
        )
        for plugin, link in plugin_rows
    ]

    routes = (
        await db.execute(
            select(ModelRoute, ProjectModel.display_order)
            .join(ProjectModel, ProjectModel.model_route_id == ModelRoute.id)
            .where(
                ProjectModel.project_id == project.id,
                ProjectModel.enabled.is_(True),
                ModelRoute.status == "active",
            )
            .order_by(ProjectModel.display_order, ModelRoute.key)
        )
    ).all()

    def route_ref(route: ModelRoute, order: int) -> RouteRef:
        return RouteRef(
            key=route.key,
            context_window=route.context_window,
            max_output_tokens=route.max_output_tokens,
            display_order=order,
        )

    entitlement = Entitlement(
        project_key=project.key,
        project_name=project.name,
        skills=[
            SkillRef(id=str(skill.id), version=skill.version, path=skill.storage_path)
            for skill in skills
        ],
        plugins=plugins,
        anthropic_routes=[route_ref(r, o) for r, o in routes if r.protocol == "anthropic-messages"],
        openai_routes=[route_ref(r, o) for r, o in routes if r.protocol == "openai-chat"],
        approval_policy=project.approval_policy,
        tool_policy=project.tool_policy,
        protected_rows=set(),
    )

    effective_cap = (
        user.max_active_turns
        if user.max_active_turns is not None
        else group.max_active_turns
        if group.max_active_turns is not None
        else default_max_active_turns
    )
    return ResolvedEntitlement(
        entitlement=entitlement,
        group_id=str(edge.group_id),
        weight=edge.weight,
        max_active_turns=effective_cap,
        config_hash=config_hash(
            entitlement,
            group_id=str(edge.group_id),
            weight=edge.weight,
            max_active_turns=effective_cap,
            dsh_image=dsh_image,
            plugin_version=PLUGIN_VERSION,
            # The row map is part of the rollout signal: a dsh upgrade that
            # renames rows must mark running instances stale even when nothing
            # the entitlement stores has changed. The caller passes the same
            # map it renders the overlay with.
            row_map=row_map,
            python_requirements=python_requirements,
        ),
        python_requirements=python_requirements,
    )


def requirements_sources(project_text: str, skills: Iterable[Skill]) -> dict[str, str]:
    """Labelled sources for the effective set: manual + contributing skills.

    Single source of the contribution filter (catalog §4.3), shared by the start
    path (``effective_requirements_sources``) and the skill-enable gate.
    ``skills`` must already be the project's *enabled* set (the caller selects
    the grant edges); a skill then contributes only when it is active, its
    ``deps_state`` is ``none``/``ready``, and it has non-empty requirements.
    Skills are ordered by name and the manual text is always first, so the
    mapping is deterministic regardless of the caller's input order.
    """
    sources: dict[str, str] = {"project": project_text}
    for skill in sorted(skills, key=lambda item: item.name):
        if skill.status != "active" or skill.deps_state not in ENABLEABLE_DEPS_STATES:
            continue
        if skill.requirements:
            sources[f"skill:{skill.name}"] = skill.requirements
    return sources


async def effective_requirements_sources(db: AsyncSession, project: Project) -> dict[str, str]:
    """Labelled sources for the project's effective requirements (catalog §4.3).

    One consistent snapshot of the enabled skills, fed through the shared
    ``requirements_sources`` filter. The caller derives both the effective union
    and the start-time conflict check from this same mapping, so the gate can
    never check a different set than it writes.

    Skill files are mounted for every enabled active skill regardless of
    ``deps_state`` (see ``resolve_entitlement``); only the *requirements*
    contribution is filtered here. A skill that was enabled while ``ready`` and
    later retried back to ``pending`` simply drops out of the effective set
    until it resolves — it is not un-enabled.
    """
    skills = (
        (
            await db.execute(
                select(Skill)
                .join(ProjectSkill, ProjectSkill.skill_id == Skill.id)
                .where(
                    ProjectSkill.project_id == project.id,
                    ProjectSkill.enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    return requirements_sources(project.python_requirements, skills)


async def can_access_project(db: AsyncSession, user: User, project_id: uuid.UUID) -> bool:
    row = await db.scalar(
        select(ProjectGroup.project_id)
        .join(UserGroup, UserGroup.group_id == ProjectGroup.group_id)
        .join(Project, Project.id == ProjectGroup.project_id)
        .where(
            UserGroup.user_id == user.id,
            ProjectGroup.project_id == project_id,
            Project.status == "active",
        )
        .limit(1)
    )
    return row is not None
