"""Sandboxed compatibility probe and row discovery for plugin bundles.

The probe is the security boundary for untrusted plugin host code (catalog
spec §5.3): a temporary container runs the pinned runtime image with
``dsh --profile web [--patch /probe/overlay.yml] --dump-config``. The baseline
dump (no bundle) and the candidate dump (bundle mounted + a one-row insert
overlay) are diffed; the new row ids become ``Plugin.row_ids`` and the diff is
the compatibility gate.

**Its own container path.** :meth:`PluginProbe._run_dump` does NOT reuse
:meth:`DockerRuntime.start`: the instance path forces a network join and an IP
and validates instance-only workspace/skills/overlay guards. The probe needs
none of that and must be independently testable. The container contract is
fixed here: non-root ``1000:1000``, read-only root, a writable ``HOME`` tmpfs
(``DSH_HOME``) and a ``noexec,nosuid`` ``/tmp`` tmpfs, all capabilities
dropped, ``no-new-privileges``, ``network_mode="none"``, memory/CPU/PID limits,
and exactly three environment variables. The environment is built from
:data:`PROBE_ENV`, never from ``os.environ``, so a deployment's
``DSH_PLATFORM_*`` credentials (instance token, LLM key, control URLs) can
never reach untrusted plugin code. A test asserts that invariant even when
``os.environ`` carries such keys.

**Baseline caching.** The baseline is a property of the pinned image, not of a
plugin, so its parsed row ids are cached per image on the probe instance (the
image tag is the cache key; a tag bump is a new entry). The cache is
opt-out-able (:class:`PluginProbe` ``cache_baseline=False``) and each instance
also exposes the cache it populated, so a test can prove the second probe does
not re-run the baseline. Concurrent first probes are serialized by a lock so
the image is not dumped once per racing task.

**Gate.** The candidate dump must exit 0, parse into a row list, contain the
deterministic inserted id, and retain every baseline row (no protected
platform row disappeared). **The dump alone is not enough**: ``--dump-config``
only composes the static profile tree and never imports the bundle, so a
bundle with a throwing entry or a missing entry file still dumps "success".
A second, detached **boot phase** runs
``dsh --profile web --patch /probe/overlay.yml --no-open --host 127.0.0.1
--port 0``; ``dsh web`` genuinely imports the host bundle, prints
``dsh web: http://...`` on readiness, and reports per-entry activation
failures (``dsh: warning: 1 entry did not activate`` followed by a line
naming the row id and ``file:///opt/dsh-plugins/...``). The boot phase
therefore requires readiness AND no line attributable to this plugin (by
deterministic id or storage-path prefix; unrelated profile noise is ignored).
Attribution is deliberately by identity and never by wording: an import
failure reads ``...: failed to import: ...`` but an ``apply()`` failure reads
``<id> (<url>): Error: ...`` with no fixed keyword, and that is the most
common real incompatibility. A plugin that does not activate is a probe
failure whatever the process exit code said. Readiness is not the end: the
boot phase keeps polling for ``PROBE_BOOT_SETTLE_SECONDS`` afterwards and
fails on a clean-exit violation or a late activation line, because a plugin
that throws from a ``nextTick``/timer surfaces only after listen. The residual
risk is explicit: a failure emitted after that window still passes -- every
bounded probe has such a window. The readiness line's live ``?token=`` never
reaches a log/error/audit: failures pass through :func:`redact_logs`, and
:meth:`PluginProbe._bounded` redacts before it truncates. Note the budget is
per container run (60 s each): a cold probe runs baseline, candidate and boot,
so it may take up to three times that; each individual run is bounded.

**Row discovery reality.** The pinned dsh build exposes no runtime row dump,
so auto-registered plugin rows are NOT observable through either surface.
``row_ids`` is therefore the deterministic insert id only. The baseline
diff is deliberately retained: if a future dsh build starts including
runtime rows in its dump, `candidate - baseline` begins producing them
without rewriting the probe. Any failure raises a typed
:class:`PluginProbeError` with a redacted, truncated ``detail``.

**Failure semantics.** Errors are applied to the row by
:func:`run_plugin_acquisition`, not raised to a request: a probe failure is a
retryable ``acquisition_state=error`` (stage ``error``), matching the B2
acquisition contract. Cancellation is never swallowed.

**YAML tolerance.** The dump is a YAML list of row dicts whose values may be
tagged JavaScript scalars (``!!js ...``); ``yaml.safe_load`` refuses unknown
tags. :class:`_DumpLoader` (a copy of ``scripts/row_map.py``'s loader) keeps
tagged scalars as raw text and never evaluates them. The loader is duplicated
rather than extracted because ``scripts/row_map.py`` runs inside the
``dsh-runtime`` image build, where ``platform_api`` is not installed, so it
cannot import this module; keeping a small copy on both sides is the only
option that preserves that build contract.

**Leaked containers.** The probe removes its container in a ``finally``, but
two paths can still leak a ``dshp.role=plugin-probe`` container: a hard process
kill between ``containers.run`` returning and the ``finally`` being entered,
and ``containers.run`` raising after the daemon already created the container.
:meth:`PluginProbe.reap_orphaned_containers` force-removes that label and the
startup sweep runs it before spawning any acquisition.

**Durability (§5.6).** :func:`plugin_acquisition_sweep` re-spawns stranded
``pending`` rows at a retryable stage (bounded by
:data:`MAX_ACQUISITION_ATTEMPTS`) and :func:`plugin_acquisition_watchdog_once`
marks a pending attempt older than :data:`ACQUISITION_TIMEOUT_SECONDS` as
``acquisition_timeout``. Both decisions are pure (:func:`should_respawn`,
:func:`is_timed_out`) and both writes are fenced so a finished row is never
resurrected. A respawn resets ``acquisition_started_at`` so the watchdog cannot
immediately re-time-out the attempt it just restarted.

**Residuals (accepted).** (1) Superseded version trees and ``.staging``/
``.uploads`` residue are not reaped after an upgrade: deleting the superseded
tree while a live container still has it bind-mounted would break that
container, so a rollout-aware reaper is a follow-up. (2) ``config_hash``
includes bundle identity even for a disabled link, so background acquisition
advancing can roll out instances that render nothing. (3) Adding bundle
identity to the hash payload forces a one-time global rollout on deploy.
(4) A deployment without Docker has no sweep/watchdog: both are gated on a
constructed probe (acquisition needs the container runtime anyway).
(5) The startup sweep's fan-out over many stranded rows is unbounded on the
acquisition side: each respawn is a background task, and the probe semaphore
bounds only the Docker phase. This is rare (a crash with many concurrently
pending rows) and bounded by catalog size, so it is accepted.
(6) Cancelling a staged upgrade (``PATCH {"cancel_upgrade": true}``) clears
the DB target but leaves the already-staged tree on disk; a later upgrade to
the same version reaps and re-stores it, and DELETE removes it, so the
residue is bounded by operator actions.
(7) DELETE removes the whole package directory once the last row is gone.
That includes a tree a still-running instance may have bind-mounted until its
next rollout; deleting it is safe on POSIX (the mount keeps the inode) but
belongs to the same rollout-aware reaper as residual (1).

**Layering (follow-up).** This module mixes the sandbox runner
(:class:`PluginProbe`) with acquisition orchestration
(:func:`run_plugin_acquisition`, the upgrade promotion, and the durability
sweep/watchdog). TODO(follow-up): split the runner from the orchestration
rather than growing both here and in ``admin_catalog``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import yaml
from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.services.audit import record
from platform_api.services.docker_runtime import redact_logs
from platform_api.services.plugin_packages import (
    PluginPackageError,
    acquire_plugin,
    plugin_package_dir,
    plugin_root,
    plugin_storage_path,
    read_stored_manifest,
    skill_tree_checksum,
)
from platform_api.services.skill_deps import append_log, redact_line
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.models import Plugin
from platform_core.timeutil import utcnow

logger = logging.getLogger(__name__)

#: Hard bound on one dump (§5.3). A hostile plugin cannot keep the probe alive.
PROBE_TIMEOUT_SECONDS = 60.0
#: Concurrent probes allowed process-wide (§5.3).
PROBE_MAX_CONCURRENCY = 2
#: Captured stdout/stderr cap. The real dump is ~45 KiB; 1 MiB leaves ample
#: headroom while bounding a hostile plugin's output. The container log driver
#: is capped at the same size so the daemon never buffers more either.
MAX_OUTPUT_BYTES = 1024 * 1024
#: Redacted failure text kept in ``error_detail`` / log lines.
MAX_ERROR_DETAIL = 2000
#: Container resource limits (§5.3 "memory/CPU limits applied").
PROBE_MEMORY_LIMIT = "1g"
PROBE_PIDS_LIMIT = 256
PROBE_NANO_CPUS = 1_000_000_000
#: Probe mount points. The bundle is mounted where the real instance mounts it
#: (§5.4) so the recorded overlay insert is identical to production.
PROBE_OVERLAY_DIR = "/probe"
PROBE_OVERLAY_TARGET = f"{PROBE_OVERLAY_DIR}/overlay.yml"
#: Host directory (under ``data_root``) for the probe overlay. It MUST live in
#: a host-shared path: bind sources are resolved by the HOST daemon, and the
#: deployed platform-api container mounts only ``data_root`` -- a
#: ``tempfile.TemporaryDirectory()`` path inside that container does not exist
#: on the host, so Docker would create an empty directory and every probe
#: would fail. It lives under the plugin root
#: (``<data_root>/plugins/.probe``), NOT in a per-package
#: ``.staging``/``.uploads`` directory.
PROBE_WORK_DIRNAME = ".probe"
#: Launcher flags precede app flags (``entrypoint.sh``): ``--patch`` is a
#: launcher flag. Verified against ``dsh --help`` and the pinned image.
PROBE_BASELINE_COMMAND: tuple[str, ...] = ("--profile", "web", "--dump-config")
PROBE_CANDIDATE_COMMAND: tuple[str, ...] = (
    "--profile",
    "web",
    "--patch",
    PROBE_OVERLAY_TARGET,
    "--dump-config",
)
#: ``--dump-config`` only composes the static profile tree; it NEVER imports
#: the bundle. The boot phase does, so activation failures are observable.
PROBE_BOOT_COMMAND: tuple[str, ...] = (
    "--profile",
    "web",
    "--patch",
    PROBE_OVERLAY_TARGET,
    "--no-open",
    "--host",
    "127.0.0.1",
    "--port",
    "0",
)
#: Readiness signal printed by ``dsh web`` on stdout. The line also carries a
#: live ``?token=`` query; it is never persisted (failures go through
#: :func:`redact_logs`, which rewrites ``token=***``).
PROBE_READY_MARKER = "dsh web: http://"
#: How often the boot phase re-reads logs/status while waiting for readiness.
PROBE_BOOT_POLL_SECONDS = 0.1
#: After readiness, keep observing for this long so a plugin that throws on
#: ``nextTick``/a timer/unhandled rejection is still caught. A few poll
#: intervals, well inside the per-run budget.
PROBE_BOOT_SETTLE_SECONDS = 0.5
#: Short bound on every non-wait Docker API call (logs/reload/remove). A hung
#: daemon must not pin a semaphore slot or block shutdown's ``cancel_all``.
PROBE_DOCKER_CALL_TIMEOUT_SECONDS = 5.0
#: Exactly the instance's read-only/noexec-safe environment minus every
#: platform credential (§5.3). ``DSH_HOME`` is writable so dsh can compose the
#: profile; ``NARB_DISABLE_NATIVE_CACHE`` mirrors ``_instance_env`` because the
#: probe runs read-only with a ``noexec`` ``/tmp``. No ``DSH_PLATFORM_*`` key is
#: ever added; this constant is the only source of the env.
PROBE_ENV: dict[str, str] = {
    "DSH_HOME": "/home/dsh/.dsh",
    "DSH_TELEMETRY_DISABLED": "1",
    "NARB_DISABLE_NATIVE_CACHE": "1",
}
#: Startup-sweep bound: a stranded pending row is re-spawned at most this many
#: times before it is marked error. An admin retry does not reset the counter
#: (the watchdog/attempt bookkeeping belongs to ``acquire_plugin``), but a NEW
#: staged upgrade resets it so an earlier row's history cannot exhaust the
#: budget for the next upgrade.
MAX_ACQUISITION_ATTEMPTS = 3
#: A pending row OLDER than this with NO live acquisition task is marked
#: ``acquisition_timeout`` (§5.6). This is a grace period for ownerless rows,
#: not a probe budget: the watchdog skips rows whose in-process task is live
#: (a queued probe is still making bounded progress), and every Docker call has
#: its own hard cap. 600 s gives an operator several restart windows before the
#: row is made retryable by the watchdog; it is deliberately longer than one
#: fetch (2 x ``plugin_packages.FETCH_TIMEOUT`` = 240 s) plus a probe, because
#: those budgets already bound a LIVE attempt.
ACQUISITION_TIMEOUT_SECONDS = 600.0
#: How often the watchdog rescans pending rows while the app is running.
ACQUISITION_WATCHDOG_INTERVAL_SECONDS = 30.0
#: Pending stages a startup sweep may resume. ``fetch``/``extract`` restart in
#: the acquisition service; ``discover`` means the bundle is stored and only the
#: probe is missing; ``error`` is where a failed attempt records itself (and is
#: therefore retryable). ``ready`` is terminal.
RETRYABLE_ACQUISITION_STAGES = frozenset({"fetch", "extract", "discover", "error"})
PROBE_TMP_FLAGS = "rw,noexec,nosuid,size=64m"
PROBE_HOME_FLAGS = "rw,nosuid,nodev,noexec,size=64m"
PROBE_LABELS = {"dshp.role": "plugin-probe"}


class PluginProbeError(Exception):
    """A probe failed; ``detail`` is redacted and truncated for the row.

    ``code`` is the stable machine-readable reason recorded in the bounded
    log (``error: <code>: <detail>``) and surfaced by ``error_detail``.
    """

    code = "probe_failed"

    def __init__(self, message: str) -> None:
        self.detail = _redacted_detail(message)
        super().__init__(self.detail)


class ProbeUnavailableError(PluginProbeError):
    """No container runtime is configured; the probe cannot run."""

    code = "probe_unavailable"


class ProbeTimeoutError(PluginProbeError):
    """The dump did not finish inside :data:`PROBE_TIMEOUT_SECONDS`."""

    code = "probe_timeout"


class ProbeExitError(PluginProbeError):
    """The container exited non-zero."""

    code = "probe_exit_failed"


class ProbeDumpError(PluginProbeError):
    """stdout was not a parseable dump row list."""

    code = "probe_invalid_dump"


class ProbeGateError(PluginProbeError):
    """The dump parsed but failed the compatibility gate."""

    code = "probe_gate_failed"


class ProbeBootError(PluginProbeError):
    """The boot run exited before it printed the readiness line."""

    code = "probe_boot_failed"


class ProbeActivationError(PluginProbeError):
    """The boot run reported an activation failure attributable to this plugin."""

    code = "probe_activation_failed"


def acquisition_percent(state: str, stage: str) -> int:
    """Best-effort stage progress for ``GET .../acquisition`` (§6.1).

    Mirrors ``skill_deps.deps_percent``: a terminal STATE reads 100; otherwise
    a known non-terminal stage maps to a fixed percentage. ``stage="error"``
    with ``state="pending"`` (the window right after ``_begin_attempt``) must
    NOT read 100 -- nothing has finished yet.
    """
    if state in {"ready", "error"}:
        return 100
    return {"fetch": 10, "extract": 40, "discover": 70}.get(stage, 0)


def _redacted_detail(text: str) -> str:
    """Audit redaction first, truncation second (never truncate a secret)."""
    return redact_line(str(text))[:MAX_ERROR_DETAIL]


def deterministic_plugin_id(package_name: str) -> str:
    """The overlay insert id: ``plugin-<sha256(package_name)[:12]>``.

    Deterministic so the probe and the real instance overlay address the same
    row (§5.3 id stability); derived only from the package name so a version
    change does not rename the row.
    """
    digest = hashlib.sha256(package_name.encode("utf-8")).hexdigest()[:12]
    return f"plugin-{digest}"


@dataclass(frozen=True)
class ProbeResult:
    """A passed probe: the deterministic insert id and every new row id."""

    inserted_id: str
    row_ids: tuple[str, ...]


class _DumpLoader(yaml.SafeLoader):
    """``SafeLoader`` tolerant of the dump's tagged JavaScript scalars.

    Copy of ``scripts/row_map.py``'s loader (see the module docstring for why
    it is duplicated). Tagged values are kept as raw text; nothing is
    evaluated, and the surrounding row structure still loads.
    """


def _construct_tagged_text(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node) if isinstance(node, yaml.MappingNode) else None


_DumpLoader.add_constructor("tag:yaml.org,2002:js", _construct_tagged_text)
_DumpLoader.add_multi_constructor("!", _construct_tagged_text)


def parse_dump(text: str) -> list[dict[str, Any]]:
    """Parse a dump into row dicts, preserving tagged JavaScript scalars."""
    try:
        data = yaml.load(text, Loader=_DumpLoader)  # noqa: S506 - local dsh dump
    except yaml.YAMLError as exc:
        raise ProbeDumpError(f"dump-config is not valid YAML: {exc}") from exc
    if not isinstance(data, list):
        raise ProbeDumpError("dump-config did not return a row list")
    return [row for row in data if isinstance(row, dict)]


def dump_row_ids(text: str) -> frozenset[str]:
    """The set of row ids in a dump (empty ids are ignored)."""
    ids = {str(row.get("id", "")) for row in parse_dump(text)}
    ids.discard("")
    return frozenset(ids)


def render_probe_overlay(*, inserted_id: str, bundle_path: str) -> str:
    """The one-insert probe overlay (much simpler than a project overlay).

    ``bundle_path`` is the ABSOLUTE container path of the bundle entry; the
    insert row config is empty because the probe only checks loadability and
    row discovery, not project configuration.
    """
    rows: list[dict[str, Any]] = [
        {
            "insert": [
                {
                    "id": inserted_id,
                    "name": bundle_path,
                    "config": {},
                }
            ]
        }
    ]
    return yaml.safe_dump(rows, sort_keys=False, allow_unicode=True)


def _as_probe_unavailable(exc: BaseException) -> ProbeUnavailableError | None:
    """Map docker-py failures to a clear ``probe_unavailable`` error.

    ``docker`` is imported lazily so this module stays importable when the SDK
    is absent (tests without Docker). A genuine bug is NOT a DockerException and
    keeps the generic ``probe_failed`` branch.
    """
    try:
        from docker.errors import DockerException
    except ImportError:
        return None
    if isinstance(exc, DockerException):
        return ProbeUnavailableError(
            f"container runtime error ({type(exc).__name__}): {exc}"
        )
    return None


def _chown_probe_file(path: Path, uid: int, gid: int) -> None:
    """Best-effort ``chown`` matching ``overlay_store._write_atomic``.

    The overlay is bind-mounted read-only into a uid-1000 container; on POSIX
    the file is chowned to 1000:1000 (mode 0600) so that container can read it.
    Windows has no ``os.chown``; Docker Desktop's bind semantics still allow
    the read there.
    """
    chown = getattr(os, "chown", None)
    if chown is None:
        return
    try:
        chown(path, uid, gid, follow_symlinks=False)
    except (NotImplementedError, PermissionError):
        return


def write_probe_overlay(target: Path, document: str) -> Path:
    """Atomically publish one probe overlay under the host-shared data root.

    Mirrors ``overlay_store._write_atomic``: unique temp file in the same
    directory, ``0600`` + ``chown 1000:1000``, then ``os.replace``. ``target``
    is chosen by the caller BEFORE the write so its ``finally`` can remove the
    file even if this thread finishes after a cancellation.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
    )
    tmp = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(document)
        os.chmod(tmp, 0o600)
        _chown_probe_file(tmp, 1000, 1000)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def remove_probe_overlay(path: Path) -> None:
    """Remove a probe overlay and prune its directory if it became empty."""
    path.unlink(missing_ok=True)
    try:
        path.parent.rmdir()
    except OSError:
        pass


