"""Keepalives for a streaming turn that is still queued (spec §8.5, §9.4).

The handler-level proof lives in ``test_upstream.py``; this module pins the
primitive: the wait emits ``b": keepalive\\n\\n"`` SSE comments at the
configured interval, yields the handle once admitted, and leaves no task
behind when the consumer stops.
"""

from __future__ import annotations

import asyncio
import time

from gateway.admission import StreamingWait


async def test_keepalives_are_emitted_until_admission() -> None:
    async def slow_admission() -> str:
        await asyncio.sleep(0.12)
        return "handle"

    wait = StreamingWait(asyncio.create_task(slow_admission()), interval=0.03)
    kinds: list[str] = []
    first_keepalive_at: float | None = None
    started = time.monotonic()

    async for kind, value in wait:
        kinds.append(kind)
        if kind == "keepalive":
            assert value == b": keepalive\n\n"
            if first_keepalive_at is None:
                first_keepalive_at = time.monotonic() - started
            continue
        assert value == "handle"
        break

    assert kinds[0] == "keepalive"
    assert kinds[-1] == "done"
    assert first_keepalive_at is not None and first_keepalive_at < 0.1


async def test_result_within_returns_none_without_cancelling_the_wait() -> None:
    gate = asyncio.Event()

    async def admission() -> str:
        await gate.wait()
        return "late"

    wait = StreamingWait(asyncio.create_task(admission()), interval=0.01)

    assert await wait.result_within(0.02) is None

    # The wait is still alive: admission continues and the handle arrives.
    gate.set()
    assert await wait.result_within(1.0) == "late"


async def test_cancel_releases_the_admission_task() -> None:
    cancelled = asyncio.Event()

    async def admission() -> str:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "never"

    wait = StreamingWait(asyncio.create_task(admission()), interval=0.01)
    await asyncio.sleep(0)  # let the task start so it sees the cancellation
    await wait.cancel()

    assert cancelled.is_set()
    assert wait._task.done()  # noqa: SLF001 - the test owns the task
