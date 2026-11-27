"""Admin read/replace of a project's manual Python requirements.

Only the project's own pinned requirements are editable here (PUT). The GET
additionally returns a read-only view of the whole dependency picture (catalog
§6.2): the enabled active skills' breakdown (with a contribution flag), the
computed effective union (manual ∪ contributing skill pins, same helpers as
the instance-start path), a wheelhouse-coverage hint naming effective DIRECT
pins without a staged wheel, and any pin conflicts in the same bounded detail
the enable/start gates report.
OS tooling (LibreOffice and friends) comes from the shared runtime image and
is not configurable per project.

Requirements are not secrets, so the audit detail records the full previous and
new text, bounded to keep one audit row reasonable.
"""

from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_api.services.entitlements import requirements_sources
from platform_api.services.python_packages import (
    ENABLEABLE_DEPS_STATES,
    effective_requirements,
    find_pin_conflicts,
    format_pin_conflicts,
    offline_wheel_warnings,
)
from platform_api.services.python_requirements import validate_requirements
from platform_core.errors import ApiError
from platform_core.models import Project, ProjectSkill, Skill

router = APIRouter(prefix="/api/admin/projects", tags=["admin-project-runtime"])

#: Each side of the audit diff is truncated to this many characters.
DIFF_LIMIT = 2000
_TRUNCATED = "...[truncated]"


class RuntimePayload(BaseModel):
    python_requirements: str = Field(max_length=65536)


def _view(project: Project) -> dict[str, object]:
    return {"python_requirements": project.python_requirements}


def _bounded(text: str) -> str:
    return text if len(text) <= DIFF_LIMIT else text[:DIFF_LIMIT] + _TRUNCATED


async def _require_project(db: AsyncSession, project_id: uuid.UUID) -> Project:
    project = await db.get(Project, project_id)
    if project is None:
        raise ApiError(404, "project_not_found")
    return project


@router.get("/{project_id}/runtime")
async def get_runtime(
    project_id: uuid.UUID,
    request: Request,
    db: DbSession,
    _admin: AdminUser,
) -> dict[str, object]:
    project = await _require_project(db, project_id)
    # ONE lightweight snapshot (no deps_log/description columns): the breakdown
    # and the effective union are derived from the same rows through the shared
    # contribution filter, so they cannot disagree under a concurrent deps
    # transition the way two statements could.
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
                .options(load_only(Skill.name, Skill.status, Skill.deps_state, Skill.requirements))
                .order_by(Skill.name)
            )
        )
        .scalars()
        .all()
    )
    sources = requirements_sources(project.python_requirements, skills)
    effective = effective_requirements(
        project.python_requirements,
        [text for label, text in sources.items() if label != "project"],
    )
    # Pure conflict detection (no I/O): the same bounded detail the enable gate
    # and the start gate report, so the drawer can surface it inline.
    conflicts = find_pin_conflicts(sources)
    # Pure directory scan (no subprocess), off the event loop; skipped entirely
    # when there is nothing to install. The start-time coverage check stays
    # authoritative for actually blocking a start.
    coverage_warnings = (
        list(
            await asyncio.to_thread(
                offline_wheel_warnings,
                effective,
                request.app.state.config.wheelhouse_dir,
            )
        )
        if effective
        else []
    )
    return {
        **_view(project),
        "skills": [
            {
                "name": skill.name,
                "deps_state": skill.deps_state,
                "requirements": skill.requirements,
                # Mirrors the contribution filter: a ready->pending/error skill
                # keeps its last-good pins stored but contributes nothing.
                "contributes": skill.deps_state in ENABLEABLE_DEPS_STATES
                and skill.requirements != "",
            }
            for skill in skills
        ],
        "effective_requirements": effective,
        "coverage_warnings": coverage_warnings,
        "conflicts": format_pin_conflicts(conflicts) if conflicts else None,
    }


@router.put("/{project_id}/runtime")
async def replace_runtime(
    project_id: uuid.UUID,
    payload: RuntimePayload,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    project = await _require_project(db, project_id)
    try:
        # Strict mode: the stored text feeds an offline ``pip install``, so
        # only exact ``name==version`` pins are accepted.
        normalised = validate_requirements(payload.python_requirements)
    except ValueError as exc:
        raise ApiError(400, "invalid_requirements", str(exc)) from exc

    before = project.python_requirements
    project.python_requirements = normalised
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="project.runtime.update",
        actor_id=admin.id,
        target_type="project",
        target_id=str(project.id),
        detail={"before": _bounded(before), "after": _bounded(normalised)},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return {"python_requirements": normalised}
