from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Setting, User
from platform_core.settings import DEFAULT_SETTINGS, SettingsService, validate_setting


async def _user(session: AsyncSession) -> User:
    user = User(username=f"u-{uuid.uuid4()}", password_hash="x")
    session.add(user)
    await session.commit()
    return user


@pytest.mark.asyncio
async def test_seed_inserts_missing_rows_only(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)

    await service.seed({"retention.hot_days": 30})
    await async_session.commit()

    # Simulate a partial table (for example one written by an older release),
    # then prove the next seed fills the gap without touching existing rows.
    missing = await async_session.get(Setting, "scheduler.total_slots")
    assert missing is not None
    await async_session.delete(missing)
    await async_session.commit()

    await service.seed({"retention.hot_days": 99, "retention.archive_days": 730})
    await async_session.commit()

    assert await service.get("retention.hot_days") == 30
    assert await service.get("retention.archive_days") == 730
    assert await service.get("scheduler.total_slots") == 20
    row_count = await async_session.scalar(select(func.count()).select_from(Setting))
    assert row_count == len(DEFAULT_SETTINGS)


@pytest.mark.asyncio
async def test_set_updates_existing_row(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)
    await service.seed()
    await async_session.commit()

    before = await async_session.get(Setting, "scheduler.total_slots")
    assert before is not None
    original_updated_at = before.updated_at
    user = await _user(async_session)

    # Timestamps are microsecond-precise; a tiny delay makes the assertion
    # independent of how fast the two statements run.
    await asyncio.sleep(0.01)
    await service.set("scheduler.total_slots", 7, user.id)
    # The update is visible before the caller commits.
    assert await service.get("scheduler.total_slots") == 7
    await async_session.commit()

    assert await service.get("scheduler.total_slots") == 7
    row = await async_session.get(Setting, "scheduler.total_slots")
    assert row is not None
    await async_session.refresh(row)
    assert row.value == 7
    assert row.updated_by == user.id
    assert row.updated_at > original_updated_at


@pytest.mark.asyncio
async def test_seed_defaults_inserts_all_default_rows(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)

    await service.seed()
    # Seeded rows are visible before the caller commits.
    assert await service.all() == DEFAULT_SETTINGS
    await async_session.commit()

    assert await service.all() == DEFAULT_SETTINGS


@pytest.mark.asyncio
async def test_seed_custom_mapping_merges_defaults(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)
    expected = {**DEFAULT_SETTINGS, "retention.hot_days": 30}

    await service.seed({"retention.hot_days": 30})
    # The caller's value wins, and the canonical defaults fill in the rest.
    assert await service.all() == expected
    await async_session.commit()

    assert await service.all() == expected


@pytest.mark.asyncio
async def test_get_returns_default_for_missing_key_and_stored_null_is_distinct(
    async_session: AsyncSession,
) -> None:
    service = SettingsService(async_session)

    assert await service.get("scheduler.total_slots") is None
    assert await service.get("scheduler.total_slots", 5) == 5

    # A JSON null is a stored value; it must not be confused with an absent row.
    async_session.add(Setting(key="scheduler.total_slots", value=None))
    await async_session.commit()

    assert await service.get("scheduler.total_slots", 5) is None


@pytest.mark.asyncio
async def test_set_inserts_missing_key_with_updated_by(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)
    user = await _user(async_session)

    await service.set("retention.hot_days", 30, user.id)
    # The insert is visible before the caller commits.
    assert await service.get("retention.hot_days") == 30
    await async_session.commit()

    assert await service.get("retention.hot_days") == 30
    row = await async_session.get(Setting, "retention.hot_days")
    assert row is not None
    assert row.value == 30
    assert row.updated_by == user.id


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("scheduler.total_slots", "20"),
        ("scheduler.total_slots", True),
        ("quota.include_cache_tokens", 1),
    ],
)
def test_validate_rejects_wrong_type(key: str, value: object) -> None:
    with pytest.raises(ValueError, match=key):
        validate_setting(key, value)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("scheduler.total_slots", 0),
        ("scheduler.total_slots", 1025),
        ("scheduler.default_max_active_turns", 0),
        ("scheduler.default_max_active_turns", 65),
        ("scheduler.idle_timeout_seconds", 59),
        ("scheduler.idle_timeout_seconds", 86401),
        ("retention.hot_days", 0),
        ("retention.hot_days", 3651),
        ("retention.archive_days", 0),
        ("retention.archive_days", 3651),
    ],
)
def test_validate_rejects_out_of_range(key: str, value: int) -> None:
    with pytest.raises(ValueError, match="between"):
        validate_setting(key, value)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("scheduler.total_slots", 1),
        ("scheduler.total_slots", 1024),
        ("scheduler.default_max_active_turns", 1),
        ("scheduler.default_max_active_turns", 64),
        ("scheduler.idle_timeout_seconds", 60),
        ("scheduler.idle_timeout_seconds", 86400),
        ("retention.hot_days", 1),
        ("retention.hot_days", 3650),
        ("retention.archive_days", 1),
        ("retention.archive_days", 3650),
        ("quota.include_cache_tokens", True),
        ("quota.include_cache_tokens", False),
    ],
)
def test_validate_accepts_inclusive_boundaries(key: str, value: object) -> None:
    validate_setting(key, value)


