"""Pin algebra, wheel-tag filter, and offline coverage (catalog §4.3/§4.5).

The pip dry-run subprocess is faked here; the real offline resolution is
exercised live in the M6 acceptance run (Task 8).
"""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest
from packaging.tags import Tag
from packaging.version import Version

from platform_api.services import python_packages
from platform_api.services.python_packages import (
    _CONFLICT_DETAIL_LIMIT,
    CoverageResult,
    check_coverage,
    effective_requirements,
    find_pin_conflicts,
    format_pin_conflicts,
    normalize_name,
    offline_wheel_warnings,
    parse_pins,
    parse_wheel_filename,
    wheel_tag_compatible,
)
from platform_api.services.python_requirements import validate_requirements

# ---------------------------------------------------------------------------
# PEP 503 normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Foo_Bar", "foo-bar"),
        ("foo-bar", "foo-bar"),
        ("zope..interface", "zope-interface"),
        ("A---B", "a-b"),
        ("Foo._-Bar", "foo-bar"),
        ("simple", "simple"),
    ],
)
def test_normalize_name(raw: str, expected: str) -> None:
    assert normalize_name(raw) == expected


# ---------------------------------------------------------------------------
# Pin parsing
# ---------------------------------------------------------------------------


def test_parse_pins_normalizes_names_and_keeps_original_line() -> None:
    pins = parse_pins("Foo_Bar==2.0\nsix==1.17.0")
    assert [(pin.name, pin.version) for pin in pins] == [("foo-bar", "2.0"), ("six", "1.17.0")]
    assert pins[0].line == "Foo_Bar==2.0"


def test_parse_pins_handles_extras_comments_and_blank_lines() -> None:
    pins = parse_pins("# header\n\nrequests[Security,socks]==2.31.0\n")
    assert len(pins) == 1
    assert pins[0].name == "requests"
    assert pins[0].extras == ("security", "socks")
    assert pins[0].version == "2.31.0"


def test_parse_pins_rejects_a_non_pin_line() -> None:
    with pytest.raises(ValueError, match="invalid requirement line"):
        parse_pins("requests>=2.0")


# ---------------------------------------------------------------------------
# Effective requirements: union, dedupe, deterministic order
# ---------------------------------------------------------------------------


def test_effective_dedupes_identical_pins_across_sources() -> None:
    text = effective_requirements("Foo_Bar==2.0\nsix==1.17.0", ["foo-bar==2.0", "six==1.17.0"])
    assert text == "foo-bar==2.0\nsix==1.17.0"


def test_effective_sorts_and_normalizes_output() -> None:
    text = effective_requirements("zlib==1.0\nAlpha==2.0", ["Middle==3.0"])
    assert text == "alpha==2.0\nmiddle==3.0\nzlib==1.0"


def test_effective_keeps_conflicting_pins_for_the_conflict_check() -> None:
    text = effective_requirements("foo==1.0", ["foo==2.0"])
    assert text == "foo==1.0\nfoo==2.0"


def test_effective_keeps_distinct_extras_of_the_same_pin() -> None:
    text = effective_requirements("foo[a]==1.0", ["foo[b]==1.0"])
    assert text == "foo[a]==1.0\nfoo[b]==1.0"


def test_effective_empty_input_is_empty_string() -> None:
    assert effective_requirements("", []) == ""
    assert effective_requirements("# only a comment") == ""


# ---------------------------------------------------------------------------
# Conflicts
# ---------------------------------------------------------------------------


def test_conflict_across_sources_lists_packages_and_sources() -> None:
    conflicts = find_pin_conflicts({"project": "foo==1.0", "skill:a": "foo==2.0"})
    assert len(conflicts) == 1
    assert conflicts[0].name == "foo"
    assert [(p.source, p.version) for p in conflicts[0].pins] == [
        ("project", "1.0"),
        ("skill:a", "2.0"),
    ]


def test_conflict_matches_pep503_normalized_names() -> None:
    conflicts = find_pin_conflicts({"project": "Foo_Bar==1.0", "skill:a": "foo-bar==2.0"})
    assert [conflict.name for conflict in conflicts] == ["foo-bar"]


def test_identical_pins_from_two_sources_are_not_a_conflict() -> None:
    assert find_pin_conflicts({"project": "foo==1.0", "skill:a": "Foo==1.0"}) == []


def test_conflict_within_a_single_source_is_detected() -> None:
    conflicts = find_pin_conflicts({"project": "foo==1.0\nfoo==2.0"})
    assert len(conflicts) == 1
    assert [(p.source, p.version) for p in conflicts[0].pins] == [
        ("project", "1.0"),
        ("project", "2.0"),
    ]


