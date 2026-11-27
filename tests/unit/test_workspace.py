import json
import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from platform_api.services.workspace import chown_tree, ensure_workspace, reset_workspace

PROJECT_ID = "01990000-0000-7000-8000-000000000001"
USER_ID = "01990000-0000-7000-8000-000000000002"


def test_empty_template_creates_marker(tmp_path: Path):
    path = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    marker = path / ".dsh-platform" / "workspace.json"
    assert marker.exists()
    data = json.loads(marker.read_text())
    assert data["template"] is None
    assert data["commit"] is None


def test_existing_workspace_is_not_recloned(tmp_path: Path):
    first = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    (first / "notes.txt").write_text("keep")
    second = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    assert (second / "notes.txt").read_text() == "keep"


def test_git_template_records_commit(tmp_path: Path, monkeypatch):
    def fake_run(command, **kwargs):
        class Result:
            stdout = "abc123\n"

        if command[:2] == ["git", "clone"]:
            destination = Path(command[-1])
            destination.mkdir(parents=True)
            (destination / "README.md").write_text("template")
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    path = ensure_workspace(
        tmp_path,
        USER_ID,
        PROJECT_ID,
        template="https://example.com/repo.git",
        branch="main",
    )
    marker = json.loads((path / ".dsh-platform" / "workspace.json").read_text())
    assert marker["template"] == "https://example.com/repo.git"
    assert marker["branch"] == "main"
    assert marker["commit"] == "abc123"


def test_failed_clone_leaves_no_partial_workspace(tmp_path: Path, monkeypatch):
    def fake_run(command, **kwargs):
        Path(command[-1]).mkdir(parents=True)
        raise subprocess.CalledProcessError(128, command)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        ensure_workspace(
            tmp_path, USER_ID, PROJECT_ID, template="https://example.com/repo.git", branch=None
        )
    assert list((tmp_path / "workspaces" / USER_ID).glob("*")) == []


def test_reset_replaces_workspace_and_is_explicit(tmp_path: Path):
    path = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    (path / "old.txt").write_text("old")
    with pytest.raises(ValueError):
        reset_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None, confirm=False)
    reset_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None, confirm=True)
    assert not (path / "old.txt").exists()


def test_workspace_path_cannot_escape_the_root(tmp_path: Path):
    # Non-UUID components are rejected before they can collapse to the shared
    # ``workspaces`` directory (which a reset would delete wholesale).
    for user, project in (("..", "project"), (".", "."), ("../..", USER_ID)):
        with pytest.raises(ValueError):
            ensure_workspace(tmp_path, user, project, template=None, branch=None)


def test_reset_keeps_the_old_workspace_when_the_clone_fails(tmp_path: Path, monkeypatch):
    path = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    (path / "keep.txt").write_text("keep")

    def fake_run(command, **kwargs):
        raise subprocess.CalledProcessError(128, command)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        reset_workspace(
            tmp_path,
            USER_ID,
            PROJECT_ID,
            template="https://example.com/repo.git",
            branch=None,
            confirm=True,
        )
    assert (path / "keep.txt").read_text() == "keep"
    assert list(path.parent.glob("*.tmp-*")) == []
    assert list(path.parent.glob("*.old-*")) == []


def test_clone_terminates_options_before_the_template(tmp_path: Path, monkeypatch):
    seen: list[list[str]] = []

    def fake_run(command, **kwargs):
        seen.append(list(command))

        class Result:
            stdout = "abc123\n"

        if command[:2] == ["git", "clone"]:
            Path(command[-1]).mkdir(parents=True)
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    template = "-oProxyCommand=evil https://example.com/repo.git"
    ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=template, branch=None)
    assert seen[0][-3] == "--"
    assert seen[0][-2] == template


def test_template_that_ships_the_marker_directory_is_reused(tmp_path: Path, monkeypatch):
    def fake_run(command, **kwargs):
        class Result:
            stdout = "abc123\n"

        if command[:2] == ["git", "clone"]:
            destination = Path(command[-1])
            destination.mkdir(parents=True)
            (destination / ".dsh-platform").mkdir()
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    path = ensure_workspace(
        tmp_path, USER_ID, PROJECT_ID, template="https://example.com/repo.git", branch=None
    )
    marker = json.loads((path / ".dsh-platform" / "workspace.json").read_text())
    assert marker["commit"] == "abc123"


def test_uuid_objects_are_accepted(tmp_path: Path):
    # The caller passes Instance.user_id / project_id, which are UUID objects.
    path = ensure_workspace(
        tmp_path,
        uuid.UUID(USER_ID),
        uuid.UUID(PROJECT_ID),
        template=None,
        branch=None,
    )
    assert path == (tmp_path / "workspaces" / USER_ID / PROJECT_ID).resolve()


