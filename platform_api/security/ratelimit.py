from __future__ import annotations

import asyncio
import time
from collections import deque

#: Hard cap on tracked keys. Without it, an attacker rotating the key (for
#: example a spoofable X-Forwarded-For) grows the dict without bound.
DEFAULT_MAX_KEYS = 10_000


class SlidingWindowLimiter:
    """Per-process limiter for login attempts. Redis-backed enforcement is a later optimization."""

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        *,
        max_keys: int = DEFAULT_MAX_KEYS,
    ) -> None:
        self._limit = limit
        self._window = window_seconds
        self._max_keys = max_keys
        self._events: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    def _prune(self, now: float) -> None:
        stale = [
            key
            for key, bucket in self._events.items()
            if not bucket or now - bucket[-1] > self._window
        ]
        for key in stale:
            del self._events[key]

    def _evict_oldest(self) -> None:
        oldest_key = min(self._events, key=lambda key: self._events[key][-1])
        del self._events[oldest_key]

    async def allow(self, key: str) -> bool:
        now = time.monotonic()
        async with self._lock:
            bucket = self._events.get(key)
            if bucket is None:
                if len(self._events) >= self._max_keys:
                    self._prune(now)
                    if len(self._events) >= self._max_keys:
                        self._evict_oldest()
                bucket = deque()
                self._events[key] = bucket
            while bucket and now - bucket[0] > self._window:
                bucket.popleft()
            if len(bucket) >= self._limit:
                return False
            bucket.append(now)
            return True
