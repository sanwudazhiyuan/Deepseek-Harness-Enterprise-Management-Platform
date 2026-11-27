"""Skill package storage.

A skill arrives as a single ``SKILL.md`` upload. The file must carry YAML
frontmatter with a ``name`` and a ``description``; the name is what the dsh
runtime registers, so it is validated to be a plain path component as well.

Files are stored under ``<data_root>/skills/<skill_id>/<version>/SKILL.md`` so
a version bump never overwrites the previous package, and the platform can
mount the directory into an instance at ``/data/skills``.

Every path component that comes from a request is validated as a plain name.
Without that, a ``version`` such as ``../../etc`` would turn the upload into
an arbitrary-directory file write, and an absolute version would discard the
data root entirely.
"""

from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path

import yaml

FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
MAX_NAME_LENGTH = 128
MAX_VERSION_LENGTH = 64
#: Canonical cap for a single SKILL.md document, shared by the single-file
#: upload path and the zip manifest cap so the two never drift apart.
MAX_SKILL_BYTES = 2 * 1024 * 1024


def _require_plain_component(value: str, label: str, max_length: int) -> str:
    if not value or len(value) > max_length:
        raise ValueError(f"{label} must be 1-{max_length} characters")
    if "/" in value or "\\" in value or "\x00" in value or ":" in value or value in {".", ".."}:
        raise ValueError(f"{label} must be a plain path component")
    # Windows strips trailing dots and spaces from a path component, so
    # ".. " and "name." would resolve somewhere other than where they look.
    if value != value.strip() or value.endswith("."):
        raise ValueError(f"{label} must not have leading/trailing spaces or a trailing dot")
    return value


def validate_version(version: str) -> str:
    return _require_plain_component(version, "version", MAX_VERSION_LENGTH)


def validate_skill_markdown(content: str) -> dict[str, str]:
    """Return the validated ``name`` and ``description`` from the frontmatter.

    CRLF line endings are normalised to LF so Windows-authored files parse.
    Malformed YAML (parser/scanner/constructor errors) and excessive nesting
    are translated to ``ValueError`` with an actionable message, so every
    caller maps them to a 400 through its existing ``ValueError`` branch
    rather than letting them escape as a 500.
    """
    content = content.replace("\r\n", "\n")
    match = FRONTMATTER.match(content)
    if match is None:
        raise ValueError("SKILL.md must start with YAML frontmatter")
    try:
        data = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise ValueError("SKILL.md frontmatter is malformed YAML") from exc
    except RecursionError as exc:
        raise ValueError("SKILL.md frontmatter nesting is too deep") from exc
    if not isinstance(data, dict):
        raise ValueError("frontmatter must be a mapping")
    name = data.get("name")
    description = data.get("description")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("frontmatter.name is required")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("frontmatter.description is required")
    name = _require_plain_component(name.strip(), "frontmatter.name", MAX_NAME_LENGTH)
    return {"name": name, "description": description.strip()}


def store_skill(root: Path, skill_id: uuid.UUID, version: str, content: bytes) -> Path:
    target = root / str(skill_id) / validate_version(version)
    target.mkdir(parents=True, exist_ok=False)
    (target / "SKILL.md").write_bytes(content)
    return target


def remove_skill(root: Path, skill_id: uuid.UUID) -> None:
    target = root / str(skill_id)
    if target.exists():
        shutil.rmtree(target)
