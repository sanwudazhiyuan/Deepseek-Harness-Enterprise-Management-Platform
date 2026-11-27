"""Scheduler admission: queueing, leases, streaming wait, and outcome mapping.

The scheduler and lease store are already covered on their own. These tests
pin how admission composes them (spec §9.2/§9.4):

* a free slot creates a durable lease and returns a handle;
* a second request for the same session attaches to the running lease and
  never enqueues a duplicate;
* an attach whose heartbeat reports the row already released retries instead
  of holding a dead lease;
* ``QueueTimeout`` marks the lease ``timed_out`` and answers 429, while
  ``QueueRemoved`` is acted on from the row's real state and is never recorded
  as a timeout;
* cancellation (client disconnect) while queued ends ``released``;
* a synthesised ``request:<id>`` session expires in five minutes, not thirty;
* waiting is asynchronous: the event loop keeps running while a turn queues.

One admission instance per scheduler is the production contract; the
per-lease enqueue events the tests exercise rely on it.
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.admission import (
    EPHEMERAL_SESSION_TTL,
    ImmediateAdmission,
    SchedulerAdmission,
    SchedulerHandle,
    StreamingWait,
)
from gateway.auth import KeyContext
from gateway.leases import LEASE_TTL, LeaseStore
from gateway.scheduler import Scheduler
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.errors import ApiError
from platform_core.models import Lease, UsageRecord
from platform_core.timeutil import utcnow
from tests.support import seed_gateway

TEST_MASTER_KEY = base64.b64encode(b"k" * 32).decode("ascii")


class _FakeScheduler:
    """Minimal scheduler seam for outcome mapping; no queue is maintained."""

    def __init__(self) -> None:
        self.enqueued = 0

    async def enqueue(self, request: object, *, timeout: float) -> None:  # noqa: ASYNC109
        self.enqueued += 1

    async def wait_for(self, lease_id: uuid.UUID, *, timeout: float) -> None:  # noqa: ASYNC109
        return None

    async def release(self, lease_id: uuid.UUID) -> bool:
        return False

    def touch(self, lease_id: uuid.UUID) -> bool:
        return True


class _QueueTimeoutScheduler(_FakeScheduler):
    async def enqueue(self, request: object, *, timeout: float) -> None:  # noqa: ASYNC109
        self.enqueued += 1
        from gateway.scheduler import QueueTimeout

        raise QueueTimeout()


class _RemovedOnceScheduler(_FakeScheduler):
    async def enqueue(self, request: object, *, timeout: float) -> None:  # noqa: ASYNC109
        from gateway.scheduler import QueueRemoved

        self.enqueued += 1
        if self.enqueued == 1:
            raise QueueRemoved()


class _BlockingScheduler(_FakeScheduler):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def enqueue(self, request: object, *, timeout: float) -> None:  # noqa: ASYNC109
        self.enqueued += 1
        self.started.set()
        await asyncio.sleep(3600)


@pytest.fixture
def config() -> PlatformConfig:
    return PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=TEST_MASTER_KEY,
        database_url="sqlite+aiosqlite:///:memory:",
        queue_keepalive_seconds=0.01,
        _env_file=None,
    )


@pytest_asyncio.fixture
async def world(
    async_session_factory: async_sessionmaker[AsyncSession], config: PlatformConfig
) -> SimpleNamespace:
    box = SecretBox(config.master_key)
    seeded = await seed_gateway(async_session_factory, box, upstream_key="upstream-key")
    return SimpleNamespace(factory=async_session_factory, box=box, **vars(seeded))


def _context(world: SimpleNamespace) -> KeyContext:
    return KeyContext(
        instance_id=world.instance.id,
        user_id=world.user.id,
        project_id=world.project.id,
        group_id=world.group.id,
        project_key=world.project.key,
        project_name=world.project.name,
        instance_public_id=str(world.instance.public_id),
    )


def _admission(
    world: SimpleNamespace,
    config: PlatformConfig,
    scheduler: Scheduler | _FakeScheduler,
) -> SchedulerAdmission:
    return SchedulerAdmission(
        sessionmaker=world.factory,
        scheduler=scheduler,  # type: ignore[arg-type] - fakes implement the seam
        box=world.box,
        config=config,
    )


async def _leases(factory: async_sessionmaker[AsyncSession]) -> list[Lease]:
    async with factory() as db:
        return list((await db.execute(select(Lease))).scalars().all())


async def _usage(factory: async_sessionmaker[AsyncSession]) -> list[UsageRecord]:
    async with factory() as db:
        return list((await db.execute(select(UsageRecord))).scalars().all())


async def _wait_until(predicate: Callable[[], bool]) -> None:
    # A real (tiny) sleep, not ``sleep(0)``: the work being awaited includes
    # aiosqlite round trips on a worker thread, which need the loop to wait on
    # I/O rather than spin through its ready queue.
    for _ in range(400):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached")


# ---------------------------------------------------------------------------
# The two implementations behind the same protocol
# ---------------------------------------------------------------------------


async def test_streaming_wait_emits_keepalives_then_result() -> None:
    task: asyncio.Task[str] = asyncio.create_task(asyncio.sleep(0.05, result="handle"))
    wait = StreamingWait(task, interval=0.01)  # type: ignore[arg-type]
    kinds: list[str] = []
    async for kind, value in wait:
        kinds.append(kind)
        if kind == "done":
            assert value == "handle"
            break
    assert "keepalive" in kinds
    assert kinds[-1] == "done"


async def test_immediate_admission_returns_handle() -> None:
    admission = ImmediateAdmission()
    handle = await admission.acquire(None, None, None, streaming=False)  # type: ignore[arg-type]
    assert handle is not None


# ---------------------------------------------------------------------------
# Free-slot admission and the running attach path
# ---------------------------------------------------------------------------


async def test_acquire_creates_running_lease_and_release_frees_slot(
    world: SimpleNamespace, config: PlatformConfig
) -> None:
    scheduler = Scheduler(total_slots=5)
    admission = _admission(world, config, scheduler)
    context = _context(world)

    handle = await admission.acquire(context, "s-new", world.anthropic_route, streaming=False)
    assert isinstance(handle, SchedulerHandle)
    assert scheduler.running_count == 1

    rows = await _leases(world.factory)
    assert [(row.session_id, row.state) for row in rows] == [("s-new", "running")]

    await handle.release()
    assert scheduler.running_count == 0
    rows = await _leases(world.factory)
    assert [row.state for row in rows] == ["released"]


async def test_streaming_acquire_wraps_handle_in_streaming_wait(
    world: SimpleNamespace, config: PlatformConfig
) -> None:
    scheduler = Scheduler(total_slots=5)
    admission = _admission(world, config, scheduler)

    wait = await admission.acquire(
        _context(world), "s-stream", world.anthropic_route, streaming=True
    )
    assert isinstance(wait, StreamingWait)
    handle = await wait.resolve()
    assert isinstance(handle, SchedulerHandle)
    assert scheduler.running_count == 1
    await handle.release()


async def test_second_request_attaches_without_enqueueing(
    world: SimpleNamespace,
    config: PlatformConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = Scheduler(total_slots=5)
    admission = _admission(world, config, scheduler)
    context = _context(world)
    first = await admission.acquire(context, "s-attach", world.anthropic_route, streaming=False)
    assert isinstance(first, SchedulerHandle)

    # Age the persisted heartbeat so a refreshed value proves the attach path
    # actually ran LeaseStore.heartbeat instead of merely re-reading the row.
    aged = utcnow() - timedelta(minutes=5)
    async with world.factory() as db:
        row = await db.get(Lease, first.lease_id)
        assert row is not None
        row.last_heartbeat_at = aged
        await db.commit()

    async def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("a running lease must be attached, never enqueued")

    monkeypatch.setattr(scheduler, "enqueue", forbidden)

    second = await admission.acquire(context, "s-attach", world.anthropic_route, streaming=False)
    assert isinstance(second, SchedulerHandle)
    assert second.lease_id == first.lease_id
    assert scheduler.running_count == 1

    rows = await _leases(world.factory)
    assert len(rows) == 1
    assert rows[0].last_heartbeat_at is not None
    assert rows[0].last_heartbeat_at > aged


async def test_attach_heartbeat_none_recreates_lease(
    world: SimpleNamespace,
    config: PlatformConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = Scheduler(total_slots=5)
    admission = _admission(world, config, scheduler)
    context = _context(world)
    first = await admission.acquire(context, "s-window", world.anthropic_route, streaming=False)
    assert isinstance(first, SchedulerHandle)

    original = LeaseStore.heartbeat
    calls = {"n": 0}

    async def releasing_heartbeat(self: LeaseStore, lease_id: uuid.UUID) -> Lease | None:
        calls["n"] += 1
        if calls["n"] == 1:
            # Another party released the row between the read and the
            # heartbeat; the attach must detect it and retry.
            await LeaseStore(self._session).release(lease_id)  # type: ignore[attr-defined]
            await self._session.commit()  # type: ignore[attr-defined]
            return None
        return await original(self, lease_id)

    monkeypatch.setattr(LeaseStore, "heartbeat", releasing_heartbeat)

    second = await admission.acquire(context, "s-window", world.anthropic_route, streaming=False)
    assert isinstance(second, SchedulerHandle)
    assert second.lease_id != first.lease_id
    rows = await _leases(world.factory)
    assert sorted(row.state for row in rows) == ["released", "running"]
    assert scheduler.running_count == 1


# ---------------------------------------------------------------------------
# Queue outcomes: timeout vs removal
# ---------------------------------------------------------------------------


async def test_queue_timeout_marks_timed_out_and_answers_429(
    world: SimpleNamespace, config: PlatformConfig
) -> None:
    scheduler = _QueueTimeoutScheduler()
    admission = _admission(world, config, scheduler)

    with pytest.raises(ApiError) as excinfo:
        await admission.acquire(
            _context(world),
            "s-timeout",
            world.anthropic_route,
            streaming=False,
            request_id="req-timeout",
        )
    assert excinfo.value.status_code == 429
    assert "queue_timeout" in excinfo.value.message

    rows = await _leases(world.factory)
    assert [row.state for row in rows] == ["timed_out"]
    usage = await _usage(world.factory)
    assert [row.status for row in usage] == ["queue_timeout"]


async def test_queue_removed_is_released_not_timed_out(
    world: SimpleNamespace, config: PlatformConfig
) -> None:
    scheduler = _RemovedOnceScheduler()
    admission = _admission(world, config, scheduler)

    handle = await admission.acquire(
        _context(world),
        "s-removed",
        world.anthropic_route,
        streaming=False,
        request_id="req-removed",
    )
    assert isinstance(handle, SchedulerHandle)
    # The first lease was removed by another party; admission cleared it and
    # created a live one rather than calling it a timeout.
    assert scheduler.enqueued == 2

    rows = await _leases(world.factory)
    assert sorted(row.state for row in rows) == ["released", "running"]
    assert not [row for row in rows if row.state == "timed_out"]
    assert await _usage(world.factory) == []


# ---------------------------------------------------------------------------
# Client disconnect while queued
# ---------------------------------------------------------------------------


async def test_cancelled_acquire_while_queued_releases_lease(
    world: SimpleNamespace, config: PlatformConfig
) -> None:
    scheduler = _BlockingScheduler()
    admission = _admission(world, config, scheduler)
    task = asyncio.create_task(
        admission.acquire(_context(world), "s-cancel", world.anthropic_route, streaming=False)
    )
    await asyncio.wait_for(scheduler.started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    rows = await _leases(world.factory)
    assert [row.state for row in rows] == ["released"]
    assert not [row for row in rows if row.state == "timed_out"]


async def test_closing_streaming_wait_while_queued_releases_lease(
    world: SimpleNamespace, config: PlatformConfig
) -> None:
    scheduler = _BlockingScheduler()
    admission = _admission(world, config, scheduler)
    wait = await admission.acquire(
        _context(world), "s-stream-cancel", world.anthropic_route, streaming=True
    )
    assert isinstance(wait, StreamingWait)

    # Close only once the turn is actually parked in the queue. Cancelling the
    # admission while it is still doing its first database read would abort
    # SQLAlchemy mid-statement, and on the in-memory StaticPool test database
    # that discards the whole schema (a test-environment artefact, not
    # something the production Postgres path reproduces).
    await asyncio.wait_for(scheduler.started.wait(), timeout=2)
    iterator: AsyncIterator[tuple[str, object]] = wait.__aiter__()
    kind, _ = await asyncio.wait_for(iterator.__anext__(), timeout=2)
    assert kind == "keepalive"
    await iterator.aclose()  # client disconnect

    async def released() -> bool:
        rows = await _leases(world.factory)
        return [row.state for row in rows] == ["released"]

    for _ in range(2000):
        if await released():
            break
        await asyncio.sleep(0)
    rows = await _leases(world.factory)
    assert [row.state for row in rows] == ["released"]


# ---------------------------------------------------------------------------
# The synthesised request-key TTL (spec §9.2)
# ---------------------------------------------------------------------------


async def test_request_key_session_gets_five_minute_ttl(
    world: SimpleNamespace, config: PlatformConfig
) -> None:
    scheduler = Scheduler(total_slots=5)
    admission = _admission(world, config, scheduler)
    context = _context(world)

    ephemeral = await admission.acquire(
        context, None, world.anthropic_route, streaming=False, request_id="req-ephemeral"
    )
    assert isinstance(ephemeral, SchedulerHandle)
    named = await admission.acquire(context, "s-named", world.anthropic_route, streaming=False)
    assert isinstance(named, SchedulerHandle)

    rows = {row.session_id: row for row in await _leases(world.factory)}
    request_row = rows["request:req-ephemeral"]
    named_row = rows["s-named"]

    request_ttl = request_row.expires_at - utcnow()  # type: ignore[operator]
    named_ttl = named_row.expires_at - utcnow()  # type: ignore[operator]
    assert timedelta(minutes=4) < request_ttl <= EPHEMERAL_SESSION_TTL
    assert LEASE_TTL - timedelta(minutes=1) < named_ttl <= LEASE_TTL

    # A heartbeat must preserve the shorter window for the ephemeral lease.
    async with world.factory() as db:
        row = await db.get(Lease, ephemeral.lease_id)
        assert row is not None
        row.expires_at = utcnow() + LEASE_TTL
        await db.commit()
    await ephemeral.heartbeat()
    rows = {row.session_id: row for row in await _leases(world.factory)}
    refreshed = rows["request:req-ephemeral"].expires_at - utcnow()  # type: ignore[operator]
    assert timedelta(minutes=4) < refreshed <= EPHEMERAL_SESSION_TTL


# ---------------------------------------------------------------------------
# The wait must not block the event loop
# ---------------------------------------------------------------------------


async def test_per_user_cap_queues_while_loop_stays_responsive(
    world: SimpleNamespace, config: PlatformConfig
) -> None:
    scheduler = Scheduler(total_slots=10, default_cap=3)
    admission = _admission(world, config, scheduler)
    context = _context(world)

    held = [
        await admission.acquire(context, f"cap-{index}", world.anthropic_route, streaming=False)
        for index in range(3)
    ]
    assert scheduler.running_count == 3

    blocked = asyncio.create_task(
        admission.acquire(context, "cap-overflow", world.anthropic_route, streaming=False)
    )
    # The poll below only makes progress if the queued acquire yielded to the
    # loop instead of blocking it.
    await _wait_until(lambda: scheduler.queue_depth() == 1)
    assert scheduler.running_count == 3
    blocked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await blocked

    for handle in held:
        await handle.release()