def test_conflicts_are_sorted_by_package_name() -> None:
    conflicts = find_pin_conflicts({"project": "z==1\nz==2\na==1\na==2"})
    assert [conflict.name for conflict in conflicts] == ["a", "z"]


def test_no_sources_no_conflicts() -> None:
    assert find_pin_conflicts({}) == []


# ---------------------------------------------------------------------------
# PEP 440 version identity (catalog §4.3): dedupe and conflict bucketing compare
# versions with packaging semantics, not as strings. Auto-pin takes versions
# from wheel filenames (0.5) while manual text may spell them 0.5.0.
# ---------------------------------------------------------------------------


def test_effective_dedupes_pep440_equivalent_versions() -> None:
    # 1.0 and 1.0.0 are the same version: one line, first-seen spelling kept.
    assert effective_requirements("foo==1.0", ["foo==1.0.0"]) == "foo==1.0"
    assert effective_requirements("foo==1.0.0", ["foo==1.0"]) == "foo==1.0.0"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("1.0", "1.0.0"),
        ("0.5", "0.5.0"),
        ("1.0rc1", "1.0-rc1"),
        ("1.0rc1", "1.0_rc1"),
        ("1.0a1", "1.0alpha1"),
        ("1.0.post1", "1.0-post1"),
        ("1!1.0", "1!1.0.0"),
    ],
)
def test_equivalent_version_spellings_are_not_a_conflict(a: str, b: str) -> None:
    assert find_pin_conflicts({"project": f"foo=={a}", "skill:s": f"foo=={b}"}) == []


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("1.0", "2.0"),
        ("1!1.0", "2!1.0"),
        ("1.0", "1.0+local"),
        ("1.0rc1", "1.0"),
    ],
)
def test_distinct_pep440_versions_conflict(a: str, b: str) -> None:
    conflicts = find_pin_conflicts({"project": f"foo=={a}", "skill:s": f"foo=={b}"})
    assert len(conflicts) == 1
    assert conflicts[0].name == "foo"
    assert {pin.source for pin in conflicts[0].pins} == {"project", "skill:s"}


def test_extras_variants_of_the_same_version_are_not_a_conflict() -> None:
    # Distinct requirement lines, but the same version of the same package: no
    # version conflict. They still stay distinct in the effective union.
    assert find_pin_conflicts({"project": "foo[a]==1.0", "skill:s": "foo[b]==1.0"}) == []
    assert effective_requirements("foo[a]==1.0", ["foo[b]==1.0"]) == "foo[a]==1.0\nfoo[b]==1.0"


def test_non_pep440_version_falls_back_to_exact_spelling() -> None:
    # The strict validator accepts some spellings PEP 440 rejects; those match
    # only an identical spelling (mirrors check_coverage's InvalidVersion path).
    assert find_pin_conflicts({"project": "foo==abc", "skill:s": "foo==abc"}) == []
    assert len(find_pin_conflicts({"project": "foo==abc", "skill:s": "foo==abd"})) == 1
    assert effective_requirements("foo==abc", ["foo==abc"]) == "foo==abc"


@pytest.mark.parametrize("skill_name", ["token", "secret", "api_key"])
def test_format_pin_conflicts_keeps_legal_secret_like_names(skill_name: str) -> None:
    # A skill legally named like a secret keyword must keep its version in the
    # detail: it is composed only of validated names + versions, so generic
    # secret-pattern redaction would wrongly eat "skill:token==1.17.0".
    conflicts = find_pin_conflicts({"project": "six==1.16.0", f"skill:{skill_name}": "six==1.17.0"})
    detail = format_pin_conflicts(conflicts)
    assert "project==1.16.0" in detail
    assert f"skill:{skill_name}==1.17.0" in detail
    assert "***" not in detail


# ---------------------------------------------------------------------------
# Oversized versions (Q1): packaging raises a plain ValueError beyond Python's
# int() digit limit; the charset-only validator accepts them, so no path may
# raise. And the conflict detail is bounded (Q3).
# ---------------------------------------------------------------------------


def test_oversized_version_identity_and_conflicts_do_not_raise() -> None:
    big = "1" + "0" * 5000
    other = "2" + "0" * 5000
    # Exact-text fallback: identical oversized spellings dedupe / do not conflict.
    assert effective_requirements(f"foo=={big}", [f"foo=={big}"]) == f"foo=={big}"
    assert find_pin_conflicts({"project": f"foo=={big}", "skill:s": f"foo=={big}"}) == []
    # Distinct oversized spellings still conflict (opaque text identity).
    conflicts = find_pin_conflicts({"project": f"foo=={big}", "skill:s": f"foo=={other}"})
    assert len(conflicts) == 1
    assert conflicts[0].name == "foo"


