"""Instance lifecycle orchestration: open, background start, stop, and error handling.

``open`` resolves entitlements under a Postgres advisory lock and either serves a
running instance (200) or spawns a deduplicated background start task (202).
The overlay document is always written before the container starts, and the
container mounts only that single overlay file.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.services.cookie_mint import mint_cookie
from platform_api.services.credentials import (
    InstanceCredentials,
    issue_instance_credentials,
    recover_redaction_secrets,
)
from platform_api.services.docker_runtime import ContainerSpec, DockerRuntime, redact_logs
from platform_api.services.entitlements import (
    effective_requirements_sources,
    resolve_entitlement,
)
from platform_api.services.locks import advisory_key, advisory_lock
from platform_api.services.overlay import PluginEntitlement, render_overlay
from platform_api.services.overlay_store import (
    remove_overlay,
    remove_requirements,
    write_overlay,
    write_requirements,
)
from platform_api.services.plugin_packages import plugin_package_dir, plugin_root
from platform_api.services.python_packages import (
    CoverageResult,
    check_coverage,
    effective_requirements,
    find_pin_conflicts,
    format_pin_conflicts,
)
from platform_api.services.tasks import TaskRegistry
from platform_api.services.traefik import remove_instance as remove_route
from platform_api.services.traefik import write_instance as write_route
from platform_api.services.workspace import chown_tree, ensure_workspace
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.ids import uuid7
from platform_core.models import Instance, Project, User
from platform_core.timeutil import utcnow

logger = logging.getLogger(__name__)

SERVABLE_STATES = {"running", "stale"}


@dataclass(frozen=True)
class OpenResult:
    status_code: int
    public_id: str
    state: str
    url: str | None = None
    status_url: str | None = None


def reset_profile_layer(home: Path) -> None:
    """Remove the instance's user profile layer before every start.

    dsh persists profile edits (including ones made by its plugin manager)
    under ``$DSH_HOME/profiles``. The platform owns the profile through the
    ``--patch`` overlay, so the user layer is dropped at start: a plugin or
    model provider installed at runtime cannot survive a restart. Session
    transcripts live elsewhere under the home and are left untouched.
    """
    shutil.rmtree(home / "profiles", ignore_errors=True)


def can_serve(state: str) -> bool:
    return state in SERVABLE_STATES


@dataclass(frozen=True)
class _EffectiveRequirements:
    """One consistent snapshot of the effective set and its labelled sources."""

    text: str
    sources: dict[str, str]


async def _effective_requirements(db: AsyncSession, project: Project) -> _EffectiveRequirements:
    """Effective pins = project manual requirements ∪ enabled active skill pins.

    Both the union text and the conflict-gate sources come from a single
    ``effective_requirements_sources`` snapshot (catalog A5), so ``open`` and
    ``_start_locked`` hash (and write) the same effective set, and the start
    gate checks exactly the set that is written and mounted.
    """
    sources = await effective_requirements_sources(db, project)
    text = effective_requirements(
        project.python_requirements,
        [skill_text for label, skill_text in sources.items() if label != "project"],
    )
    return _EffectiveRequirements(text=text, sources=sources)


def plugin_mounts_for(
    plugins: Sequence[PluginEntitlement], data_root: Path
) -> list[tuple[str, str]]:
    """Read-only ``(host tree, container path)`` binds for loaded bundles.

    Derived from the SAME entitlement objects that render the overlay
    (``PluginEntitlement.loads_bundle``), so an insert can never exist without
    its directory mounted. A project with no loaded bundle yields an empty
    list, and :meth:`ContainerSpec.to_kwargs` then adds no volume at all.
    Sorted by package/version so the spec (and its logs) are deterministic.
    """
    root = plugin_root(data_root)
    mounts: list[tuple[str, str]] = []
    for plugin in sorted(plugins, key=lambda item: (item.package_name, item.version)):
        if not plugin.loads_bundle:
            continue
        host_tree = plugin_package_dir(root, plugin.package_name) / plugin.version
        mounts.append((str(host_tree), plugin.storage_path))
    return mounts


def _coverage_detail(coverage: CoverageResult) -> str:
    """Names-only error detail for a failed coverage check (no pip output)."""
    parts: list[str] = []
    if coverage.missing_direct:
        parts.append("no compatible wheel for " + ", ".join(coverage.missing_direct))
    if coverage.unresolved:
        parts.append("unresolved offline: " + ", ".join(coverage.unresolved))
    if coverage.pip_failed and not coverage.unresolved:
        parts.append("offline pip resolution failed")
    return "; ".join(parts) or "wheel coverage check failed"


def next_state_after_open(state: str, *, hash_matches: bool) -> str:
    if state == "running":
        return "running" if hash_matches else "restart"
    if state in {"provisioning", "starting"}:
        return "wait"
    if state in {"stopped", "error", "stale"}:
        return "start"
    return "wait"


def _instance_env(
    *,
    config: PlatformConfig,
    instance: Instance,
    project: Project,
    credentials: InstanceCredentials,
) -> dict[str, str]:
    """Build the instance container environment.

    ``NARB_DISABLE_NATIVE_CACHE=1`` makes dsh's native loader
    (``node-addon-native-custom-loader``) ``dlopen`` its ``.node`` binding in
    place from the read-only image instead of copying it into a ``/tmp`` cache.
    The ``/tmp`` tmpfs is mounted ``noexec`` (M2a hardening); with the cache
    enabled the copy succeeds but the subsequent ``dlopen`` fails with "failed
    to map segment from shared object", blocking boot. Disabling the cache
    keeps ``/tmp`` ``noexec,nosuid`` and loads the binding from the immutable
    image, adding no writable-exec surface. Verified against the loader shipped
    with dsh 0.2.2-rc.1: with the cache off it returns the source path and loads
    the prebuilt binding directly, even under a ``noexec`` ``/tmp``.
    """
    return {
        # pip --user (entrypoint wheel install) and any interpreter dsh spawns
        # resolve their user-site under $HOME/.local. The image's
        # /home/dsh/.local is read-only, so HOME must be the persistent
        # writable bind — the same directory the entrypoint installs into.
        "HOME": "/home/dsh/.dsh",
        "DSH_HOME": "/home/dsh/.dsh",
        "DSH_AGENTS_HOME": "/home/dsh/.dsh/agents",
        "DSH_TELEMETRY_DISABLED": "1",
        "DSH_PUBLIC_URL": f"{config.public_authority}/dsh/{instance.public_id}/",
        "DSH_TRUSTED_HOST": config.authority_host,
        "DSH_PLATFORM_CONTROL_URL": "http://platform-api:8001",
        "DSH_PLATFORM_LEASE_URL": "http://llm-gateway:8002",
        "DSH_PLATFORM_INSTANCE_ID": str(instance.id),
        "DSH_PLATFORM_PUBLIC_ID": str(instance.public_id),
        "DSH_PLATFORM_INSTANCE_TOKEN": credentials.bearer,
        "DSH_PLATFORM_INSTANCE_SECRET": credentials.hmac_secret,
        "DSH_PLATFORM_PROJECT_KEY": project.key,
        "DSH_PLATFORM_LLM_KEY": credentials.virtual_key,
        "DSH_PLATFORM_POLICY_REFRESH_MS": "60000",
        "NARB_DISABLE_NATIVE_CACHE": "1",
        # Keep the XDG config in the persistent home: the entrypoint writes
        # user-dirs.dirs there so the default workspace resolves to the
        # persistent /workspace mount instead of an ephemeral $HOME/Documents.
        "XDG_CONFIG_HOME": "/home/dsh/.dsh/.config",
    }


# Single-writer assumption: open/_start/stop/supervisor run in the one public
# API process (M2c serves portal only on :8000, internal :8001 has no lifecycle
# routes). The per-process TaskRegistry + per-instance asyncio.Lock are
# sufficient there; scaling :8000 to multiple workers would require a DB-level
# guard (row CAS or a lock held across spawn).
class InstanceService:
    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        engine: AsyncEngine,
        config: PlatformConfig,
        docker: DockerRuntime,
        tasks: TaskRegistry,
        http_client: httpx.AsyncClient,
        box: SecretBox,
        traefik_dir: Path,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._engine = engine
        self._config = config
        self._docker = docker
        self._tasks = tasks
        self._http = http_client
        self._box = box
        self._traefik_dir = traefik_dir
        self._locks: dict[uuid.UUID, asyncio.Lock] = {}

    def _lock(self, instance_id: uuid.UUID) -> asyncio.Lock:
        return self._locks.setdefault(instance_id, asyncio.Lock())

    async def open(self, user: User, project: Project) -> OpenResult:
        key = advisory_key(str(user.id), str(project.id))
        async with advisory_lock(self._engine, key):
            async with self._sessionmaker() as db:
                # Hash with the same row map _start_locked renders with, so a
                # dsh row rename is detected as stale here too (item 4a).
                row_map = await self._load_row_map()
                effective = await _effective_requirements(db, project)
                resolved = await resolve_entitlement(
                    db,
                    user,
                    project,
                    default_max_active_turns=int(await self._default_cap(db)),
                    dsh_image=self._config.dsh_image,
                    row_map=row_map,
                    python_requirements=effective.text,
                )
                instance = await db.scalar(
                    select(Instance).where(
                        Instance.user_id == user.id,
                        Instance.project_id == project.id,
                    )
                )
                if instance is None:
                    instance = Instance(
                        public_id=uuid7(),
                        user_id=user.id,
                        project_id=project.id,
                        group_id=uuid.UUID(resolved.group_id),
                        state="provisioning",
                        config_hash=resolved.config_hash,
                        image_version=self._config.dsh_image,
                    )
                    db.add(instance)
                    await db.flush()
                else:
                    instance.group_id = uuid.UUID(resolved.group_id)
                    instance.image_version = self._config.dsh_image
                hash_matches = instance.config_hash == resolved.config_hash
                decision = next_state_after_open(instance.state, hash_matches=hash_matches)
                if decision == "running":
                    public_id, state = str(instance.public_id), instance.state
                    await db.commit()
                    return OpenResult(
                        status_code=200,
                        public_id=public_id,
                        state=state,
                        url=f"/dsh/{public_id}/",
                    )
                if decision == "wait" and self._tasks.has(f"start:{instance.id}"):
                    public_id, state = str(instance.public_id), instance.state
                    await db.commit()
                    return self._accepted(public_id, state)
                if decision == "restart":
                    instance.state = "stale"
                instance.config_hash = resolved.config_hash
                instance.error_code = None
                instance.error_detail = None
                await db.commit()
                public_id = str(instance.public_id)
                state = instance.state
                instance_id = instance.id
            self._tasks.spawn(f"start:{instance_id}", self._start(instance_id))
            return self._accepted(public_id, state)

    def _accepted(self, public_id: str, state: str) -> OpenResult:
        return OpenResult(
            status_code=202,
            public_id=public_id,
            state=state,
            status_url=f"/api/portal/instances/{public_id}/status",
        )

    async def _default_cap(self, db: AsyncSession) -> int:
        from platform_core.settings import SettingsService

        value = await SettingsService(db).get("scheduler.default_max_active_turns", 3)
        return int(value)

    async def _start(self, instance_id: uuid.UUID) -> None:
        # Collected as the start progresses so any failure detail is redacted
        # before it reaches the database.
        secrets: list[str] = []
        async with self._lock(instance_id):
            try:
                await self._start_locked(instance_id, secrets)
            except Exception as exc:
                detail = redact_logs(str(exc), secrets)
                try:
                    await self._mark_error_locked(instance_id, "start_failed", detail)
                except Exception as mark_exc:
                    # Log only the inner failure: suppress the chained context
                    # so the (possibly secret-bearing) start exception is never
                    # printed alongside it.
                    mark_exc.__suppress_context__ = True
                    logger.error(
                        "instance %s: failed to record start error",
                        instance_id,
                        exc_info=mark_exc,
                    )

    async def _start_locked(self, instance_id: uuid.UUID, secrets: list[str]) -> None:
        async with self._sessionmaker() as db:
            instance = await db.get(Instance, instance_id)
            if instance is None or instance.state == "stopping":
                return
            user = await db.get(User, instance.user_id)
            project = await db.get(Project, instance.project_id)
            if user is None or project is None:
                return
            if instance.container_id:
                try:
                    await self._docker.stop(instance.container_id, grace_seconds=10)
                except Exception:
                    logger.warning("instance %s: container stop failed during cleanup", instance_id)
                instance.container_id = None
                instance.container_ip = None
                await asyncio.to_thread(remove_route, self._traefik_dir, str(instance.public_id))
            row_map = await self._load_row_map()
            effective = await _effective_requirements(db, project)
            resolved = await resolve_entitlement(
                db,
                user,
                project,
                default_max_active_turns=int(await self._default_cap(db)),
                dsh_image=self._config.dsh_image,
                row_map=row_map,
                python_requirements=effective.text,
            )
            instance.state = "provisioning"
            instance.config_hash = resolved.config_hash
            await db.commit()

            state_root = self._config.data_root
            workspace = await asyncio.to_thread(
                ensure_workspace,
                self._config.data_root,
                str(user.id),
                str(project.id),
                template=project.workspace_template,
                branch=project.workspace_branch,
            )
            home = state_root / "homes" / str(user.id) / str(project.id)
            # The platform is the only profile author (--patch overlay). Drop
            # the user profile layer first so a plugin installed at runtime
            # cannot survive a restart; sessions live outside profiles/.
            await asyncio.to_thread(reset_profile_layer, home)
            await asyncio.to_thread(home.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(chown_tree, home, 1000, 1000)
            await asyncio.to_thread(chown_tree, workspace, 1000, 1000)
            overlay_dir = self._config.data_root / "overlays"
            overlay_doc = render_overlay(resolved.entitlement, row_map)
            await asyncio.to_thread(
                write_overlay, overlay_dir, str(instance.public_id), overlay_doc
            )

            # M6: effective Python requirements are gated BEFORE the container
            # is created. A pin conflict or a wheelhouse coverage gap marks the
            # instance error and returns; nothing is mounted in either case.
            # A stale requirements file from an earlier successful start is
            # deliberately left on disk when a gate fails: it is not mounted
            # (no container is created), and the next successful start
            # rewrites it — or removes it if the requirements became empty.
            requirements_text = resolved.python_requirements
            requirements_dir = self._config.data_root / "requirements"
            requirements_path: str | None = None
            wheelhouse_path: str | None = None
            if requirements_text:
                # The conflict gate uses the SAME sources snapshot the effective
                # union was computed from (manual + each contributing skill), so
                # it checks exactly the set that is written and mounted. A single
                # source can still conflict with itself (duplicate differing pins).
                conflicts = find_pin_conflicts(effective.sources)
                if conflicts:
                    detail = format_pin_conflicts(conflicts)
                    await self._mark_error_locked(instance_id, "requirements_conflict", detail)
                    return
                coverage = await asyncio.to_thread(
                    check_coverage, requirements_text, self._config.wheelhouse_dir
                )
                if not coverage.ok:
                    await self._mark_error_locked(
                        instance_id, "wheel_missing", _coverage_detail(coverage)
                    )
                    return
                requirements_file = await asyncio.to_thread(
                    write_requirements,
                    requirements_dir,
                    str(instance.public_id),
                    requirements_text,
                )
                requirements_path = str(requirements_file)
                wheelhouse_path = str(self._config.wheelhouse_dir)
            else:
                # Hygiene: drop a stale file from an earlier start so nothing
                # can pick up requirements the project no longer declares.
                await asyncio.to_thread(
                    remove_requirements, requirements_dir, str(instance.public_id)
                )

            credentials = await issue_instance_credentials(db, instance, self._box)
            await db.commit()

            spec = ContainerSpec(
                public_id=str(instance.public_id),
                image=self._config.dsh_image,
                env=_instance_env(
                    config=self._config,
                    instance=instance,
                    project=project,
                    credentials=credentials,
                ),
                home_path=str(state_root / "homes" / str(user.id) / str(project.id)),
                workspace_path=str(workspace),
                skills_path=str(state_root / "skills"),
                overlay_path=str(state_root / "overlays" / f"{instance.public_id}.yml"),
                network=self._config.network_name,
                labels={"dshp.instance": str(instance.public_id)},
                requirements_path=requirements_path,
                wheelhouse_path=wheelhouse_path,
                plugin_mounts=plugin_mounts_for(
                    resolved.entitlement.plugins, self._config.data_root
                ),
            )
            secrets.extend(spec.secret_values())
            instance.state = "starting"
            await db.commit()

            await self._docker.ensure_absent(f"dshp-{str(instance.public_id).replace('-', '')}")
            info = await self._docker.start(spec)
            instance.container_id = info.container_id
            instance.container_ip = info.ip
            await db.commit()

            await db.refresh(instance)
            if instance.state in {"stopping", "stopped", "error"}:
                await self._docker.stop(info.container_id, grace_seconds=10)
                return

            launch_token = await self._docker.wait_for_launch_token(
                info.container_id,
                spec.secret_values(),
                readiness_timeout=self._config.launch_readiness_timeout_seconds,
            )
            secrets.append(launch_token)
            cookie = await mint_cookie(
                self._http,
                container_ip=info.ip,
                launch_token=launch_token,
                authority_host=self._config.authority_host,
            )
            await db.refresh(instance)
            if instance.state in {"stopping", "stopped", "error"}:
                await self._docker.stop(info.container_id, grace_seconds=10)
                return
            instance.launch_token_encrypted = self._box.encrypt(launch_token)
            instance.upstream_cookie_encrypted = self._box.encrypt(cookie)
            await asyncio.to_thread(
                write_route, self._traefik_dir, str(instance.public_id), info.ip, cookie
            )
            instance.state = "running"
            instance.started_at = utcnow()
            instance.last_active_at = utcnow()
            instance.error_code = None
            instance.error_detail = None
            await db.commit()

    async def _mark_error_locked(self, instance_id: uuid.UUID, code: str, detail: str) -> None:
        async with self._sessionmaker() as db:
            instance = await db.get(Instance, instance_id)
            if instance is None or instance.state in {"stopping", "stopped"}:
                return
            instance.state = "error"
            instance.error_code = code
            instance.error_detail = detail[:2000]
            # container_id/container_ip are intentionally left set: with the
            # route and overlay removed the instance is unreachable, and the
            # next start retries stop while ensure_absent reaps by name.
            public_id = str(instance.public_id)
            container_id = instance.container_id
            await db.commit()
        await asyncio.to_thread(remove_route, self._traefik_dir, public_id)
        await asyncio.to_thread(remove_overlay, self._config.data_root / "overlays", public_id)
        if container_id:
            try:
                await self._docker.stop(container_id, grace_seconds=10)
            except Exception:
                logger.warning("instance %s: container stop failed during cleanup", instance_id)

    async def mark_error(self, instance_id: uuid.UUID, code: str, detail: str) -> None:
        async with self._lock(instance_id):
            # Redact with the instance's recoverable secrets before persisting.
            # Unlike _start, which scrubs the exception it caught, this public
            # entry point receives caller-supplied detail that may embed a
            # secret; error_detail is shown to admins, so it must be scrubbed
            # here rather than left to the caller (item 4b).
            async with self._sessionmaker() as db:
                instance = await db.get(Instance, instance_id)
                secrets = (
                    await recover_redaction_secrets(db, instance, self._box)
                    if instance is not None
                    else []
                )
            await self._mark_error_locked(instance_id, code, redact_logs(detail, secrets))

    async def restart_by_id(self, instance_id: uuid.UUID) -> None:
        """Stop a crashed container and spawn a fresh start (used by the supervisor).

        Keys are not revoked here: the subsequent ``_start`` re-issues
        credentials, which revokes the old active keys under the same lock.
        """
        async with self._lock(instance_id):
            async with self._sessionmaker() as db:
                instance = await db.get(Instance, instance_id)
                if instance is None:
                    return
                if instance.container_id:
                    try:
                        await self._docker.stop(instance.container_id, grace_seconds=10)
                    except Exception:
                        # Tolerated: _start retries the stop and ensure_absent
                        # reaps any leaked container by its fixed name.
                        pass
                instance.state = "stopped"
                instance.container_id = None
                instance.container_ip = None
                public_id = str(instance.public_id)
                await db.commit()
            await asyncio.to_thread(remove_route, self._traefik_dir, public_id)
        self._tasks.spawn(f"start:{instance_id}", self._start(instance_id))

    async def stop(self, instance: Instance, *, revoke_keys: bool = True) -> None:
        async with self._lock(instance.id):
            async with self._sessionmaker() as db:
                row = await db.get(Instance, instance.id)
                if row is None:
                    return
                row.state = "stopping"
                # Capture from the fresh row: a concurrent restart may have
                # swapped the container since the caller loaded `instance`.
                container_id = row.container_id
                public_id = str(row.public_id)
                await db.commit()
            await asyncio.to_thread(remove_route, self._traefik_dir, public_id)
            if container_id:
                try:
                    await self._docker.stop(container_id, grace_seconds=30)
                except Exception:
                    logger.warning("instance %s: container stop failed during cleanup", public_id)
            async with self._sessionmaker() as db:
                row = await db.get(Instance, instance.id)
                if row is None:
                    return
                row.state = "stopped"
                row.container_id = None
                row.container_ip = None
                row.stopped_at = utcnow()
                await db.commit()
            # Revoke under the same per-instance lock so a concurrent restart
            # cannot issue fresh active keys between the stopped commit and
            # revocation (which would then be revoked by mistake).
            if revoke_keys:
                from platform_core.models import InstanceApiKey, VirtualKey

                async with self._sessionmaker() as db:
                    for model in (InstanceApiKey, VirtualKey):
                        rows = cast(
                            Sequence[InstanceApiKey | VirtualKey],
                            (
                                await db.execute(
                                    select(model).where(
                                        model.instance_id == instance.id,
                                        model.status == "active",
                                    )
                                )
                            )
                            .scalars()
                            .all(),
                        )
                        for key in rows:
                            key.status = "revoked"
                            key.revoked_at = utcnow()
                    await db.commit()

    async def _load_row_map(self) -> dict[str, str]:
        import json

        text = await asyncio.to_thread(self._config.row_map_path.read_text, encoding="utf-8")
        row_map: dict[str, str] = json.loads(text)
        return row_map