def activation_failure(
    stdout: str, stderr: str, *, inserted_id: str, storage_path: str
) -> str | None:
    """Return the attributable activation-failure block, or ``None``.

    Attribution is by IDENTITY only — the deterministic row id or this
    plugin's ``/opt/dsh-plugins/<pkg>/<ver>/`` prefix — so an unrelated broken
    row in the profile never fails this probe. It must not depend on the
    error's wording: dsh reports an import failure as ``...: failed to import:
    ...`` but an ``apply()`` failure as ``<id> (<url>): Error: ...`` with no
    fixed keyword at all, and that is the most common real incompatibility
    (a plugin assuming a ctx API the pinned build lacks). A successful boot
    prints only the readiness line, so no attributable line means activated.
    The detail is redacted: the boot output may contain the readiness
    ``?token=``.
    """
    hits = [
        line.strip()
        for line in f"{stdout}\n{stderr}".splitlines()
        # The readiness line is never an activation failure, even if a future
        # dsh build echoed the bundle URL in it. This assumes dsh never echoes
        # a successfully loaded bundle path on success (only warnings name it).
        if PROBE_READY_MARKER not in line
        and (inserted_id in line or storage_path in line)
    ]
    if not hits:
        return None
    return redact_logs("plugin did not activate: " + " | ".join(hits[:5]))


