from __future__ import annotations

from collections.abc import AsyncIterator

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import StaticPool

from platform_core.db import Base, make_engine, make_sessionmaker


@pytest_asyncio.fixture
async def async_engine() -> AsyncIterator[AsyncEngine]:
    """In-memory engine pinned to a single connection.

    ``StaticPool`` keeps every session on the same SQLite connection, so this
    fixture is suitable for serial tests only. Concurrency tests must use the
    Postgres integration path instead.
    """
    engine = make_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def async_session_factory(
    async_engine: AsyncEngine,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    yield make_sessionmaker(async_engine)


@pytest_asyncio.fixture
async def async_session(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with async_session_factory() as session:
        yield session
        await session.rollback()
