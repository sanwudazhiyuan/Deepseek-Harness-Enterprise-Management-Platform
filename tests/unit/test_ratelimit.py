import time

from platform_api.security.ratelimit import SlidingWindowLimiter


async def test_limiter_allows_up_to_the_limit_per_key():
    limiter = SlidingWindowLimiter(limit=2, window_seconds=60)
    assert await limiter.allow("alice") is True
    assert await limiter.allow("alice") is True
    assert await limiter.allow("alice") is False
    assert await limiter.allow("bob") is True


async def test_limiter_forgets_events_outside_the_window(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    limiter = SlidingWindowLimiter(limit=1, window_seconds=10)
    assert await limiter.allow("alice") is True
    assert await limiter.allow("alice") is False

    # The event expires strictly after the window, at the recorded instant plus
    # the window; step past it rather than onto the boundary.
    now = 1010.5
    assert await limiter.allow("alice") is True


async def test_the_key_table_is_bounded(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    limiter = SlidingWindowLimiter(limit=1, window_seconds=10, max_keys=3)
    for index in range(3):
        assert await limiter.allow(f"key-{index}") is True

    # A fourth distinct key evicts the oldest bucket instead of growing forever.
    assert await limiter.allow("key-3") is True
    assert len(limiter._events) == 3


async def test_the_oldest_key_is_the_one_evicted(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    limiter = SlidingWindowLimiter(limit=1, window_seconds=10, max_keys=3)
    for index in range(3):
        now = 1000.0 + index
        assert await limiter.allow(f"key-{index}") is True

    now = 1010.0
    assert await limiter.allow("key-3") is True
    assert "key-0" not in limiter._events
    assert "key-3" in limiter._events
