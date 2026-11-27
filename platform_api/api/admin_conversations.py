"""Admin conversation list and timeline with mandatory view auditing (§11.1–§11.3).

Reading someone else's conversation is an audited act, not a normal read. The
timeline endpoint therefore refuses to answer without a reason, and it writes
both a ``conversation_views`` row (who looked, when, why, from where) and an
audit event *before* returning any content. If the write fails, the request
fails: a view that cannot be recorded must not happen.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import select
from starlette.background import BackgroundTask

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_core.errors import ApiError
from platform_core.models import Conversation, ConversationEvent, ConversationView, Project, User

router = APIRouter(prefix="/api/admin/conversations", tags=["admin-conversations"])

#: Longest reason accepted; the column is Text, but an unbounded free-text
#: field in an audit trail invites junk.
MAX_REASON = 500


def _summary(
    conversation: Conversation, project: Project | None, owner: User | None
) -> dict[str, Any]:
    return {
        "id": str(conversation.id),
        "project": {
            "id": str(conversation.project_id),
            "key": project.key if project is not None else "",
        },
        "user": {
            "id": str(conversation.user_id),
            "username": owner.username if owner is not None else "",
        },
        "title": conversation.title,
        "started_at": conversation.started_at.isoformat(),
        "last_event_at": conversation.last_event_at.isoformat(),
        "message_count": conversation.message_count,
        "token_total": conversation.token_total,
    }


@router.get("")
async def list_conversations(
    db: DbSession,
    admin: AdminUser,
    project_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """List conversations newest-first; summaries only, no content."""
    del admin
    query = select(Conversation).order_by(Conversation.last_event_at.desc(), Conversation.id.desc())
    if project_id is not None:
        query = query.where(Conversation.project_id == project_id)
    if user_id is not None:
        query = query.where(Conversation.user_id == user_id)
    rows = (await db.execute(query.limit(limit).offset(offset))).scalars().all()

    projects = (
        {
            row.id: row
            for row in (
                await db.execute(
                    select(Project).where(Project.id.in_({r.project_id for r in rows}))
                )
            ).scalars()
        }
        if rows
        else {}
    )
    owners = (
        {
            row.id: row
            for row in (
                await db.execute(select(User).where(User.id.in_({r.user_id for r in rows})))
            ).scalars()
        }
        if rows
        else {}
    )

    return {
        "items": [
            _summary(row, projects.get(row.project_id), owners.get(row.user_id)) for row in rows
        ]
    }


@router.get("/{conversation_id}")
async def get_conversation(
    conversation_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
    reason: str = Query(default=""),
) -> dict[str, Any]:
    """Return the full timeline, recording who looked and why."""
    reason = reason.strip()
    if not reason:
        raise ApiError(400, "reason_required", "a reason is required to view a conversation")
    if len(reason) > MAX_REASON:
        raise ApiError(400, "reason_too_long")

    conversation = await db.get(Conversation, conversation_id)
    if conversation is None:
        raise ApiError(404, "conversation_not_found")

    ip, user_agent = request_meta(request)
    db.add(
        ConversationView(
            admin_id=admin.id,
            conversation_id=conversation.id,
            reason=reason,
            ip=ip,
        )
    )
    await record(
        db,
        action="conversation.view",
        actor_id=admin.id,
        target_type="conversation",
        target_id=str(conversation.id),
        detail={"reason": reason},
        ip=ip,
        user_agent=user_agent,
    )
    # Committed before the timeline is read: an unrecorded view is not allowed
    # to happen, and reading after the commit keeps the write and the read
    # from ever being in doubt together.
    await db.commit()

    events = (
        (
            await db.execute(
                select(ConversationEvent)
                .where(ConversationEvent.conversation_id == conversation.id)
                .order_by(ConversationEvent.seq)
            )
        )
        .scalars()
        .all()
    )
    project = await db.get(Project, conversation.project_id)
    owner = await db.get(User, conversation.user_id)
    timeline: list[dict[str, Any]] = [
        {
            "seq": event.seq,
            "type": event.event_type,
            "role": event.role,
            "content": event.content,
            "tool_name": event.tool_name,
            "ts": event.event_ts.isoformat() if event.event_ts is not None else None,
        }
        for event in events
    ]
    return {
        **_summary(conversation, project, owner),
        "timeline": timeline,
        "view_recorded": True,
    }


@router.get("/{conversation_id}/archive")
async def download_archive(
    conversation_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> FileResponse:
    """Zip the conversation's cold archive after auditing the download.

    The path comes from the database, which the worker wrote — but a path in a
    row is not a trust boundary, so it is resolved and checked against the
    archive root before anything is read. A symlinked or edited row that points
    somewhere else is a 404, not a file read.
    """

    conversation = await db.get(Conversation, conversation_id)
    if conversation is None or not conversation.raw_archive_path:
        raise ApiError(404, "archive_not_found")
    archive_root = (Path(request.app.state.config.data_root) / "archive").resolve()
    source = await asyncio.to_thread(_inside_archive, conversation.raw_archive_path, archive_root)
    if source is None:
        raise ApiError(404, "archive_not_found")

    ip, user_agent = request_meta(request)
    await record(
        db,
        action="conversation.archive_download",
        actor_id=admin.id,
        target_type="conversation",
        target_id=str(conversation.id),
        detail={"path": str(source)},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()

    # Built in a temp file rather than streamed: an archive is small (JSONL
    # transcripts) and a complete file lets the response advertise a length.
    zipped = await asyncio.to_thread(_zip_directory, source)
    return FileResponse(
        zipped,
        media_type="application/zip",
        filename=f"{conversation.id}.zip",
        background=BackgroundTask(os.unlink, zipped),
    )


def _inside_archive(raw_path: str, archive_root: Path) -> Path | None:
    """Resolve ``raw_path`` and keep it only if it is a directory inside the archive.

    A database value is not a trust boundary: a row edited or written by
    another code path must not turn this route into an arbitrary file read.
    """

    source = Path(raw_path).resolve()
    if not source.is_relative_to(archive_root) or not source.is_dir():
        return None
    return source


def _zip_directory(source: Path) -> str:
    handle = tempfile.NamedTemporaryFile(prefix="dshp-archive-", suffix=".zip", delete=False)
    handle.close()
    with zipfile.ZipFile(handle.name, "w", zipfile.ZIP_DEFLATED) as bundle:
        for file in sorted(source.rglob("*")):
            if file.is_file() and not file.is_symlink():
                bundle.write(file, file.relative_to(source).as_posix())
    return handle.name