class PluginProbe:
    """Runs sandboxed baseline/candidate dumps against the pinned image.

    ``client`` is the Docker SDK client (the same one :class:`DockerRuntime`
    wraps); it is only used for ``containers.run`` on throwaway containers.
    ``config.dsh_image`` is the image under test.
    """

    def __init__(
        self,
        client: Any,
        config: PlatformConfig,
        *,
        timeout: float = PROBE_TIMEOUT_SECONDS,
        max_concurrency: int = PROBE_MAX_CONCURRENCY,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
        docker_call_timeout: float = PROBE_DOCKER_CALL_TIMEOUT_SECONDS,
        cache_baseline: bool = True,
    ) -> None:
        self._client = client
        self._image = config.dsh_image
        self._data_root = Path(config.data_root)
        self._timeout = timeout
        self._docker_call_timeout = docker_call_timeout
        self._max_output_bytes = max_output_bytes
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._cache_baseline = cache_baseline
        self._baseline_cache: dict[str, frozenset[str]] = {}
        self._baseline_lock = asyncio.Lock()

    @property
    def baseline_cache(self) -> dict[str, frozenset[str]]:
        """The per-image baseline row ids this instance has recorded."""
        return dict(self._baseline_cache)

    async def baseline_row_ids(self) -> frozenset[str]:
        """The full dump's row ids for the pinned image (cached per image)."""
        cached = self._baseline_cache.get(self._image)
        if cached is not None and self._cache_baseline:
            return cached
        async with self._baseline_lock:
            if self._cache_baseline:
                cached = self._baseline_cache.get(self._image)
                if cached is not None:
                    return cached
            output = await self._run_dump(command=PROBE_BASELINE_COMMAND, volumes={})
            ids = dump_row_ids(output)
            if not ids:
                raise ProbeDumpError("baseline dump contained no row ids")
            if self._cache_baseline:
                self._baseline_cache[self._image] = ids
            return ids

    async def reap_orphaned_containers(self) -> int:
        """Force-remove leftover ``dshp.role=plugin-probe`` containers (§5.6).

        The probe removes its container in a ``finally``, but a hard process
        kill between ``containers.run`` returning and that finally (or a create
        that raised after the daemon created the container) can leak one. The
        startup sweep calls this BEFORE spawning any acquisition, so a matching
        container is necessarily residue from a previous process. Returns the
        number removed; individual failures (including the bounded-call
        timeout) are logged, never raised.

        Reaping EVERY probe-labelled container assumes a single platform-api
        process: the in-process ``TaskRegistry`` liveness checks make the same
        assumption. Both daemon calls go through :meth:`_docker`, so a wedged
        daemon cannot hold the startup lifespan open.
        """
        try:
            containers = await self._docker(
                self._client.containers.list,
                all=True,
                filters={"label": "dshp.role=plugin-probe"},
            )
        except PluginProbeError as exc:
            logger.warning("plugin probe: cannot list orphaned containers: %s", exc)
            return 0
        removed = 0
        for container in containers:
            try:
                await self._docker(container.remove, force=True)
                removed += 1
            except Exception:
                logger.warning(
                    "plugin probe: cannot remove an orphaned probe container",
                    exc_info=True,
                )
        return removed

    async def probe(
        self,
        *,
        package_name: str,
        version: str,
        bundle_entry: str,
        bundle_path: str,
    ) -> ProbeResult:
        """Run the candidate dump + boot phase and apply the compatibility gate.

        ``bundle_path`` is the HOST directory to mount read-only; the container
        sees it at :func:`plugin_storage_path`. The gate is: the candidate dump
        parses, contains the inserted id, and retains every baseline row; the
        boot run reaches ``dsh web: http://``; and the boot log contains NO
        activation failure attributable to this plugin. Raises a
        :class:`PluginProbeError` subclass on any failure.
        """
        if not await asyncio.to_thread(Path(bundle_path).is_dir):
            raise ProbeGateError(f"bundle directory is missing: {bundle_path}")
        baseline = await self.baseline_row_ids()
        inserted_id = deterministic_plugin_id(package_name)
        storage_path = plugin_storage_path(package_name, version)
        bundle_abs = f"{storage_path}/{bundle_entry}"
        overlay = render_probe_overlay(inserted_id=inserted_id, bundle_path=bundle_abs)
        # The path is fixed BEFORE the write and the write is a shielded task,
        # so a cancellation cannot let the worker publish AFTER the cleanup
        # unlinked the (not-yet-existing) path: the finally awaits the task
        # first, then removes whatever it published.
        overlay_file = (
            plugin_root(self._data_root) / PROBE_WORK_DIRNAME / f"{uuid.uuid4().hex}.yml"
        )
        overlay_task = asyncio.ensure_future(
            asyncio.to_thread(write_probe_overlay, overlay_file, overlay)
        )
        try:
            await asyncio.shield(overlay_task)
            volumes = {
                bundle_path: {"bind": storage_path, "mode": "ro"},
                str(overlay_file): {"bind": PROBE_OVERLAY_TARGET, "mode": "ro"},
            }
            output = await self._run_dump(command=PROBE_CANDIDATE_COMMAND, volumes=volumes)
            candidate = dump_row_ids(output)
            if inserted_id not in candidate:
                raise ProbeGateError(
                    "the bundle did not load: the inserted row "
                    f"{inserted_id} is absent from the candidate dump"
                )
            missing = baseline - candidate
            if missing:
                listed = ", ".join(sorted(missing)[:10])
                raise ProbeGateError(
                    f"baseline rows disappeared from the candidate dump: {listed}"
                )
            # ``--dump-config`` is static: it never imports the bundle, so the
            # boot phase is the only place activation is observable.
            await self._run_boot(
                volumes=volumes, inserted_id=inserted_id, storage_path=storage_path
            )
        finally:
            try:
                await overlay_task
            except BaseException:
                # The initial await already surfaced a write failure; a
                # cancellation here must still wait for the worker to finish
                # (it may publish) before unlinking below.
                logger.warning(
                    "plugin probe: overlay write did not complete; removing residue",
                    exc_info=True,
                )
            await self._safe_remove_overlay(overlay_file)
        # Today dsh exposes no runtime row dump, so this diff yields only the
        # deterministic insert id (auto-registered rows are unobservable). The
        # diff is kept so a future dsh surface that includes runtime rows
        # starts producing them without a probe rewrite.
        new_ids = (candidate - baseline) | {inserted_id}
        return ProbeResult(inserted_id=inserted_id, row_ids=tuple(sorted(new_ids)))

    def _run_kwargs(self, volumes: dict[str, dict[str, str]]) -> dict[str, Any]:
        """The fixed sandbox contract (§5.3). No caller input can loosen it."""
        return {
            "detach": True,
            "user": "1000:1000",
            "read_only": True,
            "network_mode": "none",
            "environment": dict(PROBE_ENV),
            "volumes": volumes,
            "tmpfs": {
                "/tmp": PROBE_TMP_FLAGS,
                "/home/dsh/.dsh": PROBE_HOME_FLAGS,
            },
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "mem_limit": PROBE_MEMORY_LIMIT,
            "pids_limit": PROBE_PIDS_LIMIT,
            "nano_cpus": PROBE_NANO_CPUS,
            # Bypass the image entrypoint, which requires instance env
            # (DSH_PLATFORM_PUBLIC_ID/PUBLIC_URL/...) the probe must not set.
            "entrypoint": ["dsh"],
            "labels": dict(PROBE_LABELS),
            "log_config": {
                "type": "json-file",
                "config": {"max-size": "1m", "max-file": "1"},
            },
        }

    async def _run_dump(
        self,
        *,
        command: Sequence[str],
        volumes: dict[str, dict[str, str]],
    ) -> str:
        """Run one sandboxed dump and return bounded stdout.

        The semaphore caps concurrent probes. The container is removed in a
        ``finally`` on success, failure, timeout, and cancellation; a timeout
        force-removes it, which also releases the blocked ``wait``.
        """
        async with self._semaphore:
            container = await self._create_container(command=command, volumes=volumes)
            try:
                try:
                    status = await asyncio.wait_for(
                        asyncio.to_thread(container.wait), timeout=self._timeout
                    )
                except TimeoutError as exc:
                    raise ProbeTimeoutError(
                        f"probe did not finish within {self._timeout:g}s"
                    ) from exc
                stdout = await self._docker(container.logs, stdout=True, stderr=False)
                stderr = await self._docker(container.logs, stdout=False, stderr=True)
                exit_code = int(status.get("StatusCode", 1))
                if exit_code != 0:
                    reason = self._bounded(stderr) or self._bounded(stdout)
                    raise ProbeExitError(f"probe exited with status {exit_code}: {reason}")
                return self._bounded(stdout)
            finally:
                await self._safe_remove(container)

    async def _run_boot(
        self,
        *,
        volumes: dict[str, dict[str, str]],
        inserted_id: str,
        storage_path: str,
    ) -> None:
        """Boot the profile detached and wait for readiness + clean activation.

        ``dsh web`` imports the inserted host bundle and reports per-entry
        activation failures even while it keeps booting with exit status 0, so
        a successful exit is NOT the gate. Readiness is the
        ``dsh web: http://`` line; an attributable activation line fails the
        probe immediately. After readiness the loop keeps observing for
        :data:`PROBE_BOOT_SETTLE_SECONDS` so a plugin that throws on
        ``nextTick``, a timer, or an unhandled rejection is still caught, and
        a non-zero exit during that window fails the probe. The container is
        force-removed in a ``finally`` on every path.
        """
        async with self._semaphore:
            container = await self._create_container(
                command=PROBE_BOOT_COMMAND, volumes=volumes
            )
            try:
                deadline = time.monotonic() + self._timeout
                ready_at: float | None = None
                while True:
                    await self._docker(container.reload)
                    # tail=200 bounds each poll (readiness/activation are the
                    # most recent lines); keeping the TAIL is essential.
                    stdout = self._bounded(
                        await self._docker(
                            container.logs, stdout=True, stderr=False, tail=200
                        ),
                        tail=True,
                    )
                    stderr = self._bounded(
                        await self._docker(
                            container.logs, stdout=False, stderr=True, tail=200
                        ),
                        tail=True,
                    )
                    failure = activation_failure(
                        stdout, stderr, inserted_id=inserted_id, storage_path=storage_path
                    )
                    if failure is not None:
                        raise ProbeActivationError(failure)
                    exited = str(getattr(container, "status", "")) in {"exited", "dead"}
                    if ready_at is None and PROBE_READY_MARKER in stdout:
                        ready_at = time.monotonic()
                    if exited:
                        if ready_at is None:
                            # Redact BEFORE truncating: the readiness line
                            # carries a live ``?token=``.
                            reason = redact_logs(stderr or stdout)
                            raise ProbeBootError(
                                f"boot exited before readiness: {reason}"
                            )
                        # After readiness, an exit must still be clean; otherwise
                        # a plugin that throws in a nextTick/timer is missed.
                        result = await self._docker(container.wait)
                        exit_code = int(result.get("StatusCode", 1))
                        if exit_code != 0:
                            reason = redact_logs(stderr or stdout)
                            raise ProbeBootError(
                                f"boot exited with status {exit_code} after readiness: {reason}"
                            )
                        return
                    if ready_at is not None and (
                        time.monotonic() - ready_at >= PROBE_BOOT_SETTLE_SECONDS
                    ):
                        return
                    # Readiness at the very end of the budget still needs its
                    # settle window; bounding it by the earlier deadline would
                    # report "never became ready" for a boot that did.
                    settle_deadline = (
                        max(deadline, ready_at + PROBE_BOOT_SETTLE_SECONDS)
                        if ready_at is not None
                        else deadline
                    )
                    if time.monotonic() >= settle_deadline:
                        raise ProbeTimeoutError(
                            f"boot did not reach readiness within {self._timeout:g}s"
                        )
                    await asyncio.sleep(PROBE_BOOT_POLL_SECONDS)
            finally:
                await self._safe_remove(container)

    async def _create_container(
        self,
        *,
        command: Sequence[str],
        volumes: dict[str, dict[str, str]],
    ) -> Any:
        """Create+start one sandboxed container, shielded against cancellation."""
        run_task = asyncio.ensure_future(
            asyncio.to_thread(
                self._client.containers.run,
                self._image,
                command=list(command),
                **self._run_kwargs(volumes),
            )
        )
        try:
            # Shield the create: a cancellation here must not cancel the
            # worker future (which would discard the container handle and
            # leak an unremovable sandbox container).
            return await asyncio.shield(run_task)
        except asyncio.CancelledError:
            await self._discard_created_container(run_task)
            raise
        except Exception as exc:
            mapped = _as_probe_unavailable(exc)
            if mapped is not None:
                raise mapped from exc
            raise

    async def _discard_created_container(self, run_task: asyncio.Future[Any]) -> None:
        """Remove the container a shielded create produced after cancellation."""
        try:
            container = await run_task
        except BaseException:
            return
        await self._safe_remove(container)

    async def _docker(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        """Run one Docker SDK call off-loop under a short hard bound.

        ``container.wait`` has the per-phase budget; every other call
        (logs/reload/remove) gets :data:`PROBE_DOCKER_CALL_TIMEOUT_SECONDS` so
        a hung daemon cannot pin a semaphore slot forever or stall shutdown.
        """
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(func, *args, **kwargs),
                timeout=self._docker_call_timeout,
            )
        except TimeoutError as exc:
            raise ProbeTimeoutError(
                f"docker call did not return within {self._docker_call_timeout:g}s"
            ) from exc
        except Exception as exc:
            mapped = _as_probe_unavailable(exc)
            if mapped is not None:
                raise mapped from exc
            raise

    async def _safe_remove(self, container: Any) -> None:
        """Best-effort force-remove: cleanup must never mask the real result."""
        try:
            await self._docker(container.remove, force=True)
        except Exception:
            logger.warning("plugin probe: cannot remove probe container", exc_info=True)

    async def _safe_remove_overlay(self, path: Path) -> None:
        """Best-effort overlay removal; never mask the probe's own outcome."""
        try:
            await asyncio.to_thread(remove_probe_overlay, path)
        except Exception:
            logger.warning("plugin probe: cannot remove probe overlay", exc_info=True)

    def _bounded(self, raw: bytes | str, *, tail: bool = False) -> str:
        """Decode, REDACT, then cap captured output; ``tail`` keeps the newest.

        Redaction must precede truncation. A tail cut that lands inside a
        ``token=`` value would leave a bare suffix (``...fragment``) that
        neither ``redact_logs`` nor ``redact_line`` can match -- the exact
        invariant ``docker_runtime.redact_logs`` documents -- so the order is
        redact-then-cut, never the reverse.
        """
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        text = redact_logs(text)
        return text[-self._max_output_bytes :] if tail else text[: self._max_output_bytes]