def test_oversized_version_coverage_and_warnings_do_not_raise(tmp_path: Path) -> None:
    big = "1" + "0" * 5000
    # Unparseable -> unmatchable, reported as missing / warned, never raised.
    result = check_coverage(f"foo=={big}", tmp_path)
    assert not result.ok
    assert f"foo=={big}" in result.missing_direct
    warnings = offline_wheel_warnings(f"foo=={big}", tmp_path)
    assert any(f"foo=={big}" in warning for warning in warnings)


def test_format_pin_conflicts_bounds_many_conflicts() -> None:
    manual = "\n".join(f"pkg{i:03d}==1.0" for i in range(300))
    skill = "\n".join(f"pkg{i:03d}==2.0" for i in range(300))
    conflicts = find_pin_conflicts({"project": manual, "skill:s": skill})
    assert len(conflicts) == 300
    detail = format_pin_conflicts(conflicts)
    assert len(detail) <= _CONFLICT_DETAIL_LIMIT
    assert "more" in detail


def test_format_pin_conflicts_bounds_a_single_oversized_conflict() -> None:
    big = "1" + "0" * 5000
    conflicts = find_pin_conflicts({"project": f"foo=={big}", "skill:s": "foo==2.0"})
    assert len(conflicts) == 1
    detail = format_pin_conflicts(conflicts)
    assert len(detail) <= _CONFLICT_DETAIL_LIMIT
    # A lone oversized conflict is truncated, not counted as "N more" — there is
    # no second conflict to imply.
    assert detail.endswith("...[truncated]")
    assert "more" not in detail


def test_pathological_wheel_filename_is_invalid_not_a_raise() -> None:
    # A version beyond Python's int() digit limit makes packaging raise a plain
    # ValueError (not InvalidWheelFilename); the parse must treat it as invalid
    # so a wheelhouse scan can never raise on it.
    filename = "foo-" + "1" + "0" * 5000 + "-py3-none-any.whl"
    assert parse_wheel_filename(filename) is None
    assert not wheel_tag_compatible(filename)


# ---------------------------------------------------------------------------
# Wheel filename parse and tag compatibility (§4.5)
# ---------------------------------------------------------------------------


def test_parse_wheel_filename_plain() -> None:
    info = parse_wheel_filename("Foo_Bar-2.0-cp311-cp311-manylinux2014_x86_64.whl")
    assert info is not None
    assert info.name == "foo-bar"
    assert info.version == Version("2.0")
    assert info.tags == frozenset({Tag("cp311", "cp311", "manylinux2014_x86_64")})
    assert info.build is None


def test_parse_wheel_filename_with_build_tag() -> None:
    info = parse_wheel_filename("foo-1.0-1-cp311-cp311-manylinux2014_x86_64.whl")
    assert info is not None
    assert info.build == (1, "")
    assert info.version == Version("1.0")
    assert Tag("cp311", "cp311", "manylinux2014_x86_64") in info.tags


def test_parse_wheel_filename_expands_compressed_tags() -> None:
    info = parse_wheel_filename("six-1.17.0-py2.py3-none-any.whl")
    assert info is not None
    assert info.tags == frozenset({Tag("py2", "none", "any"), Tag("py3", "none", "any")})


@pytest.mark.parametrize(
    "filename",
    [
        "foo-1.0.tar.gz",
        "foo-1.0-cp311-cp311.whl",
        "foo-1.0-notabuild-cp311-cp311-manylinux2014_x86_64.whl",
        "foo.whl",
        # packaging (pip's own parser) rejects an underscore-escaped epoch:
        # the version must be valid PEP 440 as spelled in the filename.
        "foo-1_2.0-py3-none-any.whl",
    ],
)
def test_parse_wheel_filename_rejects_malformed(filename: str) -> None:
    assert parse_wheel_filename(filename) is None
    assert wheel_tag_compatible(filename) is False


@pytest.mark.parametrize(
    "filename",
    [
        "six-1.17.0-py2.py3-none-any.whl",
        "foo-1.0-py3-none-any.whl",
        "foo-1.0-cp311-cp311-manylinux2014_x86_64.whl",
        "foo-1.0-cp311-cp311-manylinux_2_28_x86_64.whl",
        "foo-1.0-cp311-none-any.whl",
        # abi3 wheels carry the MINIMUM cp tag: cp37 <= 3.11 is fine.
        "cryptography-42.0.0-cp37-abi3-manylinux_2_28_x86_64.whl",
        "foo-1.0-cp39-abi3-manylinux2014_x86_64.whl",
        "foo-1.0-cp311-abi3-manylinux2014_x86_64.whl",
        "foo-1.0-1-cp311-cp311-manylinux2014_x86_64.whl",
    ],
)
def test_wheel_tag_compatible_accepts(filename: str) -> None:
    assert wheel_tag_compatible(filename) is True


