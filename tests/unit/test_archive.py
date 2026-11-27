"""Cold archive of session files (spec §11.2)."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Conversation, Group, Instance, Project, User
from worker.archive import archive_all, safe_archive_root


async def _conversation(session: AsyncSession) -> tuple[Conversation, Path, Path]:
    user = User(username="u-archive", password_hash="x")
    project = Project(key="p-archive", name="P")
    group = Group(name="g-archive")
    session.add_all([user, project, group])
    await session.flush()
    instance = Instance(
        public_id=uuid.uuid4(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
        state="running",
    )
    session.add(instance)
    await session.flush()
    conversation = Conversation(
        project_id=project.id,
        user_id=user.id,
        instance_id=instance.id,
        dsh_session_id="s1",
        title="T",
    )
    session.add(conversation)
    await session.commit()
    # Homes are <user>/<project>; the archive is <project>/<user>/<session>.
    home = Path(str(user.id)) / str(project.id)
    archive = Path(str(project.id)) / str(user.id)
    return conversation, home, archive


async def test_archive_copies_files_and_writes_a_manifest(
    async_session: AsyncSession, tmp_path: Path
) -> None:
    conversation, home, archive = await _conversation(async_session)
    sessions = tmp_path / "homes" / home / ".dsh" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "s1.jsonl").write_text('{"seq": 1}\n', encoding="utf-8")

    result = await archive_all(async_session, tmp_path)
    await async_session.commit()

    dest = tmp_path / "archive" / archive / "s1"
    archived = dest / ".dsh" / "sessions" / "s1.jsonl"
    assert archived.read_text(encoding="utf-8") == '{"seq": 1}\n'
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert ".dsh/sessions/s1.jsonl" in manifest["files"]
    assert len(manifest["files"][".dsh/sessions/s1.jsonl"]["sha256"]) == 64
    assert manifest["parser_version"] == 1
    assert result["files"] == 1
    assert result["conversations"] == 1
    assert conversation.raw_archive_path == str(dest)


async def test_a_second_run_copies_nothing_new(async_session: AsyncSession, tmp_path: Path) -> None:
    _, home, archive = await _conversation(async_session)
    sessions = tmp_path / "homes" / home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "s1.jsonl").write_text("{}\n", encoding="utf-8")

    first = await archive_all(async_session, tmp_path)
    second = await archive_all(async_session, tmp_path)

    assert first["files"] == 1
    assert second["files"] == 0


async def test_files_with_the_same_name_in_different_directories_do_not_collide(
    async_session: AsyncSession, tmp_path: Path
) -> None:
    _, home, archive = await _conversation(async_session)
    for sub in ("sessions", "backup"):
        directory = tmp_path / "homes" / home / sub
        directory.mkdir(parents=True)
        (directory / "s1.jsonl").write_text(f'"{sub}"\n', encoding="utf-8")

    await archive_all(async_session, tmp_path)

    dest = tmp_path / "archive" / archive / "s1"
    assert (dest / "sessions" / "s1.jsonl").read_text(encoding="utf-8") == '"sessions"\n'
    assert (dest / "backup" / "s1.jsonl").read_text(encoding="utf-8") == '"backup"\n'


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs a privilege on Windows")
async def test_symlinked_files_are_not_archived(
    async_session: AsyncSession, tmp_path: Path
) -> None:
    _, home, archive = await _conversation(async_session)
    outside = tmp_path / "outside.jsonl"
    outside.write_text("secret\n", encoding="utf-8")
    sessions = tmp_path / "homes" / home / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "link.jsonl").symlink_to(outside)

    result = await archive_all(async_session, tmp_path)

    assert result["files"] == 0


async def test_a_missing_homes_directory_is_not_an_error(
    async_session: AsyncSession, tmp_path: Path
) -> None:
    assert await archive_all(async_session, tmp_path) == {"files": 0, "conversations": 0}


def test_archive_root_is_resolved(tmp_path: Path) -> None:
    assert safe_archive_root(tmp_path) == (tmp_path / "archive").resolve()