async def _finish_ready(
    sessionmaker: async_sessionmaker[AsyncSession],
    plugin_id: uuid.UUID,
    token: datetime,
    *,
    package_name: str,
    version: str,
    row_ids: tuple[str, ...],
) -> bool:
    """Fenced transition ``(pending, token) -> ready`` plus the discovery audit."""
    async with sessionmaker() as db:
        plugin = await db.get(Plugin, plugin_id)
        if plugin is None:
            return False
        values: dict[str, Any] = {
            "acquisition_state": "ready",
            "acquisition_stage": "ready",
            "error_detail": "",
            "row_ids": list(row_ids),
            "acquisition_log": append_log(
                plugin.acquisition_log,
                [f"compatibility probe passed; discovered rows: {', '.join(row_ids)}"],
                stage="ready",
            ),
        }
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(Plugin)
                .where(
                    Plugin.id == plugin_id,
                    Plugin.acquisition_state == "pending",
                    Plugin.acquisition_started_at == token,
                )
                .values(**values)
            ),
        )
        if not result.rowcount:
            await db.rollback()
            logger.info("plugin %s: probe result superseded before commit", plugin_id)
            return False
        await record(
            db,
            action="plugin.discovery",
            actor_type="system",
            target_type="plugin",
            target_id=str(plugin_id),
            detail={
                "package_name": package_name,
                "version": version,
                "row_ids": list(row_ids),
            },
        )
        await db.commit()
        return True


