"""Admission for model turns: immediate (M3a) or scheduler-backed (M3b).

The request path depends only on the :class:`Admission` /
:class:`AdmissionHandle` protocols and always holds the handle until the
response completes. Two implementations exist:

* :class:`ImmediateAdmission` forwards every request at once (M3a); it remains
  the default so existing tests and callers keep their behaviour.
* :class:`SchedulerAdmission` (M3b) creates a durable lease, waits for the
  weighted fair queue to admit it, and returns a :class:`SchedulerHandle`
  whose lifecycle mirrors the lease. For streaming requests the wait is an
  async iterator (:class:`StreamingWait`) so the handler can emit keepalives
  while the turn is queued (M3b.5 consumes them; until then
  :meth:`StreamingWait.resolve` drains the wait).

Lease identity is ``(user_id, project_id, session_id)`` (spec §9.2). When the
client sends no session header the gateway synthesises ``request:<id>`` and
tags the wait as ephemeral, which shortens the lease expiry to
:data:`EPHEMERAL_SESSION_TTL` (spec §9.2: five minutes). The store owns the
default 30-minute expiry; admission re-applies the shorter value after create,
admission, and heartbeat because the store has no per-call TTL parameter and is
intentionally unchanged here. The ephemeral flag is threaded through as an
explicit boolean; nothing in this module guesses a lease kind from the session
string.

Queue outcomes are kept distinct (spec §9.4):

* :class:`~gateway.scheduler.QueueTimeout` is our own deadline: the lease is
  marked ``timed_out`` and the caller gets ``429 queue_timeout``.
* :class:`~gateway.scheduler.QueueRemoved` means another party released or
  removed the request: the row is re-read and acted on (attach when running,
  clear the identity and retry when queued, ``429`` when it already timed out).
  It is never marked ``timed_out``.
* Cancellation (client disconnect) releases the lease as ``released``.

Logging records identifiers and types only: never keys, tokens, prompts, or
bodies.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.auth import KeyContext
from gateway.leases import LeaseStore
from gateway.metering import record_rejection
from gateway.scheduler import PendingRequest, QueueRemoved, QueueTimeout, Scheduler
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.errors import ApiError
from platform_core.models import Group, Instance, Lease, ModelRoute, Project, ProjectGroup, User
from platform_core.settings import SettingsService
from platform_core.timeutil import utcnow

logger = logging.getLogger("gateway.admission")

#: Expiry for a lease keyed by a synthesised ``request:<id>`` session
#: (spec §9.2). A request-scoped turn has no client session that will keep
#: heartbeating it, so it may not hold a slot for the default 30 minutes.
EPHEMERAL_SESSION_TTL = timedelta(minutes=5)

#: How many times one acquire call may restart after its lease was removed by
#: someone else before it fails closed. Each restart runs on the next event-loop
#: turn; there is no sleep or busy-wait.
_MAX_ADMISSION_RETRIES = 2

_QUEUE_TIMEOUT_MESSAGE = "queue_timeout: no concurrency slot became available"
_QUEUE_REMOVED_MESSAGE = "queue_removed: the turn was released by another request"
_ADMISSION_FAILED_MESSAGE = "admission could not be established"


class AdmissionHandle(Protocol):
    """A held admission slot; release is idempotent and must be called once
    the request finishes (including disconnects and upstream failures)."""

    async def release(self, reason: str = "turn_end") -> None: ...

    async def heartbeat(self) -> None: ...


class Admission(Protocol):
    async def acquire(
        self,
        context: KeyContext,
        session_id: str | None,
        route: ModelRoute | None,
        *,
        streaming: bool,
        request_id: str | None = None,
    ) -> AdmissionHandle | StreamingWait: ...


@dataclass
class ImmediateHandle:
    async def release(self, reason: str = "turn_end") -> None:
        return None

    async def heartbeat(self) -> None:
        return None


class ImmediateAdmission:
    async def acquire(
        self,
        context: KeyContext,
        session_id: str | None,
        route: ModelRoute | None,
        *,
        streaming: bool,
        request_id: str | None = None,
    ) -> ImmediateHandle:
        return ImmediateHandle()


class StreamingWait:
    """Yield keepalives while an admission task runs, then yield the result.

    The iterator yields ``("keepalive", b": keepalive\\n\\n")`` every
    ``interval`` seconds and finally ``("done", handle)``. If the consumer
    abandons the iterator (client disconnect), the admission task is cancelled
    and awaited so its cancellation handler can release the queued lease.
    """

    def __init__(self, task: asyncio.Task[SchedulerHandle], interval: float = 10.0) -> None:
        self._task = task
        self._interval = interval

    def __aiter__(self) -> AsyncIterator[tuple[str, object]]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[tuple[str, object]]:
        try:
            while True:
                done, _ = await asyncio.wait({self._task}, timeout=self._interval)
                if done:
                    yield ("done", self._task.result())
                    return
                yield ("keepalive", b": keepalive\n\n")
        finally:
            if not self._task.done():
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)

    async def result_within(self, timeout: float) -> AdmissionHandle | None:  # noqa: ASYNC109
        """Return the handle if admission finishes in time, else ``None``.

        Unlike draining :meth:`resolve`, a timeout here leaves the wait intact:
        the caller can still switch to keepalive mode over the same object
        instead of cancelling (and releasing) the queued turn.
        """

        done, _ = await asyncio.wait({self._task}, timeout=timeout)
        if not done:
            return None
        return cast("AdmissionHandle", self._task.result())

    async def cancel(self) -> None:
        """Abandon the wait: cancel the admission task and let it clean up.

        Used when a streaming response never starts (client gone between the
        headers and the first chunk) and nobody will consume the iterator.
        """

        if not self._task.done():
            self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def resolve(self) -> AdmissionHandle:
        """Drain the wait (without emitting keepalives) and return the handle."""

        async for kind, value in self:
            if kind == "done":
                return cast("AdmissionHandle", value)
        raise RuntimeError("admission wait finished without a result")


class SchedulerHandle:
    """A lease-backed admission slot.

    ``release`` frees the in-memory slot and marks the row ``released``;
    ``heartbeat`` refreshes both. ``reason`` is accepted for forward
    compatibility with the plugin's turn-end call but is not persisted: the
    ``leases`` table has no reason column and the store takes none.
    """

    def __init__(
        self,
        *,
        lease_id: uuid.UUID,
        scheduler: Scheduler,
        sessionmaker: async_sessionmaker[AsyncSession],
        ephemeral: bool,
    ) -> None:
        self.lease_id = lease_id
        self._scheduler = scheduler
        self._sessionmaker = sessionmaker
        self._ephemeral = ephemeral

    async def heartbeat(self) -> None:
        self._scheduler.touch(self.lease_id)
        async with self._sessionmaker() as db:
            lease = await LeaseStore(db).heartbeat(self.lease_id)
            if lease is not None and self._ephemeral:
                lease.expires_at = utcnow() + EPHEMERAL_SESSION_TTL
                await db.flush()
            await db.commit()

    async def release(self, reason: str = "turn_end") -> None:
        await self._scheduler.release(self.lease_id)
        async with self._sessionmaker() as db:
            await LeaseStore(db).release(self.lease_id)
            await db.commit()


class _RetryAcquire(Exception):
    """Internal signal: the current attempt has no lease left to wait on."""


class SchedulerAdmission:
    """Queue a model turn through the scheduler and hold its lease.

    One instance per :class:`Scheduler` (the scheduler is single-process by
    contract). The per-lease enqueue events below let a second request for the
    same session wait until the caller that won :meth:`LeaseStore.create_queued`
    has actually enqueued the shared lease, instead of racing it into a
    spurious removal.
    """

    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        scheduler: Scheduler,
        box: SecretBox,
        config: PlatformConfig,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._scheduler = scheduler
        self._box = box
        self._config = config
        self._enqueue_events: dict[uuid.UUID, asyncio.Event] = {}

    async def acquire(
        self,
        context: KeyContext,
        session_id: str | None,
        route: ModelRoute | None,
        *,
        streaming: bool = False,
        request_id: str | None = None,
    ) -> SchedulerHandle | StreamingWait:
        request_id = request_id or uuid.uuid4().hex
        ephemeral = session_id is None
        # ``request:<id>`` is synthesised here, explicitly; the store is not
        # asked to infer a kind from the string.
        key_session = session_id if session_id is not None else f"request:{request_id}"
        if streaming:
            task = asyncio.create_task(
                self._acquire(
                    context,
                    key_session,
                    route,
                    request_id=request_id,
                    ephemeral=ephemeral,
                )
            )
            return StreamingWait(task, interval=self._config.queue_keepalive_seconds)
        return await self._acquire(
            context, key_session, route, request_id=request_id, ephemeral=ephemeral
        )

    async def _acquire(
        self,
        context: KeyContext,
        key_session: str,
        route: ModelRoute | None,
        *,
        request_id: str,
        ephemeral: bool,
    ) -> SchedulerHandle:
        attempts = 0
        while True:
            try:
                return await self._attempt(
                    context,
                    key_session,
                    route,
                    request_id=request_id,
                    ephemeral=ephemeral,
                )
            except _RetryAcquire as exc:
                attempts += 1
                if attempts > _MAX_ADMISSION_RETRIES:
                    logger.info(
                        "admission retries exhausted project_id=%s session_id=%s request_id=%s",
                        context.project_id,
                        key_session if ephemeral else "session",
                        request_id,
                    )
                    raise ApiError(503, "api_error", _ADMISSION_FAILED_MESSAGE) from exc

    async def _attempt(
        self,
        context: KeyContext,
        key_session: str,
        route: ModelRoute | None,
        *,
        request_id: str,
        ephemeral: bool,
    ) -> SchedulerHandle:
        """One acquire attempt: attach, create, or wait, then hold the lease."""

        lease_id: uuid.UUID | None = None
        event: asyncio.Event | None = None
        #: True only for the caller that created and registered the event; a
        #: waiter must never pop the owner's event or wake the other waiters.
        owns_event = False
        pending: PendingRequest | None = None
        attach = False
        wait_existing = False
        timeout = 0.0
        client_session_id = None if ephemeral else key_session
        try:
            # Read/create and commit under one short transaction; never hold a
            # connection (or an open transaction) while the turn is queued.
            async with self._sessionmaker() as db:
                instance = await db.get(Instance, context.instance_id)
                project = await db.get(Project, context.project_id)
                user = await db.get(User, context.user_id)
                if instance is None or project is None or user is None:
                    raise ApiError(403, "permission_error")
                store = LeaseStore(db)
                existing = await store.find_active(user.id, project.id, key_session)

                if existing is not None and existing.state == "running":
                    lease_id = existing.id
                    attach = True
                    await db.commit()
                else:
                    weight, cap = await self._policy(db, context, project, user)
                    timeout = float(project.queue_timeout_seconds)

                    if existing is not None:
                        # A queued lease means another request already owns
                        # this session identity; wait instead of enqueuing a
                        # duplicate for the same lease.
                        lease_id = existing.id
                        event = self._enqueue_events.get(lease_id)
                        wait_existing = True
                        await db.commit()
                    else:
                        lease = await store.create_queued(
                            instance,
                            key_session,
                            str(route.id if route is not None else ""),
                            request_id,
                        )
                        lease_id = lease.id
                        owner = lease.request_id == request_id
                        state = lease.state
                        if owner:
                            # Register before the commit: a concurrent caller
                            # whose INSERT unblocks on that commit can then find
                            # the event and wait for the owner instead of
                            # assuming the lease is orphaned.
                            event = asyncio.Event()
                            self._enqueue_events[lease_id] = event
                            owns_event = True
                        else:
                            event = self._enqueue_events.get(lease_id)
                        if ephemeral and state == "queued":
                            lease.expires_at = utcnow() + EPHEMERAL_SESSION_TTL
                            await db.flush()
                        await db.commit()

                        if state == "running":
                            attach = True
                        elif owner:
                            pending = PendingRequest(
                                lease_id=lease_id,
                                user_id=str(user.id),
                                project_id=str(project.id),
                                group_id=str(context.group_id),
                                session_id=key_session,
                                route_id=str(route.id if route is not None else ""),
                                weight=weight,
                                user_cap=cap,
                                route_cap=route.max_concurrency if route is not None else None,
                            )
                        else:
                            wait_existing = True

            assert lease_id is not None
            if attach:
                return await self._require_attach(lease_id, ephemeral=ephemeral)
            # The owner enqueues immediately; only a caller that found someone
            # else's lease waits for that owner to publish it. Order matters:
            # waiting first would wait on the event this call is meant to set.
            if event is not None and not owns_event:
                await event.wait()
            if pending is not None:
                return await self._enqueue_queued(
                    pending,
                    timeout=timeout,
                    context=context,
                    route=route,
                    client_session_id=client_session_id,
                    request_id=request_id,
                    ephemeral=ephemeral,
                )
            assert wait_existing
            return await self._await_existing(
                lease_id,
                timeout=timeout,
                context=context,
                route=route,
                client_session_id=client_session_id,
                request_id=request_id,
                ephemeral=ephemeral,
            )
        except asyncio.CancelledError:
            # Client disconnect while queued (or while attaching): give the
            # row and the slot back, then propagate. Shielded so a second
            # cancellation cannot leave the lease behind half-released.
            if lease_id is not None:
                await asyncio.shield(self._abandon(lease_id))
            raise
        finally:
            # Only the owner retires the event: popping it here for a waiter
            # would strand a third caller that arrives before the owner does.
            if owns_event and event is not None and lease_id is not None:
                self._enqueue_events.pop(lease_id, None)
                event.set()

    async def _policy(
        self,
        db: AsyncSession,
        context: KeyContext,
        project: Project,
        user: User,
    ) -> tuple[int, int]:
        """Return ``(weight, effective_user_cap)`` for this turn (spec §9.1)."""

        weight = await db.scalar(
            select(ProjectGroup.weight).where(
                ProjectGroup.project_id == project.id,
                ProjectGroup.group_id == context.group_id,
            )
        )
        group = await db.get(Group, context.group_id)
        default_cap = int(
            await SettingsService(db).get(
                "scheduler.default_max_active_turns", self._config.scheduler_default_cap
            )
        )
        if user.max_active_turns is not None:
            cap = user.max_active_turns
        elif group is not None and group.max_active_turns is not None:
            cap = group.max_active_turns
        else:
            cap = default_cap
        return int(weight or 1), int(cap)

    async def _require_attach(self, lease_id: uuid.UUID, *, ephemeral: bool) -> SchedulerHandle:
        handle = await self._attach(lease_id, ephemeral=ephemeral)
        if handle is None:
            # The running row was released between the read and the heartbeat.
            raise _RetryAcquire()
        return handle

    async def _attach(self, lease_id: uuid.UUID, *, ephemeral: bool) -> SchedulerHandle | None:
        """Attach to an already-running lease; ``None`` if it was released."""

        async with self._sessionmaker() as db:
            lease = await LeaseStore(db).heartbeat(lease_id)
            if lease is None:
                # The row was released between the read and the heartbeat. A
                # slot this scheduler still holds for it is now ownerless, so
                # free it before retrying with a fresh lease.
                await self._scheduler.release(lease_id)
                return None
            if ephemeral:
                lease.expires_at = utcnow() + EPHEMERAL_SESSION_TTL
                await db.flush()
            await db.commit()
        self._scheduler.touch(lease_id)
        return self._handle(lease_id, ephemeral=ephemeral)

    async def _await_existing(
        self,
        lease_id: uuid.UUID,
        *,
        timeout: float,  # noqa: ASYNC109 - mirrors Scheduler's keyword contract
        context: KeyContext,
        route: ModelRoute | None,
        client_session_id: str | None,
        request_id: str,
        ephemeral: bool,
    ) -> SchedulerHandle:
        """Wait for a lease some other request already enqueued."""

        try:
            await self._scheduler.wait_for(lease_id, timeout=timeout)
        except QueueTimeout as exc:
            # ``wait_for`` does not remove a still-queued entry; do it before
            # marking the row so the scheduler cannot admit a dead lease.
            await self._scheduler.release(lease_id)
            await self._record_timeout(
                lease_id,
                context=context,
                route=route,
                client_session_id=client_session_id,
                request_id=request_id,
            )
            raise ApiError(429, "rate_limit_error", _QUEUE_TIMEOUT_MESSAGE) from exc
        except QueueRemoved as exc:
            return await self._resolve_removed(lease_id, ephemeral=ephemeral, exc=exc)
        await self._mark_running(lease_id, ephemeral=ephemeral)
        return self._handle(lease_id, ephemeral=ephemeral)

    async def _enqueue_queued(
        self,
        pending: PendingRequest,
        *,
        timeout: float,  # noqa: ASYNC109 - mirrors Scheduler's keyword contract
        context: KeyContext,
        route: ModelRoute | None,
        client_session_id: str | None,
        request_id: str,
        ephemeral: bool,
    ) -> SchedulerHandle:
        """Enqueue a lease this call owns (created here or re-claimed)."""

        try:
            await self._scheduler.enqueue(pending, timeout=timeout)
        except QueueTimeout as exc:
            # ``enqueue`` has already abandoned its queue entry.
            await self._record_timeout(
                pending.lease_id,
                context=context,
                route=route,
                client_session_id=client_session_id,
                request_id=request_id,
            )
            raise ApiError(429, "rate_limit_error", _QUEUE_TIMEOUT_MESSAGE) from exc
        except QueueRemoved as exc:
            return await self._resolve_removed(pending.lease_id, ephemeral=ephemeral, exc=exc)
        await self._mark_running(pending.lease_id, ephemeral=ephemeral)
        return self._handle(pending.lease_id, ephemeral=ephemeral)

    async def _resolve_removed(
        self,
        lease_id: uuid.UUID,
        *,
        ephemeral: bool,
        exc: QueueRemoved,
    ) -> SchedulerHandle:
        """Act on the lease's actual state after someone else removed it.

        Never marks it ``timed_out``: that outcome belongs to
        :class:`QueueTimeout` only (spec §9.4).
        """

        async with self._sessionmaker() as db:
            lease = await db.get(Lease, lease_id)
            state = lease.state if lease is not None else None
            if state == "running":
                pass
            elif state == "queued":
                # No scheduler entry will ever admit it; clear the identity so
                # this call (or another waiter) can create a live lease.
                await LeaseStore(db).release(lease_id)
                await db.commit()
                raise _RetryAcquire() from exc
            elif state == "timed_out":
                raise ApiError(429, "rate_limit_error", _QUEUE_TIMEOUT_MESSAGE) from exc
            else:
                raise _RetryAcquire() from exc
        return await self._require_attach(lease_id, ephemeral=ephemeral)

    async def _mark_running(self, lease_id: uuid.UUID, *, ephemeral: bool) -> None:
        async with self._sessionmaker() as db:
            store = LeaseStore(db)
            try:
                lease = await store.mark_running(lease_id)
            except LookupError as exc:
                await db.rollback()
                await self._scheduler.release(lease_id)
                raise _RetryAcquire() from exc
            if lease is None:
                current = await db.get(Lease, lease_id, populate_existing=True)
                state = current.state if current is not None else None
                await db.rollback()
                await self._scheduler.release(lease_id)
                if state == "timed_out":
                    raise ApiError(429, "rate_limit_error", _QUEUE_TIMEOUT_MESSAGE)
                raise _RetryAcquire()
            if ephemeral:
                lease.expires_at = utcnow() + EPHEMERAL_SESSION_TTL
                await db.flush()
            await db.commit()

    async def _record_timeout(
        self,
        lease_id: uuid.UUID,
        *,
        context: KeyContext,
        route: ModelRoute | None,
        client_session_id: str | None,
        request_id: str,
    ) -> None:
        """Record our own queue-timeout outcome (spec §9.4)."""

        async with self._sessionmaker() as db:
            store = LeaseStore(db)
            lease = await store.mark_timed_out(lease_id)
            if lease is None:
                # Admitted between the deadline and the transition: the slot
                # was already given back, so release the live row instead of
                # leaking a running lease that no scheduler owns.
                current = await db.get(Lease, lease_id, populate_existing=True)
                if current is not None and current.state == "running":
                    await store.release(lease_id)
            if route is not None:
                await record_rejection(
                    db,
                    request_id=request_id,
                    instance_id=context.instance_id,
                    user_id=context.user_id,
                    project_id=context.project_id,
                    group_id=context.group_id,
                    session_id=client_session_id,
                    model_route=route,
                    status="queue_timeout",
                    http_status=429,
                    reason="queue_timeout",
                )
            await db.commit()

    async def _abandon(self, lease_id: uuid.UUID) -> None:
        """Free the slot and release the row after a client disconnect."""

        await self._scheduler.release(lease_id)
        await self._release_lease(lease_id)

    async def _release_lease(self, lease_id: uuid.UUID) -> None:
        async with self._sessionmaker() as db:
            await LeaseStore(db).release(lease_id)
            await db.commit()

    def _handle(self, lease_id: uuid.UUID, *, ephemeral: bool) -> SchedulerHandle:
        return SchedulerHandle(
            lease_id=lease_id,
            scheduler=self._scheduler,
            sessionmaker=self._sessionmaker,
            ephemeral=ephemeral,
        )
