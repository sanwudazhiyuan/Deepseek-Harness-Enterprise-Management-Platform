from __future__ import annotations

import uuid

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_api.services.purge import purge_group
from platform_core.errors import ApiError
from platform_core.models import Group, Project, ProjectGroup, User, UserGroup

router = APIRouter(prefix="/api/admin/groups", tags=["admin-groups"])


class GroupCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = ""
    max_active_turns: int | None = Field(default=None, ge=1, le=50)


class GroupPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = None
    max_active_turns: int | None = Field(default=None, ge=1, le=50)


class MembersReplace(BaseModel):
    user_ids: list[uuid.UUID]


async def _member_ids(db: AsyncSession, group_id: uuid.UUID) -> list[str]:
    rows = (
        (await db.execute(select(UserGroup.user_id).where(UserGroup.group_id == group_id)))
        .scalars()
        .all()
    )
    return [str(row) for row in rows]


def _view(group: Group, member_ids: list[str]) -> dict[str, object]:
    return {
        "id": str(group.id),
        "name": group.name,
        "description": group.description,
        "max_active_turns": group.max_active_turns,
        "member_ids": member_ids,
    }


async def _name_taken(db: AsyncSession, name: str, *, except_id: uuid.UUID | None = None) -> bool:
    query = select(Group.id).where(Group.name == name)
    if except_id is not None:
        query = query.where(Group.id != except_id)
    return await db.scalar(query) is not None


@router.get("")
async def list_groups(db: DbSession, _admin: AdminUser) -> dict[str, object]:
    groups = (await db.execute(select(Group).order_by(Group.name))).scalars().all()
    return {"items": [_view(group, await _member_ids(db, group.id)) for group in groups]}


@router.post("", status_code=201)
async def create_group(
    payload: GroupCreate,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    if await _name_taken(db, payload.name):
        raise ApiError(409, "group_name_exists")
    group = Group(
        name=payload.name,
        description=payload.description,
        max_active_turns=payload.max_active_turns,
    )
    db.add(group)
    await db.flush()
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="group.create",
        actor_id=admin.id,
        target_type="group",
        target_id=str(group.id),
        detail={"name": group.name},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return _view(group, [])


@router.patch("/{group_id}")
async def patch_group(
    group_id: uuid.UUID,
    payload: GroupPatch,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    group = await db.get(Group, group_id)
    if group is None:
        raise ApiError(404, "group_not_found")

    changes: dict[str, object] = {}
    if payload.name is not None and payload.name != group.name:
        if await _name_taken(db, payload.name, except_id=group.id):
            raise ApiError(409, "group_name_exists")
        group.name = payload.name
        changes["name"] = payload.name
    if payload.description is not None:
        group.description = payload.description
        changes["description"] = payload.description
    # ``None`` clears the override; an absent key leaves it untouched.
    if "max_active_turns" in payload.model_fields_set:
        group.max_active_turns = payload.max_active_turns
        changes["max_active_turns"] = payload.max_active_turns

    ip, user_agent = request_meta(request)
    await record(
        db,
        action="group.update",
        actor_id=admin.id,
        target_type="group",
        target_id=str(group.id),
        detail={"changes": changes},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return _view(group, await _member_ids(db, group.id))


@router.delete("/{group_id}", status_code=204)
async def delete_group(
    group_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    """Delete a group and everything it owns.

    Gate (user decision 2026-11-26): a group referenced by a project is
    refused; remove it from the project first.
    """
    group = await db.get(Group, group_id)
    if group is None:
        raise ApiError(404, "group_not_found")
    projects = (
        await db.execute(
            select(Project.key)
            .join(ProjectGroup, ProjectGroup.project_id == Project.id)
            .where(ProjectGroup.group_id == group.id)
        )
    ).scalars().all()
    if projects:
        raise ApiError(
            409, "group_in_use", f"group is granted to project(s): {', '.join(sorted(projects))}"
        )
    counts = await purge_group(db, group, runtime=getattr(request.app.state, "docker", None))
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="group.delete",
        actor_id=admin.id,
        target_type="group",
        target_id=str(group_id),
        detail={"name": group.name, **counts.as_detail()},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()


@router.put("/{group_id}/members")
async def replace_members(
    group_id: uuid.UUID,
    payload: MembersReplace,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    group = await db.get(Group, group_id)
    if group is None:
        raise ApiError(404, "group_not_found")

    unique_ids = list(dict.fromkeys(payload.user_ids))
    existing = (
        (await db.execute(select(User.id).where(User.id.in_(unique_ids)))).scalars().all()
        if unique_ids
        else []
    )
    if len(existing) != len(unique_ids):
        raise ApiError(400, "unknown_user")

    await db.execute(delete(UserGroup).where(UserGroup.group_id == group_id))
    for user_id in unique_ids:
        db.add(UserGroup(user_id=user_id, group_id=group_id))

    ip, user_agent = request_meta(request)
    await record(
        db,
        action="group.members_replaced",
        actor_id=admin.id,
        target_type="group",
        target_id=str(group_id),
        detail={"user_ids": [str(item) for item in unique_ids]},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return _view(group, [str(item) for item in unique_ids])
