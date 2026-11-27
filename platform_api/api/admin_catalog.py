"""Admin APIs for the skill, plugin, and model catalog.

The catalog is the set of things a project can be granted. Model routes hold an
upstream API key; the key is encrypted with the deployment master key and is
never returned by any view, so a compromised admin session cannot read it back.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, File, Form, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_api.deps import AdminUser, DbSession, request_meta
from platform_api.services.audit import record
from platform_api.services.plugin_packages import (
    MAX_COMPRESSED_BYTES as PLUGIN_MAX_COMPRESSED_BYTES,
)
from platform_api.services.plugin_packages import (
    PluginPackageError,
    discard_plugin_artifact_temp,
    normalize_registry_url,
    plugin_artifact_path,
    plugin_artifact_temp_path,
    plugin_root,
    promote_plugin_artifact,
    read_plugin_manifest,
    remove_plugin_package,
    safe_registry_url,
    validate_package_name,
    validate_plugin_version,
    write_plugin_artifact_temp,
)
from platform_api.services.plugin_probe import (
    acquisition_percent,
    plugin_acquisition_task_key,
    spawn_plugin_acquisition,
)
from platform_api.services.python_packages import offline_wheel_warnings
from platform_api.services.python_requirements import validate_requirements
from platform_api.services.skill_deps import (
    LOG_MAX_LINES,
    append_log,
    redact_line,
    spawn_skill_deps,
)
from platform_api.services.skill_packages import (
    MAX_COMPRESSED_BYTES,
    SkillPackageError,
    SkillPackageTooLarge,
    skill_tree_checksum,
    store_skill_package,
    validate_skill_zip,
)
from platform_api.services.skills import (
    MAX_SKILL_BYTES,
    remove_skill,
    store_skill,
    validate_skill_markdown,
    validate_version,
)
from platform_core.errors import ApiError, error_body
from platform_core.models import (
    ModelRoute,
    Plugin,
    Project,
    ProjectModel,
    ProjectPlugin,
    ProjectSkill,
    Skill,
    UsageRecord,
)
from platform_core.timeutil import utcnow

router = APIRouter(prefix="/api/admin", tags=["admin-catalog"])
logger = logging.getLogger(__name__)

PROTOCOLS = {"anthropic-messages", "openai-chat"}
CATALOG_STATUSES = {"active", "disabled"}

#: Multipart endpoint whose body Starlette would otherwise spool before the
#: 100 MB cap runs. A middleware rejects on ``Content-Length`` first (finding
#: 8); the streamed cap in the endpoint remains the backstop.
PLUGIN_UPLOAD_PATH = "/api/admin/plugins/upload"
#: Allowance for multipart framing around the file bytes. The exact boundary is
#: not security-critical: an over-declared body that slips through is still
#: stopped by the streamed cap, and a legitimate file at the cap plus framing
#: must not be rejected.
PLUGIN_UPLOAD_ENVELOPE_SLACK = 1024 * 1024

# TODO(follow-up): split the plugin routes into ``admin_plugins.py``. A split
# must update two call sites: the ``admin_catalog.spawn_plugin_acquisition``
# monkeypatch in ``tests/api/test_admin_plugins.py`` and the
# ``admin_catalog.reject_oversized_plugin_upload`` middleware wiring in
# ``platform_api.main._install_common``.


def reject_oversized_plugin_upload(request: Request) -> Response | None:
    """Return a 413 response when ``Content-Length`` proves the body too large.

    Runs in middleware BEFORE the route resolves its ``UploadFile`` dependency,
    so an oversized declared body is never spooled to disk/memory. Requests
    without a usable ``Content-Length`` fall through to the streamed cap.
    """
    if request.method != "POST" or request.url.path != PLUGIN_UPLOAD_PATH:
        return None
    declared = request.headers.get("content-length")
    if declared is None:
        return None
    try:
        declared_size = int(declared)
    except ValueError:
        # Some latin-1 digits (e.g. a superscript) pass ``str.isdigit`` but not
        # ``int``; an unparseable header must fall through to the streamed cap,
        # never turn an unauthenticated upload into a 500.
        return None
    if declared_size <= PLUGIN_MAX_COMPRESSED_BYTES + PLUGIN_UPLOAD_ENVELOPE_SLACK:
        return None
    return JSONResponse(
        status_code=413,
        content=error_body(
            ApiError(
                413,
                "plugin_too_large",
                "the uploaded package exceeds the 100 MB limit",
            ),
            getattr(request.state, "request_id", ""),
        ),
    )


class PluginCreate(BaseModel):
    package_name: str = Field(min_length=1, max_length=200)
    display_name: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=64)
    description: str = ""
    bundle_patch: dict[str, Any] = Field(default_factory=dict)
    row_ids: list[str] = Field(default_factory=list)
    #: ``builtin`` (the default) keeps the image-resident registration contract
    #: exactly: 201, ``bundle_patch``/``row_ids``, ready immediately. ``registry``
    #: opts into fetch + extract + validate + store and returns 202 with the
    #: acquisition state (the probe runs in the background task). ``upload`` has its own
    #: multipart endpoint, so it is not a valid value here.
    source_type: Literal["builtin", "registry"] = "builtin"
    registry_url: str | None = None
    registry_token: str = ""


class PluginPatch(BaseModel):
    """Editable plugin metadata plus the upgrade trigger/cancel.

    ``version`` starts an upgrade (§5.5); it is never applied in place. A
    same-version value is rejected rather than treated as a no-op so a client
    cannot silently believe it re-fetched. ``cancel_upgrade`` abandons a staged
    upgrade without touching the serving version; it cannot be combined with
    ``version``.
    """

    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    status: str | None = None
    version: str | None = Field(default=None, min_length=1, max_length=64)
    cancel_upgrade: bool = False


class SkillPatch(BaseModel):
    """Editable skill metadata.

    ``status`` is the reversible enable/disable switch; ``description`` is plain
    metadata. Neither is nullable, so an explicit null is rejected (matching
    the plugin PATCH).
    """

    status: str | None = None
    description: str | None = None


class ModelCreate(BaseModel):
    key: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    display_name: str = Field(min_length=1, max_length=128)
    protocol: str
    upstream_base_url: str
    upstream_api_key: str = ""
    upstream_model_id: str = Field(min_length=1, max_length=200)
    context_window: int = Field(ge=1024)
    max_output_tokens: int = Field(ge=1)
    max_concurrency: int | None = Field(default=None, ge=1)


class ModelPatch(BaseModel):
    display_name: str | None = None
    upstream_base_url: str | None = None
    upstream_api_key: str | None = None
    upstream_model_id: str | None = None
    context_window: int | None = Field(default=None, ge=1024)
    max_output_tokens: int | None = Field(default=None, ge=1)
    max_concurrency: int | None = Field(default=None, ge=1)
    status: str | None = None


def _skill_view(skill: Skill) -> dict[str, object]:
    return {
        "id": str(skill.id),
        "name": skill.name,
        "description": skill.description,
        "version": skill.version,
        "source_type": skill.source_type,
        "storage_path": skill.storage_path,
        "checksum": skill.checksum,
        "status": skill.status,
        "requirements": skill.requirements,
        "deps_state": skill.deps_state,
    }


def _plugin_view(plugin: Plugin) -> dict[str, object]:
    # Additive acquisition fields for every source; the registry token is
    # NEVER exposed, and the registry URL is shown without userinfo/query.
    return {
        "id": str(plugin.id),
        "package_name": plugin.package_name,
        "display_name": plugin.display_name,
        "version": plugin.version,
        "description": plugin.description,
        "row_ids": plugin.row_ids,
        "status": plugin.status,
        "source_type": plugin.source_type,
        "registry_url": safe_registry_url(plugin.registry_url),
        "storage_path": plugin.storage_path,
        "bundle_entry": plugin.bundle_entry,
        "checksum": plugin.checksum,
        "acquisition_state": plugin.acquisition_state,
        "acquisition_stage": plugin.acquisition_stage,
        "error_detail": plugin.error_detail,
        # Additive (§5.5): the target of an in-flight upgrade while ``version``
        # keeps serving. ``None`` when no upgrade is staged.
        "pending_version": plugin.pending_version,
    }


def _model_view(route: ModelRoute, project_count: int = 0) -> dict[str, object]:
    return {
        "id": str(route.id),
        "key": route.key,
        "display_name": route.display_name,
        "protocol": route.protocol,
        "upstream_base_url": route.upstream_base_url,
        "upstream_model_id": route.upstream_model_id,
        "context_window": route.context_window,
        "max_output_tokens": route.max_output_tokens,
        "max_concurrency": route.max_concurrency,
        "status": route.status,
        # How many projects hold this route. A delete is refused while any of
        # them still references the route, so this is reference information,
        # not a cascade promise.
        "project_count": project_count,
    }


async def _model_project_count(db: AsyncSession, model_id: uuid.UUID) -> int:
    statement = (
        select(func.count())
        .select_from(ProjectModel)
        .where(ProjectModel.model_route_id == model_id)
    )
    return int(await db.scalar(statement) or 0)


@router.get("/skills")
async def list_skills(db: DbSession, _admin: AdminUser) -> dict[str, object]:
    rows = (await db.execute(select(Skill).order_by(Skill.name))).scalars().all()
    return {"items": [_skill_view(row) for row in rows]}


@router.post("/skills", status_code=201)
async def upload_skill(
    request: Request,
    db: DbSession,
    admin: AdminUser,
    # Form/File metadata goes through ``Annotated`` so ruff's B008 (a call in
    # a default argument) stays clean, matching the dependency convention.
    # ``version`` is required for both upload paths (it is authoritative for
    # the storage directory). ``name`` is only used by the single-SKILL.md
    # path; a zip takes its name from the frontmatter.
    version: Annotated[str, Form()],
    file: Annotated[UploadFile, File()],
    name: Annotated[str, Form()] = "",
) -> dict[str, object]:
    if (file.filename or "").lower().endswith(".zip"):
        return await _upload_skill_zip(request, db, admin, version, file)
    return await _upload_skill_markdown(request, db, admin, name, version, file)


async def _persist_skill(
    request: Request,
    db: DbSession,
    admin: AdminUser,
    skill: Skill,
    store: Callable[[Path], None],
    extra_detail: dict[str, object] | None = None,
) -> dict[str, object]:
    """Flush the row, store the package, audit, and commit -- or roll back.

    Shared by the single-file and zip upload paths. ``store`` writes the
    package under the skills root (and may set ``skill.checksum``); the
    container-visible ``storage_path`` and the ``skill.import`` audit record
    are handled here. On any failure the database row rolls back and the
    package directory is removed so no orphaned content-addressed path remains.
    """
    db.add(skill)
    await db.flush()
    root = Path(request.app.state.config.data_root) / "skills"
    ip, user_agent = request_meta(request)
    try:
        store(root)
        # The instance mounts the data root at /data, so the stored path must
        # be the container-visible one, not the host path used to write it.
        skill.storage_path = f"/data/skills/{skill.id}/{skill.version}"
        detail: dict[str, object] = {
            "name": skill.name,
            "version": skill.version,
            "checksum": skill.checksum,
        }
        detail.update(extra_detail or {})
        await record(
            db,
            action="skill.import",
            actor_id=admin.id,
            target_type="skill",
            target_id=str(skill.id),
            detail=detail,
            ip=ip,
            user_agent=user_agent,
        )
        await db.commit()
    except Exception:
        remove_skill(root, skill.id)
        raise
    return _skill_view(skill)


async def _upload_skill_markdown(
    request: Request,
    db: DbSession,
    admin: AdminUser,
    name: str,
    version: str,
    file: UploadFile,
) -> dict[str, object]:
    if not name:
        raise ApiError(400, "invalid_skill", "name is required for single-file SKILL.md uploads")
    content = await file.read(MAX_SKILL_BYTES + 1)
    if len(content) > MAX_SKILL_BYTES:
        raise ApiError(413, "skill_too_large")
    try:
        meta = validate_skill_markdown(content.decode("utf-8"))
        version = validate_version(version)
    except (UnicodeDecodeError, ValueError) as exc:
        # validate_skill_markdown translates YAML/RecursionError to ValueError.
        raise ApiError(400, "invalid_skill", str(exc)) from exc
    if meta["name"] != name:
        raise ApiError(400, "skill_name_mismatch", "form name must match frontmatter name")
    if await db.scalar(select(Skill.id).where(Skill.name == name)) is not None:
        raise ApiError(409, "skill_name_exists")

    skill = Skill(
        name=name,
        description=meta["description"],
        version=version,
        source_type="upload",
        source_ref=file.filename or "",
        storage_path="",
        checksum=hashlib.sha256(content).hexdigest(),
    )

    def store(root: Path) -> None:
        store_skill(root, skill.id, version, content)

    return await _persist_skill(request, db, admin, skill, store)


async def _upload_skill_zip(
    request: Request,
    db: DbSession,
    admin: AdminUser,
    version: str,
    file: UploadFile,
) -> dict[str, object]:
    data = await file.read(MAX_COMPRESSED_BYTES + 1)
    if len(data) > MAX_COMPRESSED_BYTES:
        raise ApiError(413, "skill_too_large")
    try:
        version = validate_version(version)
    except ValueError as exc:
        raise ApiError(400, "invalid_skill", str(exc)) from exc
    try:
        package = validate_skill_zip(data)
    except SkillPackageTooLarge as exc:
        raise ApiError(413, "skill_too_large", str(exc)) from exc
    except SkillPackageError as exc:
        raise ApiError(400, "invalid_skill_package", str(exc)) from exc

    # Requirements are validated here but resolved asynchronously (A3). The
    # raw text stays out of the pinned-only ``requirements`` column; A3
    # re-reads requirements.txt from the stored tree.
    deps_state = "none"
    deps_log = ""
    offline_warnings: list[str] | None = None
    requirements_preview = ""
    if package.requirements_text:
        online = bool(request.app.state.config.pip_index_url)
        try:
            normalized = validate_requirements(package.requirements_text, allow_ranges=online)
        except ValueError as exc:
            code = "invalid_requirements" if online else "requirements_not_pinned"
            raise ApiError(400, code, str(exc)) from exc
        if normalized:
            # §6.2 "requirements previewed at upload": echo the validated
            # upload text (ranges kept online) so the UI can show what was
            # uploaded while the pinned column is still empty (pending).
            requirements_preview = normalized
            deps_state = "pending"
            deps_log = append_log(
                "", ["requirements.txt detected; resolution pending"], stage="resolve"
            )
            if not online:
                # §4.2: the offline upload response warns about pins lacking
                # a staged wheel. Pure directory scan (no subprocess), run
                # off the event loop; start-time coverage stays authoritative.
                offline_warnings = list(
                    await asyncio.to_thread(
                        offline_wheel_warnings,
                        normalized,
                        request.app.state.config.wheelhouse_dir,
                    )
                )

    if await db.scalar(select(Skill.id).where(Skill.name == package.name)) is not None:
        raise ApiError(409, "skill_name_exists")

    skill = Skill(
        name=package.name,
        description=package.description,
        version=version,
        source_type="upload",
        source_ref=file.filename or "",
        storage_path="",
        checksum="",
        requirements="",
        deps_state=deps_state,
        deps_log=deps_log,
    )

    def store(root: Path) -> None:
        target = store_skill_package(root, skill.id, version, package)
        skill.checksum = skill_tree_checksum(target)

    try:
        view = await _persist_skill(request, db, admin, skill, store, {"deps_state": deps_state})
    except SkillPackageError as exc:
        raise ApiError(400, "invalid_skill_package", str(exc)) from exc
    if deps_state == "pending":
        # Kick off the background resolve/fetch task (catalog §4.1). Spawned
        # only after the row and tree are committed; a crash before the task
        # starts leaves a pending row the startup sweep recovers (§5.6).
        spawn_skill_deps(
            request.app.state.tasks,
            request.app.state.sessionmaker,
            request.app.state.config,
            skill.id,
        )
    if offline_warnings is not None:
        view["warnings"] = offline_warnings
    if requirements_preview:
        view["requirements_preview"] = requirements_preview
    return view


@router.patch("/skills/{skill_id}")
async def patch_skill(
    skill_id: uuid.UUID,
    payload: SkillPatch,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    """Edit metadata and toggle the reversible enable/disable switch.

    ``status`` is the same ``active``/``disabled`` switch as plugins and model
    routes. Disabling never deletes; enabling restores the row. The audit
    action mirrors the transition (``skill.enable`` / ``skill.disable``) and
    falls back to ``skill.update`` for metadata-only edits.
    """
    # Lock for the read-modify-write, matching the plugin PATCH: a concurrent
    # toggle must not lose one of the two status changes.
    skill = await db.get(Skill, skill_id, with_for_update=True)
    if skill is None:
        raise ApiError(404, "skill_not_found")
    changes = payload.model_dump(exclude_unset=True)
    if any(value is None for value in changes.values()):
        raise ApiError(400, "invalid_field")
    if "status" in changes and changes["status"] not in CATALOG_STATUSES:
        raise ApiError(400, "invalid_status")

    before_status = skill.status
    for field, value in changes.items():
        setattr(skill, field, value)
    detail: dict[str, object] = {"fields": sorted(changes)}
    if "status" in changes:
        detail["status"] = {"before": before_status, "after": changes["status"]}
    after_status = changes.get("status", before_status)
    if after_status != before_status:
        action = "skill.enable" if after_status == "active" else "skill.disable"
    else:
        action = "skill.update"
    ip, user_agent = request_meta(request)
    await record(
        db,
        action=action,
        actor_id=admin.id,
        target_type="skill",
        target_id=str(skill.id),
        detail=detail,
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return _skill_view(skill)


@router.delete("/skills/{skill_id}", status_code=204)
async def delete_skill(
    skill_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    """Hard-delete an unreferenced skill and its stored package.

    A skill still granted to a project is refused with ``409 skill_in_use``
    naming the projects, so a delete never silently strips a grant. Otherwise
    the row and ``<data_root>/skills/<id>`` are removed. Disable/enable stays
    on PATCH.
    """
    # Lock the row so the reference check and a concurrent grant cannot
    # interleave (the grant's FK check takes a conflicting lock on Postgres).
    skill = await db.get(Skill, skill_id, with_for_update=True)
    if skill is None:
        raise ApiError(404, "skill_not_found")
    references = (
        await db.execute(
            select(Project.key, Project.name)
            .join(ProjectSkill, ProjectSkill.project_id == Project.id)
            .where(ProjectSkill.skill_id == skill_id)
            .order_by(Project.key)
        )
    ).all()
    if references:
        raise ApiError(
            409,
            "skill_in_use",
            "a project still references this skill",
            detail={"projects": [{"key": key, "name": name} for key, name in references]},
        )
    name = skill.name
    version = skill.version
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="skill.delete",
        actor_id=admin.id,
        target_type="skill",
        target_id=str(skill.id),
        detail={"name": name, "version": version},
        ip=ip,
        user_agent=user_agent,
    )
    await db.delete(skill)
    await db.commit()
    # The stored tree is keyed by the immutable row id, so no other row can
    # share it; removing the whole ``<id>`` directory also clears any earlier
    # package versions stored under the same id.
    root = Path(request.app.state.config.data_root) / "skills"
    await asyncio.to_thread(remove_skill, root, skill_id)


@router.get("/plugins")
async def list_plugins(db: DbSession, _admin: AdminUser) -> dict[str, object]:
    rows = (await db.execute(select(Plugin).order_by(Plugin.package_name))).scalars().all()
    return {"items": [_plugin_view(row) for row in rows]}


async def _plugin_package_taken(db: DbSession, package_name: str) -> bool:
    """Pre-check for a duplicate registration (one row per package name)."""
    return await db.scalar(select(Plugin.id).where(Plugin.package_name == package_name)) is not None


def _discard_upload_temp(artifact_temp: Path | None) -> None:
    """Unlink THIS request's upload temp (never the canonical artifact)."""
    if artifact_temp is not None:
        discard_plugin_artifact_temp(artifact_temp)


