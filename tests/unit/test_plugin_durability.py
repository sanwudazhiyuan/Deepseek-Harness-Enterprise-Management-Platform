"""Plugin acquisition durability (§5.6): startup sweep, watchdog, fencing.

These tests drive the decision helpers and the DB effects directly; the probe
itself is faked because the sweep/watchdog never touch Docker beyond reaping
orphaned containers.
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.services import plugin_probe
from platform_api.services.plugin_probe import (
    ACQUISITION_TIMEOUT_SECONDS,
    MAX_ACQUISITION_ATTEMPTS,
    ProbeResult,
    is_timed_out,
    plugin_acquisition_sweep,
    plugin_acquisition_task_key,
    plugin_acquisition_watchdog,
    plugin_acquisition_watchdog_once,
    should_respawn,
    spawn_plugin_acquisition,
)
from platform_api.services.tasks import TaskRegistry
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.models import Plugin
from platform_core.timeutil import utcnow

SERVING_PATH = "/opt/dsh-plugins/@acme/demo/1.0.0"


def _config(tmp_path: Path) -> PlatformConfig:
    return PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=base64.b64encode(b"k" * 32).decode(),
        database_url="sqlite+aiosqlite:///:memory:",
        data_root=tmp_path / "data",
        traefik_dynamic_dir=tmp_path / "traefik",
        row_map_path=tmp_path / "row-map.json",
        admin_password="",
    )


async def _add_pending(
    session_factory: async_sessionmaker[AsyncSession], **overrides: Any
) -> uuid.UUID:
    values: dict[str, Any] = {
        "package_name": f"@acme/{uuid.uuid4().hex[:8]}",
        "display_name": "Demo",
        "version": "1.0.0",
        "source_type": "registry",
        "acquisition_state": "pending",
        "acquisition_stage": "fetch",
        "acquisition_attempts": 1,
        "acquisition_started_at": utcnow(),
    }
    values.update(overrides)
    async with session_factory() as db:
        plugin = Plugin(**values)
        db.add(plugin)
        await db.commit()
        return plugin.id


class ReapProbe:
    def __init__(self, order: list[str] | None = None) -> None:
        self.reaped = 0
        self.order = order

    async def reap_orphaned_containers(self) -> int:
        self.reaped += 1
        if self.order is not None:
            self.order.append("reap")
        return 0


@pytest.fixture
def spawn_recorder(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    calls: list[uuid.UUID] = []

    def fake_spawn(*args: Any, **kwargs: Any) -> None:
        calls.append(args[-1])

    monkeypatch.setattr(plugin_probe, "spawn_plugin_acquisition", fake_spawn)
    return calls


@pytest.mark.parametrize(
    ("state", "stage", "attempts", "live", "expected"),
    [
        ("pending", "fetch", 0, False, True),
        ("pending", "extract", 1, False, True),
        ("pending", "discover", 1, False, True),
        ("pending", "error", 0, False, True),
        ("pending", "fetch", MAX_ACQUISITION_ATTEMPTS, False, False),
        ("pending", "fetch", 0, True, False),
        ("pending", "ready", 0, False, False),
        ("ready", "fetch", 0, False, False),
        ("error", "fetch", 0, False, False),
    ],
)
def test_should_respawn_is_stage_aware(
    state: str, stage: str, attempts: int, live: bool, expected: bool
):
    assert (
        should_respawn(
            state=state, stage=stage, attempts=attempts, has_live_task=live
        )
        is expected
    )


def test_is_timed_out():
    now = utcnow()
    old = now - timedelta(seconds=ACQUISITION_TIMEOUT_SECONDS + 1)
    fresh = now - timedelta(seconds=1)
    assert is_timed_out(state="pending", started_at=old, now=now) is True
    assert is_timed_out(state="pending", started_at=fresh, now=now) is False
    # No attempt began yet: the sweep owns that case, not the watchdog.
    assert is_timed_out(state="pending", started_at=None, now=now) is False
    assert is_timed_out(state="ready", started_at=old, now=now) is False


async def test_sweep_respawns_stranded_rows_and_resets_the_horizon(
    async_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    spawn_recorder: list[uuid.UUID],
):
    old = utcnow() - timedelta(seconds=ACQUISITION_TIMEOUT_SECONDS * 2)
    plugin_id = await _add_pending(
        async_session_factory,
        acquisition_stage="discover",
        acquisition_started_at=old,
    )
    tasks = TaskRegistry()
    await plugin_acquisition_sweep(
        async_session_factory,
        tasks,
        _config(tmp_path),
        SecretBox(_config(tmp_path).master_key),
        None,
        ReapProbe(),
    )
    assert spawn_recorder == [plugin_id]
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_started_at is not None
        assert row.acquisition_started_at > old
        # A discover respawn counts itself: the acquisition service no-ops
        # there, so the attempt bound would otherwise never advance.
        assert row.acquisition_attempts == 2


async def test_sweep_reaps_orphaned_probes_before_spawning(
    async_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # One shared ordered list proves the reap happened BEFORE any respawn, not
    # merely that both happened.
    order: list[str] = []

    def fake_spawn(*args: Any, **kwargs: Any) -> None:
        order.append("spawn")

    monkeypatch.setattr(plugin_probe, "spawn_plugin_acquisition", fake_spawn)
    await _add_pending(async_session_factory)
    probe = ReapProbe(order=order)
    await plugin_acquisition_sweep(
        async_session_factory,
        TaskRegistry(),
        _config(tmp_path),
        SecretBox(_config(tmp_path).master_key),
        None,
        probe,
    )
    assert probe.reaped == 1
    assert order == ["reap", "spawn"]


async def test_sweep_reap_cancellation_is_propagated(
    async_session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
):
    class CancellingProbe:
        async def reap_orphaned_containers(self) -> int:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await plugin_acquisition_sweep(
            async_session_factory,
            TaskRegistry(),
            _config(tmp_path),
            SecretBox(_config(tmp_path).master_key),
            None,
            CancellingProbe(),  # type: ignore[arg-type]
        )


async def test_sweep_skips_rows_with_a_live_task(
    async_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    spawn_recorder: list[uuid.UUID],
):
    plugin_id = await _add_pending(async_session_factory)
    tasks = TaskRegistry()
    tasks.spawn(plugin_acquisition_task_key(plugin_id), asyncio.sleep(30))
    try:
        await plugin_acquisition_sweep(
            async_session_factory,
            tasks,
            _config(tmp_path),
            SecretBox(_config(tmp_path).master_key),
            None,
            ReapProbe(),
        )
        assert spawn_recorder == []
    finally:
        await tasks.cancel_all()


async def test_sweep_leaves_non_retryable_stages_alone(
    async_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    spawn_recorder: list[uuid.UUID],
):
    plugin_id = await _add_pending(async_session_factory, acquisition_stage="ready")
    await plugin_acquisition_sweep(
        async_session_factory,
        TaskRegistry(),
        _config(tmp_path),
        SecretBox(_config(tmp_path).master_key),
        None,
        ReapProbe(),
    )
    assert spawn_recorder == []
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "pending"


async def test_sweep_marks_attempts_exhausted(
    async_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    spawn_recorder: list[uuid.UUID],
):
    plugin_id = await _add_pending(
        async_session_factory,
        acquisition_attempts=MAX_ACQUISITION_ATTEMPTS,
    )
    await plugin_acquisition_sweep(
        async_session_factory,
        TaskRegistry(),
        _config(tmp_path),
        SecretBox(_config(tmp_path).master_key),
        None,
        ReapProbe(),
    )
    assert spawn_recorder == []
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"
        assert row.acquisition_stage == "error"
        assert "acquisition_attempts_exhausted" in row.acquisition_log
        assert row.error_detail == (
            "acquisition_attempts_exhausted: "
            f"no live task after {MAX_ACQUISITION_ATTEMPTS} attempts"
        )


async def test_watchdog_times_out_a_stale_attempt_and_keeps_the_bundle_serving(
    async_session_factory: async_sessionmaker[AsyncSession],
):
    old = utcnow() - timedelta(seconds=ACQUISITION_TIMEOUT_SECONDS + 5)
    plugin_id = await _add_pending(
        async_session_factory,
        acquisition_stage="discover",
        acquisition_started_at=old,
        storage_path=SERVING_PATH,
        bundle_entry="lib/index.js",
        checksum="a" * 64,
        pending_version="2.0.0",
        staging_path="/opt/dsh-plugins/@acme/demo/2.0.0",
    )
    await plugin_acquisition_watchdog_once(async_session_factory, TaskRegistry())
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"
        assert row.acquisition_stage == "error"
        assert "acquisition_timeout" in row.acquisition_log
        assert "acquisition_timeout" in row.error_detail
        # §5.5: the in-flight upgrade's old version keeps serving.
        assert row.version == "1.0.0"
        assert row.storage_path == SERVING_PATH
        assert row.pending_version == "2.0.0"


async def test_watchdog_leaves_fresh_and_unstarted_rows_alone(
    async_session_factory: async_sessionmaker[AsyncSession],
):
    fresh_id = await _add_pending(
        async_session_factory, acquisition_started_at=utcnow()
    )
    unstarted_id = await _add_pending(
        async_session_factory, acquisition_started_at=None
    )
    await plugin_acquisition_watchdog_once(async_session_factory, TaskRegistry())
    async with async_session_factory() as db:
        for plugin_id in (fresh_id, unstarted_id):
            row = await db.get(Plugin, plugin_id)
            assert row is not None
            assert row.acquisition_state == "pending"


async def test_watchdog_write_is_fenced_against_a_finished_row(
    async_session_factory: async_sessionmaker[AsyncSession],
):
    observed = utcnow() - timedelta(seconds=ACQUISITION_TIMEOUT_SECONDS + 5)
    plugin_id = await _add_pending(
        async_session_factory, acquisition_started_at=observed
    )
    # Simulate a probe finishing between the scan and the write (state fence).
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        row.acquisition_state = "ready"
        row.acquisition_stage = "ready"
        await db.commit()
    assert (
        await plugin_probe._timeout_if_stale(
            async_session_factory, plugin_id, observed
        )
        is False
    )

    # Simulate a NEW attempt owning the row (token fence): the old scan's
    # timestamp must not time out the fresh attempt.
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        row.acquisition_state = "pending"
        row.acquisition_stage = "fetch"
        row.acquisition_started_at = observed + timedelta(seconds=1)
        await db.commit()
    assert (
        await plugin_probe._timeout_if_stale(
            async_session_factory, plugin_id, observed
        )
        is False
    )
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "pending"
        assert row.error_detail == ""


async def test_watchdog_loop_cancels_cleanly(
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    first_scan = asyncio.Event()

    async def fake_once(sessionmaker: Any, tasks: Any, *, now: Any = None) -> None:
        first_scan.set()

    monkeypatch.setattr(plugin_probe, "plugin_acquisition_watchdog_once", fake_once)
    task = asyncio.create_task(
        plugin_acquisition_watchdog(async_session_factory, TaskRegistry(), interval_seconds=0.01)
    )
    await asyncio.wait_for(first_scan.wait(), timeout=2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()

async def test_promotion_is_fenced_against_a_superseded_target(
    async_session_factory: async_sessionmaker[AsyncSession],
):
    token = utcnow()
    plugin_id = await _add_pending(
        async_session_factory,
        acquisition_stage="discover",
        acquisition_started_at=token,
        pending_version="2.0.0",
        staging_path="/opt/dsh-plugins/@acme/demo/2.0.0",
    )
    # A newer PATCH moved the target between the probe and the promotion.
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        row.pending_version = "3.0.0"
        await db.commit()
    promoted = await plugin_probe._promote_upgrade(
        async_session_factory,
        plugin_id,
        token,
        package_name="@acme/demo",
        live_version="1.0.0",
        staged_version="2.0.0",
        bundle_entry="lib/index.js",
        checksum="b" * 64,
        row_ids=("plugin-x",),
    )
    assert promoted is False
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.version == "1.0.0"
        assert row.pending_version == "3.0.0"
        assert row.acquisition_state == "pending"


async def test_promotion_cannot_clobber_a_watchdog_error(
    async_session_factory: async_sessionmaker[AsyncSession],
):
    token = utcnow()
    plugin_id = await _add_pending(
        async_session_factory,
        acquisition_stage="discover",
        acquisition_started_at=token,
        pending_version="2.0.0",
        staging_path="/opt/dsh-plugins/@acme/demo/2.0.0",
    )
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        row.acquisition_state = "error"
        row.acquisition_stage = "error"
        await db.commit()
    promoted = await plugin_probe._promote_upgrade(
        async_session_factory,
        plugin_id,
        token,
        package_name="@acme/demo",
        live_version="1.0.0",
        staged_version="2.0.0",
        bundle_entry="lib/index.js",
        checksum="b" * 64,
        row_ids=("plugin-x",),
    )
    assert promoted is False
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"
        assert row.version == "1.0.0"


async def test_watchdog_skips_a_pending_row_with_a_live_task(
    async_session_factory: async_sessionmaker[AsyncSession],
):
    # A queued probe can age past the horizon while it waits for a semaphore
    # slot; a live task is by construction making bounded progress.
    old = utcnow() - timedelta(seconds=ACQUISITION_TIMEOUT_SECONDS + 5)
    plugin_id = await _add_pending(
        async_session_factory, acquisition_stage="discover", acquisition_started_at=old
    )
    tasks = TaskRegistry()
    tasks.spawn(plugin_acquisition_task_key(plugin_id), asyncio.sleep(30))
    try:
        await plugin_acquisition_watchdog_once(async_session_factory, tasks)
        async with async_session_factory() as db:
            row = await db.get(Plugin, plugin_id)
            assert row is not None
            assert row.acquisition_state == "pending"
        # Once the task is gone the same aged row IS a genuine stall.
        await tasks.cancel_all()
        await plugin_acquisition_watchdog_once(async_session_factory, tasks)
        async with async_session_factory() as db:
            row = await db.get(Plugin, plugin_id)
            assert row is not None
            assert row.acquisition_state == "error"
            assert "no live acquisition task" in row.error_detail
    finally:
        await tasks.cancel_all()


async def test_exhaustion_write_is_fenced_on_the_observed_attempt(
    async_session_factory: async_sessionmaker[AsyncSession],
):
    observed = utcnow() - timedelta(seconds=60)
    plugin_id = await _add_pending(
        async_session_factory,
        acquisition_attempts=MAX_ACQUISITION_ATTEMPTS,
        acquisition_started_at=observed,
    )
    # A newer attempt now owns the row (a retry/respawn reset its token).
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        row.acquisition_started_at = observed + timedelta(seconds=1)
        await db.commit()
    await plugin_probe._mark_attempts_exhausted(
        async_session_factory,
        plugin_id,
        MAX_ACQUISITION_ATTEMPTS,
        observed_started_at=observed,
    )
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "pending"
        assert row.error_detail == ""


async def test_durability_wiring_runs_sweep_then_a_cancellable_watchdog(
    async_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import platform_api.main as main

    calls: list[str] = []
    started = asyncio.Event()

    async def fake_sweep(*args: Any, **kwargs: Any) -> None:
        calls.append("sweep")

    async def fake_watchdog(
        sessionmaker: Any, tasks: Any, *, interval_seconds: float = 30.0
    ) -> None:
        calls.append("watchdog")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            calls.append("watchdog-stopped")

    monkeypatch.setattr(main, "plugin_acquisition_sweep", fake_sweep)
    monkeypatch.setattr(main, "plugin_acquisition_watchdog", fake_watchdog)
    services = main.build_services(
        _config(tmp_path), engine=async_engine, with_docker=False
    )
    # Simulate a reachable runtime; the spies ignore the probe argument.
    services.plugin_probe = object()  # type: ignore[assignment]
    try:
        task = await main.start_plugin_durability(services)
        assert task is not None
        assert calls == ["sweep"]
        await asyncio.wait_for(started.wait(), 2)
        assert calls == ["sweep", "watchdog"]
        await main.stop_plugin_durability(task)
        assert task.cancelled()
        assert calls == ["sweep", "watchdog", "watchdog-stopped"]
    finally:
        await services.http.aclose()


async def test_durability_wiring_is_skipped_without_a_probe(
    async_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import platform_api.main as main

    async def unexpected(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("durability must not start without a probe")

    monkeypatch.setattr(main, "plugin_acquisition_sweep", unexpected)
    monkeypatch.setattr(main, "plugin_acquisition_watchdog", unexpected)
    services = main.build_services(
        _config(tmp_path), engine=async_engine, with_docker=False
    )
    try:
        assert services.plugin_probe is None
        assert await main.start_plugin_durability(services) is None
        await main.stop_plugin_durability(None)
    finally:
        await services.http.aclose()


async def test_watchdog_loop_survives_a_failing_tick(
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    ticks: list[int] = []
    second_tick = asyncio.Event()

    async def flaky_once(sessionmaker: Any, tasks: Any, *, now: Any = None) -> None:
        ticks.append(1)
        if len(ticks) == 1:
            raise RuntimeError("transient scan failure")
        second_tick.set()

    monkeypatch.setattr(plugin_probe, "plugin_acquisition_watchdog_once", flaky_once)
    task = asyncio.create_task(
        plugin_acquisition_watchdog(
            async_session_factory, TaskRegistry(), interval_seconds=0.01
        )
    )
    await asyncio.wait_for(second_tick.wait(), timeout=2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert len(ticks) >= 2


class _BridgeProbe:
    def __init__(self) -> None:
        self.called = asyncio.Event()
        self.kwargs: dict[str, Any] = {}

    async def probe(self, **kwargs: Any) -> ProbeResult:
        self.kwargs = kwargs
        self.called.set()
        return ProbeResult(inserted_id="plugin-bridge", row_ids=("plugin-bridge",))


async def test_spawn_plugin_acquisition_bridges_the_real_registry(
    async_session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
):
    # Exercises the exact positional call the API seams use, with the real
    # TaskRegistry and run_plugin_acquisition, then joins the task.
    plugin_id = await _add_pending(
        async_session_factory,
        acquisition_stage="discover",
        acquisition_started_at=utcnow(),
        bundle_entry="lib/index.js",
        row_ids=[],
    )
    tasks = TaskRegistry()
    probe = _BridgeProbe()
    spawn_plugin_acquisition(
        tasks,
        async_session_factory,
        _config(tmp_path),
        SecretBox(_config(tmp_path).master_key),
        None,
        probe,
        plugin_id,
    )
    assert tasks.has(plugin_acquisition_task_key(plugin_id))
    await tasks.join_all()
    assert probe.called.is_set()
    assert probe.kwargs["package_name"].startswith("@acme/")
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "ready"
        assert row.row_ids == ["plugin-bridge"]
