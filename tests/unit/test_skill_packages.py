"""Safety and storage tests for skill zip validation (untrusted archives)."""

from __future__ import annotations

import io
import os
import stat
import uuid
import zipfile
from pathlib import Path

import pytest

from platform_api.services import skill_packages
from platform_api.services.skill_packages import (
    SkillPackageError,
    SkillPackageTooLarge,
    skill_tree_checksum,
    store_skill_package,
    validate_skill_zip,
)

MANIFEST = b"---\nname: reviewer\ndescription: Reviews code\n---\nBody\n"


def make_zip(
    entries: list[tuple[str, bytes, int]],
    compression: int = zipfile.ZIP_DEFLATED,
    date_time: tuple[int, int, int, int, int, int] = (2026, 1, 1, 0, 0, 0),
) -> bytes:
    """Build a zip from (name, payload, unix-mode) triples."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, payload, mode in entries:
            info = zipfile.ZipInfo("entry", date_time=date_time)
            # Assign after construction: ZipInfo normalises os.sep (and strips
            # null bytes), which would sanitise the hostile names under test.
            info.filename = name
            info.external_attr = mode << 16
            zf.writestr(info, payload)
    return buf.getvalue()


def lying_zip(name: str, payload: bytes, declared_size: int) -> bytes:
    """Zip whose central directory declares a size different from the payload."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("SKILL.md", MANIFEST)
        zf.writestr(name, payload)
        zf.filelist[-1].file_size = declared_size
    return buf.getvalue()