async def _remove_unbacked_plugin_row(db: DbSession, plugin_id: uuid.UUID) -> bool:
    """Best-effort delete of a committed row whose artifact never landed.

    Reached only when the promote rename fails AFTER ``db.commit()``: the row
    is committed ``pending`` at stage ``extract`` with no canonical artifact,
    and nothing else can clear it -- there is no plugin DELETE route, a
    re-upload 409s on the package name, and acquisition cannot recreate bytes
    that were never stored. Guarded on ``acquisition_started_at IS NULL``
    (true here: the endpoint inserts it NULL and no attempt has begun), so this
    can never remove a row an attempt owns.
    """
    try:
        result = cast(
            CursorResult[Any],
            await db.execute(
                delete(Plugin).where(
                    Plugin.id == plugin_id,
                    Plugin.acquisition_started_at.is_(None),
                )
            ),
        )
        await db.commit()
        return bool(result.rowcount)
    except Exception:
        logger.error(
            "plugin %s: could not remove a row committed without its artifact",
            plugin_id,
            exc_info=True,
        )
        return False


async def _insert_plugin(
    request: Request,
    db: DbSession,
    admin: AdminUser,
    plugin: Plugin,
    *,
    action: str,
    artifact_temp: Path | None = None,
    artifact_target: Path | None = None,
) -> dict[str, object]:
    """Flush the pending row, audit, and commit -- then promote the upload.

    ONLY the row insert and the registration audit happen in the request;
    acquisition is a background task (spec §5.2). An upload's bytes wait in a
    per-request unique temp file (``artifact_temp``) and are renamed into the
    canonical ``artifact_target`` ONLY after the row commits (decision B). On
    any failure -- including ``asyncio.CancelledError``, which is a
    ``BaseException`` and can be raised inside ``flush()`` -- this request only
    unlinks its own temp; it never deletes or overwrites another request's
    committed artifact (finding 1) and never deletes a committed tree.
    """
    ip, user_agent = request_meta(request)
    detail: dict[str, object] = {
        "package_name": plugin.package_name,
        "version": plugin.version,
        "source_type": plugin.source_type,
    }
    if plugin.registry_url:
        detail["registry"] = safe_registry_url(plugin.registry_url)
    try:
        db.add(plugin)
        await db.flush()
        await record(
            db,
            action=action,
            actor_id=admin.id,
            target_type="plugin",
            target_id=str(plugin.id),
            detail=detail,
            ip=ip,
            user_agent=user_agent,
        )
        await db.commit()
    except IntegrityError as exc:
        # Lost the duplicate race between the pre-check and the INSERT: a
        # concurrent registration committed the same package_name first.
        await db.rollback()
        _discard_upload_temp(artifact_temp)
        raise ApiError(
            409,
            "plugin_exists",
            "a plugin with this package name is already registered",
        ) from exc
    except BaseException:
        try:
            await db.rollback()
        finally:
            _discard_upload_temp(artifact_temp)
        raise
    if artifact_temp is not None and artifact_target is not None:
        try:
            await asyncio.to_thread(promote_plugin_artifact, artifact_temp, artifact_target)
        except BaseException:
            # The row is committed but its only copy of the bytes never reached
            # the canonical path. Compensate by removing the row we just
            # committed, so a plain re-upload works instead of leaving a
            # `pending` row that no retry can revive. Only then is this
            # request's temp garbage; if the delete fails the row stays, so the
            # temp must stay too -- it is the only copy a retry could read
            # (`_reap_artifact_temps` keeps a same-version temp while the
            # canonical artifact is missing).
            if await _remove_unbacked_plugin_row(db, plugin.id):
                _discard_upload_temp(artifact_temp)
            raise
    return _plugin_view(plugin)


