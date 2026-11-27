"""Write generated per-instance artifacts (overlay, requirements) atomically.

Each artifact is bind-mounted read-only into one instance and read at
startup: the overlay by dsh (``--patch``), the requirements file by the
entrypoint's offline ``pip install``. A partially written file would be a
broken ``--patch`` argument or a truncated pin list, so the document is
written to a uniquely named temporary file in the same directory and renamed
over the target, which is atomic on a single filesystem. The unique name
matters: two writers sharing a fixed temp path can interleave and produce a
document that is neither caller's.

Each instance mounts only its own overlay file, never the directory, so one
tenant cannot read another tenant's entitlements even though every container
runs as the same uid.

``os.replace`` publishes a new inode, so a container that bind-mounted the
previous file keeps reading the old document. Write the artifact before the
container is created; a later configuration change takes effect only when the
instance is recreated/restarted, never by rewriting the file underneath it.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def _chown_file(path: Path, uid: int, gid: int) -> None:
    chown = getattr(os, "chown", None)
    if chown is None:
        return
    try:
        chown(path, uid, gid, follow_symlinks=False)
    except (NotImplementedError, PermissionError):
        return


def _write_atomic(directory: Path, public_id: str, suffix: str, document: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{public_id}{suffix}"
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=f".{public_id}.", suffix=".tmp")
    tmp = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(document)
        os.chmod(tmp, 0o600)
        _chown_file(tmp, 1000, 1000)
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return target


def write_overlay(directory: Path, public_id: str, document: str) -> Path:
    return _write_atomic(directory, public_id, ".yml", document)


def remove_overlay(directory: Path, public_id: str) -> None:
    (directory / f"{public_id}.yml").unlink(missing_ok=True)


def write_requirements(directory: Path, public_id: str, document: str) -> Path:
    """Publish the instance's effective requirements file (M6 Task 5).

    Same atomicity and ownership contract as the overlay: uid 1000 reads it
    through the read-only single-file bind mount at
    ``/data/dsh/requirements/<public-id>.txt``.
    """
    return _write_atomic(directory, public_id, ".txt", document)


def remove_requirements(directory: Path, public_id: str) -> None:
    (directory / f"{public_id}.txt").unlink(missing_ok=True)