@pytest.mark.parametrize(
    "filename",
    [
        # abi3 with a cp312 minimum needs >=3.12, above the 3.11 runtime.
        "foo-1.0-cp312-abi3-manylinux2014_x86_64.whl",
        "foo-1.0-cp312-cp312-manylinux2014_x86_64.whl",
        "foo-1.0-cp311-cp311-musllinux_1_2_x86_64.whl",
        "foo-1.0-cp311-cp311-win_amd64.whl",
        "foo-1.0-cp311-cp311-macosx_11_0_arm64.whl",
        "foo-1.0-cp311-cp311-linux_x86_64.whl",
        "foo-1.0-py2-none-any.whl",
        "foo-1.0-cp310-cp310-manylinux2014_x86_64.whl",
        "not-a-wheel.txt",
    ],
)
def test_wheel_tag_compatible_rejects(filename: str) -> None:
    assert wheel_tag_compatible(filename) is False


# ---------------------------------------------------------------------------
# Coverage (§4.3): direct-pin wheel presence + offline closure dry-run
# ---------------------------------------------------------------------------


def _fake_pip_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_packages, "_pip_dry_run", lambda text, directory: ((), False))


def test_coverage_empty_requirements_is_ok(tmp_path: Path) -> None:
    assert check_coverage("", tmp_path).ok is True


def test_coverage_passes_with_a_compatible_wheel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "Foo_Bar-2.0-py3-none-any.whl").write_bytes(b"")
    _fake_pip_ok(monkeypatch)
    result = check_coverage("foo-bar==2.0", tmp_path)
    assert result.ok is True
    assert result.missing_direct == ()


def test_coverage_names_a_missing_direct_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _fake_pip_ok(monkeypatch)
    result = check_coverage("six==1.17.0", tmp_path)
    assert result.ok is False
    assert result.missing_direct == ("six==1.17.0",)


def test_coverage_rejects_a_wrong_abi_wheel_even_if_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "six-1.17.0-cp312-cp312-manylinux2014_x86_64.whl").write_bytes(b"")
    _fake_pip_ok(monkeypatch)
    result = check_coverage("six==1.17.0", tmp_path)
    assert result.missing_direct == ("six==1.17.0",)


def test_coverage_missing_wheelhouse_directory_reports_every_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_pip_ok(monkeypatch)
    result = check_coverage("six==1.17.0\nfoo==1.0", tmp_path / "gone")
    assert result.missing_direct == ("six==1.17.0", "foo==1.0")


def test_coverage_matches_local_version_by_pep440_equality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # pip spells local versions with a literal '+' in the filename; the old
    # hand-rolled '_' escape produced a filename pip itself cannot parse.
    (tmp_path / "foo-1.0+local-py3-none-any.whl").write_bytes(b"")
    _fake_pip_ok(monkeypatch)
    assert check_coverage("foo==1.0+local", tmp_path).ok is True


def test_coverage_matches_zero_padded_versions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "foo-0.5-py3-none-any.whl").write_bytes(b"")
    _fake_pip_ok(monkeypatch)
    # PEP 440: 0.5.0 == 0.5 — string comparison would miss this.
    assert check_coverage("foo==0.5.0", tmp_path).ok is True


def test_coverage_matches_prerelease_spellings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "foo-1.0rc1-py3-none-any.whl").write_bytes(b"")
    _fake_pip_ok(monkeypatch)
    assert check_coverage("foo==1.0-rc1", tmp_path).ok is True


def test_coverage_matches_epoch_versions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "foo-1!2.0-py3-none-any.whl").write_bytes(b"")
    _fake_pip_ok(monkeypatch)
    assert check_coverage("foo==1!2.0", tmp_path).ok is True


def test_coverage_rejects_invalid_wheel_filenames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "foo-1_2.0-py3-none-any.whl").write_bytes(b"")
    _fake_pip_ok(monkeypatch)
    result = check_coverage("foo==1!2.0", tmp_path)
    assert result.missing_direct == ("foo==1!2.0",)


def test_coverage_skips_the_dry_run_when_a_direct_wheel_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def fail_dry_run(text: str, directory: Path):
        raise AssertionError("dry-run must be skipped when a direct pin is missing")

    monkeypatch.setattr(python_packages, "_pip_dry_run", fail_dry_run)
    result = check_coverage("six==1.17.0", tmp_path)
    assert result.ok is False
    assert result.missing_direct == ("six==1.17.0",)


def test_coverage_dedupes_missing_direct_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _fake_pip_ok(monkeypatch)
    result = check_coverage("six==1.17.0\nSix==1.17.0", tmp_path)
    assert result.missing_direct == ("six==1.17.0",)


