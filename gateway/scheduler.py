"""In-process weighted fair queue scheduler for model turns.

The scheduler owns every admission slot. A single global queue is kept per
``(project_id, group_id)`` bucket and served by virtual-time weighted fair
queueing: each admitted request advances its bucket's finish time by
``COST_UNIT / weight``, and the bucket with the smallest finish time wins.
Within a bucket, users are served round-robin and each user's requests FIFO
(spec §9.3). On top of that there is a per-user cap, an optional per-route cap,
and the total slot cap.

Single instance per process
---------------------------
The slot pool and every per-user / per-route counter live in this object's
process memory. Running two scheduler instances (or two worker processes
behind the same gateway) would double the effective slot pool and every cap,
so the gateway must construct exactly one ``Scheduler`` per process and route
all admission traffic through it.

Concurrency model
-----------------
Everything runs on one event loop. The coroutine entry points
(:meth:`Scheduler.enqueue`, :meth:`Scheduler.release`,
:meth:`Scheduler.wait_for`) serialize state transitions with ``self._lock``;
every region that holds that lock is free of ``await``, so the lock can never
be observed held across a suspension point. Consequently the synchronous
helpers (``_admit_now``, ``_release_now``, :meth:`Scheduler.expire_stale`)
are atomic with respect to the event loop even when called without the lock:
they only mutate dicts/deques and complete already-pending futures/events, so
they never suspend.

The scheduler starts no background tasks; callers drive ``expire_stale`` and
``touch`` from their own timers.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field, replace

logger = logging.getLogger(__name__)

HEARTBEAT_GRACE_SECONDS = 90.0
#: Queued waits longer than this are recorded at DEBUG (never on the hot path:
#: only the admission of a request that actually waited this long logs).
LONG_QUEUE_WAIT_SECONDS = 30.0
#: Virtual-time cost of one admitted request at weight 1.
COST_UNIT = 1.0

QueueKey = tuple[str, str]
SessionKey = tuple[str, str]


class QueueTimeout(Exception):
    """The caller's own queue-timeout deadline elapsed.

    This is the ``timed_out`` outcome of spec §9.4. A request that is removed
    or released by someone else raises :class:`QueueRemoved` instead, so the
    gateway never turns a client disconnect into ``queue_timeout``.
    """


class QueueRemoved(Exception):
    """The request left the queue without being admitted.

    Raised when another party removes a still-queued request (client
    disconnect, shutdown, an explicit release) and from
    :meth:`Scheduler.wait_for` when the lease id is unknown. The caller's own
    deadline did not expire; spec §9.4 records this as ``released``.
    """


@dataclass
class PendingRequest:
    """A turn waiting (or about to wait) for an admission slot."""

    lease_id: uuid.UUID
    user_id: str
    project_id: str
    group_id: str
    session_id: str
    route_id: str
    weight: int
    user_cap: int
    route_cap: int | None
    #: ``time.monotonic()`` seconds, stamped by :meth:`Scheduler.enqueue`; a
    #: caller-supplied value is ignored. Same clock domain as
    #: :attr:`RunningLease.started_at`, so ``started_at - enqueued_at`` is the
    #: admission wait that M3b.5 reports.
    enqueued_at: float = 0.0
    future: asyncio.Future[bool] | None = None


@dataclass
class RunningLease:
    """An admission slot currently held by a turn."""

    lease_id: uuid.UUID
    user_id: str
    project_id: str
    group_id: str
    session_id: str
    route_id: str
    weight: int
    #: ``time.monotonic()`` seconds.
    started_at: float
    #: ``time.monotonic()`` seconds; refreshed by ``touch``/``begin_request``.
    last_heartbeat: float
    in_flight: int = 0


@dataclass
class _Bucket:
    """One ``(project, group)`` queue: per-user deques plus a rotation cursor."""

    users: dict[str, deque[PendingRequest]] = field(default_factory=dict)
    cursor: int = 0


@dataclass(frozen=True)
class SchedulerStats:
    """Immutable scheduler snapshot for observability consumers.

    ``queued_by_bucket`` is a fresh dict owned by the caller; mutating it never
    affects the scheduler.
    """

    total_slots: int
    running: int
    queued_by_bucket: dict[QueueKey, int]


def restart_virtual_time(persisted: float, observed: float) -> float:
    """Resume virtual time without ever moving it backwards.

    TODO(M3b.2): call this from the scheduler's startup path once persisted
    scheduler state is loaded; nothing invokes it yet.
    """

    return max(persisted, observed)


class Scheduler:
    """One global weight-based fair queue over ``(project, group)`` buckets."""

    def __init__(self, total_slots: int, default_cap: int = 3) -> None:
        if total_slots < 1:
            raise ValueError("total_slots must be >= 1")
        if default_cap < 1:
            raise ValueError("default_cap must be >= 1")
        self._total_slots = total_slots
        self._default_cap = default_cap
        self._queues: dict[QueueKey, _Bucket] = {}
        self._running: dict[uuid.UUID, RunningLease] = {}
        self._by_session: dict[SessionKey, uuid.UUID] = {}
        self._active_user: Counter[str] = Counter()
        self._active_route: Counter[str] = Counter()
        self._finish: dict[QueueKey, float] = {}
        self._vtime = 0.0
        self._lock = asyncio.Lock()
        self._events: dict[uuid.UUID, asyncio.Future[bool]] = {}
        #: Lease ids whose enqueue future was cancelled (timeout or task
        #: cancellation). Populated by the future's done callback, which runs
        #: between coroutines, so reads stay await-free inside the lock.
        self._cancelled: set[uuid.UUID] = set()

    @property
    def total_slots(self) -> int:
        return self._total_slots

    @property
    def default_cap(self) -> int:
        return self._default_cap

    @property
    def running_count(self) -> int:
        return len(self._running)

    @property
    def running(self) -> tuple[RunningLease, ...]:
        """Immutable snapshots of the running leases.

        Mutating a returned lease (or its ``in_flight``) has no effect on the
        scheduler; use :meth:`touch`, :meth:`begin_request` and
        :meth:`end_request` to change live state.
        """

        return tuple(replace(lease) for lease in self._running.values())

    def set_total_slots(self, slots: int) -> None:
        """Update the slot ceiling and admit queued work if it grew.

        Lowering the ceiling never evicts running leases: admission simply
        stays paused until the running count falls below the new limit.
        """

        if slots < 1:
            raise ValueError("total_slots must be >= 1")
        previous = self._total_slots
        self._total_slots = slots
        if slots > previous:
            self._admit_now()

    async def enqueue(self, request: PendingRequest, *, timeout: float) -> None:  # noqa: ASYNC109
        """Queue ``request`` and return once it has been admitted.

        ``request.enqueued_at`` is stamped here with ``time.monotonic()`` so
        that ``RunningLease.started_at - enqueued_at`` is a monotonic wait
        duration for M3b.5.

        Raises :class:`QueueTimeout` when *this call's* ``timeout`` expires,
        and :class:`QueueRemoved` when another party removes the still-queued
        request (release, disconnect, shutdown). The timeout is a keyword
        argument by contract because callers pass their own request budget.
        """

        if request.future is not None:
            raise ValueError("request is already enqueued")
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        future.add_done_callback(lambda done: self._on_enqueue_future_done(request.lease_id, done))
        request.future = future
        request.enqueued_at = time.monotonic()
        async with self._lock:
            # The event is created inside the lock: a task cancelled while
            # still waiting for the lock must leave no trace in ``_events``.
            self._events.setdefault(request.lease_id, loop.create_future())
            self._bind_queued_session_locked(request)
            key = (request.project_id, request.group_id)
            bucket = self._queues.get(key)
            if bucket is None:
                bucket = _Bucket()
                self._queues[key] = bucket
            user_queue = bucket.users.get(request.user_id)
            if user_queue is None:
                user_queue = bucket.users[request.user_id] = deque()
            user_queue.append(request)
            self._admit_now()
        try:
            await asyncio.wait_for(future, timeout)
        except TimeoutError as exc:
            await self._abandon(request)
            raise QueueTimeout() from exc
        except asyncio.CancelledError:
            await self._abandon(request)
            raise
        waited = time.monotonic() - request.enqueued_at
        if waited > LONG_QUEUE_WAIT_SECONDS:
            logger.debug(
                "lease %s waited %.1fs in queue (user=%s project=%s group=%s)",
                request.lease_id,
                waited,
                request.user_id,
                request.project_id,
                request.group_id,
            )

    def _on_enqueue_future_done(self, lease_id: uuid.UUID, future: asyncio.Future[bool]) -> None:
        """Remember futures cancelled by a timeout or task cancellation.

        Done callbacks run between coroutines, so this mutation never races a
        lock-held region; ``_purge_cancelled_locked`` only reads the set from
        synchronous code.
        """

        if future.cancelled():
            self._cancelled.add(lease_id)

    async def _abandon(self, request: PendingRequest) -> None:
        """Give back everything an abandoned ``enqueue`` still owns.

        Shared by the timeout and cancellation branches. The request is
        usually still queued; it can also have been admitted by a concurrent
        ``release`` between the event resolving and this coroutine resuming,
        in which case its lease is running with no owner and must be freed
        rather than leaked until expiry.
        """

        async with self._lock:
            if self._remove_pending_now(request.lease_id):
                return
            if request.lease_id in self._running:
                self._release_now(request.lease_id)

    async def release(self, lease_id: uuid.UUID) -> bool:
        """Release a running lease or drop a still-queued request.

        Returns ``True`` when a running slot was freed and ``False`` when the
        lease was unknown or still queued. A still-queued request wakes its
        :meth:`enqueue` with :class:`QueueRemoved`; a running lease is simply
        freed and the next admissible request is admitted.
        """

        async with self._lock:
            released = self._release_now(lease_id)
            if not released:
                self._remove_pending_now(lease_id)
            return released

    def _release_now(self, lease_id: uuid.UUID) -> bool:
        """Free a running lease and admit successors. Never awaits."""

        running = self._running.pop(lease_id, None)
        if running is None:
            return False
        self._decrement(self._active_user, running.user_id)
        self._decrement(self._active_route, running.route_id)
        self._unlink_session_locked(running.project_id, running.session_id, lease_id)
        self._cancelled.discard(lease_id)
        event = self._events.pop(lease_id, None)
        if event is not None and not event.done():
            event.set_result(False)
        self._admit_now()
        return True

    async def wait_for(self, lease_id: uuid.UUID, *, timeout: float) -> None:  # noqa: ASYNC109
        """Wait until ``lease_id`` is admitted.

        Outcomes are deliberately distinct so callers can record spec §9.4:

        * returns normally when the lease is (or becomes) running, even if it
          was released again before this coroutine resumed;
        * :class:`QueueTimeout` when *this call's* ``timeout`` expires;
        * :class:`QueueRemoved` when the request was removed/released by
          someone else, or when the lease id is unknown.
        """

        if lease_id in self._running:
            return
        event = self._events.get(lease_id)
        if event is None:
            raise QueueRemoved()
        try:
            admitted = await asyncio.wait_for(asyncio.shield(event), timeout)
        except TimeoutError as exc:
            raise QueueTimeout() from exc
        if not admitted:
            raise QueueRemoved()

    def restore_running(self, lease: RunningLease) -> None:
        """Re-register a lease that was running when the process stopped.

        Called at startup with rows from ``LeaseStore.recover_running``
        (spec §9.3): running leases survive a restart, queued requests do not.
        The caller supplies monotonic timestamps because the persisted ones are
        wall-clock and mixing clock domains would make every recovered lease
        look freshly heartbeated or instantly stale.
        """

        self._running[lease.lease_id] = lease
        self._active_user[lease.user_id] += 1
        self._active_route[lease.route_id] += 1
        self._by_session[(lease.project_id, lease.session_id)] = lease.lease_id

    def touch(self, lease_id: uuid.UUID) -> bool:
        running = self._running.get(lease_id)
        if running is None:
            return False
        running.last_heartbeat = time.monotonic()
        return True

    def begin_request(self, lease_id: uuid.UUID) -> None:
        running = self._running.get(lease_id)
        if running is not None:
            running.in_flight += 1
            running.last_heartbeat = time.monotonic()

    def end_request(self, lease_id: uuid.UUID) -> None:
        running = self._running.get(lease_id)
        if running is not None and running.in_flight > 0:
            running.in_flight -= 1

    def expire_stale(
        self, *, now: float | None = None, grace: float = HEARTBEAT_GRACE_SECONDS
    ) -> list[uuid.UUID]:
        """Release leases that stopped heartbeating with no request in flight.

        Synchronous by design: it runs inside a single event-loop callback and
        never awaits, so it is atomic with respect to every coroutine in this
        module even though it does not take ``self._lock``. ``_release_now``
        and ``_admit_now`` only perform synchronous mutations and complete
        already-pending futures/events, never suspending.
        """

        moment = time.monotonic() if now is None else now
        expired = [
            lease_id
            for lease_id, running in self._running.items()
            if running.in_flight == 0 and moment - running.last_heartbeat > grace
        ]
        if expired:
            logger.info("expiring %d stale lease(s): %s", len(expired), expired)
        for lease_id in expired:
            self._release_now(lease_id)
        return expired

    def position(self, lease_id: uuid.UUID) -> tuple[str, int | None]:
        """Return ``("running", 0)``, ``("queued", n)`` or ``("none", None)``.

        A queued position is a bucket-local round-robin *hint*: it counts one
        turn per user per cycle in that bucket and deliberately ignores
        per-user/route caps and every other bucket's backlog, so it is not a
        global ETA. A user at rotation rank ``r`` (zero-based) whose request
        sits at index ``i`` of that user's FIFO deque reports
        ``r + 1 + i * users``.

        ``("running", 0)`` keeps the ``0`` sentinel already committed to by
        the gateway contract (spec §15's ``queue_position`` examples); the
        HTTP layer projects non-queued states to ``null`` per spec §9.5.
        """

        if lease_id in self._running:
            return "running", 0
        for bucket in self._queues.values():
            users = bucket.users
            for rank, user in enumerate(self._rotation(bucket)):
                for index, request in enumerate(users[user]):
                    if request.lease_id == lease_id:
                        return "queued", rank + 1 + index * len(users)
        return "none", None

    def session_state(self, project_id: str, session_id: str) -> tuple[str, int | None]:
        """Return the state of the lease currently bound to a session.

        The binding is recorded at enqueue time, so a turn that is still
        waiting reports its queue position instead of ``"none"``.
        """

        key: SessionKey = (project_id, session_id)
        lease_id = self._by_session.get(key)
        if lease_id is None:
            return "none", None
        return self.position(lease_id)

    def queue_depth(self) -> int:
        """Total number of queued requests across every bucket."""

        return sum(
            len(queue) for bucket in self._queues.values() for queue in bucket.users.values()
        )

    def stats(self) -> SchedulerStats:
        """Point-in-time snapshot for M3b.5/M3b.7; never exposes live state."""

        return SchedulerStats(
            total_slots=self._total_slots,
            running=len(self._running),
            queued_by_bucket={
                key: sum(len(queue) for queue in bucket.users.values())
                for key, bucket in self._queues.items()
            },
        )

    def _remove_pending_now(self, lease_id: uuid.UUID) -> bool:
        """Drop a still-queued request, failing its enqueue with QueueRemoved."""

        for key, bucket in list(self._queues.items()):
            for user, queue in bucket.users.items():
                for request in queue:
                    if request.lease_id != lease_id:
                        continue
                    queue.remove(request)
                    self._forget_queued_locked(request, fail_with=QueueRemoved())
                    if not queue:
                        self._drop_user_locked(bucket, user)
                    if not bucket.users:
                        del self._queues[key]
                    return True
        self._cancelled.discard(lease_id)
        return False

    def _forget_queued_locked(
        self, request: PendingRequest, *, fail_with: Exception | None
    ) -> None:
        """Shared tail of every queued-request removal.

        The caller has already unlinked ``request`` from its user's deque (or
        rebuilt that deque without it). Clears the session binding, resolves
        the admission event with ``False`` so ``wait_for`` fails fast, and --
        when the removal is deliberate -- fails the enqueue future.
        """

        self._cancelled.discard(request.lease_id)
        self._unlink_session_locked(request.project_id, request.session_id, request.lease_id)
        if fail_with is not None:
            future = request.future
            if future is not None and not future.done():
                future.set_exception(fail_with)
        event = self._events.pop(request.lease_id, None)
        if event is not None and not event.done():
            event.set_result(False)

    def _drop_user_locked(self, bucket: _Bucket, user: str) -> None:
        """Remove an empty user from the rotation without skipping a peer."""

        users = list(bucket.users)
        index = users.index(user)
        del bucket.users[user]
        remaining = len(users) - 1
        if remaining == 0:
            bucket.cursor = 0
        elif index < bucket.cursor:
            bucket.cursor -= 1
        elif bucket.cursor >= remaining:
            bucket.cursor = 0

    def _remove_from_bucket_locked(self, bucket: _Bucket, request: PendingRequest) -> None:
        """Drop an admitted request and advance the cursor past its user."""

        user_queue = bucket.users[request.user_id]
        user_queue.remove(request)
        users = list(bucket.users)
        index = users.index(request.user_id)
        if user_queue:
            bucket.cursor = (index + 1) % len(users)
        else:
            del bucket.users[request.user_id]
            remaining = len(users) - 1
            bucket.cursor = index % remaining if remaining else 0

    def _purge_cancelled_locked(self) -> None:
        """Drop queued requests whose waiter was cancelled or timed out.

        ``_cancelled`` is fed by the enqueue future's done callback, so the
        common path (nothing cancelled) returns without touching the queues.
        A purge rebuilds each user's deque once -- O(N) in total -- instead of
        calling ``deque.remove`` per dead request (O(N^2) for a large queue).

        Any ``wait_for`` on the same lease is failed fast instead of waiting
        for its full timeout. Every cancelled id still queued is removed here;
        the remainder belong to leases admitted or removed by another path and
        are stale, so the set is cleared before returning. This method never
        awaits, so no request can be admitted mid-scan.
        """

        if not self._cancelled:
            return
        cancelled = self._cancelled
        for key, bucket in list(self._queues.items()):
            for user, queue in list(bucket.users.items()):
                kept: deque[PendingRequest] = deque()
                removed: list[PendingRequest] = []
                for request in queue:
                    if request.lease_id in cancelled:
                        removed.append(request)
                    else:
                        kept.append(request)
                if not removed:
                    continue
                bucket.users[user] = kept
                for request in removed:
                    self._forget_queued_locked(request, fail_with=None)
                if not kept:
                    self._drop_user_locked(bucket, user)
            if not bucket.users:
                self._queues.pop(key, None)
        cancelled.clear()

    def _bind_queued_session_locked(self, request: PendingRequest) -> None:
        """Record a queued request's session without displacing a running turn.

        Two *queued* duplicates still bind newest-wins (the caller's newest
        request owns the session view), but a newer duplicate must not clobber
        the binding of the lease that is currently running: that lease still
        owns the session until it is released, and clobbering it would make
        the running turn invisible to :meth:`session_state`.
        """

        key: SessionKey = (request.project_id, request.session_id)
        existing = self._by_session.get(key)
        if existing is None or existing not in self._running:
            self._by_session[key] = request.lease_id

    def _bind_session_locked(self, request: PendingRequest) -> None:
        """Bind a session to a freshly admitted lease without stealing a queued turn.

        One turn per session is the working invariant, but two requests for the
        same session can still be queued (a race in the caller). An older lease
        being admitted must not overwrite a binding that still points at a
        newer *queued* request: when the older lease is released it would then
        clear that binding and the queued turn would become invisible.
        """

        key: SessionKey = (request.project_id, request.session_id)
        existing = self._by_session.get(key)
        if existing is None or existing == request.lease_id or existing in self._running:
            self._by_session[key] = request.lease_id

    def _unlink_session_locked(self, project_id: str, session_id: str, lease_id: uuid.UUID) -> None:
        key: SessionKey = (project_id, session_id)
        # Only the lease that currently owns the session binding may clear it;
        # a newer request for the same session may already have replaced it.
        if self._by_session.get(key) == lease_id:
            del self._by_session[key]

    @staticmethod
    def _decrement(counter: Counter[str], key: str) -> None:
        remaining = counter[key] - 1
        if remaining > 0:
            counter[key] = remaining
        else:
            counter.pop(key, None)

    def _caps_allow(self, request: PendingRequest) -> bool:
        """Whether the per-user and per-route caps both permit admission."""

        # ``user_cap <= 0`` means "use the scheduler default": callers that
        # have no per-project cap pass 0 to inherit it.
        cap = request.user_cap if request.user_cap > 0 else self._default_cap
        if self._active_user[request.user_id] >= cap:
            return False
        if request.route_cap is not None and (
            self._active_route[request.route_id] >= request.route_cap
        ):
            return False
        return True

    @staticmethod
    def _rotation(bucket: _Bucket) -> list[str]:
        """Users in this bucket's round-robin service order from the cursor."""

        users = list(bucket.users)
        count = len(users)
        if count == 0:
            return []
        return [users[(bucket.cursor + offset) % count] for offset in range(count)]

    def _first_admissible(self, bucket: _Bucket) -> PendingRequest | None:
        """Head of the first non-capped user in round-robin order."""

        for user in self._rotation(bucket):
            request = bucket.users[user][0]
            if self._caps_allow(request):
                return request
        return None

    def _prune_finish_locked(self) -> None:
        """Forget finish times only for fully idle buckets.

        Spec §9.3: on reactivation a bucket sets ``F = max(F, V)`` and its
        finish time never moves backwards. A bucket whose queue drained while
        its leases are still running is therefore still active: dropping its
        tag would let it re-enter at the current virtual time and jump ahead of
        a backlogged peer. Only buckets with neither queued nor running work
        are forgotten, and once nothing at all is active the virtual clock
        itself may restart at zero without affecting any decision.
        """

        busy = set(self._queues)
        busy.update((lease.project_id, lease.group_id) for lease in self._running.values())
        if not busy:
            self._finish.clear()
            self._vtime = 0.0
            return
        stale = [key for key in self._finish if key not in busy]
        for key in stale:
            del self._finish[key]

    def _admit_now(self) -> None:
        """Fill free slots. Synchronous by contract: never awaits."""

        self._purge_cancelled_locked()
        while len(self._running) < self._total_slots:
            pending = [key for key, bucket in self._queues.items() if bucket.users]
            if not pending:
                break

            candidates: list[tuple[float, str, QueueKey, PendingRequest]] = []
            for key in pending:
                request = self._first_admissible(self._queues[key])
                if request is None:
                    continue
                finish = self._finish.get(key, self._vtime)
                candidates.append((finish, f"{key[0]}:{key[1]}", key, request))
            if not candidates:
                break

            # Work-conserving virtual-time floor: only buckets with an
            # admissible request set the clock. Counting a cap-blocked bucket
            # would pin V at its old tag while peers are served, and the
            # blocked bucket would monopolise service the moment it unblocks;
            # with this floor, ``base = max(F, V)`` re-enters it at the clock
            # its peers have already advanced to.
            minimum_finish = min(finish for finish, _, _, _ in candidates)
            self._vtime = max(self._vtime, minimum_finish)
            _, _, key, request = min(candidates, key=lambda item: (item[0], item[1]))

            base = max(self._finish.get(key, self._vtime), self._vtime)
            # A weight below 1 is invalid input; clamping it to 1 (rather than
            # rejecting the request mid-admission) is intentional.
            self._finish[key] = base + COST_UNIT / max(1, request.weight)
            bucket = self._queues[key]
            self._remove_from_bucket_locked(bucket, request)
            if not bucket.users:
                del self._queues[key]

            now = time.monotonic()
            running = RunningLease(
                lease_id=request.lease_id,
                user_id=request.user_id,
                project_id=request.project_id,
                group_id=request.group_id,
                session_id=request.session_id,
                route_id=request.route_id,
                weight=request.weight,
                started_at=now,
                last_heartbeat=now,
            )
            self._running[request.lease_id] = running
            self._bind_session_locked(request)
            self._active_user[request.user_id] += 1
            self._active_route[request.route_id] += 1
            self._cancelled.discard(request.lease_id)
            if request.future is not None and not request.future.done():
                request.future.set_result(True)
            event = self._events.pop(request.lease_id, None)
            if event is not None and not event.done():
                event.set_result(True)
        self._prune_finish_locked()
