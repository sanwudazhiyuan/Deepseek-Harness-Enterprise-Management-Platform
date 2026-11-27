"""Admin API for offline wheel uploads into the shared wheelhouse (catalog §4.2).

This is the offline staging path for hosts with no PyPI access: an admin
uploads a zip of already-built ``.whl`` files and they land in
``PlatformConfig.wheelhouse_dir``, the directory instances mount read-only at
start. Skill packages and wheels are two separate calls in either order.

Validation lives in :mod:`platform_api.services.wheel_packages`: the whole
archive is checked (safe root-level ``.whl`` names, no traversal/symlinks/
duplicates, ``wheel_tag_compatible``) before the wheelhouse is touched, so an
upload with any bad entry is rejected fail-closed and writes nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, File, Request, UploadFile
from packaging.version import Version
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services import wheel_packages
from platform_api.services.audit import record
from platform_api.services.python_packages import (
    WheelInfo,
    parse_pins,
    parse_wheel_filename,
    wheel_tag_compatible,
)
from platform_api.services.skills import _require_plain_component
from platform_api.services.wheel_packages import (
    WheelPackageError,
    WheelPackageTooLarge,
    store_wheels,
    validate_wheel_package,
)
from platform_core.errors import ApiError
from platform_core.models import Skill

router = APIRouter(prefix="/api/admin/wheels", tags=["admin-catalog"])

_WHEEL_SUFFIX = ".whl"
_MAX_FILENAME_LENGTH = 255

#: ``(skill name, normalised pin name, pin version spelling)`` for every pin
#: stored on an enabled skill.
PinReference = tuple[str, str, str]


def _python_tag(filename: str) -> str:
    """The python tag component of a PEP 427 filename (best effort).

    Distribution and version fields cannot contain ``-`` (PEP 427 normalises
    them to ``_``), so the last three fields are always python-abi-platform.
    """
    stem = filename[: -len(_WHEEL_SUFFIX)] if filename.endswith(_WHEEL_SUFFIX) else filename
    parts = stem.split("-")
    return parts[-3] if len(parts) >= 5 else ""


def _pins_from_skills(rows: Sequence[tuple[str, str]]) -> list[PinReference]:
    """Flatten enabled skills' stored pins; malformed text is skipped.

    ``requirements`` is only committed after strict validation, but a defensive
    skip keeps one bad historical row from making the whole list endpoint fail.
    """
    pins: list[PinReference] = []
    for skill_name, requirements in rows:
        if not requirements:
            continue
        try:
            parsed = parse_pins(requirements)
        except ValueError:
            continue
        pins.extend((skill_name, pin.name, pin.version) for pin in parsed)
    return pins


def _pin_matches(pin_name: str, pin_version: str, info: WheelInfo) -> bool:
    """PEP 440 version identity, never string comparison (``0.5`` ≡ ``0.5.0``)."""
    if pin_name != info.name:
        return False
    try:
        return Version(pin_version) == info.version
    except ValueError:
        # Charset-valid but unparseable version: it can match no real wheel.
        return False


def _referenced_by(pins: Sequence[PinReference], info: WheelInfo) -> list[str]:
    return sorted({skill for skill, name, version in pins if _pin_matches(name, version, info)})


def _scan_wheels(wheelhouse: Path, pins: Sequence[PinReference]) -> list[dict[str, object]]:
    """Describe every ``.whl`` file in the wheelhouse; blocking directory scan.

    A filename ``packaging`` cannot parse stays visible (with empty package and
    version and ``compatible`` false) so an admin can remove it; it can be
    referenced by no pin because no identity can be derived from it.
    """
    items: list[dict[str, object]] = []
    if not wheelhouse.is_dir():
        return items
    for entry in sorted(wheelhouse.iterdir(), key=lambda path: path.name):
        if not entry.is_file() or not entry.name.endswith(_WHEEL_SUFFIX):
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue
        info = parse_wheel_filename(entry.name)
        items.append(
            {
                "filename": entry.name,
                "package": info.name if info is not None else "",
                "version": str(info.version) if info is not None else "",
                "size": stat.st_size,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
                "python_tag": _python_tag(entry.name),
                "compatible": wheel_tag_compatible(entry.name),
                "referenced_by": _referenced_by(pins, info) if info is not None else [],
            }
        )
    return items


async def _enabled_pins(db: AsyncSession) -> list[PinReference]:
    rows = (
        await db.execute(
            select(Skill.name, Skill.requirements)
            .where(Skill.status == "active")
            .order_by(Skill.name)
        )
    ).all()
    return _pins_from_skills([(row[0], row[1]) for row in rows])


@router.get("")
async def list_wheels(
    request: Request,
    db: DbSession,
    _admin: AdminUser,
) -> dict[str, object]:
    pins = await _enabled_pins(db)
    items = await asyncio.to_thread(
        _scan_wheels, request.app.state.config.wheelhouse_dir, pins
    )
    return {"items": items}


@router.delete("/{filename}", status_code=204)
async def delete_wheel(
    filename: str,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    """Delete one wheel unless an enabled skill still pins it.

    The filename is validated as a plain path component BEFORE any filesystem
    call, so a traversal spelling can never resolve outside the wheelhouse.
    Deleting a wheel an enabled skill depends on would break its next start, so
    that is a 409 ``wheel_in_use`` naming the skills.
    """
    try:
        name = _require_plain_component(filename, "wheel filename", _MAX_FILENAME_LENGTH)
    except ValueError as exc:
        raise ApiError(400, "invalid_wheel_filename", str(exc)) from exc
    if not name.endswith(_WHEEL_SUFFIX):
        raise ApiError(400, "invalid_wheel_filename", "only .whl files can be deleted")

    wheelhouse: Path = request.app.state.config.wheelhouse_dir
    path = wheelhouse / name
    if not await asyncio.to_thread(path.is_file):
        raise ApiError(404, "wheel_not_found")

    info = parse_wheel_filename(name)
    referenced = _referenced_by(await _enabled_pins(db), info) if info is not None else []
    if referenced:
        raise ApiError(
            409,
            "wheel_in_use",
            "enabled skills still pin this wheel",
            detail={"skills": referenced},
        )

    try:
        await asyncio.to_thread(path.unlink)
    except FileNotFoundError as exc:
        # Lost the race with another admin: still an unknown file.
        raise ApiError(404, "wheel_not_found") from exc

    ip, user_agent = request_meta(request)
    await record(
        db,
        action="wheels.delete",
        actor_id=admin.id,
        target_type="wheelhouse",
        # Short stable id, same reason as the upload endpoint.
        target_id="shared",
        detail={
            "filename": name,
            "package": info.name if info is not None else "",
            "version": str(info.version) if info is not None else "",
        },
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()


@router.post("/upload", status_code=201)
async def upload_wheels(
    request: Request,
    db: DbSession,
    admin: AdminUser,
    file: Annotated[UploadFile, File()],
) -> dict[str, object]:
    cap = wheel_packages.MAX_COMPRESSED_BYTES
    data = await file.read(cap + 1)
    if len(data) > cap:
        raise ApiError(413, "wheel_too_large")
    try:
        # Validation reads the whole archive with bounded reads; keep it off
        # the event loop (same pattern as the skill upload warning scan).
        package = await asyncio.to_thread(validate_wheel_package, data)
    except WheelPackageTooLarge as exc:
        raise ApiError(413, "wheel_too_large", str(exc)) from exc
    except WheelPackageError as exc:
        raise ApiError(400, "invalid_wheel_package", str(exc)) from exc

    wheelhouse = request.app.state.config.wheelhouse_dir
    try:
        filenames = await asyncio.to_thread(store_wheels, wheelhouse, package)
    except WheelPackageError as exc:
        raise ApiError(400, "invalid_wheel_package", str(exc)) from exc

    ip, user_agent = request_meta(request)
    await record(
        db,
        action="wheels.upload",
        actor_id=admin.id,
        target_type="wheelhouse",
        # Short stable id: the host path can exceed the audit column width
        # (String(128)), which would fail the INSERT after the wheels landed.
        target_id="shared",
        detail={"count": len(filenames), "filenames": list(filenames)},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return {"count": len(filenames), "filenames": list(filenames)}