def test_coverage_carries_unresolved_closure_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "six-1.17.0-py3-none-any.whl").write_bytes(b"")
    monkeypatch.setattr(
        python_packages, "_pip_dry_run", lambda text, directory: (("transitive-dep",), True)
    )
    result = check_coverage("six==1.17.0", tmp_path)
    assert result.ok is False
    assert result.missing_direct == ()
    assert result.unresolved == ("transitive-dep",)


# ---------------------------------------------------------------------------
# The pip dry-run command itself (subprocess faked, flags asserted)
# ---------------------------------------------------------------------------


def _run_result(returncode: int, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr=stderr)


def test_pip_dry_run_uses_cross_target_flags_and_a_throwaway_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return _run_result(0)

    monkeypatch.setattr(python_packages.subprocess, "run", fake_run)
    unresolved, failed = python_packages._pip_dry_run("six==1.17.0", tmp_path)
    assert (unresolved, failed) == ((), False)
    command = captured["command"]
    assert isinstance(command, list)
    # Scrubbed environment: no inherited PIP_* could reintroduce an index.
    run_kwargs = captured["kwargs"]
    assert not any(key.startswith("PIP_") for key in run_kwargs["env"])
    assert "PATH" in run_kwargs["env"]
    assert run_kwargs["encoding"] == "utf-8"
    assert run_kwargs["errors"] == "replace"
    # Same cross-target flags as the fetch path; without them the host cp312
    # interpreter falsely rejects cp311 wheels.
    for flag in (
        "--dry-run",
        "--no-index",
        "--only-binary=:all:",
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
    ):
        assert flag in command
    assert command[command.index("--find-links") + 1] == str(tmp_path)
    # pip refuses cross-target install flags without --target; dry-run writes
    # nothing there (recorded adaptation).
    assert "--target" in command


def test_pip_dry_run_parses_unresolved_names_from_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    stderr = (
        "ERROR: Could not find a version that satisfies the requirement Foo_Bar==2.0 "
        "(from versions: none)\n"
        "ERROR: No matching distribution found for six==1.17.0\n"
    )
    monkeypatch.setattr(
        python_packages.subprocess, "run", lambda command, **kwargs: _run_result(1, stderr)
    )
    unresolved, failed = python_packages._pip_dry_run("six==1.17.0", tmp_path)
    assert failed is True
    assert unresolved == ("foo-bar", "six")


def test_pip_dry_run_failure_without_parseable_names_is_still_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        python_packages.subprocess, "run", lambda command, **kwargs: _run_result(1, "boom")
    )
    unresolved, failed = python_packages._pip_dry_run("six==1.17.0", tmp_path)
    assert (unresolved, failed) == ((), True)


def test_pip_dry_run_timeout_is_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def raise_timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(cmd=command, timeout=1)

    monkeypatch.setattr(python_packages.subprocess, "run", raise_timeout)
    assert python_packages._pip_dry_run("six==1.17.0", tmp_path) == ((), True)


def test_coverage_result_ok_requires_both_checks() -> None:
    assert CoverageResult().ok is True
    assert CoverageResult(missing_direct=("six==1.17.0",)).ok is False
    assert CoverageResult(pip_failed=True).ok is False
    # Unresolved names only ever accompany pip_failed; ok hinges on the flag.
    assert CoverageResult(unresolved=("x",), pip_failed=True).ok is False


# ---------------------------------------------------------------------------
# Auto-pin resolution and wheel fetch (§4.1 / §4.2)
# ---------------------------------------------------------------------------


#: The landed closure for the fixtures below: two direct requests (one with
#: extras) plus a transitive dependency that must NOT become a stored pin.
CLOSURE_WHEELS = [
    "Foo_Bar-2.1.0-py3-none-any.whl",
    "six-1.17.0-py2.py3-none-any.whl",
    "transitive_dep-0.5-py3-none-any.whl",
]


def test_direct_pins_from_wheels_selects_direct_and_normalizes() -> None:
    pins = python_packages.direct_pins_from_wheels("Foo_Bar[socks]>=2.0\nsix>=1.16", CLOSURE_WHEELS)
    assert [(pin.name, pin.version, pin.extras) for pin in pins] == [
        ("foo-bar", "2.1.0", ("socks",)),
        ("six", "1.17.0", ()),
    ]


def test_direct_pins_from_wheels_dedupes_identical_lines() -> None:
    pins = python_packages.direct_pins_from_wheels("six>=1.16\nsix<2", CLOSURE_WHEELS)
    assert len(pins) == 1


def test_direct_pins_from_wheels_missing_wheel_names_the_package() -> None:
    with pytest.raises(python_packages.ResolveError, match="no compatible wheel landed for six"):
        python_packages.direct_pins_from_wheels("six", ["Foo_Bar-2.1.0-py3-none-any.whl"])


