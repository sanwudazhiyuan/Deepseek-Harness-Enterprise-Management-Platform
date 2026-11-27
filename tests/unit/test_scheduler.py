"""Unit tests for the weighted fair queue scheduler.

These pin the admission contract the gateway will rely on: per-user and
per-route caps, virtual-time weight shaping under contention, one-based queue
positions, session visibility for *queued* requests (M3b.6 exposes exactly
this), cleanup of timed-out/removed/cancelled requests, and stale-lease
expiry.

The removal outcomes are split on purpose (spec §9.4): a caller whose own
deadline expired sees :class:`QueueTimeout`, while a request removed or
released by someone else sees :class:`QueueRemoved` and must be recorded as
``released`` rather than ``queue_timeout``.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable

import pytest

from gateway.scheduler import (
    PendingRequest,
    QueueRemoved,
    QueueTimeout,
    Scheduler,
    _Bucket,
    restart_virtual_time,
)


def _request(
    *,
    project: str,
    group: str,
    user: str,
    weight: int,
    cap: int,
    route_cap: int | None = None,
    route: str = "r",
) -> PendingRequest:
    return PendingRequest(
        lease_id=uuid.uuid4(),
        user_id=user,
        project_id=project,
        group_id=group,
        session_id=f"s-{uuid.uuid4()}",
        route_id=route,
        weight=weight,
        user_cap=cap,
        route_cap=route_cap,
        enqueued_at=time.monotonic(),
    )


async def _wait_until(predicate: Callable[[], bool]) -> None:
    # A for-loop (not a while-loop) keeps ruff's ASYNC110 happy; sleep(0) gives
    # the enqueue tasks their turn without wall-clock delays.
    for _ in range(1000):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not reached")


@pytest.mark.asyncio
async def test_per_user_cap_queues_fourth_turn():
    scheduler = Scheduler(total_slots=10, default_cap=3)
    admitted = []

    async def one(user: str):
        request = _request(project="p", group="g", user=user, weight=1, cap=3)
        await scheduler.enqueue(request, timeout=5)
        admitted.append(user)

    tasks = [asyncio.create_task(one("u1")) for _ in range(3)]
    await asyncio.gather(*tasks)
    assert admitted == ["u1", "u1", "u1"]
    assert scheduler.running_count == 3

    fourth = _request(project="p", group="g", user="u1", weight=1, cap=3)
    with pytest.raises(QueueTimeout):
        await scheduler.enqueue(fourth, timeout=0.05)
    assert scheduler.running_count == 3


@pytest.mark.asyncio
async def test_release_admits_next_user():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    first = _request(project="p", group="g", user="u1", weight=1, cap=1)
    second = _request(project="p", group="g", user="u2", weight=1, cap=1)
    await scheduler.enqueue(first, timeout=5)
    task = asyncio.create_task(scheduler.enqueue(second, timeout=5))
    await _wait_until(lambda: scheduler.position(second.lease_id)[0] == "queued")
    assert scheduler.running_count == 1
    await scheduler.release(first.lease_id)
    await asyncio.wait_for(task, 2)
    assert scheduler.running_count == 1
    assert scheduler.running[0].user_id == "u2"


@pytest.mark.asyncio
async def test_weights_shape_admission():
    # Weight shaping is only observable with a backlog and a withdrawal event.
    # Fill all slots with warm-up leases, queue three buckets behind them, then
    # free the warm-up slots one by one and record who was admitted each time.
    # The plan's original variant released each request immediately, so no two
    # buckets ever contended for a slot and every bucket finished with exactly
    # 20 admissions -- its ``g1 > g2`` assertion was unsatisfiable.
    scheduler = Scheduler(total_slots=10, default_cap=100)
    warmup = [
        _request(project="warm", group="w", user=f"warm-{index}", weight=1, cap=100)
        for index in range(10)
    ]
    for request in warmup:
        await scheduler.enqueue(request, timeout=5)
    assert scheduler.running_count == 10

    served: Counter[tuple[str, str]] = Counter()
    pending: list[PendingRequest] = []
    tasks: list[asyncio.Task[None]] = []

    async def one(request: PendingRequest) -> None:
        await scheduler.enqueue(request, timeout=30)
        served[(request.project_id, request.group_id)] += 1
        await scheduler.release(request.lease_id)

    for project, group, weight in (
        ("p1", "g1", 3),
        ("p1", "g2", 1),
        ("p2", "g3", 1),
    ):
        for index in range(20):
            request = _request(
                project=project,
                group=group,
                user=f"{project}-{group}-{index}",
                weight=weight,
                cap=100,
            )
            pending.append(request)
            tasks.append(asyncio.create_task(one(request)))

    await _wait_until(
        lambda: all(scheduler.position(request.lease_id)[0] == "queued" for request in pending)
    )

    order: Counter[str] = Counter()
    for request in warmup:
        before = {lease.lease_id for lease in scheduler.running}
        assert await scheduler.release(request.lease_id) is True
        after = {lease.lease_id: lease for lease in scheduler.running}
        new_lease = after[next(iter(after.keys() - before))]
        order[new_lease.group_id] += 1

    # Weight 3 versus two weight-1 buckets: total weight 3 + 1 + 1 = 5, so the
    # first ten slots split 3/5, 1/5, 1/5 and round to 6 : 2 : 2.
    assert order == Counter({"g1": 6, "g2": 2, "g3": 2})

    await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert sum(served.values()) == 60


@pytest.mark.asyncio
async def test_queue_position_is_one_based():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    first = _request(project="p", group="g", user="u1", weight=1, cap=1)
    second = _request(project="p", group="g", user="u2", weight=1, cap=1)
    await scheduler.enqueue(first, timeout=5)
    task = asyncio.create_task(scheduler.enqueue(second, timeout=5))
    await _wait_until(lambda: scheduler.position(second.lease_id)[0] == "queued")
    state, position = scheduler.position(second.lease_id)
    assert state == "queued" and position == 1
    await scheduler.release(first.lease_id)
    await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
async def test_position_counts_deeper_entries_in_round_robin_order():
    scheduler = Scheduler(total_slots=1, default_cap=5)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=5)
    await scheduler.enqueue(blocker, timeout=5)

    requests = [
        _request(project="p", group="g", user="u1", weight=1, cap=5),
        _request(project="p", group="g", user="u2", weight=1, cap=5),
        _request(project="p", group="g", user="u1", weight=1, cap=5),
        _request(project="p", group="g", user="u1", weight=1, cap=5),
    ]
    tasks = [asyncio.create_task(scheduler.enqueue(r, timeout=5)) for r in requests]
    await _wait_until(
        lambda: all(scheduler.position(request.lease_id)[0] == "queued" for request in requests)
    )

    # Two users rotate; u1's requests sit at indices 0, 1, 2 of its deque.
    assert scheduler.position(requests[0].lease_id) == ("queued", 1)
    assert scheduler.position(requests[1].lease_id) == ("queued", 2)
    assert scheduler.position(requests[2].lease_id) == ("queued", 3)
    assert scheduler.position(requests[3].lease_id) == ("queued", 5)

    await scheduler.release(blocker.lease_id)
    for _ in range(len(requests)):
        await scheduler.release(scheduler.running[0].lease_id)
    await asyncio.wait_for(asyncio.gather(*tasks), 2)


def test_restart_virtual_time_never_moves_backwards():
    assert restart_virtual_time(10.0, 4.0) == 10.0
    assert restart_virtual_time(4.0, 10.0) == 10.0


@pytest.mark.asyncio
async def test_session_state_sees_queued_requests_and_shifts():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=1)
    first = _request(project="p", group="g", user="u1", weight=1, cap=1)
    second = _request(project="p", group="g", user="u2", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)

    first_task = asyncio.create_task(scheduler.enqueue(first, timeout=5))
    second_task = asyncio.create_task(scheduler.enqueue(second, timeout=5))
    await _wait_until(lambda: scheduler.session_state("p", second.session_id) == ("queued", 2))

    assert scheduler.session_state("p", first.session_id) == ("queued", 1)
    assert scheduler.session_state("p", second.session_id) == ("queued", 2)

    await scheduler.release(blocker.lease_id)
    await asyncio.wait_for(first_task, 2)
    assert scheduler.session_state("p", first.session_id) == ("running", 0)
    assert scheduler.session_state("p", second.session_id) == ("queued", 1)

    await scheduler.release(first.lease_id)
    await asyncio.wait_for(second_task, 2)
    assert scheduler.session_state("p", first.session_id) == ("none", None)
    assert scheduler.session_state("p", second.session_id) == ("running", 0)
    await scheduler.release(second.lease_id)
    assert scheduler.session_state("p", second.session_id) == ("none", None)


@pytest.mark.asyncio
async def test_timeout_clears_session_state_and_cancelled_future_is_safe():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)

    timed_out = _request(project="p", group="g", user="u1", weight=1, cap=1)
    # The timeout cancels the future; _remove_pending_now must not raise
    # InvalidStateError trying to set an exception on it afterwards.
    with pytest.raises(QueueTimeout):
        await scheduler.enqueue(timed_out, timeout=0.01)

    assert scheduler.position(timed_out.lease_id) == ("none", None)
    assert scheduler.session_state("p", timed_out.session_id) == ("none", None)
    assert scheduler.running_count == 1
    # Releasing the dead lease is a harmless no-op, not a second failure.
    assert await scheduler.release(timed_out.lease_id) is False


@pytest.mark.asyncio
async def test_releasing_queued_request_clears_session_state():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)

    queued = _request(project="p", group="g", user="u1", weight=1, cap=1)
    task = asyncio.create_task(scheduler.enqueue(queued, timeout=5))
    await _wait_until(lambda: scheduler.position(queued.lease_id)[0] == "queued")

    assert await scheduler.release(queued.lease_id) is False
    with pytest.raises(QueueRemoved):
        await task
    assert scheduler.session_state("p", queued.session_id) == ("none", None)
    assert scheduler.running_count == 1


@pytest.mark.asyncio
async def test_route_cap_queues_second_request():
    scheduler = Scheduler(total_slots=5, default_cap=5)
    first = _request(project="p", group="g", user="u1", weight=1, cap=5, route_cap=1)
    second = _request(project="p", group="g", user="u2", weight=1, cap=5, route_cap=1)
    await scheduler.enqueue(first, timeout=5)
    with pytest.raises(QueueTimeout):
        await scheduler.enqueue(second, timeout=0.01)
    assert scheduler.running_count == 1


@pytest.mark.asyncio
async def test_route_cap_is_scoped_per_route():
    scheduler = Scheduler(total_slots=5, default_cap=5)
    first = _request(project="p", group="g", user="u1", weight=1, cap=5, route="a", route_cap=1)
    second = _request(project="p", group="g", user="u2", weight=1, cap=5, route="b", route_cap=1)
    await scheduler.enqueue(first, timeout=5)
    await scheduler.enqueue(second, timeout=5)
    assert scheduler.running_count == 2

    third = _request(project="p", group="g", user="u3", weight=1, cap=5, route="a", route_cap=1)
    with pytest.raises(QueueTimeout):
        await scheduler.enqueue(third, timeout=0.01)
    assert scheduler.running_count == 2


@pytest.mark.asyncio
async def test_wait_for_returns_when_admitted():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=1)
    queued = _request(project="p", group="g", user="u1", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)

    task = asyncio.create_task(scheduler.enqueue(queued, timeout=5))
    await _wait_until(lambda: scheduler.position(queued.lease_id)[0] == "queued")

    waiter = asyncio.create_task(scheduler.wait_for(queued.lease_id, timeout=2))
    # Let the waiter actually start and subscribe to the admission event before
    # the slot frees up; otherwise the running fast-path masks a missing event.
    await asyncio.sleep(0)
    assert not waiter.done()
    await scheduler.release(blocker.lease_id)
    await asyncio.wait_for(waiter, 2)
    await asyncio.wait_for(task, 2)
    assert scheduler.position(queued.lease_id) == ("running", 0)

    with pytest.raises(QueueRemoved):
        await scheduler.wait_for(uuid.uuid4(), timeout=0.01)


@pytest.mark.asyncio
async def test_expire_stale_skips_in_flight_and_admits_successor():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    stale = _request(project="p", group="g", user="u0", weight=1, cap=1)
    queued = _request(project="p", group="g", user="u1", weight=1, cap=1)
    await scheduler.enqueue(stale, timeout=5)

    successor = asyncio.create_task(scheduler.enqueue(queued, timeout=5))
    await _wait_until(lambda: scheduler.position(queued.lease_id)[0] == "queued")

    lease = scheduler.running[0]
    scheduler.begin_request(stale.lease_id)
    assert scheduler.expire_stale(now=lease.last_heartbeat + 1000.0) == []
    scheduler.end_request(stale.lease_id)

    expired = scheduler.expire_stale(now=lease.last_heartbeat + 1000.0)
    assert expired == [stale.lease_id]
    assert scheduler.session_state("p", stale.session_id) == ("none", None)
    await asyncio.wait_for(successor, 2)
    assert scheduler.session_state("p", queued.session_id) == ("running", 0)
    assert scheduler.running[0].user_id == "u1"


@pytest.mark.asyncio
async def test_set_total_slots_admits_queued_work():
    scheduler = Scheduler(total_slots=1, default_cap=5)
    first = _request(project="p", group="g", user="u1", weight=1, cap=5)
    second = _request(project="p", group="g", user="u2", weight=1, cap=5)
    await scheduler.enqueue(first, timeout=5)

    task = asyncio.create_task(scheduler.enqueue(second, timeout=5))
    await _wait_until(lambda: scheduler.position(second.lease_id)[0] == "queued")

    scheduler.set_total_slots(2)
    await asyncio.wait_for(task, 2)
    assert scheduler.running_count == 2


@pytest.mark.asyncio
async def test_set_total_slots_lowering_does_not_evict_running_leases():
    scheduler = Scheduler(total_slots=3, default_cap=5)
    running = [
        _request(project="p", group="g", user=f"u{index}", weight=1, cap=5) for index in range(3)
    ]
    for request in running:
        await scheduler.enqueue(request, timeout=5)
    assert scheduler.running_count == 3

    scheduler.set_total_slots(1)
    assert scheduler.total_slots == 1
    assert scheduler.running_count == 3

    queued = _request(project="p", group="g", user="u9", weight=1, cap=5)
    task = asyncio.create_task(scheduler.enqueue(queued, timeout=5))
    await _wait_until(lambda: scheduler.position(queued.lease_id)[0] == "queued")

    await scheduler.release(running[0].lease_id)
    await scheduler.release(running[1].lease_id)
    await asyncio.sleep(0)
    assert scheduler.position(queued.lease_id)[0] == "queued"

    await scheduler.release(running[2].lease_id)
    await asyncio.wait_for(task, 2)
    assert scheduler.running_count == 1
    assert scheduler.running[0].lease_id == queued.lease_id
    await scheduler.release(queued.lease_id)


@pytest.mark.asyncio
async def test_release_is_idempotent():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    request = _request(project="p", group="g", user="u1", weight=1, cap=1)
    await scheduler.enqueue(request, timeout=5)
    assert await scheduler.release(request.lease_id) is True
    assert await scheduler.release(request.lease_id) is False
    assert scheduler.running_count == 0


@pytest.mark.asyncio
async def test_cancelled_waiter_frees_admitted_lease_and_admits_peer():
    # An enqueue can be cancelled after a concurrent release admitted its
    # request but before the enqueue coroutine resumes. The lease would then be
    # running with no owner; freeing it must admit the next waiter.
    scheduler = Scheduler(total_slots=1, default_cap=1)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=1)
    target = _request(project="p", group="g", user="u1", weight=1, cap=1)
    peer = _request(project="p", group="g", user="u2", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)

    target_task = asyncio.create_task(scheduler.enqueue(target, timeout=5))
    peer_task = asyncio.create_task(scheduler.enqueue(peer, timeout=5))
    await _wait_until(
        lambda: (
            scheduler.position(target.lease_id)[0] == "queued"
            and scheduler.position(peer.lease_id)[0] == "queued"
        )
    )

    # ``release`` resolves the future synchronously; no other task can run
    # before the cancel below, which reproduces the exact race ordering.
    await scheduler.release(blocker.lease_id)
    assert scheduler.position(target.lease_id) == ("running", 0)
    target_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await target_task

    assert scheduler.running_count == 1
    assert scheduler.running[0].lease_id == peer.lease_id
    assert scheduler.session_state("p", target.session_id) == ("none", None)
    await asyncio.wait_for(peer_task, 2)
    await scheduler.release(peer.lease_id)
    assert scheduler.running_count == 0


@pytest.mark.asyncio
async def test_timeout_after_admission_does_not_leak_the_lease(monkeypatch):
    # ``asyncio.wait_for`` can report a timeout even though a concurrent
    # release already admitted the request and resolved its future. The lease
    # then has no owner and must be released, exactly like the cancellation
    # branch.
    scheduler = Scheduler(total_slots=1, default_cap=1)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=1)
    target = _request(project="p", group="g", user="u1", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)

    original_wait_for = asyncio.wait_for
    entered = asyncio.Event()

    async def wait_then_timeout(awaitable, timeout):  # noqa: ASYNC109
        entered.set()
        await original_wait_for(awaitable, 1.0)  # admission resolves the future
        raise TimeoutError  # the timer "wins" the race

    monkeypatch.setattr(asyncio, "wait_for", wait_then_timeout)

    task = asyncio.create_task(scheduler.enqueue(target, timeout=5))
    await _wait_until(lambda: scheduler.position(target.lease_id)[0] == "queued")
    await entered.wait()
    await scheduler.release(blocker.lease_id)  # admits ``target``

    with pytest.raises(QueueTimeout):
        await task
    assert scheduler.running_count == 0
    assert scheduler._events == {}
    assert scheduler.session_state("p", target.session_id) == ("none", None)


@pytest.mark.asyncio
async def test_cancel_while_waiting_for_lock_leaks_nothing():
    # The admission event is created inside the lock: a task cancelled while
    # still queued for the lock must not leave an ``_events`` entry behind.
    scheduler = Scheduler(total_slots=1, default_cap=1)
    request = _request(project="p", group="g", user="u1", weight=1, cap=1)

    await scheduler._lock.acquire()
    try:
        task = asyncio.create_task(scheduler.enqueue(request, timeout=5))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert scheduler._events == {}
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        scheduler._lock.release()

    assert scheduler._events == {}
    assert scheduler._queues == {}
    assert scheduler._by_session == {}
    assert scheduler.position(request.lease_id) == ("none", None)


@pytest.mark.asyncio
async def test_enqueue_does_not_clobber_a_running_session_binding():
    # A newer duplicate for a session must not replace the binding of the lease
    # that is already running; only a queued binding is newest-wins.
    scheduler = Scheduler(total_slots=1, default_cap=5)
    session_id = f"s-{uuid.uuid4()}"
    running = PendingRequest(
        lease_id=uuid.uuid4(),
        user_id="u1",
        project_id="p",
        group_id="g",
        session_id=session_id,
        route_id="r",
        weight=1,
        user_cap=5,
        route_cap=None,
        enqueued_at=time.monotonic(),
    )
    await scheduler.enqueue(running, timeout=5)

    duplicate = PendingRequest(
        lease_id=uuid.uuid4(),
        user_id="u2",
        project_id="p",
        group_id="g",
        session_id=session_id,
        route_id="r",
        weight=1,
        user_cap=5,
        route_cap=None,
        enqueued_at=time.monotonic(),
    )
    task = asyncio.create_task(scheduler.enqueue(duplicate, timeout=5))
    await _wait_until(lambda: scheduler.position(duplicate.lease_id)[0] == "queued")

    assert scheduler.session_state("p", session_id) == ("running", 0)

    await scheduler.release(running.lease_id)
    await asyncio.wait_for(task, 2)
    assert scheduler.session_state("p", session_id) == ("running", 0)
    await scheduler.release(duplicate.lease_id)
    assert scheduler.session_state("p", session_id) == ("none", None)


@pytest.mark.asyncio
async def test_users_are_served_round_robin_within_a_bucket():
    scheduler = Scheduler(total_slots=1, default_cap=2)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=2)
    await scheduler.enqueue(blocker, timeout=5)

    requests = [
        _request(project="p", group="g", user="u1", weight=1, cap=2),
        _request(project="p", group="g", user="u2", weight=1, cap=2),
        _request(project="p", group="g", user="u1", weight=1, cap=2),
        _request(project="p", group="g", user="u2", weight=1, cap=2),
    ]
    tasks = [asyncio.create_task(scheduler.enqueue(r, timeout=5)) for r in requests]
    await _wait_until(
        lambda: all(scheduler.position(request.lease_id)[0] == "queued" for request in requests)
    )

    admitted: list[uuid.UUID] = []
    await scheduler.release(blocker.lease_id)
    for _ in range(len(requests)):
        running = scheduler.running[0]
        admitted.append(running.lease_id)
        await scheduler.release(running.lease_id)
    await asyncio.wait_for(asyncio.gather(*tasks), 2)

    # u1 and u2 alternate; each user's own requests stay FIFO.
    assert admitted == [
        requests[0].lease_id,
        requests[1].lease_id,
        requests[2].lease_id,
        requests[3].lease_id,
    ]


@pytest.mark.asyncio
async def test_round_robin_keeps_each_users_requests_fifo():
    scheduler = Scheduler(total_slots=1, default_cap=3)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=3)
    await scheduler.enqueue(blocker, timeout=5)

    first_u1 = _request(project="p", group="g", user="u1", weight=1, cap=3)
    second_u1 = _request(project="p", group="g", user="u1", weight=1, cap=3)
    only_u2 = _request(project="p", group="g", user="u2", weight=1, cap=3)
    requests = [first_u1, second_u1, only_u2]
    tasks = [asyncio.create_task(scheduler.enqueue(r, timeout=5)) for r in requests]
    await _wait_until(
        lambda: all(scheduler.position(request.lease_id)[0] == "queued" for request in requests)
    )

    admitted: list[uuid.UUID] = []
    await scheduler.release(blocker.lease_id)
    for _ in range(len(requests)):
        running = scheduler.running[0]
        admitted.append(running.lease_id)
        await scheduler.release(running.lease_id)
    await asyncio.wait_for(asyncio.gather(*tasks), 2)

    # One turn per user: u1's first, u2's only, then u1's second.
    assert admitted == [
        first_u1.lease_id,
        only_u2.lease_id,
        second_u1.lease_id,
    ]


@pytest.mark.asyncio
async def test_wait_for_returns_normally_after_admission_then_release():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=1)
    queued = _request(project="p", group="g", user="u1", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)

    task = asyncio.create_task(scheduler.enqueue(queued, timeout=5))
    await _wait_until(lambda: scheduler.position(queued.lease_id)[0] == "queued")

    # The waiter's own timeout is still a QueueTimeout while it stays queued.
    with pytest.raises(QueueTimeout):
        await scheduler.wait_for(queued.lease_id, timeout=0.01)

    waiter = asyncio.create_task(scheduler.wait_for(queued.lease_id, timeout=2))
    await asyncio.sleep(0)
    assert not waiter.done()

    await scheduler.release(blocker.lease_id)  # admits the queued request
    await scheduler.release(queued.lease_id)  # releases it before the waiter resumes
    await asyncio.wait_for(waiter, 2)  # admission happened: no QueueTimeout
    await asyncio.wait_for(task, 2)
    assert scheduler.running_count == 0


@pytest.mark.asyncio
async def test_wait_for_reports_removal_as_queue_removed():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=1)
    queued = _request(project="p", group="g", user="u1", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)

    task = asyncio.create_task(scheduler.enqueue(queued, timeout=5))
    await _wait_until(lambda: scheduler.position(queued.lease_id)[0] == "queued")

    waiter = asyncio.create_task(scheduler.wait_for(queued.lease_id, timeout=2))
    await asyncio.sleep(0)
    assert not waiter.done()

    assert await scheduler.release(queued.lease_id) is False
    with pytest.raises(QueueRemoved):
        await asyncio.wait_for(waiter, 2)
    with pytest.raises(QueueRemoved):
        await task
    assert scheduler.session_state("p", queued.session_id) == ("none", None)


@pytest.mark.asyncio
async def test_finish_tag_survives_a_drained_but_running_bucket():
    # Bucket ``a`` drains its queue while its lease still runs; bucket ``b``
    # keeps a backlog. Spec 9.3 says the drained bucket keeps F = max(F, V),
    # so it must not jump ahead of the backlogged peer when new work arrives.
    scheduler = Scheduler(total_slots=2, default_cap=5)
    bursty = _request(project="p", group="a", user="ua", weight=1, cap=5)
    backlogged = _request(project="p", group="b", user="ub", weight=10, cap=5)
    await scheduler.enqueue(bursty, timeout=5)  # F[a] = 1.0
    await scheduler.enqueue(backlogged, timeout=5)  # F[b] = 0.1
    assert scheduler.running_count == 2

    queued_b = _request(project="p", group="b", user="ub2", weight=10, cap=5)
    queued_a = _request(project="p", group="a", user="ua2", weight=1, cap=5)
    b_task = asyncio.create_task(scheduler.enqueue(queued_b, timeout=5))
    a_task = asyncio.create_task(scheduler.enqueue(queued_a, timeout=5))
    await _wait_until(
        lambda: (
            scheduler.position(queued_a.lease_id)[0] == "queued"
            and scheduler.position(queued_b.lease_id)[0] == "queued"
        )
    )

    await scheduler.release(bursty.lease_id)
    running_ids = {lease.lease_id for lease in scheduler.running}
    assert queued_b.lease_id in running_ids
    assert queued_a.lease_id not in running_ids
    assert scheduler.position(queued_a.lease_id) == ("queued", 1)

    await asyncio.wait_for(b_task, 2)
    await scheduler.release(backlogged.lease_id)
    await asyncio.wait_for(a_task, 2)
    await scheduler.release(queued_b.lease_id)
    await scheduler.release(queued_a.lease_id)
    assert scheduler.running_count == 0


@pytest.mark.asyncio
async def test_admission_does_not_drop_a_newer_queued_session_binding():
    # Two requests for one session race: the newer one is queued when the older
    # one is admitted. That admission must not rebind the session and later
    # unlink the newer queued request when the older lease is released.
    scheduler = Scheduler(total_slots=2, default_cap=3)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=3)
    other = _request(project="p", group="g", user="u2", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)
    await scheduler.enqueue(other, timeout=5)
    assert scheduler.running_count == 2

    session_id = f"s-{uuid.uuid4()}"
    older = PendingRequest(
        lease_id=uuid.uuid4(),
        user_id="u1",
        project_id="p",
        group_id="g",
        session_id=session_id,
        route_id="r",
        weight=1,
        user_cap=3,
        route_cap=None,
        enqueued_at=time.monotonic(),
    )
    newer = PendingRequest(
        lease_id=uuid.uuid4(),
        user_id="u2",
        project_id="p",
        group_id="g",
        session_id=session_id,
        route_id="r",
        weight=1,
        user_cap=1,
        route_cap=None,
        enqueued_at=time.monotonic(),
    )
    third = _request(project="p", group="g", user="u3", weight=1, cap=3)

    older_task = asyncio.create_task(scheduler.enqueue(older, timeout=5))
    newer_task = asyncio.create_task(scheduler.enqueue(newer, timeout=5))
    third_task = asyncio.create_task(scheduler.enqueue(third, timeout=5))
    await _wait_until(
        lambda: all(
            scheduler.position(request.lease_id)[0] == "queued" for request in (older, newer, third)
        )
    )
    assert scheduler.session_state("p", session_id) == ("queued", 2)

    await scheduler.release(blocker.lease_id)  # admits ``older``
    running_ids = {lease.lease_id for lease in scheduler.running}
    assert older.lease_id in running_ids
    # The binding still points at the queued newer request.
    assert scheduler.session_state("p", session_id) == ("queued", 1)

    await scheduler.release(older.lease_id)  # ``newer`` is user-capped, so third runs
    running_ids = {lease.lease_id for lease in scheduler.running}
    assert third.lease_id in running_ids
    assert scheduler.session_state("p", session_id) == ("queued", 1)

    await scheduler.release(other.lease_id)  # frees u2's cap: ``newer`` runs
    await asyncio.wait_for(newer_task, 2)
    assert scheduler.session_state("p", session_id) == ("running", 0)

    await asyncio.wait_for(older_task, 2)
    await asyncio.wait_for(third_task, 2)
    await scheduler.release(newer.lease_id)
    await scheduler.release(third.lease_id)
    assert scheduler.running_count == 0


@pytest.mark.asyncio
async def test_cap_blocked_bucket_cannot_bank_virtual_time_credit():
    # While ``a`` is capped out its queue still exists, but it has no
    # admissible request. Virtual time must follow the candidates (``b``), or
    # ``a`` keeps its old, very low finish tag and monopolises the first slots
    # after it unblocks.
    scheduler = Scheduler(total_slots=2, default_cap=5)
    blocker_a = _request(project="p", group="a", user="ua", weight=1, cap=1)
    blocker_b = _request(project="p", group="b", user="ub", weight=1, cap=5)
    await scheduler.enqueue(blocker_a, timeout=5)
    await scheduler.enqueue(blocker_b, timeout=5)

    a_requests = [_request(project="p", group="a", user="ua", weight=1, cap=1) for _ in range(30)]
    b_requests = [_request(project="p", group="b", user="ub", weight=1, cap=5) for _ in range(30)]
    tasks = [
        asyncio.create_task(scheduler.enqueue(request, timeout=60))
        for request in a_requests + b_requests
    ]
    await _wait_until(
        lambda: all(
            scheduler.position(request.lease_id)[0] == "queued"
            for request in a_requests + b_requests
        )
    )

    # Serve ``b`` while ``a`` is capped out, advancing virtual time past
    # ``a``'s banked tag. Exactly one ``b`` lease is ever running here.
    await scheduler.release(blocker_b.lease_id)
    for _ in range(20):
        current_b = next(lease for lease in scheduler.running if lease.group_id == "b")
        await scheduler.release(current_b.lease_id)

    # Unblock ``a`` and record the next 20 admissions, releasing each one so
    # its per-user cap frees up again.
    seen: Counter[str] = Counter()
    before = {lease.lease_id for lease in scheduler.running}
    await scheduler.release(blocker_a.lease_id)
    for _ in range(20):
        after = {lease.lease_id for lease in scheduler.running}
        new_ids = after - before
        assert len(new_ids) == 1
        admitted = next(lease for lease in scheduler.running if lease.lease_id in new_ids)
        seen[admitted.group_id] += 1
        before = after
        await scheduler.release(admitted.lease_id)

    # Without the candidate-only floor ``a`` wins ~19 of 20 here.
    assert seen["a"] <= 12
    assert seen["b"] >= 8

    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for lease in scheduler.running:
        await scheduler.release(lease.lease_id)


def test_purge_skips_the_queue_scan_when_nothing_is_cancelled():
    scheduler = Scheduler(total_slots=1)

    class _ExplodingQueues(dict):
        def items(self):
            raise AssertionError("purge scanned queues with nothing cancelled")

    scheduler._queues = _ExplodingQueues()
    scheduler._purge_cancelled_locked()
    assert scheduler._cancelled == set()


def test_purge_large_backlog_is_linear():
    scheduler = Scheduler(total_slots=1)
    bucket = _Bucket()
    queue: deque[PendingRequest] = deque(
        _request(project="p", group="g", user="u1", weight=1, cap=5) for _ in range(20_000)
    )
    bucket.users["u1"] = queue
    scheduler._queues[("p", "g")] = bucket
    scheduler._cancelled = {
        request.lease_id for index, request in enumerate(queue) if index % 2 == 0
    }

    started = time.perf_counter()
    scheduler._purge_cancelled_locked()
    elapsed = time.perf_counter() - started

    assert elapsed < 0.5  # the old deque.remove-per-entry version took ~1.1 s
    assert len(bucket.users["u1"]) == 10_000
    assert scheduler._cancelled == set()


@pytest.mark.asyncio
async def test_prune_resets_finish_and_virtual_time_when_fully_idle():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    request = _request(project="p", group="g", user="u1", weight=1, cap=1)
    await scheduler.enqueue(request, timeout=5)
    assert scheduler._finish

    await scheduler.release(request.lease_id)
    assert scheduler._finish == {}
    assert scheduler._vtime == 0.0


@pytest.mark.asyncio
async def test_enqueued_at_is_stamped_with_the_monotonic_clock():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    request = _request(project="p", group="g", user="u1", weight=1, cap=1)
    request.enqueued_at = 123.0  # caller-supplied value must be ignored

    await scheduler.enqueue(request, timeout=5)
    lease = scheduler.running[0]
    assert request.enqueued_at != 123.0
    assert 0.0 <= lease.started_at - request.enqueued_at < 60.0
    await scheduler.release(request.lease_id)


@pytest.mark.asyncio
async def test_queue_depth_and_stats_are_snapshots():
    scheduler = Scheduler(total_slots=1, default_cap=1)
    blocker = _request(project="p", group="g", user="u0", weight=1, cap=1)
    queued = _request(project="p", group="g", user="u1", weight=1, cap=1)
    await scheduler.enqueue(blocker, timeout=5)

    task = asyncio.create_task(scheduler.enqueue(queued, timeout=5))
    await _wait_until(lambda: scheduler.queue_depth() == 1)

    snapshot = scheduler.stats()
    assert snapshot.total_slots == 1
    assert snapshot.running == 1
    assert snapshot.queued_by_bucket == {("p", "g"): 1}

    # Snapshot copies are not live: mutating them changes nothing.
    snapshot.queued_by_bucket.clear()
    assert scheduler.queue_depth() == 1
    lease = scheduler.running[0]
    lease.in_flight = 99
    assert scheduler.running[0].in_flight == 0

    await scheduler.release(blocker.lease_id)
    await asyncio.wait_for(task, 2)
    await scheduler.release(queued.lease_id)
    assert scheduler.queue_depth() == 0
    assert scheduler.stats().queued_by_bucket == {}


def test_invalid_configuration_raises():
    with pytest.raises(ValueError):
        Scheduler(total_slots=0)
    with pytest.raises(ValueError):
        Scheduler(total_slots=1, default_cap=0)
    scheduler = Scheduler(total_slots=1)
    with pytest.raises(ValueError):
        scheduler.set_total_slots(0)


@pytest.mark.asyncio
async def test_churn_leaves_every_internal_structure_empty():
    scheduler = Scheduler(total_slots=3, default_cap=2)
    rng = random.Random(20261119)

    async def run(request: PendingRequest, timeout: float) -> None:  # noqa: ASYNC109
        await scheduler.enqueue(request, timeout=timeout)

    for _ in range(200):
        batch: list[tuple[PendingRequest, asyncio.Task[None]]] = []
        for _ in range(rng.randint(1, 4)):
            request = _request(
                project=f"p{rng.randint(0, 2)}",
                group=f"g{rng.randint(0, 1)}",
                user=f"u{rng.randint(0, 5)}",
                weight=rng.randint(1, 3),
                cap=rng.randint(1, 3),
            )
            batch.append((request, asyncio.create_task(run(request, 0.02))))
        await asyncio.sleep(0)

        for lease in scheduler.running:
            if rng.random() < 0.5:
                await scheduler.release(lease.lease_id)

        for request, task in batch:
            if task.done() or request.future is None:
                continue
            roll = rng.random()
            if roll < 0.35:
                task.cancel()
            elif roll < 0.6 and not request.future.done():
                # Mirrors asyncio.wait_for's timeout path: the future is
                # cancelled first and the enqueue handler cleans up after.
                request.future.cancel()

        await asyncio.sleep(0)  # done callbacks populate _cancelled
        scheduler._admit_now()  # exercises the purge path
        await asyncio.sleep(0)

        for _, task in batch:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, QueueTimeout, QueueRemoved):
                await task

    for lease in scheduler.running:
        await scheduler.release(lease.lease_id)
    await asyncio.sleep(0)

    assert scheduler._queues == {}
    assert scheduler._running == {}
    assert scheduler._by_session == {}
    assert scheduler._events == {}
    assert scheduler._finish == {}
    assert scheduler._cancelled == set()
    assert scheduler._active_user == Counter()
    assert scheduler._active_route == Counter()
    assert scheduler._vtime == 0.0
    assert scheduler.stats().queued_by_bucket == {}
