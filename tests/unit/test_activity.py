import pytest

from platform_api.services.activity import ActivityStore


@pytest.mark.asyncio
async def test_in_memory_activity_roundtrip():
    store = ActivityStore(redis=None)
    await store.touch("i1", now=100.0)
    assert await store.last_active("i1") == 100.0
    assert await store.last_active("missing") is None


@pytest.mark.asyncio
async def test_touch_updates_value():
    store = ActivityStore(redis=None)
    await store.touch("i1", now=100.0)
    await store.touch("i1", now=200.0)
    assert await store.last_active("i1") == 200.0
