"""Per-user workspace provisioning.

Every ``(user, project)`` pair gets a private directory under
``<data_root>/workspaces/<user_id>/<project_id>`` that is bind-mounted into
the user's container at ``/workspace``. A git template is cloned into a
staging directory next to the target and renamed into place, so a failed
clone never leaves a half-populated workspace that a later call would mistake
for a finished one.

Both path components are canonicalised as UUIDs: a route or caller that
passes ``.`` or ``..`` must never collapse into the shared ``workspaces``
directory, because a reset would then delete every user's data.

The marker file ``.dsh-platform/workspace.json`` records which template,
branch, and commit produced the workspace. A template change therefore only
affects workspaces created afterwards; replacing an existing one is the
explicit ``reset_workspace`` operation, which builds the replacement before
removing the old tree so a failed clone cannot destroy data.

A reset swaps the trees with two renames: old tree to ``<project>.old-*``,
then the replacement into place. A process killed between those renames
leaves the real data in the backup with no target; a kill after the swap
leaves the backup beside a finished target. ``ensure_workspace`` reconciles
both leftovers before provisioning, so an interrupted reset can never be
mistaken for a brand-new workspace and cloned over with an empty tree.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path

#: Recovery and provisioning for one workspace must not interleave: two callers
#: restoring the same stranded backup would race on the rename. A fixed set of
#: striped locks serialises callers by path without growing with the tenant
#: count. The lock is per-process; the rename in recovery is additionally
#: guarded so cross-process callers degrade to "already recovered" rather than
#: raising.
_LOCK_STRIPES = tuple(threading.Lock() for _ in range(64))


def _workspace_lock(target: Path) -> threading.Lock:
    return _LOCK_STRIPES[hash(str(target)) % len(_LOCK_STRIPES)]


def _is_finished(target: Path) -> bool:
    """A workspace is finished only once its marker file exists.

    An empty directory (for example a bind source Docker auto-created) is not a
    finished workspace, so recovery must not treat it as proof that a reset's
    swap completed and discard the backup that still holds the real data.
    """
    return (target / ".dsh-platform" / "workspace.json").is_file()


def chown_tree(path: Path, uid: int, gid: int) -> None:
    """Give the container user ownership of a host directory tree.

    Symlinks are chowned themselves rather than followed: a cloned template
    can contain ``link -> /data/dsh/homes/<other user>``, and following it
    would hand another tenant's files to this container's user.

    ``os.chown`` does not exist on Windows, where the development stack runs;
    there the files stay owned by the Docker Desktop user and the container's
    uid mapping is handled by the bind mount.
    """
    chown = getattr(os, "chown", None)
    if chown is None:
        return
    for target in [path, *path.rglob("*")]:
        try:
            chown(target, uid, gid, follow_symlinks=False)
        except NotImplementedError:
            return
        except PermissionError:
            continue


def _uuid_component(value: str | uuid.UUID, label: str) -> str:
    # Callers pass ``Instance.user_id``, which is already a UUID object.
    if isinstance(value, uuid.UUID):
        return str(value)
    try:
        return str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"workspace {label} must be a UUID") from exc


def _workspace_path(root: Path, user_id: str, project_id: str) -> Path:
    base = (root / "workspaces").resolve()
    user = _uuid_component(user_id, "user id")
    project = _uuid_component(project_id, "project id")
    target = (base / user / project).resolve()
    if target.parent.parent != base:
        raise ValueError("workspace path escapes the workspace root")
    return target


def _marker(template: str | None, branch: str | None, commit: str | None) -> dict[str, object]:
    return {"template": template, "branch": branch, "commit": commit}


def _build_workspace(target: Path, *, template: str | None, branch: str | None) -> Path:
    """Materialise a workspace in a staging directory next to ``target``."""
    # 12 hex characters (48 bits) is ample for a per-target name; a full uuid
    # hex string pushes the marker file past Windows' 260-character path limit
    # once the target sits under a long temporary directory.
    staging = target.with_name(f"{target.name}.tmp-{uuid.uuid4().hex[:12]}")
    try:
        commit: str | None = None
        if template:
            command = ["git", "clone", "--depth", "1"]
            if branch:
                command += ["--branch", branch]
            # ``--`` ends option parsing: a template that begins with ``-``
            # must be treated as a URL, not as a git flag.
            command += ["--", template, str(staging)]
            subprocess.run(command, check=True, capture_output=True, text=True)
            commit = subprocess.run(
                ["git", "-C", str(staging), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        else:
            staging.mkdir(parents=True)
        # A template may already ship ``.dsh-platform``; the platform's marker
        # must still be written, and its directory is shared with the template.
        marker_dir = staging / ".dsh-platform"
        marker_dir.mkdir(exist_ok=True)
        (marker_dir / "workspace.json").write_text(
            json.dumps(_marker(template, branch, commit), indent=2),
            encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return staging


def _recover_workspace(target: Path) -> None:
    """Reconcile leftovers from an interrupted reset or clone.

    Called before provisioning (under the workspace lock) so a crash cannot
    cost the user their data:

    * finished target (marker present) + ``.old-*`` backup: the reset's swap
      completed and only the cleanup was interrupted; the backup is the
      discarded old tree.
    * unfinished or absent target + ``.old-*`` backup: the swap never completed
      (or an empty bind source stands in for the target); the backup holds the
      last known-good data and is restored. An interrupted replacement
      (``.tmp-*``) is discarded rather than installed half-built — the user can
      re-issue the reset.
    * ``.tmp-*`` staging: a crashed clone; removed so the next build starts
      clean.

    Only directory backups are considered: a stray regular file or symlink
    named ``*.old-*`` must never be installed as a workspace or hide the real
    backup. The restore rename is guarded so a concurrent caller that already
    restored the workspace does not turn into a raised error.
    """
    parent = target.parent
    if not parent.exists():
        return
    backups = [
        path
        for path in parent.glob(f"{target.name}.old-*")
        if path.is_dir() and not path.is_symlink()
    ]
    for path in parent.glob(f"{target.name}.tmp-*"):
        shutil.rmtree(path, ignore_errors=True)

    if _is_finished(target):
        for path in backups:
            shutil.rmtree(path, ignore_errors=True)
        return

    if backups:
        newest = max(backups, key=lambda path: path.stat().st_mtime)
        if target.exists() and not _is_finished(target):
            shutil.rmtree(target, ignore_errors=True)
        try:
            newest.rename(target)
        except OSError:
            # Another caller restored the workspace concurrently.
            if not _is_finished(target):
                raise
        for path in backups:
            if path != target and path.exists():
                shutil.rmtree(path, ignore_errors=True)
    elif target.exists() and not _is_finished(target):
        # An incomplete target with no backup: clear it so provisioning rebuilds.
        shutil.rmtree(target, ignore_errors=True)


def ensure_workspace(
    root: Path,
    user_id: str,
    project_id: str,
    *,
    template: str | None,
    branch: str | None,
) -> Path:
    """Return the user's workspace, creating it from ``template`` if missing."""
    target = _workspace_path(root, user_id, project_id)
    with _workspace_lock(target):
        _recover_workspace(target)
        if target.exists():
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = _build_workspace(target, template=template, branch=branch)
        try:
            staging.rename(target)
        except OSError:
            # Another request provisioned the workspace while this one cloned.
            # POSIX reports ENOTEMPTY rather than FileExistsError here.
            if not target.exists():
                shutil.rmtree(staging, ignore_errors=True)
                raise
            shutil.rmtree(staging, ignore_errors=True)
        return target


def reset_workspace(
    root: Path,
    user_id: str,
    project_id: str,
    *,
    template: str | None,
    branch: str | None,
    confirm: bool,
) -> Path:
    """Replace a workspace; ``confirm`` must be true because data is lost."""
    if not confirm:
        raise ValueError("workspace reset requires explicit confirmation")
    target = _workspace_path(root, user_id, project_id)
    with _workspace_lock(target):
        # Start from a consistent state: recover any interrupted reset first.
        _recover_workspace(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = _build_workspace(target, template=template, branch=branch)
        # Same short suffix as the staging directory (Windows path length).
        backup = target.with_name(f"{target.name}.old-{uuid.uuid4().hex[:12]}")
        try:
            if target.exists():
                target.rename(backup)
            staging.rename(target)
        except Exception:
            if not target.exists() and backup.exists():
                backup.rename(target)
            shutil.rmtree(staging, ignore_errors=True)
            raise
        shutil.rmtree(backup, ignore_errors=True)
        return target