@router.post("/plugins", status_code=201)
async def register_plugin(
    payload: PluginCreate,
    request: Request,
    response: Response,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    try:
        package_name = validate_package_name(payload.package_name)
        version = validate_plugin_version(payload.version)
    except (PluginPackageError, ValueError) as exc:
        raise ApiError(400, "invalid_plugin", str(exc)) from exc
    if await _plugin_package_taken(db, package_name):
        raise ApiError(
            409,
            "plugin_exists",
            "a plugin with this package name is already registered",
        )

    if payload.source_type == "builtin":
        if payload.registry_url is not None or payload.registry_token:
            raise ApiError(400, "invalid_field", "registry fields require source_type='registry'")
        # Image-resident plugins have no bundle to fetch: they are builtin and
        # ready immediately (catalog spec §5.1), keeping the pre-M6 request and
        # response contract (201 + bundle_patch/row_ids) exactly.
        plugin = Plugin(
            package_name=package_name,
            display_name=payload.display_name,
            version=version,
            description=payload.description,
            bundle_patch=payload.bundle_patch,
            row_ids=payload.row_ids,
            source_type="builtin",
            acquisition_state="ready",
        )
        return await _insert_plugin(request, db, admin, plugin, action="plugin.register")

    # Registry source: validate the request, insert a ``pending`` row at the
    # FIRST acquisition stage, and return 202. Fetch/extract/validate/store
    # happen in the background acquisition task (spec §5.2), so a later
    # failure becomes a retryable ``error`` row, not a request error.
    try:
        registry_url = normalize_registry_url(
            payload.registry_url
            if payload.registry_url is not None
            else request.app.state.config.npm_registry
        )
    except PluginPackageError as exc:
        raise ApiError(400, "invalid_plugin", str(exc)) from exc
    token_encrypted = (
        request.app.state.secret_box.encrypt(payload.registry_token)
        if payload.registry_token
        else ""
    )
    plugin = Plugin(
        package_name=package_name,
        display_name=payload.display_name,
        version=version,
        description=payload.description,
        source_type="registry",
        registry_url=registry_url,
        registry_token_encrypted=token_encrypted,
        acquisition_state="pending",
        acquisition_stage="fetch",
        # A row that never got an attempt has not started one: `acquire_plugin`
        # owns the counter/timestamp (skill_deps ownership split).
        acquisition_attempts=0,
        acquisition_started_at=None,
    )
    view = await _insert_plugin(request, db, admin, plugin, action="plugin.register")
    # The 202 is immediate: only the row insert and audit happened above. The
    # background task fetches -> extracts -> probes and writes its own progress
    # (catalog §5.2/§5.3); a crash before it starts leaves a pending row for
    # The startup sweep covers a crash before it starts.
    spawn_plugin_acquisition(
        request.app.state.tasks,
        request.app.state.sessionmaker,
        request.app.state.config,
        request.app.state.secret_box,
        request.app.state.http_client,
        getattr(request.app.state, "plugin_probe", None),
        plugin.id,
    )
    response.status_code = 202
    return view


@router.post("/plugins/upload", status_code=202)
async def upload_plugin(
    request: Request,
    db: DbSession,
    admin: AdminUser,
    file: Annotated[UploadFile, File()],
    version: Annotated[str | None, Form()] = None,
    display_name: Annotated[str | None, Form(max_length=128)] = None,
    description: Annotated[str, Form()] = "",
) -> dict[str, object]:
    """Register a plugin from a local ``npm pack`` ``.tgz`` (the offline route).

    Deviation from B2's original form contract: identity (``package_name``,
    ``version``, default ``display_name``) is DERIVED from ``package.json``,
    which is authoritative. ``version`` is now optional; when supplied it must
    match the manifest or the request is 400 ``invalid_plugin_package``.
    ``display_name`` is optional and defaults to the manifest name.

    Only the request-safe parts run here: read the body under the compressed
    cap, peek at the manifest to name the row, write the ``.tgz`` to a unique
    per-request temp (those bytes exist nowhere else), insert ``pending`` at
    stage ``extract``, audit, commit, and only THEN rename the temp into the
    canonical artifact path (decision B). A losing concurrent upload can
    therefore never delete or overwrite the winner's only copy. Full tgz
    validation and storage belong to the background acquisition task, so an
    invalid archive becomes a retryable ``error`` row, not a 4xx.

    Starlette spools a multipart body before this handler runs, so
    :func:`reject_oversized_plugin_upload` (registered as middleware) rejects a
    too-large declared ``Content-Length`` first; the streamed cap below is the
    backstop for a missing or lying header. A reverse proxy body limit is still
    advisable before this point.
    """
    if not (file.filename or "").lower().endswith(".tgz"):
        raise ApiError(400, "invalid_plugin_package", "upload must be an npm pack .tgz artifact")
    data = await file.read(PLUGIN_MAX_COMPRESSED_BYTES + 1)
    if len(data) > PLUGIN_MAX_COMPRESSED_BYTES:
        raise ApiError(
            413,
            "plugin_too_large",
            "the uploaded package exceeds the 100 MB limit",
        )
    try:
        package_name, manifest_version, manifest_display = await asyncio.to_thread(
            read_plugin_manifest, data
        )
    except PluginPackageError as exc:
        # Without a readable name/version there is no row to create.
        raise ApiError(400, "invalid_plugin_package", str(exc)) from exc
    if version is not None:
        try:
            requested = validate_plugin_version(version)
        except ValueError as exc:
            raise ApiError(400, "invalid_plugin", str(exc)) from exc
        if requested != manifest_version:
            raise ApiError(
                400,
                "invalid_plugin_package",
                "uploaded manifest version does not match the form version",
            )
    if await _plugin_package_taken(db, package_name):
        raise ApiError(
            409,
            "plugin_exists",
            "a plugin with this package name is already registered",
        )

    root = plugin_root(Path(request.app.state.config.data_root))
    # Reserve the unique temp path on the loop so a cancellation during the
    # worker-thread write can still unlink exactly this request's file.
    artifact_temp = plugin_artifact_temp_path(root, package_name, manifest_version)
    try:
        await asyncio.to_thread(write_plugin_artifact_temp, artifact_temp, data)
    except BaseException:
        _discard_upload_temp(artifact_temp)
        raise
    plugin = Plugin(
        package_name=package_name,
        display_name=display_name or manifest_display,
        version=manifest_version,
        description=description,
        source_type="upload",
        acquisition_state="pending",
        acquisition_stage="extract",
        # `acquire_plugin` owns the counter/timestamp (skill_deps split).
        acquisition_attempts=0,
        acquisition_started_at=None,
    )
    view = await _insert_plugin(
        request,
        db,
        admin,
        plugin,
        action="plugin.upload",
        artifact_temp=artifact_temp,
        artifact_target=plugin_artifact_path(root, package_name, manifest_version),
    )
    # Same seam as registry registration: the upload request only retained the
    # bytes and committed the pending row; extract + probe run out of band.
    spawn_plugin_acquisition(
        request.app.state.tasks,
        request.app.state.sessionmaker,
        request.app.state.config,
        request.app.state.secret_box,
        request.app.state.http_client,
        getattr(request.app.state, "plugin_probe", None),
        plugin.id,
    )
    return view


@router.patch("/plugins/{plugin_id}")
async def patch_plugin(
    plugin_id: uuid.UUID,
    payload: PluginPatch,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    """Edit metadata/status, or stage an upgrade (§5.5).

    ``display_name``/``description``/``status`` are plain updates; a ``status``
    toggle only changes ``config_hash`` on the next rollout, so running
    instances are never mutated here. A ``version`` change is an UPGRADE: the
    row's serving fields stay untouched, ``pending_version`` records the target,
    and acquisition+probe run into the staged tree. Success promotes; failure
    leaves the old version serving (the entitlement's upgrade exception).
    An upgrade can only START from a ``ready`` bundle (or retarget one already
    mid-upgrade); a registry is the only source whose new artifact can be
    fetched, so ``upload`` rows are refused at the edge.
    """
    # Lock the row for the read-modify-write: two concurrent upgrades must not
    # both pass the guards and lose one target. SQLite ignores FOR UPDATE.
    plugin = await db.get(Plugin, plugin_id, with_for_update=True)
    if plugin is None:
        raise ApiError(404, "plugin_not_found")
    changes = payload.model_dump(exclude_unset=True)
    cancel_upgrade = bool(changes.pop("cancel_upgrade", False))
    if any(value is None for value in changes.values()):
        # Every field here is non-nullable; an explicit null is a mistake.
        raise ApiError(400, "invalid_field")
    if "status" in changes and changes["status"] not in CATALOG_STATUSES:
        raise ApiError(400, "invalid_status")
    if cancel_upgrade and "version" in changes:
        raise ApiError(
            400, "invalid_field", "cancel_upgrade cannot be combined with a version change"
        )

    new_version: str | None = None
    if "version" in changes:
        try:
            new_version = validate_plugin_version(changes.pop("version"))
        except (PluginPackageError, ValueError) as exc:
            raise ApiError(400, "invalid_plugin", str(exc)) from exc
        if plugin.source_type == "builtin":
            raise ApiError(
                400,
                "plugin_not_upgradable",
                "builtin plugins live in the image and have no bundle to upgrade",
            )
        if new_version == plugin.version:
            # The store refuses an already-stored version; treat it as a
            # conflict instead of staging an attempt that must fail.
            raise ApiError(
                409,
                "plugin_version_unchanged",
                f"plugin {plugin.package_name} is already serving version {plugin.version}",
            )
        if plugin.source_type == "upload":
            # An upload's only bytes are the retained ``.tgz`` of the CURRENT
            # version, and the upload endpoint rejects an existing package, so
            # there is no way to supply the new version's artifact. Refuse at
            # the edge instead of staging an upgrade that can never succeed.
            raise ApiError(
                409,
                "plugin_upgrade_unsupported",
                "upload-source plugins cannot change version in place: the new "
                "version's artifact cannot be supplied. Register the new version "
                "under a new package name, or delete this plugin (when no project "
                "references it) and upload the new .tgz",
            )
        if request.app.state.tasks.has(plugin_acquisition_task_key(plugin_id)):
            raise ApiError(
                409,
                "plugin_upgrade_in_progress",
                "another acquisition is already running for this plugin",
            )
        if plugin.acquisition_state != "ready" and plugin.pending_version is None:
            # Only a serving, probed bundle can be upgraded. A first acquisition
            # stranded at ``discover`` has never passed the probe; staging an
            # upgrade onto it would make the entitlement render an unprobed
            # tree. A row already mid-upgrade (``pending_version`` set) is
            # retargetable/retryable.
            raise ApiError(
                409,
                "plugin_upgrade_not_ready",
                f"plugin {plugin.package_name} is not ready to upgrade "
                f"(state: {plugin.acquisition_state}); retry or wait for its "
                "acquisition to become ready first",
            )

    abandoned_version: str | None = None
    if cancel_upgrade:
        if plugin.pending_version is None:
            raise ApiError(409, "plugin_no_upgrade", "there is no staged upgrade to cancel")
        if request.app.state.tasks.has(plugin_acquisition_task_key(plugin_id)):
            raise ApiError(
                409,
                "plugin_upgrade_in_progress",
                "the upgrade acquisition is still running; wait for it to finish",
            )
        abandoned_version = plugin.pending_version
        # Clear only the staging target; every serving field is untouched.
        plugin.pending_version = None
        plugin.staging_path = None
        plugin.acquisition_state = "ready"
        plugin.acquisition_stage = "ready"
        plugin.acquisition_started_at = None
        plugin.error_detail = ""
        plugin.acquisition_log = append_log(
            plugin.acquisition_log,
            [f"upgrade to {abandoned_version} cancelled; version {plugin.version} keeps serving"],
            stage="ready",
        )

    before_status = plugin.status
    for field, value in changes.items():
        setattr(plugin, field, value)
    fields = {
        *changes,
        *(("version",) if new_version is not None else ()),
        *(("cancel_upgrade",) if cancel_upgrade else ()),
    }
    detail: dict[str, object] = {"fields": sorted(fields)}
    if "status" in changes:
        detail["status"] = {"before": before_status, "after": changes["status"]}
    if new_version is not None:
        stage = "fetch" if plugin.source_type == "registry" else "extract"
        # Keep version/storage_path/bundle_entry/checksum/row_ids serving; only
        # the staging target and progress fields change (§5.5).
        plugin.pending_version = new_version
        plugin.staging_path = None
        plugin.acquisition_state = "pending"
        plugin.acquisition_stage = stage
        plugin.acquisition_started_at = None
        plugin.error_detail = ""
        # ``acquisition_attempts`` is lifetime-cumulative. A new staged upgrade
        # starts a fresh crash-recovery budget; otherwise register + a retry +
        # an earlier upgrade could exhaust the bound and the NEXT upgrade would
        # never be respawned after a crash.
        plugin.acquisition_attempts = 0
        plugin.acquisition_log = append_log(
            plugin.acquisition_log,
            [f"upgrade to {new_version} requested"],
            stage=stage,
        )
        detail["upgrade"] = {"from": plugin.version, "to": new_version}
    if abandoned_version is not None:
        detail["cancel_upgrade"] = {"abandoned_version": abandoned_version}
    action = (
        "plugin.upgrade_cancel"
        if cancel_upgrade
        else "plugin.upgrade"
        if new_version is not None
        else "plugin.update"
    )
    ip, user_agent = request_meta(request)
    await record(
        db,
        action=action,
        actor_id=admin.id,
        target_type="plugin",
        target_id=str(plugin.id),
        detail=detail,
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    if new_version is not None:
        spawn_plugin_acquisition(
            request.app.state.tasks,
            request.app.state.sessionmaker,
            request.app.state.config,
            request.app.state.secret_box,
            request.app.state.http_client,
            getattr(request.app.state, "plugin_probe", None),
            plugin.id,
        )
    return _plugin_view(plugin)


@router.delete("/plugins/{plugin_id}", status_code=204)
async def delete_plugin(
    plugin_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    """Delete an unreferenced, non-builtin plugin and its stored tree (§5.5).

    A ``builtin`` row lives in the image; a granted row is still referenced by
    a project; a row with a live acquisition would otherwise race the tree
    removal. The stored tree/artifact are removed only when no other row shares
    the same container path (one row per package today, checked cheaply).
    """
    # Lock the row: the reference check below and a concurrent grant must not
    # interleave. A grant's FK check takes a FOR KEY SHARE lock on this row,
    # which conflicts with our FOR UPDATE, so Postgres serializes the two.
    plugin = await db.get(Plugin, plugin_id, with_for_update=True)
    if plugin is None:
        raise ApiError(404, "plugin_not_found")
    if plugin.source_type == "builtin":
        raise ApiError(
            409,
            "plugin_builtin",
            "builtin plugins live in the image and cannot be deleted",
        )
    reference = await db.scalar(
        select(ProjectPlugin.plugin_id).where(ProjectPlugin.plugin_id == plugin_id).limit(1)
    )
    if reference is not None:
        raise ApiError(409, "plugin_in_use", "a project still references this plugin")
    if request.app.state.tasks.has(plugin_acquisition_task_key(plugin_id)):
        raise ApiError(
            409,
            "plugin_acquisition_running",
            "wait for the running acquisition to finish before deleting",
        )
    shared_path = False
    if plugin.storage_path:
        shared_path = (
            await db.scalar(
                select(Plugin.id)
                .where(
                    Plugin.storage_path == plugin.storage_path,
                    Plugin.id != plugin.id,
                )
                .limit(1)
            )
            is not None
        )
    package_name = plugin.package_name
    versions = {plugin.version}
    if plugin.pending_version:
        versions.add(plugin.pending_version)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="plugin.delete",
        actor_id=admin.id,
        target_type="plugin",
        target_id=str(plugin.id),
        detail={"package_name": package_name, "versions": sorted(versions)},
        ip=ip,
        user_agent=user_agent,
    )
    await db.delete(plugin)
    await db.commit()
    if not shared_path:
        # ``package_name`` is unique, so this row is the last one for the
        # package: remove every version/artifact/scratch directory, not only
        # the current and pending versions.
        root = plugin_root(Path(request.app.state.config.data_root))
        await asyncio.to_thread(remove_plugin_package, root, package_name)


#: How many live log lines the acquisition progress endpoint returns (§6.1).
#: Shared with skill deps so both progress endpoints stay aligned.
ACQUISITION_LOG_TAIL_LINES = LOG_MAX_LINES


def _acquisition_view(plugin: Plugin) -> dict[str, object]:
    """The §6.1 progress contract, reusing the skill-deps key names.

    ``state``/``stage``/``percent``/``log``/``error`` are the same core shape
    as ``GET /api/admin/skills/{id}/deps``, so B5's UI reuses one progress
    component and one polling rule (stop on a terminal state). Deliberately no
    ``acquisition_*`` aliases: there is no consumer for them, and duplicating
    the response surface invites the two spellings drifting apart.
    ``started_at``/``elapsed_seconds`` describe the CURRENT attempt (the token
    resets per attempt). ``version``/``pending_version`` let the UI render
    "serving -> staged" during an upgrade. The log and error are already
    redacted by the acquisition/probe writers; the registry token is never
    persisted.
    """
    started = plugin.acquisition_started_at
    # A terminal row is not "elapsed" any more: a ready/error row keeps its
    # last attempt's token, but the wall-clock difference would grow forever.
    elapsed = (
        (utcnow() - started).total_seconds()
        if started is not None and plugin.acquisition_state == "pending"
        else None
    )
    # Defence in depth: every writer already redacts, but a row written before
    # that discipline (or seeded by a bug) must not leak a token through this
    # read-only endpoint either.
    log_tail = [
        redact_line(line)
        for line in plugin.acquisition_log.splitlines()[-ACQUISITION_LOG_TAIL_LINES:]
    ]
    error = (
        redact_line(plugin.error_detail)
        if plugin.acquisition_state == "error"
        else None
    )
    return {
        "id": str(plugin.id),
        "source_type": plugin.source_type,
        # B5 renders "serving -> staged" from this one endpoint.
        "version": plugin.version,
        "pending_version": plugin.pending_version,
        "state": plugin.acquisition_state,
        "stage": plugin.acquisition_stage,
        "percent": acquisition_percent(plugin.acquisition_state, plugin.acquisition_stage),
        "log": log_tail,
        "error": error,
        "attempts": plugin.acquisition_attempts,
        "started_at": started.isoformat() if started is not None else None,
        "elapsed_seconds": elapsed,
    }


@router.get("/plugins/{plugin_id}/acquisition")
async def get_plugin_acquisition(
    plugin_id: uuid.UUID,
    db: DbSession,
    _admin: AdminUser,
) -> dict[str, object]:
    plugin = await db.get(Plugin, plugin_id)
    if plugin is None:
        raise ApiError(404, "plugin_not_found")
    return _acquisition_view(plugin)


@router.post("/plugins/{plugin_id}/retry", status_code=202)
async def retry_plugin_acquisition(
    plugin_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    """Re-run acquisition for a non-builtin plugin (catalog §5.5).

    A registry retry re-fetches; an upload retry resumes from the retained
    ``.tgz`` (``acquire_plugin`` owns both behaviours). The attempt counter and
    ``acquisition_started_at`` belong to ``acquire_plugin``, so this endpoint
    only resets the terminal fields and spawns. A live task means this is a
    no-op (the running attempt is already authoritative). A ``ready`` row with
    a ``pending_version`` IS retryable: it re-runs the staged upgrade while the
    old version keeps serving (§5.5). A plain ready row has nothing to retry.
    """
    plugin = await db.get(Plugin, plugin_id)
    if plugin is None:
        raise ApiError(404, "plugin_not_found")
    if plugin.source_type not in {"registry", "upload"}:
        raise ApiError(
            400,
            "plugin_not_retryable",
            "builtin plugins have no bundle to acquire",
        )
    tasks = request.app.state.tasks
    if tasks.has(plugin_acquisition_task_key(plugin_id)):
        return _acquisition_view(plugin)
    if plugin.acquisition_state == "ready" and plugin.pending_version is None:
        raise ApiError(409, "plugin_ready", "plugin is already ready; retry is unnecessary")
    before = plugin.acquisition_state
    stage = "fetch" if plugin.source_type == "registry" else "extract"
    plugin.acquisition_state = "pending"
    plugin.acquisition_stage = stage
    plugin.error_detail = ""
    # ``pending_version`` is deliberately kept: a ready row being retried is a
    # staged upgrade, and a failed upgrade retries the same target while the
    # old version keeps serving. The attempt re-stages the tree from scratch.
    plugin.staging_path = None
    # A new attempt token is stamped by acquire_plugin; clearing the old one
    # keeps the watchdog from immediately timing out the reset row.
    plugin.acquisition_started_at = None
    plugin.acquisition_log = append_log(
        plugin.acquisition_log, ["retry requested by admin"], stage=stage
    )
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="plugin.retry",
        actor_id=admin.id,
        target_type="plugin",
        target_id=str(plugin.id),
        detail={"state": {"before": before, "after": "pending"}, "stage": stage},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    spawn_plugin_acquisition(
        tasks,
        request.app.state.sessionmaker,
        request.app.state.config,
        request.app.state.secret_box,
        request.app.state.http_client,
        getattr(request.app.state, "plugin_probe", None),
        plugin.id,
    )
    return _acquisition_view(plugin)


@router.get("/models")
async def list_models(db: DbSession, _admin: AdminUser) -> dict[str, object]:
    rows = (await db.execute(select(ModelRoute).order_by(ModelRoute.key))).scalars().all()
    counts = dict(
        (
            await db.execute(
                select(ProjectModel.model_route_id, func.count()).group_by(
                    ProjectModel.model_route_id
                )
            )
        ).all()
    )
    return {"items": [_model_view(row, int(counts.get(row.id, 0))) for row in rows]}


@router.post("/models", status_code=201)
async def create_model(
    payload: ModelCreate,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    if payload.protocol not in PROTOCOLS:
        raise ApiError(400, "invalid_protocol")
    if await db.scalar(select(ModelRoute.id).where(ModelRoute.key == payload.key)) is not None:
        raise ApiError(409, "model_key_exists")
    encrypted = (
        request.app.state.secret_box.encrypt(payload.upstream_api_key)
        if payload.upstream_api_key
        else ""
    )
    route = ModelRoute(
        key=payload.key,
        display_name=payload.display_name,
        protocol=payload.protocol,
        upstream_base_url=payload.upstream_base_url.rstrip("/"),
        upstream_api_key_encrypted=encrypted,
        upstream_model_id=payload.upstream_model_id,
        context_window=payload.context_window,
        max_output_tokens=payload.max_output_tokens,
        max_concurrency=payload.max_concurrency,
    )
    db.add(route)
    await db.flush()
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="model.create",
        actor_id=admin.id,
        target_type="model_route",
        target_id=str(route.id),
        detail={"key": route.key, "protocol": route.protocol},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return _model_view(route)


@router.patch("/models/{model_id}")
async def patch_model(
    model_id: uuid.UUID,
    payload: ModelPatch,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> dict[str, object]:
    route = await db.get(ModelRoute, model_id)
    if route is None:
        raise ApiError(404, "model_not_found")
    changes = payload.model_dump(exclude_unset=True)
    if "status" in changes and changes["status"] not in CATALOG_STATUSES:
        raise ApiError(400, "invalid_status")
    # Only these two fields are nullable in the model; an explicit null for
    # anything else would fail at commit with a 500.
    nullable = {"upstream_api_key", "max_concurrency"}
    if any(value is None and field not in nullable for field, value in changes.items()):
        raise ApiError(400, "invalid_field")
    key_rotated = "upstream_api_key" in changes
    if key_rotated:
        key = changes.pop("upstream_api_key")
        route.upstream_api_key_encrypted = request.app.state.secret_box.encrypt(key) if key else ""
    for field, value in changes.items():
        if field == "upstream_base_url" and isinstance(value, str):
            value = value.rstrip("/")
        setattr(route, field, value)
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="model.update",
        actor_id=admin.id,
        target_type="model_route",
        target_id=str(route.id),
        detail={"fields": sorted(changes), "api_key_rotated": key_rotated},
        ip=ip,
        user_agent=user_agent,
    )
    await db.commit()
    return _model_view(route, await _model_project_count(db, route.id))


@router.delete("/models/{model_id}", status_code=204)
async def delete_model(
    model_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    """Hard-delete a model route; any reference blocks it.

    A route granted to a project is refused with ``409 model_in_use`` naming
    the projects, and a route referenced by ``usage_records`` is refused with
    the same code and row count -- deleting either would strip a live grant or
    lose history. Disable/enable stays on PATCH.
    """
    route = await db.get(ModelRoute, model_id, with_for_update=True)
    if route is None:
        raise ApiError(404, "model_not_found")
    usage = int(
        await db.scalar(
            select(func.count())
            .select_from(UsageRecord)
            .where(UsageRecord.model_route_id == model_id)
        )
        or 0
    )
    references = (
        await db.execute(
            select(Project.key, Project.name)
            .join(ProjectModel, ProjectModel.project_id == Project.id)
            .where(ProjectModel.model_route_id == model_id)
            .order_by(Project.key)
        )
    ).all()
    if usage or references:
        raise ApiError(
            409,
            "model_in_use",
            "projects or usage records still reference this model route; "
            "disable it instead",
            detail={
                "projects": [{"key": key, "name": name} for key, name in references],
                "usage_records": usage,
            },
        )
    key = route.key
    ip, user_agent = request_meta(request)
    await record(
        db,
        action="model.delete",
        actor_id=admin.id,
        target_type="model_route",
        target_id=str(route.id),
        detail={"key": key},
        ip=ip,
        user_agent=user_agent,
    )
    try:
        await db.delete(route)
        await db.commit()
    except IntegrityError as exc:
        # A runtime row (for example an active lease) can still hold the route;
        # the schema refuses the delete. Same 409 contract, no content leaked.
        await db.rollback()
        raise ApiError(
            409,
            "model_in_use",
            "runtime records still reference this model route; disable it instead",
        ) from exc
