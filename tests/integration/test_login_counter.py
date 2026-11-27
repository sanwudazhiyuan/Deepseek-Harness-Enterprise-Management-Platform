"""Postgres proof that the login failure counter is atomic.

SQLite serializes writes anyway, so it cannot show whether the row-level
guarantee works; this module runs the same statement against the real database.
It builds and drops the schema around itself so the migration tests still find
an empty ``public`` schema.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from platform_api.api.auth import _record_failure
from platform_core.db import Base
from platform_core.models import User
from platform_core.timeutil import utcnow

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("DSHP_TEST_DATABASE_URL")
if TEST_DATABASE_URL is None:
    pytest.skip("DSHP_TEST_DATABASE_URL not set", allow_module_level=True)


async def test_concurrent_failures_each_increment_the_counter() -> None:
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as db:
            user = User(username="concurrent", password_hash="x")
            db.add(user)
            await db.commit()
            user_id = user.id

        async def fail() -> int:
            async with factory() as db:
                count = await _record_failure(db, user_id, utcnow())
                await db.commit()
                return count

        results = sorted(await asyncio.gather(*(fail() for _ in range(5))))
        assert results == [1, 2, 3, 4, 5]

        async with factory() as db:
            stored = await db.get(User, user_id)
            assert stored is not None
            assert stored.failed_attempts == 5
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()
