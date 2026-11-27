"""Model allowlist resolution for the model gateway.

A requested model string resolves only to an active :class:`ModelRoute` that
is enabled for the requesting project, matched by route key or upstream model
id. Rejections are generic: the allowlist itself is not disclosed to callers.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.errors import ApiError
from platform_core.models import ModelRoute, ProjectModel


async def resolve_route(
    db: AsyncSession,
    project_id: uuid.UUID,
    requested_model: str,
) -> ModelRoute:
    """Return the enabled route for ``requested_model`` or raise 403.

    An exact ``key`` match always wins over another route's ``upstream_model_id``
    match. ``upstream_model_id`` is not unique, so a shared upstream id resolves
    deterministically to the enabled route with the smallest ``key``.
    """
    enabled_for_project = (
        select(ModelRoute)
        .join(ProjectModel, ProjectModel.model_route_id == ModelRoute.id)
        .where(
            ProjectModel.project_id == project_id,
            ProjectModel.enabled.is_(True),
            ModelRoute.status == "active",
        )
    )
    # Precedence 1: exact key match (``key`` is unique).
    route = await db.scalar(enabled_for_project.where(ModelRoute.key == requested_model))
    if route is None:
        # Precedence 2: upstream id match, ordered by key so the choice among
        # routes sharing an upstream id never depends on row order or plan.
        route = await db.scalar(
            enabled_for_project.where(ModelRoute.upstream_model_id == requested_model)
            .order_by(ModelRoute.key)
            .limit(1)
        )
    if route is None:
        raise ApiError(403, "model_not_allowed", "model is not enabled for this project")
    return route


async def allowed_models(db: AsyncSession, project_id: uuid.UUID) -> list[ModelRoute]:
    """Return the project's enabled active routes, ordered by key.

    These are full ORM rows carrying ``upstream_api_key_encrypted`` and
    ``upstream_base_url``; callers (e.g. a models-list handler) must project
    only safe fields and never serialize a row wholesale.
    """
    result = await db.execute(
        select(ModelRoute)
        .join(ProjectModel, ProjectModel.model_route_id == ModelRoute.id)
        .where(
            ProjectModel.project_id == project_id,
            ProjectModel.enabled.is_(True),
            ModelRoute.status == "active",
        )
        .order_by(ModelRoute.key)
    )
    return list(result.scalars().all())