async def _finish_error(
    sessionmaker: async_sessionmaker[AsyncSession],
    plugin_id: uuid.UUID,
    token: datetime,
    *,
    code: str,
    detail: str,
) -> bool:
    """Fenced transition ``(pending, token) -> error``; redacted reason only."""
    async with sessionmaker() as db:
        plugin = await db.get(Plugin, plugin_id)
        if plugin is None:
            return False
        reason = _redacted_detail(detail) or "compatibility probe failed"
        values: dict[str, Any] = {
            "acquisition_state": "error",
            "acquisition_stage": "error",
            "error_detail": reason,
            "acquisition_log": append_log(
                plugin.acquisition_log,
                [f"error: {code}: {reason}"],
                stage="error",
            ),
        }
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(Plugin)
                .where(
                    Plugin.id == plugin_id,
                    Plugin.acquisition_state == "pending",
                    Plugin.acquisition_started_at == token,
                )
                .values(**values)
            ),
        )
        await db.commit()
        if not result.rowcount:
            logger.info("plugin %s: probe failure superseded before commit", plugin_id)
            return False
        return True


async def _finish_upgrade_error(
    sessionmaker: async_sessionmaker[AsyncSession],
    plugin_id: uuid.UUID,
    token: datetime,
    *,
    live_version: str,
    code: str,
    detail: str,
) -> None:
    """Record an upgrade failure while the OLD ready version keeps serving.

    ``pending_version``/``staging_path`` are deliberately left in place: the
    row keeps its live ``version``/``storage_path``/``bundle_entry``/
    ``checksum``/``row_ids`` untouched, and the entitlement keeps serving that
    bundle (§5.5). The staged target also stays visible for a retry/PATCH.
    """
    await _finish_error(
        sessionmaker,
        plugin_id,
        token,
        code=code,
        detail=f"{detail}; version {live_version} keeps serving",
    )


