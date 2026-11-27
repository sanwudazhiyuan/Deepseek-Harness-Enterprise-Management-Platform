"""Admin progress/retry API for skill dependency resolution (catalog §6.1).

Kept separate from ``admin_catalog`` (which owns upload/list/disable) so the
progress contract has one small home. The error field is derived from the
deps log — see ``skill_deps`` for why there is no dedicated column.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_api.services.skill_deps import (
    append_log,
    deps_error,
    deps_percent,
    deps_wheel_count,
    spawn_skill_deps,
)
from platform_core.errors import ApiError
from platform_core.models import Skill

router = APIRouter(prefix="/api/admin/skills", tags=["admin-catalog"])


@router.get("/{skill_id}/deps")
async def skill_deps_progress(
    skill_id: uuid.UUID,
    db: DbSession,
    _admin: AdminUser,
) -> dict[str, object]:
    skill = await db.get(Skill, skill_id)
    if skill is None:
        raise ApiError(404, "skill_not_found")
    return {
        "state": skill.deps_state,
        "stage": skill.deps_stage,
        "percent": deps_percent(skill.deps_state, skill.deps_stage),
        "log": skill.deps_log.splitlines(),
        "error": deps_error(skill.deps_state, skill.deps_log),
        # Additive (catalog §6.2): the ready summary's wheel count, so the UI
        # can show "pins + wheel count" without parsing the log client-side.
        "wheel_count": deps_wheel_count(skill.deps_state, skill.deps_log),
        # Additive: the stored pins from the same row read, so the ready view
        # never flashes empty while a separate catalog refetch is in flight.
        "requirements": skill.requirements,
    }


@router.post("/{skill_id}/deps/retry", status_code=202)
async def retry_skill_deps(
    skill_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    skill = await db.get(Skill, skill_id)
    if skill is None:
        raise ApiError(404, "skill_not_found")
    if skill.deps_state == "pending":
        raise ApiError(409, "deps_pending")
    if skill.deps_state == "none":
        raise ApiError(400, "deps_none", "skill has no requirements to resolve")
    # Retry is allowed from error (fix the cause, re-run) and from ready
    # (re-fetch against the current index). A manual retry is an explicit
    # admin action, so it resets the sweep's attempt budget.
    before = skill.deps_state
    skill.deps_state = "pending"
    skill.deps_stage = ""
    skill.deps_attempts = 0
    skill.deps_started_at = None
    skill.deps_log = append_log(skill.deps_log, ["retry requested by admin"], stage="resolve")
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="skill.deps_retry",
        actor_id=admin.id,
        target_type="skill",
        target_id=str(skill.id),
        detail={"state": {"before": before, "after": "pending"}},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    spawn_skill_deps(
        request.app.state.tasks,
        request.app.state.sessionmaker,
        request.app.state.config,
        skill.id,
    )
    return {"state": "pending"}