def test_direct_pins_from_wheels_ambiguous_versions_are_an_error() -> None:
    with pytest.raises(python_packages.ResolveError, match="ambiguous resolved versions for six"):
        python_packages.direct_pins_from_wheels(
            "six",
            ["six-1.16.0-py2.py3-none-any.whl", "six-1.17.0-py2.py3-none-any.whl"],
        )


def test_pip_saved_regex_handles_both_landing_lines_and_path_styles() -> None:
    output = (
        "Collecting six\n"
        "Saved d:\\tmp\\wh\\six-1.17.0-py2.py3-none-any.whl\n"
        "  File was already downloaded /data/wheelhouse/Foo_Bar-2.1.0-py3-none-any.whl\n"
    )
    names = [Path(match.group(1)).name for match in python_packages._PIP_SAVED.finditer(output)]
    assert names == ["six-1.17.0-py2.py3-none-any.whl", "Foo_Bar-2.1.0-py3-none-any.whl"]


class _FakePipProcess:
    """asyncio.subprocess.Process stand-in for the fetch tests."""

    def __init__(
        self, returncode: int, stdout: str = "", stderr: str = "", *, hang: bool = False
    ) -> None:
        self.returncode: int | None = None if hang else returncode
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")
        self._hang = hang
        self.terminated = False
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._hang:
            await asyncio.sleep(30)
        return self._stdout, self._stderr

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        assert self.returncode is not None
        return self.returncode


def _patch_exec(monkeypatch: pytest.MonkeyPatch, factory) -> None:
    async def fake_exec(*command, **kwargs):
        return factory(list(command))

    monkeypatch.setattr(python_packages.asyncio, "create_subprocess_exec", fake_exec)


def _fake_download(wheel_names: list[str], *, already: bool = False):
    """Process factory: land the wheel files and print pip's landing lines."""

    def make(command: list[str]) -> _FakePipProcess:
        dest = Path(command[command.index("-d") + 1])
        lines = ["Collecting six"]
        for name in wheel_names:
            (dest / name).write_bytes(b"fake wheel")
            verb = "File was already downloaded" if already else "Saved"
            lines.append(f"{verb} {dest / name}")
        lines.append("Successfully downloaded six")
        return _FakePipProcess(0, stdout="\n".join(lines))

    return make


async def test_resolve_and_fetch_online_pins_direct_only_and_lands_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _patch_exec(monkeypatch, _fake_download(CLOSURE_WHEELS))
    result = await python_packages.resolve_and_fetch(
        "Foo_Bar[socks]>=2.0\nsix>=1.16",
        wheelhouse_dir=wheelhouse,
        index_url="https://mirror.example/simple",
    )
    assert result.pinned_text == "foo-bar[socks]==2.1.0\nsix==1.17.0"
    # The stored rewrite must pass strict validation (§4.1).
    assert validate_requirements(result.pinned_text) == result.pinned_text
    # The wheelhouse receives the FULL transitive closure.
    assert set(result.wheels) == set(CLOSURE_WHEELS)
    assert all((wheelhouse / name).is_file() for name in CLOSURE_WHEELS)
    assert any("Collecting six" in line for line in result.log_lines)


async def test_resolve_and_fetch_accepts_already_downloaded_wheels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pip skips re-downloading wheels already in -d; they are still resolved.
    wheelhouse = tmp_path / "wheelhouse"
    _patch_exec(monkeypatch, _fake_download(CLOSURE_WHEELS, already=True))
    result = await python_packages.resolve_and_fetch(
        "Foo_Bar[socks]>=2.0\nsix>=1.16",
        wheelhouse_dir=wheelhouse,
        index_url="https://mirror.example/simple",
    )
    assert result.pinned_text == "foo-bar[socks]==2.1.0\nsix==1.17.0"
    assert set(result.wheels) == set(CLOSURE_WHEELS)


async def test_resolve_and_fetch_uses_cross_target_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[list[str]] = []

    def make(command: list[str]) -> _FakePipProcess:
        captured.append(command)
        return _fake_download(["six-1.17.0-py2.py3-none-any.whl"])(command)

    _patch_exec(monkeypatch, make)
    await python_packages.resolve_and_fetch(
        "six>=1.16",
        wheelhouse_dir=tmp_path / "wheelhouse",
        index_url="https://mirror.example/simple",
    )
    command = captured[0]
    assert command[1:4] == ["-m", "pip", "download"]
    for flag in (
        "--isolated",
        "--no-input",
        "--disable-pip-version-check",
        "--only-binary=:all:",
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
    ):
        assert flag in command
    assert command[command.index("--index-url") + 1] == "https://mirror.example/simple"
    assert command[command.index("-d") + 1] == str(tmp_path / "wheelhouse")


