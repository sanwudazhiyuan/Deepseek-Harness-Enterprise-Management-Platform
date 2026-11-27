from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_core.db import UTCDateTime, session_scope

PROBE_DDL = "create table probe (id integer primary key, value text)"

UTCTIMESTAMP_PROBE = Table(
    "utc_timestamp_probe",
    MetaData(),
    Column("id", Integer, primary_key=True),
    Column("value", UTCDateTime),
)


def test_utc_datetime_type_decorator_normalizes_offsets() -> None:
    decorator = UTCDateTime()
    dialect = create_engine("sqlite://").dialect

    beijing = datetime(2026, 11, 10, 8, 0, tzinfo=timezone(timedelta(hours=8)))
    bound = decorator.process_bind_param(beijing, dialect)
    assert bound == datetime(2026, 11, 10, 0, 0, tzinfo=UTC)
    assert bound.utcoffset() == timedelta(0)

    karachi = datetime(2026, 11, 10, 5, 0, tzinfo=timezone(timedelta(hours=5)))
    result = decorator.process_result_value(karachi, dialect)
    assert result == karachi
    assert result.utcoffset() == timedelta(0)


async def _create_probe_table(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(PROBE_DDL))


async def _probe_count(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        result = await session.execute(text("select count(*) from probe"))
        return result.scalar_one()


@pytest.mark.asyncio
async def test_engine_can_execute_a_query(async_engine: AsyncEngine) -> None:
    async with async_engine.connect() as conn:
        result = await conn.execute(text("select 1"))
        assert result.scalar_one() == 1


@pytest.mark.asyncio
async def test_session_fixture_shares_engine_and_rolls_back(
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_probe_table(async_engine)
    await async_session.execute(text("insert into probe (id, value) values (1, 'pending')"))
    await async_session.rollback()

    assert await _probe_count(async_session_factory) == 0


@pytest.mark.asyncio
async def test_session_scope_commits_on_success(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_probe_table(async_engine)
    async with session_scope(async_session_factory) as session:
        await session.execute(text("insert into probe (id, value) values (1, 'kept')"))

    assert await _probe_count(async_session_factory) == 1


@pytest.mark.asyncio
async def test_session_scope_rolls_back_and_reraises(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _create_probe_table(async_engine)
    with pytest.raises(RuntimeError, match="boom"):
        async with session_scope(async_session_factory) as session:
            await session.execute(text("insert into probe (id, value) values (1, 'discarded')"))
            raise RuntimeError("boom")

    assert await _probe_count(async_session_factory) == 0


@pytest.mark.asyncio
async def test_utc_datetime_normalizes_aware_non_utc_before_bind(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with async_engine.begin() as conn:
        await conn.run_sync(UTCTIMESTAMP_PROBE.metadata.create_all)

    beijing = datetime(2026, 11, 10, 8, 0, tzinfo=timezone(timedelta(hours=8)))
    async with async_session_factory() as session:
        await session.execute(UTCTIMESTAMP_PROBE.insert().values(id=1, value=beijing))
        await session.commit()
        result = await session.execute(
            select(UTCTIMESTAMP_PROBE.c.value).where(UTCTIMESTAMP_PROBE.c.id == 1)
        )
        stored = result.scalar_one()

    assert stored == beijing
    assert stored == datetime(2026, 11, 10, 0, 0, tzinfo=UTC)
    assert stored.utcoffset() == timedelta(0)