async def _probe_and_promote_upgrade(
    sessionmaker: async_sessionmaker[AsyncSession],
    plugin_id: uuid.UUID,
    token: datetime,
    *,
    package_name: str,
    live_version: str,
    staged_version: str,
    host_path: str,
    probe: PluginProbe,
) -> None:
    """Probe the staged tree, then promote it atomically (§5.5).

    Upgrade acquisition writes only ``staging_path`` (no ``bundle_entry`` or
    ``checksum``), so both are re-derived here from the stored tree through the
    same manifest gate the archive path uses. Failure leaves the old version
    serving; success swaps every serving field in one fenced UPDATE.
    """
    staged_tree = Path(host_path)
    try:
        manifest_name, manifest_version, bundle_entry = await asyncio.to_thread(
            read_stored_manifest, staged_tree
        )
        checksum = await asyncio.to_thread(skill_tree_checksum, staged_tree)
    except PluginPackageError as exc:
        await _finish_upgrade_error(
            sessionmaker,
            plugin_id,
            token,
            live_version=live_version,
            code="invalid_plugin_package",
            detail=str(exc),
        )
        return
    if (manifest_name, manifest_version) != (package_name, staged_version):
        await _finish_upgrade_error(
            sessionmaker,
            plugin_id,
            token,
            live_version=live_version,
            code="invalid_plugin_package",
            detail="staged bundle manifest name/version does not match the upgrade",
        )
        return
    try:
        result = await probe.probe(
            package_name=package_name,
            version=staged_version,
            bundle_entry=bundle_entry,
            bundle_path=host_path,
        )
    except asyncio.CancelledError:
        raise
    except PluginProbeError as exc:
        await _finish_upgrade_error(
            sessionmaker,
            plugin_id,
            token,
            live_version=live_version,
            code=exc.code,
            detail=exc.detail,
        )
        return
    except Exception as exc:
        await _finish_upgrade_error(
            sessionmaker,
            plugin_id,
            token,
            live_version=live_version,
            code="probe_failed",
            detail=f"probe failed unexpectedly ({type(exc).__name__}): {exc}",
        )
        return
    await _promote_upgrade(
        sessionmaker,
        plugin_id,
        token,
        package_name=package_name,
        live_version=live_version,
        staged_version=staged_version,
        bundle_entry=bundle_entry,
        checksum=checksum,
        row_ids=result.row_ids,
    )


async def _promote_upgrade(
    sessionmaker: async_sessionmaker[AsyncSession],
    plugin_id: uuid.UUID,
    token: datetime,
    *,
    package_name: str,
    live_version: str,
    staged_version: str,
    bundle_entry: str,
    checksum: str,
    row_ids: tuple[str, ...],
) -> bool:
    """Fenced swap of the staged bundle into the serving fields.

    Fenced on ``(pending, token, pending_version=staged_version)`` so a
    watchdog timeout, a newer attempt, or a superseded PATCH cannot be
    overwritten by a late probe result.
    """
    async with sessionmaker() as db:
        plugin = await db.get(Plugin, plugin_id)
        if plugin is None:
            return False
        values: dict[str, Any] = {
            "version": staged_version,
            "storage_path": plugin_storage_path(package_name, staged_version),
            "bundle_entry": bundle_entry,
            "checksum": checksum,
            "row_ids": list(row_ids),
            "pending_version": None,
            "staging_path": None,
            "acquisition_state": "ready",
            "acquisition_stage": "ready",
            "error_detail": "",
            "acquisition_log": append_log(
                plugin.acquisition_log,
                [
                    f"upgrade promoted: {live_version} -> {staged_version}",
                    f"compatibility probe passed; discovered rows: {', '.join(row_ids)}",
                ],
                stage="ready",
            ),
        }
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(Plugin)
                .where(
                    Plugin.id == plugin_id,
                    Plugin.acquisition_state == "pending",
                    Plugin.acquisition_started_at == token,
                    Plugin.pending_version == staged_version,
                )
                .values(**values)
            ),
        )
        if not result.rowcount:
            await db.rollback()
            logger.info("plugin %s: upgrade promotion superseded before commit", plugin_id)
            return False
        await record(
            db,
            action="plugin.discovery",
            actor_type="system",
            target_type="plugin",
            target_id=str(plugin_id),
            detail={
                "package_name": package_name,
                "version": staged_version,
                "row_ids": list(row_ids),
                "upgraded_from": live_version,
            },
        )
        await db.commit()
        return True