class TestValidation:
    def test_root_level_package(self):
        data = make_zip(
            [
                ("SKILL.md", MANIFEST, 0o644),
                ("scripts/run.sh", b"#!/bin/sh\n", 0o755),
                ("data.txt", b"resource", 0o644),
            ]
        )
        package = validate_skill_zip(data)
        assert package.name == "reviewer"
        assert package.description == "Reviews code"
        assert package.requirements_text == ""
        assert package.root_prefix == ""
        assert [entry.path for entry in package.entries] == [
            "SKILL.md",
            "data.txt",
            "scripts/run.sh",
        ]
        by_path = {entry.path: entry for entry in package.entries}
        assert by_path["scripts/run.sh"].executable is True
        assert by_path["data.txt"].executable is False

    def test_single_top_dir(self):
        data = make_zip(
            [
                ("pkg/", b"", 0o755),
                ("pkg/SKILL.md", MANIFEST, 0o644),
                ("pkg/sub/", b"", 0o755),
                ("pkg/sub/resource.txt", b"x", 0o644),
            ]
        )
        package = validate_skill_zip(data)
        assert package.root_prefix == "pkg/"
        assert [entry.path for entry in package.entries] == [
            "SKILL.md",
            "sub",
            "sub/resource.txt",
        ]

    def test_requirements_read_from_skill_root(self):
        text = "requests>=2.0\n"
        root_level = make_zip(
            [("SKILL.md", MANIFEST, 0o644), ("requirements.txt", text.encode(), 0o644)]
        )
        assert validate_skill_zip(root_level).requirements_text == text
        top_dir = make_zip(
            [
                ("pkg/SKILL.md", MANIFEST, 0o644),
                ("pkg/requirements.txt", text.encode(), 0o644),
            ]
        )
        assert validate_skill_zip(top_dir).requirements_text == text

    def test_requirements_in_nested_dir_is_not_the_skill_requirements(self):
        data = make_zip(
            [
                ("SKILL.md", MANIFEST, 0o644),
                ("sub/requirements.txt", b"requests>=2.0\n", 0o644),
            ]
        )
        assert validate_skill_zip(data).requirements_text == ""

    @pytest.mark.parametrize(
        "name",
        [
            "../evil",
            "a/../../evil",
            "/etc/passwd",
            "C:\\x",
            "C:/x",
            "a//b",
            "./SKILL.md",
            "a/./b",
            "evil.",
            ".. ",
            "a/../b",
        ],
    )
    def test_unsafe_paths_rejected(self, name: str):
        data = make_zip([("SKILL.md", MANIFEST, 0o644), (name, b"x", 0o644)])
        with pytest.raises(SkillPackageError):
            validate_skill_zip(data)

    def test_backslash_path_rejected(self, monkeypatch: pytest.MonkeyPatch):
        data = make_zip([("SKILL.md", MANIFEST, 0o644), ("zzz/zzz", b"x", 0o644)])
        # Plant the backslash directly in the archive bytes (names are not
        # CRC-covered). zipfile itself replaces os.sep with "/" on both write
        # and read, so on Windows that sanitising must be neutralised to test
        # the validator the way the Linux production host sees the archive.
        data = data.replace(b"zzz/zzz", b"zzz" + bytes([0x5C]) + b"zzz")
        monkeypatch.setattr(os, "sep", "/")
        with pytest.raises(SkillPackageError, match="backslash"):
            validate_skill_zip(data)

    def test_symlink_entry_rejected(self):
        data = make_zip(
            [("SKILL.md", MANIFEST, 0o644), ("link", b"SKILL.md", stat.S_IFLNK | 0o777)]
        )
        with pytest.raises(SkillPackageError, match="symlink"):
            validate_skill_zip(data)

    def test_non_regular_entry_type_rejected(self):
        data = make_zip([("SKILL.md", MANIFEST, 0o644), ("fifo", b"", stat.S_IFIFO | 0o644)])
        with pytest.raises(SkillPackageError, match="unsupported entry type"):
            validate_skill_zip(data)

    def test_duplicate_entry_rejected(self):
        with pytest.warns(UserWarning, match="Duplicate name"):
            data = make_zip(
                [("SKILL.md", MANIFEST, 0o644), ("a.txt", b"1", 0o644), ("a.txt", b"2", 0o644)]
            )
        with pytest.raises(SkillPackageError, match="duplicate"):
            validate_skill_zip(data)

    @pytest.mark.parametrize(
        "entries",
        [
            [],
            [("data.txt", b"x", 0o644)],
            [("sub/deeper/SKILL.md", MANIFEST, 0o644)],
            [("a/SKILL.md", MANIFEST, 0o644), ("b/other.txt", b"x", 0o644)],
            [("pkg/SKILL.md", MANIFEST, 0o644), ("stray.txt", b"x", 0o644)],
            [("SKILL.md/", b"", 0o755)],
        ],
    )
    def test_missing_or_misplaced_manifest_rejected(self, entries):
        with pytest.raises(SkillPackageError):
            validate_skill_zip(make_zip(entries))

    def test_invalid_frontmatter_rejected(self):
        data = make_zip([("SKILL.md", b"no frontmatter", 0o644)])
        with pytest.raises(SkillPackageError, match="invalid SKILL.md"):
            validate_skill_zip(data)

    @pytest.mark.parametrize(
        "manifest",
        [
            b"---\nname: [\ndescription: d\n---\nBody",
            b"---\n\tname: r\ndescription: d\n---\nBody",
            b"---\nname: !!python/object/apply:os.system ['x']\ndescription: d\n---\nBody",
        ],
    )
    def test_malformed_yaml_frontmatter_rejected(self, manifest: bytes):
        data = make_zip([("SKILL.md", manifest, 0o644)])
        with pytest.raises(SkillPackageError, match="malformed YAML"):
            validate_skill_zip(data)

    def test_deeply_nested_frontmatter_rejected(self):
        manifest = b"---\nname: " + b"[" * 5000 + b"]" * 5000 + b"\ndescription: d\n---\nBody"
        data = make_zip([("SKILL.md", manifest, 0o644)])
        with pytest.raises(SkillPackageError, match="nesting is too deep"):
            validate_skill_zip(data)

    def test_oversize_manifest_rejected(self):
        manifest = MANIFEST + b"x" * (2 * 1024 * 1024 + 1)
        data = make_zip([("SKILL.md", manifest, 0o644)])
        with pytest.raises(SkillPackageError, match="SKILL.md exceeds"):
            validate_skill_zip(data)

    def test_file_dir_collision_rejected(self):
        data = make_zip(
            [("SKILL.md", MANIFEST, 0o644), ("a", b"file", 0o644), ("a/b", b"x", 0o644)]
        )
        with pytest.raises(SkillPackageError, match="collision"):
            validate_skill_zip(data)

    def test_overlong_path_rejected(self):
        long_path = "/".join("c" * 255 for _ in range(20))
        data = make_zip([("SKILL.md", MANIFEST, 0o644), (long_path, b"x", 0o644)])
        with pytest.raises(SkillPackageError, match="characters"):
            validate_skill_zip(data)

    def test_non_utf8_manifest_rejected(self):
        data = make_zip([("SKILL.md", b"\xff\xfe", 0o644)])
        with pytest.raises(SkillPackageError):
            validate_skill_zip(data)

    def test_non_utf8_requirements_rejected(self):
        data = make_zip([("SKILL.md", MANIFEST, 0o644), ("requirements.txt", b"\xff", 0o644)])
        with pytest.raises(SkillPackageError, match="UTF-8"):
            validate_skill_zip(data)

    def test_not_a_zip_rejected(self):
        with pytest.raises(SkillPackageError, match="not a valid zip"):
            validate_skill_zip(b"this is not a zip")

    def test_declared_per_entry_bomb_rejected(self):
        data = lying_zip("big.bin", b"x" * 16, 60 * 1024 * 1024)
        with pytest.raises(SkillPackageError, match="uncompressed bytes"):
            validate_skill_zip(data)

    def test_declared_total_bomb_rejected(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("SKILL.md", MANIFEST)
            for index in range(5):
                zf.writestr(f"blob{index}.bin", b"x" * 16)
                zf.filelist[-1].file_size = 50 * 1024 * 1024
        with pytest.raises(SkillPackageError, match="total uncompressed bytes"):
            validate_skill_zip(buf.getvalue())

    def test_actual_size_bomb_rejected(self):
        # Central directory claims 10 bytes but the stream holds far more;
        # the bounded read / CRC check must reject it, not trust the header.
        data = lying_zip("big.bin", b"x" * (2 * 1024 * 1024), 10)
        with pytest.raises(SkillPackageError):
            validate_skill_zip(data)

    def test_per_entry_cap_rejects_real_payload(self, monkeypatch: pytest.MonkeyPatch):
        # Honest archive (declared == actual): a real payload over the cap is
        # rejected by the size guard, not by a CRC artifact.
        monkeypatch.setattr(skill_packages, "MAX_ENTRY_BYTES", 40)
        manifest = b"---\nname: r\ndescription: d\n---\n"  # 31 bytes, under the cap
        data = make_zip([("SKILL.md", manifest, 0o644), ("res.bin", b"x" * 100, 0o644)])
        with pytest.raises(SkillPackageError, match="uncompressed bytes"):
            validate_skill_zip(data)

    def test_cumulative_cap_rejects_real_payload(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(skill_packages, "MAX_UNCOMPRESSED_BYTES", 50)
        manifest = b"---\nname: r\ndescription: d\n---\n"  # 31 bytes
        data = make_zip([("SKILL.md", manifest, 0o644), ("res.bin", b"x" * 40, 0o644)])
        with pytest.raises(SkillPackageError, match="total uncompressed bytes"):
            validate_skill_zip(data)

    def test_entry_count_bomb_rejected(self):
        entries = [("SKILL.md", MANIFEST, 0o644)]
        entries.extend((f"f{index}.txt", b"x", 0o644) for index in range(2000))
        with pytest.raises(SkillPackageError, match="entries"):
            validate_skill_zip(make_zip(entries))

    def test_compressed_cap(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(skill_packages, "MAX_COMPRESSED_BYTES", 10)
        with pytest.raises(SkillPackageTooLarge):
            validate_skill_zip(b"x" * 11)

    def test_zero_external_attrs_are_plain_files(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo("SKILL.md")
            info.external_attr = 0  # Windows-style: no Unix mode bits at all
            zf.writestr(info, MANIFEST)
        package = validate_skill_zip(buf.getvalue())
        assert all(entry.executable is False for entry in package.entries)


class TestStorage:
    def _package(self):
        return validate_skill_zip(
            make_zip(
                [
                    ("pkg/", b"", 0o755),
                    ("pkg/SKILL.md", MANIFEST, 0o644),
                    ("pkg/scripts/run.sh", b"#!/bin/sh\n", 0o755),
                    ("pkg/empty/", b"", 0o755),
                    ("pkg/data.txt", b"resource", 0o644),
                ]
            )
        )

    def test_extracts_tree(self, tmp_path: Path):
        package = self._package()
        skill_id = uuid.uuid4()
        target = store_skill_package(tmp_path, skill_id, "1.0.0", package)
        assert target == tmp_path / str(skill_id) / "1.0.0"
        assert (target / "SKILL.md").read_bytes() == MANIFEST
        assert (target / "scripts/run.sh").read_bytes() == b"#!/bin/sh\n"
        assert (target / "data.txt").read_bytes() == b"resource"
        assert (target / "empty").is_dir()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX modes are best-effort on Windows")
    def test_modes(self, tmp_path: Path):
        target = store_skill_package(tmp_path, uuid.uuid4(), "1.0.0", self._package())
        assert stat.S_IMODE((target / "SKILL.md").stat().st_mode) == 0o644
        assert stat.S_IMODE((target / "scripts/run.sh").stat().st_mode) == 0o755
        assert stat.S_IMODE((target / "scripts").stat().st_mode) == 0o755
        assert stat.S_IMODE(target.stat().st_mode) == 0o755

    def test_existing_target_is_not_overwritten(self, tmp_path: Path):
        package = self._package()
        skill_id = uuid.uuid4()
        store_skill_package(tmp_path, skill_id, "1.0.0", package)
        with pytest.raises(FileExistsError):
            store_skill_package(tmp_path, skill_id, "1.0.0", package)

    def test_version_cannot_escape(self, tmp_path: Path):
        with pytest.raises(ValueError):
            store_skill_package(tmp_path, uuid.uuid4(), "../../escape", self._package())
        assert not (tmp_path / "escape").exists()

    def test_store_oserror_maps_to_package_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        package = self._package()

        def boom(*args: object, **kwargs: object):
            raise OSError("simulated filesystem failure")

        # Fail during extraction (not os.walk, which shutil.rmtree also uses
        # for cleanup on Windows) so the OSError -> SkillPackageError mapping
        # is exercised while cleanup still runs.
        monkeypatch.setattr(zipfile.ZipFile, "open", boom)
        with pytest.raises(SkillPackageError, match="cannot extract"):
            store_skill_package(tmp_path, uuid.uuid4(), "1.0.0", package)

    def test_checksum_stable_across_rezips(self, tmp_path: Path):
        entries = [
            ("SKILL.md", MANIFEST, 0o644),
            ("scripts/run.sh", b"#!/bin/sh\n", 0o755),
            ("data.txt", b"resource", 0o644),
        ]
        first = validate_skill_zip(make_zip(entries))
        second = validate_skill_zip(
            make_zip(
                list(reversed(entries)),
                compression=zipfile.ZIP_STORED,
                date_time=(2020, 5, 5, 12, 30, 0),
            )
        )
        one = store_skill_package(tmp_path, uuid.uuid4(), "1.0.0", first)
        two = store_skill_package(tmp_path, uuid.uuid4(), "1.0.0", second)
        assert skill_tree_checksum(one) == skill_tree_checksum(two)

    def test_checksum_changes_with_content(self, tmp_path: Path):
        first = validate_skill_zip(make_zip([("SKILL.md", MANIFEST, 0o644)]))
        changed = MANIFEST.replace(b"Reviews code", b"Reviews code!")
        second = validate_skill_zip(make_zip([("SKILL.md", changed, 0o644)]))
        one = store_skill_package(tmp_path, uuid.uuid4(), "1.0.0", first)
        two = store_skill_package(tmp_path, uuid.uuid4(), "1.0.0", second)
        assert skill_tree_checksum(one) != skill_tree_checksum(two)
