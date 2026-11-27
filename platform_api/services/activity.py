"""Best-effort last-active tracking for instances.

Redis is optional: when a client is supplied it is used as a shared store, and
the process-local dict is only a fallback. Redis errors never propagate, so a
monitoring outage cannot take an instance down.
"""

from __future__ import annotations

import time
from typing import Any


class ActivityStore:
    """Best-effort last-active tracking. Redis is optional; memory is process-local."""

    def __init__(self, redis: Any | None) -> None:
        # ``Any`` keeps the redis client duck-typed; only ``set``/``get`` are used.
        self._redis = redis
        self._memory: dict[str, float] = {}

    async def touch(self, instance_id: str, *, now: float | None = None) -> None:
        moment = time.time() if now is None else now
        self._memory[instance_id] = moment
        if self._redis is not None:
            try:
                await self._redis.set(f"instance:last_active:{instance_id}", moment)
            except Exception:
                pass

    async def last_active(self, instance_id: str) -> float | None:
        if self._redis is not None:
            try:
                raw = await self._redis.get(f"instance:last_active:{instance_id}")
                if raw is not None:
                    return float(raw)
            except Exception:
                pass
        return self._memory.get(instance_id)
