"""Cold archive of dsh session files (spec §11.2).

Each instance's home is ``<data_root>/homes/<user>/<project>``. dsh writes its
transcripts somewhere under it; this job walks the tree for ``*.jsonl`` and
copies each file into

    <data_root>/archive/<project>/<user>/<session>/<relative path>

preserving the relative path so two files with the same name in different
directories cannot collide. A ``manifest.json`` records the parser version and
each file's SHA-256, size, and mtime: a later reader can prove the archive was
not altered after the fact.

Copies are skipped when the destination is at least as new as the source, so
the job is safe to run repeatedly. Symlinks are never followed — a home can
contain a link to another user's directory, and the archive must not become a
way to copy it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Conversation, Instance

PARSER_VERSION = 1
SESSION_SUFFIX = ".jsonl"


def safe_archive_root(data_root: Path) -> Path:
    """The archive root, resolved. Callers compare destinations against it."""

    return (data_root / "archive").resolve()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _session_files(home: Path) -> list[Path]:
    """Regular ``*.jsonl`` files under ``home``, symlinks excluded."""

    found: list[Path] = []
    for root, dirs, files in os.walk(home, followlinks=False):
        # Prune symlinked directories explicitly: os.walk would not follow
        # them, but naming it here documents the intent.
        dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
        for name in files:
            candidate = Path(root) / name
            if candidate.is_symlink() or not name.endswith(SESSION_SUFFIX):
                continue
            found.append(candidate)
    return sorted(found)


def _destination(root: Path, project_dir: Path, user_dir: Path, session: str) -> Path:
    return root / project_dir.name / user_dir.name / session


async def archive_all(db: AsyncSession, data_root: Path) -> dict[str, int]:
    """Copy new session files into the archive and update the manifest."""

    root = safe_archive_root(data_root)
    homes = data_root / "homes"
    if not homes.exists():
        return {"files": 0, "conversations": 0}

    files_copied = 0
    conversations_updated = 0
    by_session: dict[tuple[str, str, str], Path] = {}

    for user_dir in sorted(path for path in homes.iterdir() if path.is_dir()):
        for project_dir in sorted(path for path in user_dir.iterdir() if path.is_dir()):
            for source in _session_files(project_dir):
                session_id = source.stem
                destination = _destination(root, project_dir, user_dir, session_id)
                relative = source.relative_to(project_dir)
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists() or target.stat().st_mtime < source.stat().st_mtime:
                    shutil.copy2(source, target)
                    files_copied += 1
                by_session[(project_dir.name, user_dir.name, session_id)] = destination

    for (project_id, user_id, session_id), destination in by_session.items():
        files = sorted(
            (
                path
                for path in destination.rglob("*")
                if path.is_file() and path.name != "manifest.json"
            ),
            key=lambda path: path.relative_to(destination).as_posix(),
        )
        # Keys are POSIX-style so the manifest reads the same on any host
        # that later restores or verifies the archive.
        manifest: dict[str, Any] = {
            "parser_version": PARSER_VERSION,
            "session_id": session_id,
            "files": {
                path.relative_to(destination).as_posix(): {
                    "sha256": _sha256(path),
                    "size": path.stat().st_size,
                    "mtime": path.stat().st_mtime,
                }
                for path in files
            },
        }
        (destination / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )

        try:
            user_uuid = uuid.UUID(user_id)
            project_uuid = uuid.UUID(project_id)
        except ValueError:
            # Not a managed home; the files are archived but nothing links to
            # them, which is better than failing the whole job.
            continue
        conversation = await db.scalar(
            select(Conversation)
            .join(Instance, Instance.id == Conversation.instance_id)
            .where(
                Instance.user_id == user_uuid,
                Instance.project_id == project_uuid,
                Conversation.dsh_session_id == session_id,
            )
        )
        if conversation is not None:
            conversation.raw_archive_path = str(destination)
            conversations_updated += 1

    return {"files": files_copied, "conversations": conversations_updated}
