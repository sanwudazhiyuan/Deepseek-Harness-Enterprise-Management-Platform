"""Admin APIs for projects and their entitlements.

A project is the authorization and configuration unit: it owns a quota, a
queue policy, and the sets of groups, skills, plugins, and model routes it
exposes. Entitlement ``PUT`` requests replace the whole relevant edge table,
so the client always states the desired set rather than a delta; each
replacement is audited with the previous and the new set.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_api.services.entitlements import requirements_sources
from platform_api.services.purge import purge_project
from platform_api.services.python_packages import (
    ENABLEABLE_DEPS_STATES,
    find_pin_conflicts,
    format_pin_conflicts,
)
from platform_api.services.quota import ensure_period, set_limit, snapshot
from platform_core.errors import ApiError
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
from platform_core.timeutil import timezone_is_valid

router = APIRouter(prefix="/api/admin/projects", tags=["admin-projects"])

PROJECT_STATUSES = {"active", "archived"}


def _validate_timezone(value: str) -> str:
    """Reject an unknown zone at the API edge."""
    if not timezone_is_valid(value):
        raise ValueError("quota_timezone must be a valid IANA timezone")
    return value


class ProjectCreate(BaseModel):
    key: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    token_quota_monthly: int | None = Field(default=None, ge=0)
    quota_timezone: str = "Asia/Shanghai"
    queue_timeout_seconds: int = Field(default=600, ge=30, le=7200)
    workspace_template: str | None = None
    workspace_branch: str | None = None
    approval_policy: dict[str, Any] = Field(default_factory=dict)
    tool_policy: dict[str, Any] = Field(default_factory=dict)
    redaction_patterns: list[str] = Field(default_factory=list)
    archive_system_prompts: bool = False

    @field_validator("quota_timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        return _validate_timezone(value)


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    status: str | None = None
    queue_timeout_seconds: int | None = Field(default=None, ge=30, le=7200)
    workspace_template: str | None = None
    workspace_branch: str | None = Field(default=None, max_length=200)
    approval_policy: dict[str, Any] | None = None
    tool_policy: dict[str, Any] | None = None
    redaction_patterns: list[str] | None = None
    archive_system_prompts: bool | None = None


class GroupEdge(BaseModel):
    group_id: uuid.UUID
    weight: int = Field(default=1, ge=1, le=10)


class GroupsReplace(BaseModel):
    groups: list[GroupEdge]


class SkillEdge(BaseModel):
    skill_id: uuid.UUID
    enabled: bool = True
    pinned_version: str | None = None

    @field_validator("pinned_version")
    @classmethod
    def validate_pinned_version(cls, value: str | None) -> str | None:
        # The mount code joins this into a path later; keep it a component.
        if value is None:
            return None
        if not value or len(value) > 64:
            raise ValueError("pinned_version must be 1-64 characters")
        if (
            "/" in value
            or "\\" in value
            or ":" in value
            or value in {".", ".."}
            or value != value.strip()
            or value.endswith(".")
        ):
            raise ValueError("pinned_version must be a plain version name")
        return value


class SkillsReplace(BaseModel):
    skills: list[SkillEdge]


class PluginEdge(BaseModel):
    plugin_id: uuid.UUID
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)


class PluginsReplace(BaseModel):
    plugins: list[PluginEdge]


class ModelEdge(BaseModel):
    model_route_id: uuid.UUID
    enabled: bool = True
    display_order: int = Field(default=0, ge=0)


class ModelsReplace(BaseModel):
    models: list[ModelEdge]


class GrantsReplace(BaseModel):
    """Every grant list in one request; each list is replaced wholesale."""

    groups: list[GroupEdge]
    skills: list[SkillEdge]
    plugins: list[PluginEdge]
    models: list[ModelEdge]


class QuotaPatch(BaseModel):
    token_quota_monthly: int | None = Field(default=None, ge=0)


#: Patch fields the model declares NOT NULL; an explicit JSON null is a
#: client mistake, not a request to clear the column.
NOT_NULLABLE_PATCH_FIELDS = {
    "name",
    "description",
    "status",
    "queue_timeout_seconds",
    "approval_policy",
    "tool_policy",
    "redaction_patterns",
    "archive_system_prompts",
}


async def _detail(db: AsyncSession, project: Project) -> dict[str, Any]:
    groups = (
        (await db.execute(select(ProjectGroup).where(ProjectGroup.project_id == project.id)))
        .scalars()
        .all()
    )
    skills = (
        (await db.execute(select(ProjectSkill).where(ProjectSkill.project_id == project.id)))
        .scalars()
        .all()
    )
    plugins = (
        (await db.execute(select(ProjectPlugin).where(ProjectPlugin.project_id == project.id)))
        .scalars()
        .all()
    )
    models = (
        (
            await db.execute(
                select(ProjectModel)
                .where(ProjectModel.project_id == project.id)
                .order_by(ProjectModel.display_order)
            )
        )
        .scalars()
        .all()
    )
    quota = await snapshot(db, project)
    return {
        "id": str(project.id),
        "key": project.key,
        "name": project.name,
        "description": project.description,
        "status": project.status,
        "token_quota_monthly": project.token_quota_monthly,
        "quota_timezone": project.quota_timezone,
        # False means the stored zone cannot be loaded (a row written before
        # validation); quota math for it runs in UTC until it is repaired.
        "quota_timezone_valid": timezone_is_valid(project.quota_timezone),
        "queue_timeout_seconds": project.queue_timeout_seconds,
        "workspace_template": project.workspace_template,
        "workspace_branch": project.workspace_branch,
        "approval_policy": project.approval_policy,
        "tool_policy": project.tool_policy,
        "redaction_patterns": project.redaction_patterns,
        "archive_system_prompts": project.archive_system_prompts,
        "quota": {
            "period_start": quota.period_start.isoformat(),
            "token_limit": quota.token_limit,
            "token_used": quota.token_used,
            "reset_at": quota.reset_at.isoformat(),
        },
        "groups": [{"group_id": str(row.group_id), "weight": row.weight} for row in groups],
        "skills": [
            {
                "skill_id": str(row.skill_id),
                "enabled": row.enabled,
                "pinned_version": row.pinned_version,
            }
            for row in skills
        ],
        "plugins": [
            {"plugin_id": str(row.plugin_id), "enabled": row.enabled, "config": row.config}
            for row in plugins
        ],
        "models": [
            {
                "model_route_id": str(row.model_route_id),
                "enabled": row.enabled,
                "display_order": row.display_order,
            }
            for row in models
        ],
    }


async def _require_project(db: AsyncSession, project_id: uuid.UUID) -> Project:
    project = await db.get(Project, project_id)
    if project is None:
        raise ApiError(404, "project_not_found")
    return project


def _require_unique(ids: list[uuid.UUID], code: str) -> None:
    if len(set(ids)) != len(ids):
        raise ApiError(400, code)


# The per-list PUTs and the atomic grants endpoint share these validators so a
# rule (duplicate/unknown id, weight bounds via the models, enable gates) is
# stated once. They only read; nothing is written until the caller replaces an
# edge table, which is what makes "validate everything, then mutate" possible.


async def _validate_group_edges(db: AsyncSession, edges: list[GroupEdge]) -> None:
    ids = [edge.group_id for edge in edges]
    _require_unique(ids, "duplicate_group")
    if ids:
        found = set((await db.execute(select(Group.id).where(Group.id.in_(ids)))).scalars().all())
        if found != set(ids):
            raise ApiError(400, "unknown_group")


async def _validate_skill_edges(
    db: AsyncSession, project: Project, edges: list[SkillEdge]
) -> dict[uuid.UUID, Skill]:
    ids = [edge.skill_id for edge in edges]
    _require_unique(ids, "duplicate_skill")
    skill_rows: dict[uuid.UUID, Skill] = {}
    if ids:
        rows = (await db.execute(select(Skill).where(Skill.id.in_(ids)))).scalars().all()
        skill_rows = {row.id: row for row in rows}
        if set(skill_rows) != set(ids):
            raise ApiError(400, "unknown_skill")
    await _gate_skill_enable(db, project, edges, skill_rows)
    return skill_rows


async def _validate_plugin_edges(
    db: AsyncSession, project: Project, edges: list[PluginEdge]
) -> dict[uuid.UUID, Plugin]:
    ids = [edge.plugin_id for edge in edges]
    _require_unique(ids, "duplicate_plugin")
    plugin_rows: dict[uuid.UUID, Plugin] = {}
    if ids:
        # Lock the catalog rows so a concurrent DELETE cannot commit between
        # this validation and the grant insert (Postgres; SQLite ignores the
        # clause, where the FK backstop on flush covers it). The id order gives
        # concurrent grants a deterministic lock order.
        rows = (
            (
                await db.execute(
                    select(Plugin).where(Plugin.id.in_(ids)).order_by(Plugin.id).with_for_update()
                )
            )
            .scalars()
            .all()
        )
        plugin_rows = {row.id: row for row in rows}
        if set(plugin_rows) != set(ids):
            raise ApiError(400, "unknown_plugin")
    await _gate_plugin_enable(db, project, edges, plugin_rows)
    return plugin_rows


async def _validate_model_edges(db: AsyncSession, edges: list[ModelEdge]) -> None:
    ids = [edge.model_route_id for edge in edges]
    _require_unique(ids, "duplicate_model")
    if ids:
        found = set(
            (await db.execute(select(ModelRoute.id).where(ModelRoute.id.in_(ids)))).scalars().all()
        )
        if found != set(ids):
            raise ApiError(400, "unknown_model")


@router.get("")
async def list_projects(db: DbSession, _admin: AdminUser) -> dict[str, object]:
    rows = (await db.execute(select(Project).order_by(Project.key))).scalars().all()
    return {"items": [await _detail(db, row) for row in rows]}


@router.post("", status_code=201)
async def create_project(
    payload: ProjectCreate,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    if await db.scalar(select(Project.id).where(Project.key == payload.key)) is not None:
        raise ApiError(409, "project_key_exists")
    project = Project(**payload.model_dump())
    db.add(project)
    await db.flush()
    # Create the current period with the project so that listing projects
    # never writes. Later months are still created on the first charge.
    await ensure_period(db, project)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.create",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={"key": project.key, "name": project.name},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return await _detail(db, project)


@router.get("/{project_id}")
async def get_project(project_id: uuid.UUID, db: DbSession, _admin: AdminUser) -> dict[str, object]:
    project = await _require_project(db, project_id)
    return await _detail(db, project)


@router.patch("/{project_id}")
async def patch_project(
    project_id: uuid.UUID,
    payload: ProjectPatch,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    project = await _require_project(db, project_id)
    changes = payload.model_dump(exclude_unset=True)
    if "status" in changes and changes["status"] not in PROJECT_STATUSES:
        raise ApiError(400, "invalid_status")
    if any(changes.get(field) is None for field in NOT_NULLABLE_PATCH_FIELDS & changes.keys()):
        raise ApiError(400, "invalid_field")

    audited: dict[str, object] = {}
    for field, value in changes.items():
        audited[field] = {"before": getattr(project, field), "after": value}
        setattr(project, field, value)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.update",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={"changes": audited},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return await _detail(db, project)


@router.post("/{project_id}/archive", status_code=204)
async def archive_project(
    project_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    project = await _require_project(db, project_id)
    before = project.status
    project.status = "archived"
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.archive",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={"status": {"before": before, "after": "archived"}},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()


@router.put("/{project_id}/groups")
async def replace_groups(
    project_id: uuid.UUID,
    payload: GroupsReplace,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    project = await _require_project(db, project_id)
    await _validate_group_edges(db, payload.groups)
    before = (
        (
            await db.execute(
                select(ProjectGroup.group_id).where(ProjectGroup.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    await db.execute(delete(ProjectGroup).where(ProjectGroup.project_id == project.id))
    for edge in payload.groups:
        db.add(ProjectGroup(project_id=project.id, group_id=edge.group_id, weight=edge.weight))
    await db.flush()
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.groups_replaced",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={
            "before": [str(item) for item in before],
            "after": [edge.model_dump(mode="json") for edge in payload.groups],
        },
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return await _detail(db, project)


async def _gate_skill_enable(
    db: AsyncSession,
    project: Project,
    edges: list[SkillEdge],
    skill_rows: dict[uuid.UUID, Skill],
) -> None:
    """Catalog A5 enable gating: deps readiness + effective-set pin conflicts.

    Both gates are scoped to *enable* operations. Only newly enabled skills are
    gated on ``deps_state``; a skill already enabled that later drops back to
    ``pending`` (an admin retry) is simply excluded from the effective set at
    start, not un-enabled. The conflict check runs only when the request newly
    enables at least one skill (spec §4.3 ties the 409 to "project skill
    enable"): a pure disable or no-op PUT is not an enable and must not be
    blocked by a pre-existing conflict — disabling a conflicting skill is how
    an admin clears one. When an enable does happen, the whole prospective
    effective set (manual + enabled active skills with ready/none deps) is
    checked and a conflicting ENABLE payload is rejected.

    This is a best-effort gate, not a serialization point: concurrent enable
    PUTs can still commit a union neither payload requested (READ COMMITTED),
    and ``replace_runtime`` does not conflict-check manual edits. The start-time
    gate is the runtime safety net that blocks any effective conflict, manual
    internal included.
    """
    current_enabled = set(
        (
            await db.execute(
                select(ProjectSkill.skill_id).where(
                    ProjectSkill.project_id == project.id,
                    ProjectSkill.enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    newly_enabled = [
        edge for edge in edges if edge.enabled and edge.skill_id not in current_enabled
    ]
    for edge in newly_enabled:
        skill = skill_rows[edge.skill_id]
        # Spec §3.2 is literal: a skill is enableable only when deps_state ∈
        # {none, ready}, regardless of its status — an inactive skill is gated
        # on deps readiness too (kept as-is by review decision Q8).
        if skill.deps_state not in ENABLEABLE_DEPS_STATES:
            raise ApiError(
                409, "skill_deps_not_ready", f"skill {skill.name} dependencies are not ready"
            )
    if not newly_enabled:
        # A pure disable / no-op is not an enable: never block it on a
        # pre-existing conflict (removing a source is how a conflict clears).
        return
    enabled_skills = [skill_rows[edge.skill_id] for edge in edges if edge.enabled]
    sources = requirements_sources(project.python_requirements, enabled_skills)
    conflicts = find_pin_conflicts(sources)
    if conflicts:
        raise ApiError(409, "requirements_conflict", format_pin_conflicts(conflicts))


async def _gate_plugin_enable(
    db: AsyncSession,
    project: Project,
    edges: list[PluginEdge],
    plugin_rows: dict[uuid.UUID, Plugin],
) -> None:
    """Only a ``ready`` plugin may be newly enabled (catalog §5.1/§6.2).

    New grants are stricter than rendering: ``plugin_is_usable`` lets an
    EXISTING grant keep serving the previous ready bundle mid-upgrade (§5.5),
    but a NEW enable requires ``ready``, and a staged upgrade must be cancelled
    first (the 409 says so).

    Scoped to NEW enables, mirroring the skill-deps gate: a plugin that is
    already enabled and later drops to ``pending``/``error`` (a retry, or an
    upgrade staging the next version) is not un-enabled by re-sending the
    unchanged link, and disabling is always allowed. An already-enabled link
    re-sent unchanged therefore never starts failing. A NEW enable also
    refuses a ``disabled`` catalog row, whose grant would render nothing.
    """
    current_enabled = set(
        (
            await db.execute(
                select(ProjectPlugin.plugin_id).where(
                    ProjectPlugin.project_id == project.id,
                    ProjectPlugin.enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    for edge in edges:
        if not edge.enabled or edge.plugin_id in current_enabled:
            continue
        plugin = plugin_rows[edge.plugin_id]
        if plugin.status != "active":
            # A disabled plugin renders nothing (``plugin_is_usable``), so a
            # grant would be silently dead. Surface it as a conflict instead.
            raise ApiError(
                409,
                "plugin_disabled",
                f"plugin {plugin.package_name} is disabled; "
                "enable it in the plugin catalog first",
            )
        # New grants require ready (§5.1/§6.2), even though an EXISTING grant
        # keeps serving the old bundle mid-upgrade (§5.5, plugin_is_usable).
        if plugin.acquisition_state != "ready":
            message = (
                f"plugin {plugin.package_name} is not ready "
                f"(state: {plugin.acquisition_state}, version: {plugin.version})"
            )
            if plugin.pending_version is not None:
                message += (
                    f"; a staged upgrade to {plugin.pending_version} is in progress. "
                    'Cancel it with PATCH {"cancel_upgrade": true} to make the '
                    "plugin grantable again"
                )
            raise ApiError(409, "plugin_not_ready", message)


async def _replace_plugin_edges(
    db: AsyncSession, project: Project, edges: list[PluginEdge]
) -> None:
    """Replace the project's plugin grants; map a concurrent race to a 409.

    ``replace_plugins`` locks the plugin rows first, but that lock serializes
    with DELETE only on Postgres; the constraints are still the final
    authority. The insert can raise ``IntegrityError`` for a vanished row (FK
    violation) OR two simultaneous PUTs racing on the composite primary key,
    so the response is deliberately neutral: a retryable conflict, never a
    500. SQLite enforces the same FK (``PRAGMA foreign_keys=ON``), so the
    FK half of the backstop is testable there.
    """
    await db.execute(delete(ProjectPlugin).where(ProjectPlugin.project_id == project.id))
    for edge in edges:
        db.add(
            ProjectPlugin(
                project_id=project.id,
                plugin_id=edge.plugin_id,
                enabled=edge.enabled,
                config=edge.config,
            )
        )
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ApiError(
            409,
            "plugin_grant_conflict",
            "plugin grants changed concurrently; reload and retry",
        ) from exc


@router.put("/{project_id}/skills")
async def replace_skills(
    project_id: uuid.UUID,
    payload: SkillsReplace,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    project = await _require_project(db, project_id)
    # Reject a not-ready enable or a pin conflict BEFORE any edge is replaced,
    # so a rejected request leaves the project's grants untouched.
    await _validate_skill_edges(db, project, payload.skills)
    before = (
        (
            await db.execute(
                select(ProjectSkill.skill_id).where(ProjectSkill.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    await db.execute(delete(ProjectSkill).where(ProjectSkill.project_id == project.id))
    for edge in payload.skills:
        db.add(
            ProjectSkill(
                project_id=project.id,
                skill_id=edge.skill_id,
                enabled=edge.enabled,
                pinned_version=edge.pinned_version,
            )
        )
    await db.flush()
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.skills_replaced",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={
            "before": [str(item) for item in before],
            "after": [edge.model_dump(mode="json") for edge in payload.skills],
        },
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return await _detail(db, project)


@router.put("/{project_id}/plugins")
async def replace_plugins(
    project_id: uuid.UUID,
    payload: PluginsReplace,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    project = await _require_project(db, project_id)
    # Reject a not-ready ENABLE before any edge is replaced, so a rejected
    # request leaves the project's grants untouched.
    await _validate_plugin_edges(db, project, payload.plugins)
    before = (
        (
            await db.execute(
                select(ProjectPlugin.plugin_id).where(ProjectPlugin.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    await _replace_plugin_edges(db, project, payload.plugins)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.plugins_replaced",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={
            "before": [str(item) for item in before],
            "after": [edge.model_dump(mode="json") for edge in payload.plugins],
        },
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return await _detail(db, project)


@router.put("/{project_id}/models")
async def replace_models(
    project_id: uuid.UUID,
    payload: ModelsReplace,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    project = await _require_project(db, project_id)
    await _validate_model_edges(db, payload.models)
    before = (
        (
            await db.execute(
                select(ProjectModel.model_route_id).where(ProjectModel.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    await db.execute(delete(ProjectModel).where(ProjectModel.project_id == project.id))
    for edge in payload.models:
        db.add(
            ProjectModel(
                project_id=project.id,
                model_route_id=edge.model_route_id,
                enabled=edge.enabled,
                display_order=edge.display_order,
            )
        )
    await db.flush()
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.models_replaced",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={
            "before": [str(item) for item in before],
            "after": [edge.model_dump(mode="json") for edge in payload.models],
        },
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return await _detail(db, project)


@router.put("/{project_id}/grants")
async def replace_grants(
    project_id: uuid.UUID,
    payload: GrantsReplace,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    """Replace all four grant lists in one transaction.

    The save is validate-then-write: every id set and enable gate is checked
    before the first edge is deleted, and the four edge tables are then
    replaced inside a single flush/commit. A rejection (409/400) or a raced
    catalog delete therefore leaves every list exactly as it was, unlike the
    sequential per-list PUTs the admin UI used before. Those PUTs remain for
    other callers.
    """
    project = await _require_project(db, project_id)
    if project.status != "active":
        raise ApiError(409, "project_archived", "project is archived")
    # Read-only validation, in list order; nothing is written until all pass.
    await _validate_group_edges(db, payload.groups)
    await _validate_skill_edges(db, project, payload.skills)
    await _validate_plugin_edges(db, project, payload.plugins)
    await _validate_model_edges(db, payload.models)

    groups_before = (
        (
            await db.execute(
                select(ProjectGroup.group_id).where(ProjectGroup.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    skills_before = (
        (
            await db.execute(
                select(ProjectSkill.skill_id).where(ProjectSkill.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    plugins_before = (
        (
            await db.execute(
                select(ProjectPlugin.plugin_id).where(ProjectPlugin.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    models_before = (
        (
            await db.execute(
                select(ProjectModel.model_route_id).where(ProjectModel.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )

    # All deletes precede all inserts so no pending insert can trigger an
    # implicit autoflush mid-replacement. One explicit flush is the atomic
    # point: if any edge hits a raced FK or PK, roll the whole set back.
    await db.execute(delete(ProjectGroup).where(ProjectGroup.project_id == project.id))
    await db.execute(delete(ProjectSkill).where(ProjectSkill.project_id == project.id))
    await db.execute(delete(ProjectPlugin).where(ProjectPlugin.project_id == project.id))
    await db.execute(delete(ProjectModel).where(ProjectModel.project_id == project.id))
    for group_edge in payload.groups:
        db.add(
            ProjectGroup(
                project_id=project.id,
                group_id=group_edge.group_id,
                weight=group_edge.weight,
            )
        )
    for skill_edge in payload.skills:
        db.add(
            ProjectSkill(
                project_id=project.id,
                skill_id=skill_edge.skill_id,
                enabled=skill_edge.enabled,
                pinned_version=skill_edge.pinned_version,
            )
        )
    for plugin_edge in payload.plugins:
        db.add(
            ProjectPlugin(
                project_id=project.id,
                plugin_id=plugin_edge.plugin_id,
                enabled=plugin_edge.enabled,
                config=plugin_edge.config,
            )
        )
    for model_edge in payload.models:
        db.add(
            ProjectModel(
                project_id=project.id,
                model_route_id=model_edge.model_route_id,
                enabled=model_edge.enabled,
                display_order=model_edge.display_order,
            )
        )
    try:
        await db.flush()
    except IntegrityError as exc:
        # Same retryable conflict the plugins PUT maps a raced delete to; the
        # rollback also discards every other list, so none is partially applied.
        await db.rollback()
        raise ApiError(
            409,
            "plugin_grant_conflict",
            "project grants changed concurrently; reload and retry",
        ) from exc

    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.grants_replaced",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={
            "groups": {
                "before": [str(item) for item in groups_before],
                "after": [edge.model_dump(mode="json") for edge in payload.groups],
            },
            "skills": {
                "before": [str(item) for item in skills_before],
                "after": [edge.model_dump(mode="json") for edge in payload.skills],
            },
            "plugins": {
                "before": [str(item) for item in plugins_before],
                "after": [edge.model_dump(mode="json") for edge in payload.plugins],
            },
            "models": {
                "before": [str(item) for item in models_before],
                "after": [edge.model_dump(mode="json") for edge in payload.models],
            },
        },
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return await _detail(db, project)


@router.patch("/{project_id}/quota")
async def patch_quota(
    project_id: uuid.UUID,
    payload: QuotaPatch,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    if "token_quota_monthly" not in payload.model_fields_set:
        raise ApiError(400, "quota_value_required")
    project = await _require_project(db, project_id)
    before = project.token_quota_monthly
    await set_limit(db, project, payload.token_quota_monthly)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.quota_changed",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={"token_quota_monthly": {"before": before, "after": payload.token_quota_monthly}},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return await _detail(db, project)


@router.delete("/{project_id}", status_code=204)
async def delete_project(
    project_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    """Delete a project and everything it owns (user decision 2026-11-26).

    Stops its instances, then removes conversations, usage, leases, keys and
    service users; grants and quota periods cascade. Irreversible.
    """
    project = await _require_project(db, project_id)
    counts = await purge_project(db, project, runtime=getattr(request.app.state, "docker", None))
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.delete",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project_id),
        detail={"key": project.key, **counts.as_detail()},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
