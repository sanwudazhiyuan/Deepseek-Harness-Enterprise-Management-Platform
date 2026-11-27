#!/usr/bin/env python3
"""Stage the offline wheelhouse from a *networked* host (catalog §4.1/§6.9).

The offline Linux target never reaches a package index. Its instances install
their per-project pins from a host directory (``DSHP_WHEELHOUSE_DIR``, default
``/data/wheelhouse``) mounted read-only at ``/data/wheelhouse``. This script
runs on a machine that *does* have network access, unions the **effective**
requirements of every project (manual ``python_requirements`` plus the pins of
enabled, active skills), and downloads matching wheels into that directory.

Target ABI: the runtime image is Debian bookworm **Python 3.11.2**, so wheels
are fetched for ``cp311`` / ``manylinux2014_x86_64`` /
``manylinux_2_28_x86_64`` / ``any``. A sync-host-native cp312 or musllinux
wheel would not install and is rejected by the ``--only-binary`` cross-target
flags below — the same flag set the start-time coverage check uses.

Coverage: the wheelhouse must satisfy each project's **full transitive
closure**, not just its direct pins. ``pip download`` resolves the closure and
writes every wheel it needs, so syncing from the union of effective
requirements covers it; keep the wheelhouse as the source of truth and re-run
this script after any requirement change.

Shipping: the image itself travels by ``docker save`` / ``docker load`` (see
the M6 acceptance note, Task 3); the wheelhouse is a separate directory an
operator copies to the offline host. Its size grows with the union's closure,
so ship it with the same release archive. If a wheel is missing after the
fact, the admin wheel-upload surface (M6 Task 6 / A4) is the offline
alternative to re-running this script.

Usage::

    # dry-run: print the union and the exact pip command, download nothing
    ./.venv/Scripts/python.exe scripts/sync_wheelhouse.py \\
        --requirements staging/requirements.txt --dry-run

    # union explicit files and the database, then download into the wheelhouse
    DSHP_DATABASE_URL=postgresql+asyncpg://... \\
    DSHP_WHEELHOUSE_DIR=/data/wheelhouse \\
    ./.venv/Scripts/python.exe scripts/sync_wheelhouse.py \\
        --requirements staging/extra.txt --from-db

``--requirements`` is repeatable. Input goes through the platform's strict
validator, so wildcard pins (``==1.*``) are rejected and inline comments are
stripped, exactly as for stored project requirements. Conflicting pins across
sources are reported on stderr and exit non-zero: a shared wheelhouse can
physically hold both versions, but the operator must decide before instances
start. Conflict coverage differs by kind: a single project's manual
requirements are also checked by the instance start gate, while conflicts
between projects or involving skill pins are **only** caught here until
catalog Part A5 extends the start gate to the same source set.
``--from-db`` performs read-only queries only.

Exit codes: ``0`` success (including a dry-run and an empty union); ``1``
conflicting pins, pip failure, database read failure, or a filesystem error;
``2`` usage or validation errors (missing input, unreadable/invalid
requirements, empty index URL or destination).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shlex
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from platform_api.services.python_packages import (
    Conflict,
    effective_requirements,
    find_pin_conflicts,
    parse_pins,
)
from platform_api.services.python_requirements import validate_requirements
from platform_core.db import make_engine, make_sessionmaker
from platform_core.models.catalog import Skill
from platform_core.models.projects import Project, ProjectSkill

#: Defaults mirror ``PlatformConfig.wheelhouse_dir`` / ``pip_index_url``
#: (platform_core/config.py). They are duplicated rather than loaded because
#: PlatformConfig requires mandatory secrets this script has no use for; keep
#: the two in sync if the config defaults change.
DEFAULT_WHEELHOUSE_DIR = "/data/wheelhouse"
DEFAULT_PIP_INDEX_URL = "https://pypi.tuna.tsinghua.edu.cn/simple"

#: The runtime image's interpreter ABI: Debian bookworm Python 3.11, x86_64.
TARGET_PYTHON_VERSION = "311"
TARGET_ABI = "cp311"
TARGET_PLATFORMS = ("manylinux2014_x86_64", "manylinux_2_28_x86_64", "any")

#: Placeholder printed by ``--dry-run`` in place of the transient union file.
UNION_FILE_PLACEHOLDER = "<union-requirements.txt>"


@dataclass(frozen=True)
class Union:
    """Result of unioning labelled requirement sources."""

    requirements: str
    """Effective pins, deduped and deterministically sorted (one per line)."""
    conflicts: tuple[Conflict, ...]
    """Packages pinned to differing versions anywhere in the sources."""
    pin_count: int
    """Number of distinct pins in :attr:`requirements`."""
    source_count: int
    """Labelled sources that contributed at least one line of text."""


def build_union(sources: Sequence[tuple[str, str]]) -> Union:
    """Union ``(label, requirements_text)`` pairs via the shared pin algebra.

    Every source is run through the platform's strict validator first, so the
    accepted syntax is exactly what the platform stores (wildcard pins
    rejected, inline/full-line comments stripped) and an invalid line is
    reported against the source that produced it. ``effective_requirements``
    then dedupes identical pins and sorts the output. Conflicting pins are not
    resolved — they are returned so the caller can block the sync.
    """
    labelled: dict[str, str] = {}
    normalised: list[tuple[str, str]] = []
    non_empty = 0
    for label, text in sources:
        try:
            validated = validate_requirements(text)
        except ValueError as exc:
            raise ValueError(f"{label}: {exc}") from exc
        # Duplicate labels (the same file passed twice) must still be visible
        # to conflict detection, so suffix them instead of overwriting.
        unique = label
        suffix = 2
        while unique in labelled:
            unique = f"{label}#{suffix}"
            suffix += 1
        labelled[unique] = validated
        normalised.append((unique, validated))
        if validated:
            non_empty += 1
    requirements = effective_requirements("", [text for _, text in normalised])
    return Union(
        requirements=requirements,
        conflicts=tuple(find_pin_conflicts(labelled)),
        pin_count=len(parse_pins(requirements)),
        source_count=non_empty,
    )


def format_conflicts(conflicts: Sequence[Conflict]) -> str:
    """One indented line per conflict: ``name: source==version, ...``."""
    return "\n".join(
        f"  {conflict.name}: " + ", ".join(f"{pin.source}=={pin.version}" for pin in conflict.pins)
        for conflict in conflicts
    )


def redact_index_url(url: str) -> str:
    """Drop the userinfo from an index URL for display (never print secrets)."""
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def display_command(command: Sequence[str], index_url: str) -> list[str]:
    """A copy of the pip argv with any index credential redacted."""
    redacted = redact_index_url(index_url)
    if redacted == index_url:
        return list(command)
    return [redacted if argument == index_url else argument for argument in command]


def build_pip_command(*, index_url: str, dest: Path, requirements_file: str) -> list[str]:
    """The cross-target ``pip download`` invocation (mirrors the fetch path)."""
    command = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--isolated",
        "--no-input",
        "--disable-pip-version-check",
        "--python-version",
        TARGET_PYTHON_VERSION,
        "--abi",
        TARGET_ABI,
    ]
    for platform in TARGET_PLATFORMS:
        command += ["--platform", platform]
    command += [
        "--only-binary=:all:",
        "--index-url",
        index_url,
        "-d",
        str(dest),
        "-r",
        requirements_file,
    ]
    return command


def _pip_env() -> dict[str, str]:
    """Ambient environment without ``PIP_*`` settings.

    ``--index-url`` is passed explicitly; inherited ``PIP_NO_INDEX`` or a
    private ``PIP_FIND_LINKS`` could otherwise redirect or break the fetch.
    Proxy variables and certificates stay intact.
    """
    return {key: value for key, value in os.environ.items() if not key.upper().startswith("PIP_")}


def _read_requirements_file(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


async def _collect_db_sources(database_url: str) -> list[tuple[str, str]]:
    """Read every project's effective requirement sources (read-only).

    Only enabled project-skill edges to active skills contribute. The
    ``Skill.requirements`` column arrives with catalog Part A1; until then the
    attribute is absent and ``getattr`` yields an empty text, so this script
    needs no edit when the column lands.
    """
    engine = make_engine(database_url)
    try:
        factory = make_sessionmaker(engine)
        async with factory() as session:
            projects = (
                (await session.execute(select(Project).order_by(Project.key))).scalars().all()
            )
            skill_rows = (
                await session.execute(
                    select(ProjectSkill.project_id, Skill)
                    .join(Skill, Skill.id == ProjectSkill.skill_id)
                    .where(
                        ProjectSkill.enabled.is_(True),
                        Skill.status == "active",
                    )
                    .order_by(Skill.name)
                )
            ).all()
            return _db_sources(projects, skill_rows)
    finally:
        await engine.dispose()


def _db_sources(
    projects: Sequence[Project],
    skill_rows: Sequence[tuple[uuid.UUID, Skill]],
) -> list[tuple[str, str]]:
    """Split the flat edge rows into per-project labelled sources."""
    project_keys = {project.id: project.key for project in projects}
    skill_sources: dict[uuid.UUID, list[tuple[str, str]]] = {}
    for project_id, skill in skill_rows:
        requirements = getattr(skill, "requirements", "") or ""
        # The project key keeps the label unambiguous when the same global
        # skill is enabled on several projects.
        label = f"skill:{project_keys.get(project_id, project_id)}:{skill.name}"
        skill_sources.setdefault(project_id, []).append((label, requirements))
    sources: list[tuple[str, str]] = []
    for project in projects:
        sources.append((f"project:{project.key}", project.python_requirements or ""))
        sources.extend(skill_sources.get(project.id, []))
    return sources


def load_db_sources(database_url: str) -> list[tuple[str, str]]:
    """Synchronous wrapper for the async read-only database collection."""
    return asyncio.run(_collect_db_sources(database_url))


def _effective_env(name: str, default: str) -> str:
    """Environment value with the documented default; empty is preserved."""
    return os.environ.get(name, default)


def _print_union(union: Union) -> None:
    print(f"effective requirements: {union.pin_count} pin(s) from {union.source_count} source(s)")
    if union.requirements:
        print(union.requirements)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Download the union of projects' effective Python requirements "
            "into the offline wheelhouse (run on a networked host)."
        ),
        epilog=(
            "exit codes: 0 success (including dry-run and an empty union); "
            "1 conflicting pins, pip failure, database read failure, or a "
            "filesystem error; 2 usage or validation error."
        ),
    )
    parser.add_argument(
        "--requirements",
        action="append",
        default=[],
        metavar="FILE",
        help="requirements file to union (repeatable; strict name==version pins)",
    )
    parser.add_argument(
        "--from-db",
        action="store_true",
        help="union every project's manual requirements and enabled active skills",
    )
    parser.add_argument(
        "--dest",
        default=_effective_env("DSHP_WHEELHOUSE_DIR", DEFAULT_WHEELHOUSE_DIR),
        metavar="DIR",
        help=(f"wheelhouse directory (default: DSHP_WHEELHOUSE_DIR or {DEFAULT_WHEELHOUSE_DIR})"),
    )
    parser.add_argument(
        "--index-url",
        default=_effective_env("DSHP_PIP_INDEX_URL", DEFAULT_PIP_INDEX_URL),
        metavar="URL",
        help=(f"package index (default: DSHP_PIP_INDEX_URL or {DEFAULT_PIP_INDEX_URL})"),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the union and the pip command without downloading",
    )
    args = parser.parse_args(argv)

    index_url = args.index_url.strip()
    if not index_url:
        print(
            "error: refusing an empty --index-url (sync needs a networked index; "
            "offline staging uses the admin wheel upload instead)",
            file=sys.stderr,
        )
        return 2
    if not args.dest.strip():
        print("error: --dest must name a wheelhouse directory", file=sys.stderr)
        return 2
    dest = Path(args.dest.strip())
    if not args.requirements and not args.from_db:
        print("error: pass --requirements and/or --from-db", file=sys.stderr)
        return 2

    sources: list[tuple[str, str]] = []
    for raw_path in args.requirements:
        path = Path(raw_path)
        try:
            text = _read_requirements_file(path)
        except FileNotFoundError:
            print(f"error: requirements file not found: {raw_path}", file=sys.stderr)
            return 2
        except (OSError, UnicodeDecodeError) as exc:
            print(f"error: cannot read {raw_path}: {exc}", file=sys.stderr)
            return 2
        sources.append((f"requirements:{raw_path}", text))

    if args.from_db:
        database_url = os.environ.get("DSHP_DATABASE_URL", "")
        if not database_url:
            print("error: --from-db requires DSHP_DATABASE_URL", file=sys.stderr)
            return 2
        try:
            db_sources = load_db_sources(database_url)
        except (SQLAlchemyError, OSError) as exc:
            print(f"error: database read failed: {exc}", file=sys.stderr)
            return 1
        print(f"database: read {len(db_sources)} project/skill source(s)")
        sources.extend(db_sources)

    try:
        union = build_union(sources)
    except ValueError as exc:
        print(f"error: invalid requirements: {exc}", file=sys.stderr)
        return 2

    _print_union(union)
    if union.conflicts:
        print(
            "error: conflicting pins across sources (a shared wheelhouse can "
            "hold both versions, but instances will refuse to start; a "
            "single project's manual conflicts are also blocked at start, "
            "while project/skill conflicts are caught only here until A5):",
            file=sys.stderr,
        )
        print(format_conflicts(union.conflicts), file=sys.stderr)
        return 1
    if not union.requirements:
        print("no requirements to download")
        return 0

    if args.dry_run:
        command = build_pip_command(
            index_url=index_url,
            dest=dest,
            requirements_file=UNION_FILE_PLACEHOLDER,
        )
        print("\npip command (replace the placeholder with a file holding the union above):")
        print(shlex.join(display_command(command, index_url)))
        return 0

    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"error: cannot create wheelhouse {dest}: {exc}", file=sys.stderr)
        return 1
    try:
        with tempfile.TemporaryDirectory(prefix="dshp-wheelhouse-sync-") as tmp:
            requirements_file = Path(tmp) / "requirements.txt"
            requirements_file.write_text(union.requirements + "\n", encoding="utf-8")
            command = build_pip_command(
                index_url=index_url,
                dest=dest,
                requirements_file=str(requirements_file),
            )
            print(
                f"\nrunning: {shlex.join(display_command(command, index_url))}",
                flush=True,
            )
            try:
                completed = subprocess.run(command, env=_pip_env(), check=False)
            except OSError as exc:
                print(f"error: cannot run pip: {exc}", file=sys.stderr)
                return 1
    except OSError as exc:
        print(f"error: cannot write the union requirements file: {exc}", file=sys.stderr)
        return 1
    if completed.returncode != 0:
        print(
            f"error: pip download failed with exit code {completed.returncode}",
            file=sys.stderr,
        )
        return 1
    print(f"wheelhouse synced: {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
