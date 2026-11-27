import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from platform_api.services.overlay_store import (
    remove_overlay,
    remove_requirements,
    write_overlay,
    write_requirements,
)


def test_overlay_is_written_atomically(tmp_path: Path):
    target = write_overlay(tmp_path, "01990000-0000-7000-8000-000000000001", "- id: x\n")
    assert target.read_text() == "- id: x\n"
    assert list(tmp_path.glob("*.tmp")) == []
    assert [path.name for path in tmp_path.iterdir()] == [target.name]


def test_overlay_is_not_group_or_world_readable(tmp_path: Path):
    if os.name == "nt":
        # Windows only models the read-only bit; POSIX modes are not applied.
        return
    target = write_overlay(tmp_path, "abc", "- id: x\n")
    assert oct(target.stat().st_mode & 0o777) == "0o600"


def test_overlay_filename_uses_public_id(tmp_path: Path):
    target = write_overlay(tmp_path, "abc", "- id: x\n")
    assert target.name == "abc.yml"


def test_overlay_rewrite_replaces_the_previous_document(tmp_path: Path):
    write_overlay(tmp_path, "abc", "- id: old\n")
    target = write_overlay(tmp_path, "abc", "- id: new\n")
    assert target.read_text() == "- id: new\n"


def test_failed_replace_keeps_the_previous_overlay_and_no_temp_file(tmp_path: Path, monkeypatch):
    target = write_overlay(tmp_path, "abc", "- id: old\n")

    def fail_replace(source, destination):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        write_overlay(tmp_path, "abc", "- id: new\n")
    assert target.read_text() == "- id: old\n"
    assert [path.name for path in tmp_path.iterdir()] == [target.name]


def test_remove_overlay_is_idempotent(tmp_path: Path):
    write_overlay(tmp_path, "abc", "- id: x\n")
    remove_overlay(tmp_path, "abc")
    remove_overlay(tmp_path, "abc")
    assert not (tmp_path / "abc.yml").exists()


def test_concurrent_writers_and_reader_never_observe_a_partial_overlay(tmp_path: Path):
    # The atomicity guarantee is that a reader sees a whole document — either
    # the previous one or the new one — never a truncated or interleaved mix.
    # Unique temp names plus os.replace provide it; this exercises it under
    # real concurrency rather than only on the failure path.
    public_id = "abc"
    target = tmp_path / f"{public_id}.yml"
    documents = [f"- id: row-{i}\n  config:\n    value: {i}\n" for i in range(8)]
    write_overlay(tmp_path, public_id, documents[0])

    partial_reads: list[str] = []
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            try:
                text = target.read_text()
            except OSError:
                # Windows file-sharing can briefly block a read during a
                # replace; a failed read is not evidence of a partial document.
                continue
            if text not in documents:
                partial_reads.append(text)

    def write(document: str) -> None:
        for _ in range(100):
            try:
                write_overlay(tmp_path, public_id, document)
                return
            except PermissionError:
                # Windows: a reader holds the target open without share-delete.
                time.sleep(0.001)
        raise AssertionError("overlay write kept failing under concurrency")

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write, documents * 25))
    finally:
        stop.set()
        reader_thread.join()

    assert partial_reads == []
    assert target.read_text() in documents
    assert list(tmp_path.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# Requirements files share the overlay's atomic-write contract (M6 Task 5).
# ---------------------------------------------------------------------------


def test_requirements_are_written_atomically_with_the_public_id(tmp_path: Path):
    target = write_requirements(tmp_path, "abc", "six==1.17.0")
    assert target.name == "abc.txt"
    assert target.read_text() == "six==1.17.0"
    assert list(tmp_path.glob("*.tmp")) == []
    assert [path.name for path in tmp_path.iterdir()] == [target.name]


def test_requirements_are_not_group_or_world_readable(tmp_path: Path):
    if os.name == "nt":
        return
    target = write_requirements(tmp_path, "abc", "six==1.17.0")
    assert oct(target.stat().st_mode & 0o777) == "0o600"


def test_requirements_rewrite_replaces_the_previous_text(tmp_path: Path):
    write_requirements(tmp_path, "abc", "six==1.16.0")
    target = write_requirements(tmp_path, "abc", "six==1.17.0")
    assert target.read_text() == "six==1.17.0"


def test_remove_requirements_is_idempotent(tmp_path: Path):
    write_requirements(tmp_path, "abc", "six==1.17.0")
    remove_requirements(tmp_path, "abc")
    remove_requirements(tmp_path, "abc")
    assert not (tmp_path / "abc.txt").exists()


def test_requirements_and_overlay_do_not_collide(tmp_path: Path):
    overlay = write_overlay(tmp_path, "abc", "- id: x\n")
    requirements = write_requirements(tmp_path, "abc", "six==1.17.0")
    assert overlay.name == "abc.yml"
    assert requirements.name == "abc.txt"
    remove_requirements(tmp_path, "abc")
    assert overlay.exists()
