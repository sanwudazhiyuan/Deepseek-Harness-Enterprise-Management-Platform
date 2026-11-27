"""Keyed async-task registry that deduplicates concurrent background work."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


class TaskRegistry:
    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    def has(self, key: str) -> bool:
        task = self._tasks.get(key)
        return task is not None and not task.done()

    def spawn(self, key: str, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        existing = self._tasks.get(key)
        if existing is not None and not existing.done():
            coro.close()
            return existing
        task = asyncio.create_task(coro, name=key)
        self._tasks[key] = task

        def _cleanup(finished: asyncio.Task[Any]) -> None:
            if self._tasks.get(key) is finished:
                self._tasks.pop(key, None)

        task.add_done_callback(_cleanup)
        return task

    async def join_all(self) -> None:
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def cancel_all(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