async def test_resolve_and_fetch_failure_names_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stderr = "ERROR: No matching distribution found for sdist_only\n"
    _patch_exec(monkeypatch, lambda command: _FakePipProcess(1, stderr=stderr))
    with pytest.raises(python_packages.ResolveError, match="no compatible wheel for sdist-only"):
        await python_packages.resolve_and_fetch(
            "sdist_only", wheelhouse_dir=tmp_path, index_url="https://mirror.example/simple"
        )


async def test_resolve_and_fetch_sdist_only_rejection_names_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # --only-binary=:all: turns an sdist-only distribution into this error.
    stderr = (
        "ERROR: Could not find a version that satisfies the requirement Foo_Bar "
        "(from versions: none)\n"
    )
    _patch_exec(monkeypatch, lambda command: _FakePipProcess(1, stderr=stderr))
    with pytest.raises(python_packages.ResolveError, match="foo-bar"):
        await python_packages.resolve_and_fetch(
            "Foo_Bar", wheelhouse_dir=tmp_path, index_url="https://mirror.example/simple"
        )


async def test_resolve_and_fetch_generic_failure_carries_output_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Q1: the failure must carry pip's output so the deps log keeps the
    # detail, not just the one-line message.
    stderr = "ERROR: something went badly wrong\nmore detail here\n"
    _patch_exec(monkeypatch, lambda command: _FakePipProcess(1, stderr=stderr))
    with pytest.raises(python_packages.ResolveError, match="pip download failed") as excinfo:
        await python_packages.resolve_and_fetch(
            "six", wheelhouse_dir=tmp_path, index_url="https://mirror.example/simple"
        )
    assert any("something went badly wrong" in line for line in excinfo.value.log_lines)
    assert any("more detail here" in line for line in excinfo.value.log_lines)


async def test_resolve_and_fetch_timeout_kills_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(python_packages, "_FETCH_TIMEOUT_SECONDS", 0.05)
    procs: list[_FakePipProcess] = []

    def make(command: list[str]) -> _FakePipProcess:
        proc = _FakePipProcess(0, hang=True)
        procs.append(proc)
        return proc

    _patch_exec(monkeypatch, make)
    with pytest.raises(python_packages.ResolveError, match="timed out"):
        await python_packages.resolve_and_fetch(
            "six", wheelhouse_dir=tmp_path, index_url="https://mirror.example/simple"
        )
    assert procs[0].terminated is True


