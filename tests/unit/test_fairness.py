"""Weighted fair sharing across five (project, group) queues (spec §9.1).

The acceptance bar is the M3b exit criterion: with weights 3 / 1 / 2 / 1 / 1
each queue's share of admitted turns stays within 10% of its weight share
(``docs/superpowers/plans/2026-11-10-phase1-m3b-scheduler-leases-keepalive.md``).

Two things make the measurement honest:

* Every bucket is *backlogged* well past its expected share. A workload that
  enqueues 20 turns per bucket while the weights predict 37.5 for the heavy
  bucket measures the supply, not the scheduler (the plan's original variant
  had exactly this defect).
* Slots are withdrawn one at a time and the admission that each withdrawal
  causes is recorded. Filling the free slots at once would only measure the
  order the test happened to enqueue in.

Measured over this many samples the scheduler is deterministic, so the band is
a regression guard rather than a statistical one. Observed split of the first
60 admissions (expected 22.5 / 7.5 / 15.0 / 7.5 / 7.5): 22 / 8 / 15 / 8 / 7.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter, deque

from gateway.scheduler import PendingRequest, Scheduler

WEIGHTS: dict[tuple[str, str], int] = {
    ("p1", "g1"): 3,
    ("p1", "g2"): 1,
    ("p2", "g3"): 2,
    ("p2", "g4"): 1,
    ("p3", "g5"): 1,
}
SLOTS = 20
BACKLOG_PER_BUCKET = 100
MEASURED_ADMISSIONS = 60
TOLERANCE = 0.10


def _request(project: str, group: str, weight: int, user: str) -> PendingRequest:
    return PendingRequest(
        lease_id=uuid.uuid4(),
        user_id=user,
        project_id=project,
        group_id=group,
        session_id=uuid.uuid4().hex,
        route_id="r",
        weight=weight,
        user_cap=100,
        route_cap=None,
    )


async def _wait_until(predicate: object) -> None:
    for _ in range(500):
        if predicate():  # type: ignore[operator]
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached")


async def test_weighted_share_is_within_ten_percent() -> None:
    scheduler = Scheduler(total_slots=SLOTS, default_cap=100)

    # Hold every slot so the measured workload has to queue behind it.
    warmup = [_request("warm", "w", 1, f"warm-{index}") for index in range(SLOTS)]
    for request in warmup:
        await scheduler.enqueue(request, timeout=5)
    assert scheduler.running_count == SLOTS

    queued: list[PendingRequest] = []
    tasks: list[asyncio.Task[None]] = []

    async def hold(request: PendingRequest) -> None:
        await scheduler.enqueue(request, timeout=30)

    for (project, group), weight in WEIGHTS.items():
        for index in range(BACKLOG_PER_BUCKET):
            request = _request(project, group, weight, f"{project}-{group}-{index}")
            queued.append(request)
            tasks.append(asyncio.create_task(hold(request)))

    await _wait_until(
        lambda: all(scheduler.position(request.lease_id)[0] == "queued" for request in queued)
    )

    # Withdraw slots one at a time and record which bucket each admission
    # serves. Newly admitted leases are queued for withdrawal too, which keeps
    # exactly one free slot per round and a live backlog throughout.
    running = [lease.lease_id for lease in scheduler.running]
    to_release = deque(running)
    served: Counter[tuple[str, str]] = Counter()
    by_lease = {request.lease_id: (request.project_id, request.group_id) for request in queued}

    for _ in range(MEASURED_ADMISSIONS):
        before = {lease.lease_id for lease in scheduler.running}
        released = to_release.popleft()
        await scheduler.release(released)
        after = {lease.lease_id for lease in scheduler.running}
        admitted = after - before
        assert len(admitted) == 1
        served[by_lease[next(iter(admitted))]] += 1
        to_release.append(next(iter(admitted)))

    total_weight = sum(WEIGHTS.values())
    for key, weight in WEIGHTS.items():
        expected = MEASURED_ADMISSIONS * weight / total_weight
        observed = served[key]
        assert abs(observed - expected) / expected <= TOLERANCE, (key, observed, expected)

    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
