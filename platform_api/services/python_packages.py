"""Pin algebra, offline coverage, and auto-pin resolution (catalog §4.1–§4.5).

This module owns the *pin algebra*, the offline coverage check, and the
async resolve/fetch step (``resolve_and_fetch``); the background task that
drives it and writes the database lives in ``skill_deps``.

* :func:`normalize_name` — PEP 503 name normalisation (``Foo_Bar`` ≡ ``foo-bar``).
* :func:`parse_pins` — parse strict-validated ``name==version`` lines.
* :func:`effective_requirements` — union of manual + skill pins, identical pins
  deduped, deterministic sorted output with normalised names. Version identity
  is PEP 440 (``packaging``), so ``1.0`` ≡ ``1.0.0``. Conflicting pins are *not*
  resolved here; they survive so :func:`find_pin_conflicts` can block the start.
* :func:`find_pin_conflicts` — packages pinned to more than one PEP 440 version
  across (or within) labelled sources.
* :func:`format_pin_conflicts` — unredacted ``name (source==version, ...)``
  detail shared by the start gate and the skill-enable gate (names/versions
  only, no secret material by construction).
* :data:`ENABLEABLE_DEPS_STATES` — the ``deps_state`` values (``none``/``ready``)
  that let a skill be enabled and contribute to the effective set.
* :func:`parse_wheel_filename` / :func:`wheel_tag_compatible` — PEP 427 filename
  parse (delegated to ``packaging``, the authoritative parser pip itself uses)
  and the runtime-ABI tag filter (§4.5). Direct-pin coverage matches versions
  with PEP 440 equality (``0.5`` ≡ ``0.5.0``, pre-release spellings, epochs,
  local versions), never string comparison.
* :func:`check_coverage` — (a) every direct pin has a tag-compatible wheel in
  the wheelhouse, (b) the full closure resolves offline via a pip dry-run with
  the same cross-target flags as the fetch path. Blocking; callers run it in
  ``asyncio.to_thread``.
* :func:`direct_pins_from_wheels` — match the DIRECTLY requested lines against
  the wheel filenames pip landed (§4.1 auto-pin scope).
* :func:`offline_wheel_warnings` — pure wheelhouse scan naming pins without a
  staged compatible wheel (§4.2 upload-response warnings).
* :func:`resolve_and_fetch` — online: ``pip download`` of the full transitive
  closure into the wheelhouse with the runtime cross-target flags, returning
  the strict-valid direct-pin rewrite; offline (empty index): strict-validate
  the already-pinned input and scan the wheelhouse, no subprocess. Async:
  the pip child runs under ``asyncio.create_subprocess_exec`` so shutdown
  cancellation terminates it instead of waiting out the fetch timeout.

Resolved versions come from the wheel filenames pip reports as ``Saved`` /
``File was already downloaded`` — the spec's "wheel filenames" option. The
``pip download --report`` alternative needs pip ≥ 25.1 (the project venv and
older ``python:3.12-slim`` images ship 24.x), so the filename path keeps one
code path across pip versions.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from packaging.tags import Tag
from packaging.utils import parse_wheel_filename as _packaging_parse_wheel
from packaging.version import Version

from platform_api.services.audit import redact
from platform_api.services.python_requirements import validate_requirements

_NAME_RUNS = re.compile(r"[-_.]+")

# Mirrors the strict validator's accepted shape (python_requirements.py):
# name[extras]==version. Input is assumed already strict-validated.
_PIN = re.compile(
    r"(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)"
    r"(?:\[(?P<extras>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
    r"(?:,[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)*)\])?"
    r"==(?P<version>[A-Za-z0-9!+._*-]+)"
)


def normalize_name(name: str) -> str:
    """PEP 503: lowercase, runs of ``-_.`` collapsed to a single ``-``."""
    return _NAME_RUNS.sub("-", name).lower()


@dataclass(frozen=True)
class Pin:
    name: str
    """PEP 503 normalised distribution name, without extras."""
    version: str
    line: str
    """The original (trimmed) requirement line."""
    extras: tuple[str, ...] = ()
    """Normalised, sorted extras (``foo[bar]==1`` -> ``("bar",)``)."""


def parse_pins(text: str) -> list[Pin]:
    """Parse strict-validated requirements text into pins.

    Blank and comment lines are skipped defensively; any other line that does
    not match the strict pin shape raises ``ValueError`` (callers validate
    before storing, so this should never fire in production).
    """
    pins: list[Pin] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _PIN.fullmatch(line)
        if match is None:
            raise ValueError(f"invalid requirement line: {line!r}")
        extras = tuple(
            sorted(normalize_name(extra) for extra in (match.group("extras") or "").split(","))
            if match.group("extras")
            else ()
        )
        pins.append(
            Pin(
                name=normalize_name(match.group("name")),
                version=match.group("version"),
                line=line,
                extras=extras,
            )
        )
    return pins


def _render_pin(pin: Pin) -> str:
    extras = f"[{','.join(pin.extras)}]" if pin.extras else ""
    return f"{pin.name}{extras}=={pin.version}"


#: ``deps_state`` values that let a skill be enabled and contribute to the
#: effective requirements set (catalog §3.2 / §4.3). ``none`` = no
#: requirements.txt; ``ready`` = pins stored and wheels available. A
#: ``pending``/``error`` skill is excluded so it can never poison the pin-based
#: effective set. Shared by the skill-enable gate and the start-time union.
ENABLEABLE_DEPS_STATES = frozenset({"none", "ready"})


def _parse_version(version: str) -> Version | None:
    """Parse a PEP 440 version, or ``None`` when it cannot be parsed.

    Catches ``ValueError``, not just ``InvalidVersion`` (a subclass): packaging
    also raises a plain ``ValueError`` for release/epoch numbers beyond Python's
    ``int()`` digit limit, which the charset-only strict validator still accepts.
    Shared by the identity, coverage and warning paths so an oversized spelling
    can never raise out of a start / enable / upload request.
    """
    try:
        return Version(version)
    except ValueError:
        return None


def _version_identity(version: str) -> Version | str:
    """PEP 440 identity for dedupe and conflict bucketing (catalog §4.3).

    Valid versions compare by ``packaging`` semantics — ``1.0`` ≡ ``1.0.0``,
    pre/post-release spellings, epochs — so equal versions dedupe and never
    conflict regardless of spelling (auto-pin reads versions from wheel
    filenames, manual text may spell them differently). A spelling that cannot
    be parsed falls back to its exact text, matching only an identical spelling,
    using the same InvalidVersion/ValueError guard as ``check_coverage`` (which
    instead treats an unparseable version as unmatchable). Local versions stay
    distinct per packaging (``1.0+local`` ≠ ``1.0``).
    """
    parsed = _parse_version(version)
    return version if parsed is None else parsed


def effective_requirements(manual: str, skill_requirements: Sequence[str] = ()) -> str:
    """Union of manual and skill pins, deduped and deterministically sorted.

    Identical pins (normalised name, extras, PEP 440 version) from two sources
    collapse to one line; output names are PEP 503 normalised. Version identity
    is packaging-based, so ``1.0`` and ``1.0.0`` dedupe; the first-seen spelling
    is kept, which is deterministic given the caller's source order. Conflicting
    pins are kept verbatim — conflict detection is :func:`find_pin_conflicts`'
    job, and the start path blocks on it before anything is written.
    """
    pins: dict[tuple[str, tuple[str, ...], Version | str], Pin] = {}
    for text in (manual, *skill_requirements):
        for pin in parse_pins(text):
            pins.setdefault((pin.name, pin.extras, _version_identity(pin.version)), pin)
    ordered = sorted(pins.values(), key=lambda pin: (pin.name, pin.version, pin.extras))
    return "\n".join(_render_pin(pin) for pin in ordered)


@dataclass(frozen=True)
class SourcePin:
    source: str
    version: str


@dataclass(frozen=True)
class Conflict:
    name: str
    """Normalised package name pinned to more than one version."""
    pins: tuple[SourcePin, ...]
    """The conflicting (source label, version) pairs, sorted."""


def find_pin_conflicts(sources: Mapping[str, str]) -> list[Conflict]:
    """Packages pinned to >1 PEP 440 version across (or within) labelled sources.

    ``sources`` maps a label (``"project"``, ``"skill:<name>"``, ...) to its
    requirements text. Version identity is packaging-based (``1.0`` ≡ ``1.0.0``),
    so equal versions repeated by several sources are not a conflict; only
    differing versions for the same normalised name are. Extras do not affect
    conflict detection — ``foo[a]==1.0`` and ``foo[b]==1.0`` are the same version
    of ``foo`` (they remain distinct lines in the effective union). Each source
    keeps its first-seen spelling in the reported detail.
    """
    # name -> version identity -> source -> first-seen spelled version.
    by_name: dict[str, dict[Version | str, dict[str, str]]] = {}
    for label, text in sources.items():
        for pin in parse_pins(text):
            groups = by_name.setdefault(pin.name, {})
            spellings = groups.setdefault(_version_identity(pin.version), {})
            spellings.setdefault(label, pin.version)
    conflicts: list[Conflict] = []
    for name in sorted(by_name):
        versions = by_name[name]
        if len(versions) <= 1:
            continue
        entries = sorted(
            (
                SourcePin(source=source, version=spelling)
                for group in versions.values()
                for source, spelling in group.items()
            ),
            key=lambda entry: (entry.source, entry.version),
        )
        conflicts.append(Conflict(name=name, pins=tuple(entries)))
    return conflicts


#: Upper bound on the conflict detail (admin 409 message / instance
#: ``error_detail``). Matches the start path's 2000-char ``error_detail``
#: truncation and ``admin_project_runtime.DIFF_LIMIT`` precedent, so a large
#: manual + skill requirements set cannot build a multi-hundred-KB body on the
#: event loop.
_CONFLICT_DETAIL_LIMIT = 2000


def format_pin_conflicts(conflicts: Sequence[Conflict]) -> str:
    """Error detail naming each conflicting package and its labelled sources.

    Shared by the instance start gate and the project skill-enable gate so the
    two report the same shape (``name (source==version, ...)``). Deliberately
    NOT redacted: the detail is composed solely of strict-validated package
    names, source labels and pin versions — no secret material by construction.
    Generic secret-pattern redaction would instead eat the version of a legal
    package/skill named e.g. ``token`` or ``secret`` (``skill:token==1.0`` matches
    the ``token=`` pattern), dropping the very sources §4.3 requires the detail
    to list. Redaction of genuinely secret-bearing text stays at its other call
    sites (fetch workspace / pip errors).

    Bounded to ``_CONFLICT_DETAIL_LIMIT`` characters: the leading conflicts that
    fit are kept and the remainder counted (``... and N more``); a single
    oversized conflict is truncated rather than allowed to blow the budget.
    """
    prefix = "conflicting python requirements: "
    parts = [
        f"{conflict.name} ("
        + ", ".join(f"{pin.source}=={pin.version}" for pin in conflict.pins)
        + ")"
        for conflict in conflicts
    ]
    full = prefix + "; ".join(parts)
    if len(full) <= _CONFLICT_DETAIL_LIMIT:
        return full
    # Reserve room for the "... and N more" suffix, then keep the leading
    # conflicts that fit within the remaining budget.
    budget = _CONFLICT_DETAIL_LIMIT - 64
    kept: list[str] = []
    used = len(prefix)
    for part in parts:
        separator = 2 if kept else 0
        if used + separator + len(part) > budget:
            break
        kept.append(part)
        used += separator + len(part)
    if kept:
        note = f"... and {len(parts) - len(kept)} more"
        detail = prefix + "; ".join(kept) + "; " + note
    else:
        # Not even one conflict fits: hard-truncate the first. Use a truncation
        # marker, not "N more" — the truncated conflict is the only one, so a
        # remainder count would imply a second conflict that does not exist.
        suffix = "...[truncated]"
        detail = (prefix + parts[0])[: _CONFLICT_DETAIL_LIMIT - len(suffix)] + suffix
    return detail[:_CONFLICT_DETAIL_LIMIT]


@dataclass(frozen=True)
class WheelInfo:
    name: str
    """PEP 503 normalised distribution name from the filename."""
    version: Version
    """Parsed PEP 440 version; compare with ``==``, never as a string."""
    tags: frozenset[Tag]
    """Expanded tag set (compressed ``py2.py3`` etc. become separate tags)."""
    build: tuple[int, str] | None = None


def parse_wheel_filename(filename: str) -> WheelInfo | None:
    """PEP 427 parse delegated to ``packaging`` (pip's own parser).

    Returns ``None`` for anything packaging rejects: wrong extension, wrong
    field count, a non-numeric build tag, or a version that is not valid
    PEP 440 as spelled in the filename. Catches ``ValueError`` (of which
    ``InvalidWheelFilename`` is a subclass) so a pathological version beyond
    Python's ``int()`` digit limit — which raises a plain ``ValueError`` — is
    treated as invalid rather than escaping out of a wheelhouse scan.
    """
    try:
        name, version, build, tags = _packaging_parse_wheel(filename)
    except ValueError:
        return None
    return WheelInfo(
        name=name,
        version=version,
        tags=tags,
        build=build if len(build) == 2 else None,
    )


_CP_TAG = re.compile(r"cp3(\d+)")


def _tag_compatible(tag: Tag) -> bool:
    if tag.abi not in {"cp311", "abi3", "none"}:
        return False
    if tag.platform != "any" and not tag.platform.startswith("manylinux"):
        return False
    if tag.interpreter in {"cp311", "py3", "none"}:
        return True
    # abi3 wheels carry the MINIMUM cp tag: cp37-abi3 runs on 3.11, but
    # cp312-abi3 needs >=3.12 and is rejected.
    match = _CP_TAG.fullmatch(tag.interpreter)
    return match is not None and tag.abi == "abi3" and int(match.group(1)) <= 11


def wheel_tag_compatible(filename: str) -> bool:
    """§4.5 tag filter for the cp311 manylinux runtime.

    Accept abi ``cp311``/``abi3``/``none``; platform ``manylinux*``/``any``;
    python ``cp311``/``py3``/``py2.py3``/``none``, or ``cp3X`` with X ≤ 11 when
    the abi is ``abi3``. ``musllinux``/``win*``/``macosx*``/plain ``linux``,
    non-abi3 ``cp312`` and a bare ``py2`` are rejected. A compressed tag set
    is compatible when ANY expanded tag is (pip picks the matching one), so
    ``py2.py3-none-any`` passes via its ``py3`` tag. Invalid filenames are
    incompatible.
    """
    info = parse_wheel_filename(filename)
    if info is None:
        return False
    return any(_tag_compatible(tag) for tag in info.tags)


@dataclass(frozen=True)
class CoverageResult:
    missing_direct: tuple[str, ...] = ()
    """Direct pins (``name==version``) with no tag-compatible wheel."""
    unresolved: tuple[str, ...] = ()
    """Package names pip could not resolve offline (best-effort parse)."""
    pip_failed: bool = False
    """The pip dry-run itself failed (even if no names could be parsed)."""

    @property
    def ok(self) -> bool:
        return not self.missing_direct and not self.pip_failed


_PIP_NO_MATCH = re.compile(r"No matching distribution found for (\S+)")
_PIP_NO_VERSION = re.compile(r"Could not find a version that satisfies the requirement (\S+)")
_REQ_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")

#: The dry-run only resolves metadata from local wheels; two minutes is far
#: beyond any realistic closure and keeps a wedged pip from pinning the start.
_PIP_TIMEOUT_SECONDS = 120


#: Host network/TLS trust configuration pip needs to reach the mirror through
#: a corporate proxy or a private CA. These are host settings, not platform
#: secrets; everything else (notably every ``PIP_*`` override) stays scrubbed.
_PIP_ENV_PASSTHROUGH = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)


def _pip_env() -> dict[str, str]:
    """Minimal subprocess environment: no inherited ``PIP_*`` overrides.

    An ambient ``PIP_INDEX_URL``/``PIP_FIND_LINKS`` could silently reintroduce
    network access into the offline check, so only the variables pip needs to
    run at all are passed through, plus the host proxy/TLS trust allowlist.
    """
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", os.environ.get("USERPROFILE", "")),
    }
    for key in _PIP_ENV_PASSTHROUGH:
        if key in os.environ:
            env[key] = os.environ[key]
    if os.name == "nt":
        env["SystemRoot"] = os.environ.get("SystemRoot", r"C:\Windows")
        # tempfile (used by pip even with --no-cache-dir) probes these.
        for key in ("TEMP", "TMP"):
            if key in os.environ:
                env[key] = os.environ[key]
    return env


#: The runtime cross-target flags (§4.1/§4.5), shared by the fetch and the
#: offline coverage dry-run so the two can never drift apart.
_PIP_TARGET_FLAGS = [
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
]


def _pip_failure_names(output: str) -> tuple[str, ...]:
    """Best-effort package names from pip's no-match/no-version errors."""
    names: set[str] = set()
    for pattern in (_PIP_NO_MATCH, _PIP_NO_VERSION):
        for match in pattern.finditer(output):
            name_match = _REQ_NAME.match(match.group(1))
            if name_match is not None:
                names.add(normalize_name(name_match.group(0)))
    return tuple(sorted(names))


def _pip_dry_run(requirements_text: str, wheelhouse_dir: Path) -> tuple[tuple[str, ...], bool]:
    """Resolve the full closure offline; return (unresolved names, failed).

    Uses the SAME cross-target flags as the fetch path (§4.1): without them
    the host interpreter (cp312) would falsely reject cp311 wheels. pip
    refuses ``--python-version``/``--abi``/``--platform`` on ``install``
    without ``--target``, so a throwaway target directory is supplied; with
    ``--dry-run`` nothing is written to it.
    """
    with tempfile.TemporaryDirectory(prefix="dshp-coverage-") as tmp:
        requirements_file = Path(tmp) / "requirements.txt"
        requirements_file.write_text(requirements_text + "\n", encoding="utf-8")
        command = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--dry-run",
            "--no-index",
            "--find-links",
            str(wheelhouse_dir),
            *_PIP_TARGET_FLAGS,
            "--target",
            str(Path(tmp) / "target"),
            "--disable-pip-version-check",
            "--no-input",
            "--no-cache-dir",
            "-r",
            str(requirements_file),
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_pip_env(),
                timeout=_PIP_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return (), True
    if result.returncode == 0:
        return (), False
    return _pip_failure_names(f"{result.stdout}\n{result.stderr}"), True


def check_coverage(requirements_text: str, wheelhouse_dir: Path) -> CoverageResult:
    """§4.3 coverage: direct-pin wheel presence + offline closure resolution.

    Blocking (directory scan + pip subprocess); the instance service runs it
    via ``asyncio.to_thread``. A missing wheelhouse directory is not special-
    cased: every direct pin comes back missing. The closure dry-run only runs
    when every direct pin already has a compatible wheel.
    """
    pins = parse_pins(requirements_text)
    if not pins:
        return CoverageResult()
    wheels = [info for _, info in _compatible_wheels(wheelhouse_dir)]
    missing: list[str] = []
    for pin in pins:
        wanted = _parse_version(pin.version)
        if wanted is None:
            # Validator-charset-valid but not PEP 440: no wheel can match.
            missing.append(f"{pin.name}=={pin.version}")
            continue
        # PEP 440 equality, not string equality: 0.5 == 0.5.0, 1.0-rc1 ==
        # 1.0rc1, epochs and local versions compare semantically.
        if not any(wheel.name == pin.name and wheel.version == wanted for wheel in wheels):
            missing.append(f"{pin.name}=={pin.version}")
    if missing:
        # Fast-fail: a missing direct wheel already fails coverage; the
        # closure dry-run cannot change the outcome, so skip the subprocess.
        # dict.fromkeys dedupes while keeping first-seen (pin) order.
        return CoverageResult(missing_direct=tuple(dict.fromkeys(missing)))
    unresolved, pip_failed = _pip_dry_run(requirements_text, wheelhouse_dir)
    return CoverageResult(
        missing_direct=(),
        unresolved=unresolved,
        pip_failed=pip_failed,
    )


# ---------------------------------------------------------------------------
# Auto-pin resolution and wheel fetch (§4.1 / §4.2)
# ---------------------------------------------------------------------------


class ResolveError(ValueError):
    """Resolution or wheel fetch failed.

    The message names the offending package(s) when pip's output identifies
    them (e.g. an sdist-only distribution under ``--only-binary=:all:``).
    ``log_lines`` carries the bounded pip output tail so the caller can put
    the failure detail in the deps log, not just the one-line message.
    """

    def __init__(self, message: str, *, log_lines: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.log_lines = tuple(log_lines)


@dataclass(frozen=True)
class PinnedResult:
    pinned_text: str
    """Direct-pin rewrite (``name==version``, PEP 503 names); strict-valid."""
    wheels: tuple[str, ...] = ()
    """Wheel filenames, per branch: ONLINE the full transitive closure this
    fetch landed; OFFLINE every tag-compatible wheel staged in the shared
    wheelhouse (not just this skill's pins — the wheelhouse is shared)."""
    log_lines: tuple[str, ...] = ()
    """Raw progress/warning lines for the deps log; the caller bounds/redacts.
    Offline these are exactly the missing-wheel warnings, one per uncovered
    pin."""


#: Leading ``name[extras]`` of a validated requirement line (the specifier
#: tail is irrelevant here — pip already resolved it to a landed wheel).
_REQ_HEAD = re.compile(
    r"(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)"
    r"(?:\[(?P<extras>[^\]]+)\])?"
)
#: pip's per-file landing lines: a fresh download and a wheel already present
#: in ``-d`` (pip skips re-downloading it, but it IS the resolved version).
_PIP_SAVED = re.compile(r"^\s*(?:Saved|File was already downloaded) (.+?)\s*$", re.MULTILINE)


def direct_pins_from_wheels(requirements_text: str, wheel_filenames: Sequence[str]) -> list[Pin]:
    """Direct pins by matching requested lines against landed wheel filenames.

    Only the DIRECTLY requested lines become pins (§4.1): the transitive
    closure lands in the wheelhouse but never in the stored text. Each direct
    name must match exactly one resolved version among the landed wheels;
    names are PEP 503 normalised and extras sorted/normalised. Identical pins
    are deduped; output is sorted by name.
    """
    infos = [
        info
        for info in (parse_wheel_filename(filename) for filename in wheel_filenames)
        if info is not None
    ]
    pins: dict[tuple[str, tuple[str, ...], str], Pin] = {}
    for raw_line in requirements_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _REQ_HEAD.match(line)
        if match is None:  # pragma: no cover - input is validator-checked
            raise ResolveError(f"cannot parse requirement line: {line!r}")
        name = normalize_name(match.group("name"))
        extras = tuple(
            sorted(normalize_name(extra) for extra in match.group("extras").split(","))
            if match.group("extras")
            else ()
        )
        matches = [info for info in infos if info.name == name]
        if not matches:
            raise ResolveError(f"no compatible wheel landed for {name}")
        versions = {info.version for info in matches}
        if len(versions) > 1:
            raise ResolveError(f"ambiguous resolved versions for {name}")
        version = str(matches[0].version)
        pin = Pin(name=name, version=version, line=line, extras=extras)
        pins.setdefault((pin.name, pin.extras, pin.version), pin)
    return sorted(pins.values(), key=lambda pin: (pin.name, pin.version, pin.extras))


def _compatible_wheels(wheelhouse_dir: Path) -> list[tuple[str, WheelInfo]]:
    """(filename, parsed info) for every tag-compatible wheel in the directory.

    Each filename is parsed once; the tag filter is the same one
    :func:`wheel_tag_compatible` applies.
    """
    wheels: list[tuple[str, WheelInfo]] = []
    if wheelhouse_dir.is_dir():
        for entry in sorted(wheelhouse_dir.iterdir()):
            if not entry.is_file():
                continue
            info = parse_wheel_filename(entry.name)
            if info is not None and any(_tag_compatible(tag) for tag in info.tags):
                wheels.append((entry.name, info))
    return wheels


#: Large transitive closures can take minutes on a slow mirror; ten minutes
#: bounds a wedged fetch (the deps watchdog uses the same horizon).
_FETCH_TIMEOUT_SECONDS = 600
#: Keep only the tail of pip's output; the deps log is bounded anyway.
_OUTPUT_TAIL_LINES = 200


def _missing_wheel_warnings(
    requirements_text: str, wheels: Sequence[tuple[str, WheelInfo]]
) -> list[str]:
    """Pins with no tag-compatible wheel among ``wheels`` (PEP 440 equality).

    One warning per unique pin (name, extras, version) — duplicate input
    lines must not inflate the count, and extras variants stay distinct so
    the offline ready summary (pin count minus warnings) stays truthful.
    """
    warnings: dict[tuple[str, tuple[str, ...], str], str] = {}
    for pin in parse_pins(requirements_text):
        key = (pin.name, pin.extras, pin.version)
        if key in warnings:
            continue
        wanted = _parse_version(pin.version)
        if wanted is None or not any(
            info.name == pin.name and info.version == wanted for _, info in wheels
        ):
            warnings[key] = f"no compatible wheel staged for {pin.name}=={pin.version}"
    return list(warnings.values())


def offline_wheel_warnings(requirements_text: str, wheelhouse_dir: Path) -> tuple[str, ...]:
    """§4.2 upload warnings: pins lacking a staged tag-compatible wheel.

    Pure directory scan (no subprocess); the upload endpoint runs it via
    ``asyncio.to_thread``. Input is assumed strict-validated; names in the
    messages are PEP 503 normalised.
    """
    return tuple(_missing_wheel_warnings(requirements_text, _compatible_wheels(wheelhouse_dir)))


def _offline_result(requirements_text: str, wheelhouse_dir: Path) -> PinnedResult:
    """Offline branch (§4.2): strict pins only, no subprocess.

    Raises ``ValueError`` when the input is not already strictly pinned.
    The returned pins are PEP 503 normalised (same rendering as the online
    path). Wheels must be pre-staged; a pin without a compatible wheel
    produces a warning line, not an error — the start-time coverage check
    (§4.3) stays authoritative.
    """
    text = validate_requirements(requirements_text)
    wheels = _compatible_wheels(wheelhouse_dir)
    pins = sorted(
        {(pin.name, pin.extras, pin.version): pin for pin in parse_pins(text)}.values(),
        key=lambda pin: (pin.name, pin.version, pin.extras),
    )
    return PinnedResult(
        pinned_text="\n".join(_render_pin(pin) for pin in pins),
        wheels=tuple(filename for filename, _ in wheels),
        log_lines=tuple(f"warning: {w}" for w in _missing_wheel_warnings(text, wheels)),
    )


#: Grace between terminate() and kill() when stopping the pip child.
_CHILD_GRACE_SECONDS = 5


async def _stop_child(proc: asyncio.subprocess.Process) -> None:
    """Terminate (then kill) a pip child so shutdown does not wait on it.

    Called from the timeout and cancellation paths. A second cancellation
    arriving while this helper waits is absorbed so the kill still completes;
    what happens next depends on the caller's branch:

    * TIMEOUT branch: the absorbed cancellation lets the caller proceed to
      raise ``ResolveError`` — the kill completes and the timeout outcome
      stays correct.
    * CANCELLATION branch: the caller re-raises the original
      ``CancelledError`` after the child is dead.
    """
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=_CHILD_GRACE_SECONDS)
        return
    except TimeoutError:
        pass
    except asyncio.CancelledError:
        pass
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(asyncio.CancelledError):
        await proc.wait()


def _prepare_workspace(
    wheelhouse_dir: Path, text: str
) -> tuple[tempfile.TemporaryDirectory[str], Path]:
    """Blocking workspace setup (run via ``asyncio.to_thread``): wheelhouse
    directory, throwaway temp dir, and the requirements file pip reads."""
    wheelhouse_dir.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.TemporaryDirectory(prefix="dshp-resolve-")
    requirements_file = Path(tmp.name) / "requirements.txt"
    requirements_file.write_text(text + "\n", encoding="utf-8")
    return tmp, requirements_file


async def resolve_and_fetch(
    requirements_text: str, *, wheelhouse_dir: Path, index_url: str
) -> PinnedResult:
    """Resolve requirements to direct pins and fetch the full wheel closure.

    Online: ``pip download`` with the runtime cross-target flags (cp311 /
    manylinux2014 / manylinux_2_28 / any, wheels only) into ``wheelhouse_dir``;
    the landed wheel filenames pip reports become the direct-pin rewrite, and
    the wheelhouse receives the full transitive closure. Offline (empty
    ``index_url``): the input must already be strictly pinned; the wheelhouse
    is scanned and missing wheels are reported as warnings.

    Async: the pip child runs under ``asyncio.create_subprocess_exec`` with a
    600 s ``asyncio.wait_for`` horizon; on timeout OR cancellation the child
    is terminated (then killed) before propagating, so app shutdown never
    waits out the fetch. Raises ``ResolveError`` (a ``ValueError``) on any
    failure — including workspace filesystem errors — naming the package
    when pip's output identifies it and carrying the output tail in
    ``log_lines``; the offline strict validator's ``ValueError`` propagates
    unchanged.
    """
    if not index_url:
        return await asyncio.to_thread(_offline_result, requirements_text, wheelhouse_dir)
    text = validate_requirements(requirements_text, allow_ranges=True)
    if not text:
        return PinnedResult(pinned_text="")
    try:
        tmp, requirements_file = await asyncio.to_thread(_prepare_workspace, wheelhouse_dir, text)
    except OSError as exc:
        raise ResolveError(f"cannot prepare the fetch workspace: {redact(str(exc))}") from exc
    with tmp:
        command = [
            sys.executable,
            "-m",
            "pip",
            "download",
            *_PIP_TARGET_FLAGS,
            "--index-url",
            index_url,
            "--isolated",
            "--no-input",
            "--disable-pip-version-check",
            "--no-cache-dir",
            "-d",
            str(wheelhouse_dir),
            "-r",
            str(requirements_file),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_pip_env(),
            )
        except OSError as exc:
            raise ResolveError(f"cannot run pip: {redact(str(exc))}") from exc
        try:
            stdout_raw, stderr_raw = await asyncio.wait_for(
                proc.communicate(), timeout=_FETCH_TIMEOUT_SECONDS
            )
        except TimeoutError as exc:
            await _stop_child(proc)
            raise ResolveError(f"pip download timed out after {_FETCH_TIMEOUT_SECONDS}s") from exc
        except asyncio.CancelledError:
            # Shutdown (or a superseding retry): kill the child NOW instead
            # of leaving it running under a cancelled coroutine.
            await _stop_child(proc)
            raise
        output = (
            stdout_raw.decode("utf-8", errors="replace")
            + "\n"
            + stderr_raw.decode("utf-8", errors="replace")
        )
        log_lines = tuple(output.splitlines()[-_OUTPUT_TAIL_LINES:])
        if proc.returncode != 0:
            names = _pip_failure_names(output)
            if names:
                raise ResolveError(
                    "no compatible wheel for " + ", ".join(names), log_lines=log_lines
                )
            raise ResolveError(
                "pip download failed; see the deps log for details", log_lines=log_lines
            )

    # The resolved closure is exactly what pip reports as landed: "Saved" for
    # fresh downloads, "File was already downloaded" for wheels already in -d
    # (pip skips the transfer but the file IS the resolved version). Basenames
    # normalise the host path separators pip prints on each platform.
    landed = tuple(
        dict.fromkeys(Path(match.group(1)).name for match in _PIP_SAVED.finditer(output))
    )
    missing = [filename for filename in landed if not (wheelhouse_dir / filename).is_file()]
    if missing:
        raise ResolveError(
            "wheels did not land in the wheelhouse: " + ", ".join(missing), log_lines=log_lines
        )
    pins = direct_pins_from_wheels(text, landed)
    pinned_text = "\n".join(_render_pin(pin) for pin in pins)
    try:
        # The stored rewrite MUST pass strict validation (§4.1); a resolution
        # that cannot produce one is a resolver bug, surfaced as a deps error.
        pinned_text = validate_requirements(pinned_text)
    except ValueError as exc:
        raise ResolveError(f"resolved pins failed strict validation: {exc}") from exc
    return PinnedResult(pinned_text=pinned_text, wheels=landed, log_lines=log_lines)