@pytest.mark.asyncio
async def test_seed_validates_before_writing(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)

    # The first key is valid; validation must still reject the mapping before
    # either row reaches the session.
    with pytest.raises(ValueError, match="scheduler.bogus"):
        await service.seed({"retention.hot_days": 10, "scheduler.bogus": 1})

    assert not async_session.new
    assert await service.all() == {}


@pytest.mark.asyncio
async def test_set_rejects_unknown_key(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)

    with pytest.raises(ValueError, match="scheduler.bogus"):
        await service.set("scheduler.bogus", 1, None)

    assert not async_session.new
    assert await service.all() == {}


@pytest.mark.asyncio
async def test_instances_see_fresh_values_without_cache_invalidation(
    async_session: AsyncSession,
) -> None:
    writer = SettingsService(async_session)
    await writer.seed()
    await async_session.commit()

    reader = SettingsService(async_session)
    assert await reader.get("scheduler.total_slots") == DEFAULT_SETTINGS["scheduler.total_slots"]

    await writer.set("scheduler.total_slots", 15, None)
    await async_session.commit()

    assert await reader.get("scheduler.total_slots") == 15

    await reader.set("retention.hot_days", 99, None)
    await async_session.commit()

    assert await writer.get("retention.hot_days") == 99


@pytest.mark.asyncio
async def test_seed_tolerates_concurrent_insert(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SettingsService(async_session)
    await service.seed({"retention.hot_days": 30})
    await async_session.commit()

    async def _no_existing_keys(_keys: list[str]) -> set[str]:
        return set()

    # Pretend the lookup raced: it sees nothing even though the rows exist.
    monkeypatch.setattr(service, "_existing_keys", _no_existing_keys)
    await service.seed({"retention.hot_days": 99})
    await async_session.commit()

    # The loser of the race keeps the winner's value and the transaction lives.
    assert await service.get("retention.hot_days") == 30


@pytest.mark.asyncio
async def test_set_tolerates_concurrent_insert(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SettingsService(async_session)
    await service.set("retention.hot_days", 30, None)
    await async_session.commit()

    real_get = AsyncSession.get
    lookup_count = 0

    async def _miss_first_lookup(
        session: AsyncSession, entity: object, ident: object, **kwargs: object
    ) -> object:
        nonlocal lookup_count
        if entity is Setting and ident == "retention.hot_days" and lookup_count == 0:
            lookup_count += 1
            return None
        return await real_get(session, entity, ident, **kwargs)

    # Pretend the lookup raced: set() tries to insert a row that already
    # exists, its re-read finds the winner, and last-writer-wins applies.
    monkeypatch.setattr(AsyncSession, "get", _miss_first_lookup)
    await service.set("retention.hot_days", 99, None)
    await async_session.commit()

    assert (await service.all())["retention.hot_days"] == 99


@pytest.mark.asyncio
async def test_set_surfaces_foreign_key_violation(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)

    # The row is absent, so set() tries to INSERT; the foreign key rejects the
    # nonexistent updated_by. This must not be mistaken for a lost insert race.
    with pytest.raises(IntegrityError):
        await service.set("retention.hot_days", 30, uuid.uuid4())

    assert await service.get("retention.hot_days") is None


@pytest.mark.asyncio
async def test_get_refreshes_stale_identity_map_row(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)
    await service.seed()
    await async_session.commit()

    row = await async_session.get(Setting, "scheduler.total_slots")
    assert row is not None
    assert row.value == DEFAULT_SETTINGS["scheduler.total_slots"]

    # Simulate another process writing the same row out of band.
    await async_session.execute(
        update(Setting.__table__)
        .where(Setting.__table__.c.key == "scheduler.total_slots")
        .values(value=42)
    )
    await async_session.commit()
    assert row.value == DEFAULT_SETTINGS["scheduler.total_slots"]

    assert await service.get("scheduler.total_slots") == 42
    assert row.value == 42


@pytest.mark.asyncio
async def test_all_refreshes_stale_identity_map_rows(async_session: AsyncSession) -> None:
    service = SettingsService(async_session)
    await service.seed()
    await async_session.commit()

    row = await async_session.get(Setting, "retention.hot_days")
    assert row is not None

    await async_session.execute(
        update(Setting.__table__)
        .where(Setting.__table__.c.key == "retention.hot_days")
        .values(value=99)
    )
    await async_session.commit()
    assert row.value == DEFAULT_SETTINGS["retention.hot_days"]

    assert (await service.all())["retention.hot_days"] == 99
    assert row.value == 99