async def run_plugin_acquisition(
    plugin_id: uuid.UUID,
    *,
    sessionmaker: async_sessionmaker[AsyncSession],
    client: Any,
    config: PlatformConfig,
    secret_box: SecretBox,
    probe: PluginProbe | None,
) -> None:
    """Acquire then probe one plugin: fetch/extract -> discover -> ready/error.

    The probe is the full gate: structural dump checks plus a detached boot
    that must reach readiness and report no activation failure for this
    plugin, so a bundle that does not import becomes ``error`` regardless of
    the process exit code. ``acquire_plugin`` leaves the row ``pending`` at
    stage ``discover`` on success (or ``error`` on failure). This function
    re-reads the row and only probes a row that is still
    ``pending``/``discover``, using that row's ``acquisition_started_at`` as
    the fence token, so a superseded attempt abandons silently. Every
    transition is a conditional UPDATE on
    ``(id, state='pending', started_at=token)``; a zero rowcount means a newer
    attempt (or the watchdog) owns the row.

    Upgrade staging (§5.5): when ``pending_version`` is set, the staged tree is
    probed instead of the live one. Its manifest (``bundle_entry``) and tree
    checksum are re-derived from ``staging_path`` because upgrade acquisition
    records only the path; a passing probe promotes every serving field in one
    fenced UPDATE, and a failure leaves the OLD ready version serving.

    An outer guard covers DB errors after the probe and before
    ``_finish_ready`` (or any other unexpected phase failure): the task must
    not escape with the row stranded ``pending``/``discover`` (which the
    registry would report as "Task exception was never retrieved"). Where a
    fence token is known it best-effort records the same retryable ``error``
    a probe failure records; the chained context is suppressed.
    """
    token: datetime | None = None
    try:
        await acquire_plugin(
            plugin_id,
            sessionmaker=sessionmaker,
            client=client,
            config=config,
            secret_box=secret_box,
        )
        async with sessionmaker() as db:
            plugin = await db.get(Plugin, plugin_id)
            if plugin is None:
                return
            if plugin.acquisition_state != "pending" or plugin.acquisition_stage != "discover":
                return
            token = plugin.acquisition_started_at
            package_name = plugin.package_name
            version = plugin.version
            bundle_entry = plugin.bundle_entry
            staged_version = plugin.pending_version
            staging_path = plugin.staging_path
        if token is None:
            logger.warning("plugin %s: discover row has no attempt token", plugin_id)
            return
        if probe is None:
            if staged_version is not None:
                await _finish_upgrade_error(
                    sessionmaker,
                    plugin_id,
                    token,
                    live_version=version,
                    code=ProbeUnavailableError.code,
                    detail="container runtime is unavailable; cannot probe the staged upgrade",
                )
            else:
                await _finish_error(
                    sessionmaker,
                    plugin_id,
                    token,
                    code=ProbeUnavailableError.code,
                    detail=(
                        "container runtime is unavailable; cannot run the compatibility probe"
                    ),
                )
            return
        if staged_version is not None:
            if not staging_path:
                # ``staging_path`` PRESENCE is meaningful (the upgrade
                # acquisition finished staging); the path itself is
                # informational -- the host tree is re-derived from
                # ``package_name``/``pending_version`` below. Without the
                # marker there is nothing to promote and the live version
                # keeps serving.
                await _finish_upgrade_error(
                    sessionmaker,
                    plugin_id,
                    token,
                    live_version=version,
                    code="probe_gate_failed",
                    detail="staged bundle path is missing",
                )
                return
            staged_host_path = str(
                plugin_package_dir(plugin_root(config.data_root), package_name)
                / staged_version
            )
            await _probe_and_promote_upgrade(
                sessionmaker,
                plugin_id,
                token,
                package_name=package_name,
                live_version=version,
                staged_version=staged_version,
                host_path=staged_host_path,
                probe=probe,
            )
            return
        host_path = str(
            plugin_package_dir(plugin_root(config.data_root), package_name) / version
        )
        try:
            result = await probe.probe(
                package_name=package_name,
                version=version,
                bundle_entry=bundle_entry,
                bundle_path=host_path,
            )
        except asyncio.CancelledError:
            raise
        except PluginProbeError as exc:
            await _finish_error(
                sessionmaker, plugin_id, token, code=exc.code, detail=exc.detail
            )
            return
        except Exception as exc:
            await _finish_error(
                sessionmaker,
                plugin_id,
                token,
                code="probe_failed",
                detail=f"probe failed unexpectedly ({type(exc).__name__}): {exc}",
            )
            return
        await _finish_ready(
            sessionmaker,
            plugin_id,
            token,
            package_name=package_name,
            version=version,
            row_ids=result.row_ids,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if token is None:
            logger.error(
                "plugin %s: acquisition phase failed (%s)",
                plugin_id,
                type(exc).__name__,
            )
            return
        try:
            await _finish_error(
                sessionmaker,
                plugin_id,
                token,
                code="probe_failed",
                detail=(
                    "acquisition phase failed unexpectedly "
                    f"({type(exc).__name__}): {exc}"
                ),
            )
        except Exception as mark_exc:
            # Suppress the chained context so a possibly secret-bearing
            # exception is never printed alongside the inner failure.
            mark_exc.__suppress_context__ = True
            logger.error(
                "plugin %s: failed to record acquisition phase failure",
                plugin_id,
                exc_info=mark_exc,
            )


def plugin_acquisition_task_key(plugin_id: uuid.UUID) -> str:
    """One live acquisition task per plugin (deduplicated by TaskRegistry)."""
    return f"plugin-acquire:{plugin_id}"


def spawn_plugin_acquisition(
    tasks: Any,
    sessionmaker: async_sessionmaker[AsyncSession],
    config: PlatformConfig,
    secret_box: SecretBox,
    client: Any,
    probe: PluginProbe | None,
    plugin_id: uuid.UUID,
) -> None:
    """Spawn (or dedupe against) the background acquisition+probe task."""
    tasks.spawn(
        plugin_acquisition_task_key(plugin_id),
        run_plugin_acquisition(
            plugin_id,
            sessionmaker=sessionmaker,
            client=client,
            config=config,
            secret_box=secret_box,
            probe=probe,
        ),
    )


def should_respawn(
    *,
    state: str,
    stage: str,
    attempts: int,
    has_live_task: bool,
) -> bool:
    """Startup-sweep decision: a stranded pending row below the attempt bound.

    Stage-aware on purpose (``plugin_packages`` documents why): ``discover`` is
    a stored bundle awaiting the probe, not a stalled fetch, but both are
    resumable. ``ready`` is terminal even if a stale row still says pending.
    """
    return (
        state == "pending"
        and stage in RETRYABLE_ACQUISITION_STAGES
        and attempts < MAX_ACQUISITION_ATTEMPTS
        and not has_live_task
    )


def is_timed_out(
    *,
    state: str,
    started_at: datetime | None,
    now: datetime,
    seconds: float = ACQUISITION_TIMEOUT_SECONDS,
) -> bool:
    """Watchdog decision: a pending attempt that exceeded the horizon.

    ``started_at is None`` means no attempt ever began (the row was just
    inserted/retried and the task has not stamped its token yet); the sweep
    owns that case, not the watchdog.
    """
    return (
        state == "pending"
        and started_at is not None
        and now - started_at > timedelta(seconds=seconds)
    )


async def _mark_attempts_exhausted(
    sessionmaker: async_sessionmaker[AsyncSession],
    plugin_id: uuid.UUID,
    attempts: int,
    *,
    observed_started_at: datetime | None,
) -> None:
    """Mark a stranded pending row error once the attempt bound is reached.

    CAS on ``(state='pending', started_at=observed)`` -- the same fence as
    ``_timeout_if_stale`` -- so a row that was retried or respawned between the
    sweep's scan and this write is left to the newer attempt.
    ``pending_version``/``staging_path`` are untouched: the OLD ready version
    keeps serving (§5.5).
    """
    reason = f"no live task after {attempts} attempts"
    async with sessionmaker() as db:
        plugin = await db.get(Plugin, plugin_id)
        if plugin is None:
            return
        new_log = append_log(
            plugin.acquisition_log,
            [f"error: acquisition_attempts_exhausted: {reason}"],
            stage="error",
        )
        await db.execute(
            update(Plugin)
            .where(
                Plugin.id == plugin_id,
                Plugin.acquisition_state == "pending",
                Plugin.acquisition_started_at == observed_started_at,
            )
            .values(
                acquisition_state="error",
                acquisition_stage="error",
                error_detail=f"acquisition_attempts_exhausted: {reason}",
                acquisition_log=new_log,
            )
        )
        await db.commit()


async def plugin_acquisition_sweep(
    sessionmaker: async_sessionmaker[AsyncSession],
    tasks: Any,
    config: PlatformConfig,
    secret_box: SecretBox,
    client: Any,
    probe: PluginProbe | None,
) -> None:
    """Startup recovery (§5.6): reap leaked probes, resume stranded rows.

    Runs BEFORE any acquisition is spawned, so every ``dshp.role=plugin-probe``
    container it finds is residue from a crashed process. Rows are keyed by
    stage: ``fetch``/``extract``/``error`` restart in the acquisition service,
    ``discover`` resumes straight at the probe. A row at the attempt bound with
    no live task is marked ``acquisition_attempts_exhausted`` (retryable by an
    admin). The watchdog horizon is reset before spawning so the first scan
    cannot immediately time out the attempt we just restarted.
    """
    if probe is not None:
        try:
            reaped = await probe.reap_orphaned_containers()
            if reaped:
                logger.info("plugin acquisition sweep: reaped %s orphaned probe(s)", reaped)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("plugin acquisition sweep: probe reap failed", exc_info=True)
    async with sessionmaker() as db:
        rows = (
            (await db.execute(select(Plugin).where(Plugin.acquisition_state == "pending")))
            .scalars()
            .all()
        )
        stranded = [
            (
                row.id,
                row.acquisition_state,
                row.acquisition_stage,
                row.acquisition_attempts,
                row.acquisition_started_at,
            )
            for row in rows
        ]
    for plugin_id, state, stage, attempts, started_at in stranded:
        live = tasks.has(plugin_acquisition_task_key(plugin_id))
        if should_respawn(
            state=state, stage=stage, attempts=attempts, has_live_task=live
        ):
            values: dict[str, Any] = {"acquisition_started_at": utcnow()}
            if stage == "discover":
                # ``acquire_plugin`` is a no-op at ``discover`` (the bundle is
                # already stored), so its attempt counter would never bound a
                # crash-during-probe loop. Count this respawn here instead.
                values["acquisition_attempts"] = Plugin.acquisition_attempts + 1
            async with sessionmaker() as db:
                result = cast(
                    CursorResult[Any],
                    await db.execute(
                        update(Plugin)
                        .where(Plugin.id == plugin_id, Plugin.acquisition_state == "pending")
                        .values(**values)
                    ),
                )
                await db.commit()
                if not result.rowcount:
                    continue
            logger.info("plugin %s: re-spawning stranded acquisition", plugin_id)
            spawn_plugin_acquisition(
                tasks, sessionmaker, config, secret_box, client, probe, plugin_id
            )
        elif not live and stage in RETRYABLE_ACQUISITION_STAGES:
            await _mark_attempts_exhausted(
                sessionmaker,
                plugin_id,
                attempts,
                observed_started_at=started_at,
            )


async def _timeout_if_stale(
    sessionmaker: async_sessionmaker[AsyncSession],
    plugin_id: uuid.UUID,
    observed_started_at: datetime | None,
) -> bool:
    """Mark ``acquisition_timeout`` only if the row is STILL that attempt.

    Atomic compare-and-set on ``(id, state='pending', started_at=observed)``:
    a retry (which clears the token), a sweep respawn (which resets it), or a
    finished probe matches no row and the write is dropped. The caller only
    reaches this for a row with NO live acquisition task, so the reason says
    that explicitly (a marked row distinguishes a real stall from a queued,
    still-running attempt). Returns whether the timeout was written.
    """
    reason = (
        f"plugin acquisition did not finish within {ACQUISITION_TIMEOUT_SECONDS:g}s "
        "with no live acquisition task"
    )
    async with sessionmaker() as db:
        plugin = await db.get(Plugin, plugin_id)
        if plugin is None:
            return False
        new_log = append_log(
            plugin.acquisition_log,
            [f"error: acquisition_timeout: {reason}"],
            stage="error",
        )
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(Plugin)
                .where(
                    Plugin.id == plugin_id,
                    Plugin.acquisition_state == "pending",
                    Plugin.acquisition_started_at == observed_started_at,
                )
                .values(
                    acquisition_state="error",
                    acquisition_stage="error",
                    error_detail=f"acquisition_timeout: {reason}",
                    acquisition_log=new_log,
                )
            ),
        )
        await db.commit()
        return bool(result.rowcount)


