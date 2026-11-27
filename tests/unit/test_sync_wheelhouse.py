"""Offline wheelhouse sync helpers (catalog §4.1/§6.9).

The pip download subprocess itself is exercised live on the networked M6 host;
these tests cover the pure union/conflict report and the CLI wiring up to the
dry-run boundary.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from platform_core.db import Base, make_engine, make_sessionmaker
from platform_core.models.catalog import Skill
from platform_core.models.projects import Project, ProjectSkill
from scripts.sync_wheelhouse import (
    TARGET_PLATFORMS,
    UNION_FILE_PLACEHOLDER,
    _collect_db_sources,
    _db_sources,
    _pip_env,
    build_pip_command,
    build_union,
    format_conflicts,
    main,
    redact_index_url,
)

# ---------------------------------------------------------------------------
# Union and conflict report
# ---------------------------------------------------------------------------


def test_build_union_dedupes_identical_pins_across_sources() -> None:
    union = build_union(
        [
            ("requirements:a.txt", "six==1.17.0\nFoo_Bar==2.0\n"),
            ("project:demo", "foo-bar==2.0\nsix==1.17.0\n"),
        ]
    )
    assert union.requirements == "foo-bar==2.0\nsix==1.17.0"
    assert union.conflicts == ()
    assert union.pin_count == 2
    assert union.source_count == 2


def test_build_union_reports_conflicting_versions_with_source_labels() -> None:
    union = build_union(
        [
            ("project:alpha", "six==1.17.0\n"),
            ("skill:compat", "six==1.16.0\n"),
            ("project:beta", "six==1.17.0\n"),
        ]
    )
    # Both versions survive in the union; the caller must refuse to sync.
    assert union.requirements == "six==1.16.0\nsix==1.17.0"
    assert len(union.conflicts) == 1
    conflict = union.conflicts[0]
    assert conflict.name == "six"
    assert [(pin.source, pin.version) for pin in conflict.pins] == [
        ("project:alpha", "1.17.0"),
        ("project:beta", "1.17.0"),
        ("skill:compat", "1.16.0"),
    ]
    report = format_conflicts(union.conflicts)
    assert report == "  six: project:alpha==1.17.0, project:beta==1.17.0, skill:compat==1.16.0"


def test_build_union_detects_conflict_within_a_single_source() -> None:
    union = build_union([("requirements:a.txt", "six==1.17.0\nsix==1.16.0\n")])
    assert [conflict.name for conflict in union.conflicts] == ["six"]


def test_build_union_keeps_duplicate_labels_visible() -> None:
    # The same file passed twice must not hide one of the texts from the
    # conflict scan.
    union = build_union([("requirements:a.txt", "six==1.17.0\n")] * 2)
    assert union.requirements == "six==1.17.0"
    assert union.conflicts == ()
    assert union.source_count == 2


def test_build_union_rejects_non_pin_lines_with_the_source_label() -> None:
    with pytest.raises(ValueError, match=r"requirements:bad\.txt: invalid requirement line"):
        build_union([("requirements:bad.txt", "six>=1.17.0\n")])


def test_build_union_rejects_wildcard_pins() -> None:
    # ``==1.*`` is a range, not a pin; the platform's strict validator
    # rejects it and the sync must not accept a different syntax than start.
    with pytest.raises(ValueError, match=r"project:demo: invalid requirement line.*six==1\.\*"):
        build_union([("project:demo", "six==1.*\n")])


def test_build_union_strips_inline_comments_like_the_platform_validator() -> None:
    union = build_union(
        [
            ("requirements:a.txt", "six==1.17.0  # required by the compat skill\n"),
            ("project:demo", "# header\ncachetools==5.5.0\n"),
        ]
    )
    assert union.requirements == "cachetools==5.5.0\nsix==1.17.0"
    assert union.conflicts == ()


def test_build_union_empty_sources_is_a_noop() -> None:
    union = build_union([("project:empty", "")])
    assert union.requirements == ""
    assert union.pin_count == 0
    assert union.source_count == 0
    assert union.conflicts == ()


# ---------------------------------------------------------------------------
# pip command
# ---------------------------------------------------------------------------


def test_build_pip_command_uses_the_cp311_cross_target_flags() -> None:
    dest = Path("/data/wheelhouse")
    command = build_pip_command(
        index_url="https://pypi.example/simple",
        dest=dest,
        requirements_file="/tmp/union.txt",
    )
    assert command == [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--isolated",
        "--no-input",
        "--disable-pip-version-check",
        "--python-version",
        "311",
        "--abi",
        "cp311",
        "--platform",
        "manylinux2014_x86_64",
        "--platform",
        "manylinux_2_28_x86_64",
        "--platform",
        "any",
        "--only-binary=:all:",
        "--index-url",
        "https://pypi.example/simple",
        "-d",
        str(dest),
        "-r",
        "/tmp/union.txt",
    ]
    assert TARGET_PLATFORMS == ("manylinux2014_x86_64", "manylinux_2_28_x86_64", "any")


def test_redact_index_url_drops_userinfo() -> None:
    assert (
        redact_index_url("https://user:secret@example.com:8443/simple?x=1")
        == "https://example.com:8443/simple?x=1"
    )
    assert redact_index_url("https://example.com/simple") == "https://example.com/simple"


def test_pip_env_strips_ambient_pip_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIP_INDEX_URL", "https://evil.example/simple")
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PATH", "/usr/bin")
    env = _pip_env()
    assert "PIP_INDEX_URL" not in env
    assert "PIP_NO_INDEX" not in env
    assert env["PATH"] == "/usr/bin"


# ---------------------------------------------------------------------------
# CLI (dry-run boundary)
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_main_dry_run_prints_union_and_command_without_downloading(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    requirements = _write(tmp_path / "requirements.txt", "six==1.17.0\n")
    dest = tmp_path / "wheelhouse"
    exit_code = main(
        [
            "--requirements",
            str(requirements),
            "--dest",
            str(dest),
            "--index-url",
            "https://pypi.example/simple",
            "--dry-run",
        ]
    )
    assert exit_code == 0
    output = capsys.readouterr().out
    assert "1 pin(s)" in output
    assert "six==1.17.0" in output
    assert UNION_FILE_PLACEHOLDER in output
    assert "--platform manylinux2014_x86_64" in output
    # Dry-run must not create the destination or write wheels.
    assert not dest.exists()


def test_main_refuses_an_empty_index_url(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    requirements = _write(tmp_path / "requirements.txt", "six==1.17.0\n")
    exit_code = main(
        [
            "--requirements",
            str(requirements),
            "--dest",
            str(tmp_path / "wheelhouse"),
            "--index-url",
            "",
            "--dry-run",
        ]
    )
    assert exit_code == 2
    assert "empty --index-url" in capsys.readouterr().err


def test_main_requires_an_input_source(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["--dest", "/tmp/wheelhouse", "--dry-run"])
    assert exit_code == 2
    assert "--requirements and/or --from-db" in capsys.readouterr().err


def test_main_exits_non_zero_on_conflicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _write(tmp_path / "first.txt", "six==1.17.0\n")
    second = _write(tmp_path / "second.txt", "six==1.16.0\n")
    exit_code = main(
        [
            "--requirements",
            str(first),
            "--requirements",
            str(second),
            "--dest",
            str(tmp_path / "wheelhouse"),
            "--index-url",
            "https://pypi.example/simple",
            "--dry-run",
        ]
    )
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "conflicting pins" in captured.err
    assert "six" in captured.err
    # No pip command is printed when the sync is blocked.
    assert "download" not in captured.out


def test_main_reports_a_missing_requirements_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(
        [
            "--requirements",
            str(tmp_path / "missing.txt"),
            "--dest",
            str(tmp_path / "wheelhouse"),
            "--dry-run",
        ]
    )
    assert exit_code == 2
    assert "not found" in capsys.readouterr().err


def test_main_uses_the_environment_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requirements = _write(tmp_path / "requirements.txt", "six==1.17.0\n")
    env_dest = tmp_path / "env-wheelhouse"
    monkeypatch.setenv("DSHP_WHEELHOUSE_DIR", str(env_dest))
    monkeypatch.setenv("DSHP_PIP_INDEX_URL", "https://env.example/simple")
    assert main(["--requirements", str(requirements), "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert str(env_dest) in output
    assert "https://env.example/simple" in output
    assert not env_dest.exists()


def test_main_refuses_an_empty_dest(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    requirements = _write(tmp_path / "requirements.txt", "six==1.17.0\n")
    exit_code = main(["--requirements", str(requirements), "--dest", "   ", "--dry-run"])
    assert exit_code == 2
    assert "must name a wheelhouse directory" in capsys.readouterr().err


def test_main_from_db_requires_a_database_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DSHP_DATABASE_URL", raising=False)
    exit_code = main(["--from-db", "--dest", str(tmp_path / "wheelhouse"), "--dry-run"])
    assert exit_code == 2
    assert "--from-db requires DSHP_DATABASE_URL" in capsys.readouterr().err


def test_main_returns_one_on_pip_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    requirements = _write(tmp_path / "requirements.txt", "six==1.17.0\n")

    def fake_run(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=5)

    monkeypatch.setattr("scripts.sync_wheelhouse.subprocess.run", fake_run)
    exit_code = main(
        [
            "--requirements",
            str(requirements),
            "--dest",
            str(tmp_path / "wheelhouse"),
            "--index-url",
            "https://pypi.example/simple",
        ]
    )
    assert exit_code == 1
    assert "pip download failed with exit code 5" in capsys.readouterr().err


def test_main_dry_run_redacts_index_credentials(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    requirements = _write(tmp_path / "requirements.txt", "six==1.17.0\n")
    exit_code = main(
        [
            "--requirements",
            str(requirements),
            "--dest",
            str(tmp_path / "wheelhouse"),
            "--index-url",
            "https://user:secret@example.com/simple",
            "--dry-run",
        ]
    )
    assert exit_code == 0
    output = capsys.readouterr().out
    assert "user:secret@" not in output
    assert "https://example.com/simple" in output


# ---------------------------------------------------------------------------
# --from-db collection
# ---------------------------------------------------------------------------


def test_db_sources_reads_skill_requirements_when_the_column_exists() -> None:
    """Part A1 adds Skill.requirements; the script reads it via getattr."""

    class _Skill:
        name = "compat"
        requirements = "six==1.17.0"

    project = SimpleNamespace(id=uuid.uuid4(), key="demo", python_requirements="cachetools==5.5.0")
    sources = _db_sources([project], [(project.id, _Skill())])  # type: ignore[list-item]
    assert sources == [
        ("project:demo", "cachetools==5.5.0"),
        ("skill:demo:compat", "six==1.17.0"),
    ]


async def test_collect_db_sources_uses_enabled_edges_to_active_skills(
    tmp_path: Path,
) -> None:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'sync.db').as_posix()}"
    engine = make_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = make_sessionmaker(engine)
        async with factory() as session:
            project = Project(key="demo", name="Demo", python_requirements="six==1.17.0")
            active = Skill(name="compat", version="1.0", storage_path="skills/compat")
            disabled_skill = Skill(
                name="retired", version="1.0", storage_path="skills/retired", status="disabled"
            )
            disabled_edge = Skill(name="edgeoff", version="1.0", storage_path="skills/edgeoff")
            session.add_all([project, active, disabled_skill, disabled_edge])
            await session.flush()
            session.add_all(
                [
                    ProjectSkill(project_id=project.id, skill_id=active.id, enabled=True),
                    ProjectSkill(project_id=project.id, skill_id=disabled_skill.id, enabled=True),
                    ProjectSkill(project_id=project.id, skill_id=disabled_edge.id, enabled=False),
                ]
            )
            await session.commit()
    finally:
        await engine.dispose()

    sources = await _collect_db_sources(url)

    # Skill.requirements is absent pre-A1, so the getattr fallback contributes
    # an empty text; the edge/skill filters still apply.
    assert sources == [("project:demo", "six==1.17.0"), ("skill:demo:compat", "")]