def test_chown_tree_is_a_noop_without_os_chown(tmp_path: Path, monkeypatch):
    (tmp_path / "file.txt").write_text("x")
    monkeypatch.delattr("os.chown", raising=False)
    chown_tree(tmp_path, 1000, 1000)


def test_interrupted_reset_restores_the_backup(tmp_path: Path, monkeypatch):
    # A kill between the two renames leaves the real data in the backup with no
    # target. The next provisioning call must recover it, not clone an empty
    # workspace over it. KeyboardInterrupt bypasses reset's `except Exception`,
    # faithfully modelling a process death rather than a handled error.
    path = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    (path / "keep.txt").write_text("keep")

    real_rename = Path.rename
    calls = {"n": 0}

    def interrupting_rename(self, target):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", interrupting_rename)
    with pytest.raises(KeyboardInterrupt):
        reset_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None, confirm=True)
    monkeypatch.undo()

    assert not path.exists()
    recovered = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    assert (recovered / "keep.txt").read_text() == "keep"
    assert list(path.parent.glob("*.old-*")) == []
    assert list(path.parent.glob("*.tmp-*")) == []


def test_completed_reset_leftover_backup_is_removed(tmp_path: Path):
    path = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    (path / "current.txt").write_text("current")
    # A kill after the swap but before the backup cleanup.
    leftover = path.with_name(f"{path.name}.old-deadbeef")
    leftover.mkdir()
    (leftover / "stale.txt").write_text("stale")
    recovered = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    assert (recovered / "current.txt").read_text() == "current"
    assert not leftover.exists()


def test_recovery_prefers_the_backup_over_an_interrupted_replacement(tmp_path: Path):
    parent = tmp_path / "workspaces" / USER_ID
    parent.mkdir(parents=True)
    backup = parent / f"{PROJECT_ID}.old-cafe"
    backup.mkdir()
    (backup / "data.txt").write_text("real")
    staging = parent / f"{PROJECT_ID}.tmp-babe"
    staging.mkdir()
    (staging / "half.txt").write_text("half")
    recovered = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    assert (recovered / "data.txt").read_text() == "real"
    assert not (recovered / "half.txt").exists()
    assert not backup.exists()
    assert not staging.exists()


def test_crashed_clone_staging_is_cleaned_before_a_fresh_build(tmp_path: Path):
    parent = tmp_path / "workspaces" / USER_ID
    parent.mkdir(parents=True)
    staging = parent / f"{PROJECT_ID}.tmp-dead"
    staging.mkdir()
    (staging / "junk.txt").write_text("junk")
    recovered = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    assert (recovered / ".dsh-platform" / "workspace.json").exists()
    assert not (recovered / "junk.txt").exists()
    assert not staging.exists()


def _stranded_backup(parent: Path, name: str) -> Path:
    backup = parent / f"{PROJECT_ID}.old-{name}"
    (backup / ".dsh-platform").mkdir(parents=True)
    (backup / ".dsh-platform" / "workspace.json").write_text("{}")
    (backup / "data.txt").write_text("real")
    return backup


def test_concurrent_recovery_of_a_stranded_backup_never_raises(tmp_path: Path):
    # Two callers restoring the same backup used to race on the rename and leak
    # FileNotFoundError. Recovery is now serialised per workspace.
    parent = tmp_path / "workspaces" / USER_ID
    parent.mkdir(parents=True)
    _stranded_backup(parent, "stranded")

    def recover(_: int) -> Path:
        return ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(recover, range(60)))

    target = parent / PROJECT_ID
    assert all(result == target for result in results)
    assert (target / "data.txt").read_text() == "real"
    assert list(parent.glob("*.old-*")) == []


def test_empty_target_does_not_cause_the_backup_to_be_discarded(tmp_path: Path):
    # An empty bind source (no marker) is not a finished workspace; the backup
    # still holds the only real data and must be restored, not deleted.
    parent = tmp_path / "workspaces" / USER_ID
    parent.mkdir(parents=True)
    (parent / PROJECT_ID).mkdir()
    backup = _stranded_backup(parent, "real")
    recovered = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    assert (recovered / "data.txt").read_text() == "real"
    assert not backup.exists()


def test_a_non_directory_backup_is_ignored(tmp_path: Path):
    parent = tmp_path / "workspaces" / USER_ID
    parent.mkdir(parents=True)
    _stranded_backup(parent, "real")
    stray = parent / f"{PROJECT_ID}.old-stray"
    stray.write_text("not a workspace")
    # A newer mtime must not let a regular file win over the real directory.
    os.utime(stray, (2**31 - 1, 2**31 - 1))
    recovered = ensure_workspace(tmp_path, USER_ID, PROJECT_ID, template=None, branch=None)
    assert recovered.is_dir()
    assert (recovered / "data.txt").read_text() == "real"