async def plugin_acquisition_watchdog_once(
    sessionmaker: async_sessionmaker[AsyncSession],
    tasks: Any,
    *,
    now: datetime | None = None,
) -> None:
    """One watchdog scan: mark stalled pending attempts past the horizon.

    Task-aware: a row whose acquisition task is still live in the registry is
    skipped even when its ``acquisition_started_at`` is old. Probes serialize
    behind a process-wide semaphore (and the startup sweep can respawn several
    at once), so a healthy task can legitimately wait its turn for longer than
    the timeout horizon; every Docker call is bounded, so a LIVE task is making
    progress and only queueing can age it. Only a row with no live task is a
    genuine stall.
    """
    moment = now or utcnow()
    async with sessionmaker() as db:
        rows = (
            (await db.execute(select(Plugin).where(Plugin.acquisition_state == "pending")))
            .scalars()
            .all()
        )
        stalled = [
            (row.id, row.acquisition_started_at)
            for row in rows
            if is_timed_out(
                state=row.acquisition_state,
                started_at=row.acquisition_started_at,
                now=moment,
            )
            # Liveness is checked against the registry, not the row: a queued
            # task has not written progress yet but is still alive.
            and not tasks.has(plugin_acquisition_task_key(row.id))
        ]
    for plugin_id, observed in stalled:
        await _timeout_if_stale(sessionmaker, plugin_id, observed)


async def plugin_acquisition_watchdog(
    sessionmaker: async_sessionmaker[AsyncSession],
    tasks: Any,
    *,
    interval_seconds: float = ACQUISITION_WATCHDOG_INTERVAL_SECONDS,
) -> None:
    """Periodic watchdog loop, started in the public app lifespan.

    Cancellation is propagated (never swallowed) and the loop wakes at the
    interval boundary, so shutdown's ``cancel_all``/``gather`` completes
    promptly.
    """
    while True:
        try:
            await plugin_acquisition_watchdog_once(sessionmaker, tasks)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("plugin acquisition watchdog iteration failed")
        await asyncio.sleep(interval_seconds)


__all__ = [
    "ACQUISITION_TIMEOUT_SECONDS",
    "ACQUISITION_WATCHDOG_INTERVAL_SECONDS",
    "MAX_ACQUISITION_ATTEMPTS",
    "MAX_OUTPUT_BYTES",
    "PROBE_BASELINE_COMMAND",
    "PROBE_BOOT_COMMAND",
    "PROBE_CANDIDATE_COMMAND",
    "PROBE_ENV",
    "PROBE_MAX_CONCURRENCY",
    "PROBE_READY_MARKER",
    "PROBE_TIMEOUT_SECONDS",
    "PROBE_WORK_DIRNAME",
    "RETRYABLE_ACQUISITION_STAGES",
    "PluginProbe",
    "PluginProbeError",
    "ProbeActivationError",
    "ProbeBootError",
    "ProbeDumpError",
    "ProbeExitError",
    "ProbeGateError",
    "ProbeResult",
    "ProbeTimeoutError",
    "ProbeUnavailableError",
    "acquisition_percent",
    "activation_failure",
    "deterministic_plugin_id",
    "dump_row_ids",
    "is_timed_out",
    "parse_dump",
    "plugin_acquisition_sweep",
    "plugin_acquisition_task_key",
    "plugin_acquisition_watchdog",
    "plugin_acquisition_watchdog_once",
    "remove_probe_overlay",
    "render_probe_overlay",
    "run_plugin_acquisition",
    "should_respawn",
    "spawn_plugin_acquisition",
    "write_probe_overlay",
]
