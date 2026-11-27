"""Audited archive download (spec §11.2).

The download is a copy of a user's transcripts leaving the platform, so it is
audited like a view. The path stored on the conversation is treated as data,
not as a capability: anything that resolves outside the archive root is a 404.
"""

from __future__ import annotations

import io
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.models import AuditEvent, Conversation, Group, Instance, Project, User


@pytest_asyncio.fixture
async def conversation(
    session_factory: async_sessionmaker[AsyncSession], admin_user: User, test_config: Any
) -> tuple[Conversation, Path]:
    async with session_factory() as db:
        user = User(username="owner-archive", password_hash="x")
        project = Project(key="p-archive-dl", name="P")
        group = Group(name="g-archive-dl")
        db.add_all([user, project, group])
        await db.flush()
        instance = Instance(
            public_id=uuid.uuid4(),
            user_id=user.id,
            project_id=project.id,
            group_id=group.id,
            state="running",
        )
        db.add(instance)
        await db.flush()
        row = Conversation(
            project_id=project.id,
            user_id=user.id,
            instance_id=instance.id,
            dsh_session_id="s1",
            title="archived",
        )
        db.add(row)
        await db.flush()
        archive_dir = (
            Path(test_config.data_root) / "archive" / str(project.id) / str(user.id) / "s1"
        )
        archive_dir.mkdir(parents=True)
        (archive_dir / "s1.jsonl").write_text("{}\n", encoding="utf-8")
        row.raw_archive_path = str(archive_dir)
        await db.commit()
        return row, archive_dir


@pytest_asyncio.fixture
async def logged_in(client: Any, admin_user: User) -> Any:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "AdminPassword123!"}
    )
    assert response.status_code in (200, 204)
    return client


async def test_archive_download_is_audited(
    logged_in: Any,
    conversation: tuple[Conversation, Path],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    row, _ = conversation

    response = await logged_in.get(f"/api/admin/conversations/{row.id}/archive")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as bundle:
        assert bundle.namelist() == ["s1.jsonl"]
    async with session_factory() as db:
        audits = (
            (
                await db.execute(
                    select(AuditEvent).where(AuditEvent.action == "conversation.archive_download")
                )
            )
            .scalars()
            .all()
        )
    assert len(audits) == 1
    assert audits[0].target_id == str(row.id)


async def test_a_conversation_without_an_archive_is_a_404(
    logged_in: Any, conversation: tuple[Conversation, Path], session_factory: Any
) -> None:
    row, _ = conversation
    async with session_factory() as db:
        fresh = await db.get(Conversation, row.id)
        assert fresh is not None
        fresh.raw_archive_path = None
        await db.commit()

    response = await logged_in.get(f"/api/admin/conversations/{row.id}/archive")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "archive_not_found"


async def test_a_path_outside_the_archive_root_is_refused(
    logged_in: Any,
    conversation: tuple[Conversation, Path],
    session_factory: Any,
    tmp_path: Path,
) -> None:
    row, _ = conversation
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope", encoding="utf-8")
    async with session_factory() as db:
        fresh = await db.get(Conversation, row.id)
        assert fresh is not None
        fresh.raw_archive_path = str(outside)
        await db.commit()

    response = await logged_in.get(f"/api/admin/conversations/{row.id}/archive")

    assert response.status_code == 404


async def test_archive_download_requires_admin(client: Any, conversation: Any) -> None:
    row, _ = conversation
    response = await client.get(f"/api/admin/conversations/{row.id}/archive")
    assert response.status_code == 401