async def test_resolve_and_fetch_timeout_escalates_to_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M4: a child that ignores terminate() (returncode stays None) must be
    # killed after the grace period instead of hanging the timeout path.
    monkeypatch.setattr(python_packages, "_FETCH_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(python_packages, "_CHILD_GRACE_SECONDS", 0.05)

    class _StubbornProcess(_FakePipProcess):
        def terminate(self) -> None:
            self.terminated = True  # does NOT reap the child

        async def wait(self) -> int:
            if self.returncode is None:
                await asyncio.sleep(30)
            assert self.returncode is not None
            return self.returncode

    procs: list[_StubbornProcess] = []

    def make(command: list[str]) -> _StubbornProcess:
        proc = _StubbornProcess(0, hang=True)
        procs.append(proc)
        return proc

    _patch_exec(monkeypatch, make)
    with pytest.raises(python_packages.ResolveError, match="timed out"):
        await python_packages.resolve_and_fetch(
            "six", wheelhouse_dir=tmp_path, index_url="https://mirror.example/simple"
        )
    assert procs[0].terminated is True
    assert procs[0].killed is True


async def test_resolve_and_fetch_cancellation_kills_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Q2: shutdown cancellation must terminate the pip child, not leave it
    # running under a cancelled coroutine.
    procs: list[_FakePipProcess] = []
    started = asyncio.Event()

    def make(command: list[str]) -> _FakePipProcess:
        proc = _FakePipProcess(0, hang=True)
        procs.append(proc)
        started.set()
        return proc

    _patch_exec(monkeypatch, make)
    task = asyncio.create_task(
        python_packages.resolve_and_fetch(
            "six", wheelhouse_dir=tmp_path, index_url="https://mirror.example/simple"
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert procs[0].terminated is True


async def test_resolve_and_fetch_no_landing_lines_names_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pip "succeeds" but reports no landed wheel for the direct request.
    _patch_exec(monkeypatch, lambda command: _FakePipProcess(0))
    with pytest.raises(python_packages.ResolveError, match="no compatible wheel landed for six"):
        await python_packages.resolve_and_fetch(
            "six", wheelhouse_dir=tmp_path, index_url="https://mirror.example/simple"
        )


async def test_resolve_and_fetch_empty_input_skips_pip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def forbidden(*command, **kwargs):
        raise AssertionError("pip must not run for empty requirements")

    monkeypatch.setattr(python_packages.asyncio, "create_subprocess_exec", forbidden)
    result = await python_packages.resolve_and_fetch(
        "# comment only\n", wheelhouse_dir=tmp_path, index_url="https://mirror.example/simple"
    )
    assert result.pinned_text == ""


async def test_resolve_and_fetch_offline_rejects_ranges_without_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def forbidden(*command, **kwargs):
        raise AssertionError("offline mode must not run pip")

    monkeypatch.setattr(python_packages.asyncio, "create_subprocess_exec", forbidden)
    with pytest.raises(ValueError, match="invalid requirement line"):
        await python_packages.resolve_and_fetch("six>=1.16", wheelhouse_dir=tmp_path, index_url="")


async def test_resolve_and_fetch_offline_returns_pins_and_missing_wheel_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def forbidden(*command, **kwargs):
        raise AssertionError("offline mode must not run pip")

    monkeypatch.setattr(python_packages.asyncio, "create_subprocess_exec", forbidden)
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    (wheelhouse / "six-1.17.0-py2.py3-none-any.whl").write_bytes(b"fake")
    result = await python_packages.resolve_and_fetch(
        "Foo_Bar==2.0\nsix==1.17.0", wheelhouse_dir=wheelhouse, index_url=""
    )
    # Offline pins are PEP 503 normalised, same rendering as the online path.
    assert result.pinned_text == "foo-bar==2.0\nsix==1.17.0"
    assert result.wheels == ("six-1.17.0-py2.py3-none-any.whl",)
    # Warnings name the PEP 503 normalised pin.
    assert any("foo-bar==2.0" in line for line in result.log_lines)
    assert all(line.startswith("warning:") for line in result.log_lines)


async def test_resolve_and_fetch_offline_normalizes_sorts_and_dedupes(tmp_path: Path) -> None:
    result = await python_packages.resolve_and_fetch(
        "Six==1.17.0\nfoo_bar==2.0\nsix==1.17.0\n", wheelhouse_dir=tmp_path, index_url=""
    )
    assert result.pinned_text == "foo-bar==2.0\nsix==1.17.0"
    assert validate_requirements(result.pinned_text) == result.pinned_text


async def test_resolve_and_fetch_offline_missing_wheelhouse_warns_for_every_pin(
    tmp_path: Path,
) -> None:
    result = await python_packages.resolve_and_fetch(
        "six==1.17.0", wheelhouse_dir=tmp_path / "absent", index_url=""
    )
    assert result.wheels == ()
    assert len(result.log_lines) == 1
    assert "six==1.17.0" in result.log_lines[0]


def test_offline_wheel_warnings_scan(tmp_path: Path) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    (wheelhouse / "six-1.17.0-py2.py3-none-any.whl").write_bytes(b"fake")
    # Pure scan: no subprocess, normalised names, PEP 440 version equality.
    assert python_packages.offline_wheel_warnings("six==1.17.0", wheelhouse) == ()
    assert python_packages.offline_wheel_warnings("six==1.17", wheelhouse) == ()
    warnings = python_packages.offline_wheel_warnings("Foo_Bar==2.0\nsix==9.9", wheelhouse)
    assert warnings == (
        "no compatible wheel staged for foo-bar==2.0",
        "no compatible wheel staged for six==9.9",
    )
    # Duplicate input lines yield one warning per unique pin; extras variants
    # stay distinct so the offline ready summary count stays truthful.
    assert len(python_packages.offline_wheel_warnings("six==9.9\nsix==9.9", wheelhouse)) == 1
    assert len(python_packages.offline_wheel_warnings("six[a]==9.9\nsix[b]==9.9", wheelhouse)) == 2


def test_pip_env_allowlist_and_scrubbing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Q10: host proxy/TLS trust config passes; PIP_* overrides stay scrubbed.
    uppercase = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
    lowercase = ("http_proxy", "https_proxy", "no_proxy")
    for key in uppercase:
        monkeypatch.setenv(key, f"value-of-{key}")
    # Windows environment variables are case-insensitive, so the lowercase
    # variants cannot coexist with the uppercase ones there; the production
    # Linux host distinguishes them and the allowlist covers both spellings.
    if os.name != "nt":
        for key in lowercase:
            monkeypatch.setenv(key, f"value-of-{key}")
    monkeypatch.setenv("PIP_INDEX_URL", "https://evil.example/simple")
    monkeypatch.setenv("PIP_FIND_LINKS", "https://evil.example/wheels")
    monkeypatch.setenv("SECRET_TOKEN", "do-not-pass")
    env = python_packages._pip_env()
    for key in uppercase:
        assert env[key] == f"value-of-{key}"
    if os.name != "nt":
        for key in lowercase:
            assert env[key] == f"value-of-{key}"
    assert "PIP_INDEX_URL" not in env
    assert "PIP_FIND_LINKS" not in env
    assert "SECRET_TOKEN" not in env
