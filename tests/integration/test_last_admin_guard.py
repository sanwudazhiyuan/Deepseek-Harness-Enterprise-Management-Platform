"""Postgres proof that admins cannot demote each other into zero admins.

SQLite ignores ``SELECT ... FOR UPDATE``, so the serialization that makes the
guard correct cannot be shown there. This module runs the real statement
against the real database and observes the lock directly: while one transaction
holds the admin set, a second check must block, and once the first commits it
must find itself the last admin and refuse.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from platform_api.api.admin_users import _ensure_admin_remains
from platform_core.db import Base
from platform_core.errors import ApiError
from platform_core.models import User

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("DSHP_TEST_DATABASE_URL")
if TEST_DATABASE_URL is None:
    pytest.skip("DSHP_TEST_DATABASE_URL not set", allow_module_level=True)


async def test_guard_serializes_two_admins_demoting_each_other() -> None:
    engine = create_async_engine(TEST_DATABASE_URL)
    locked = asyncio.Event()
    release = asyncio.Event()
    first_task: asyncio.Task[None] | None = None
    second_task: asyncio.Task[None] | None = None
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as db:
            first = User(username="admin_a", password_hash="x", role="admin", status="active")
            second = User(username="admin_b", password_hash="x", role="admin", status="active")
            db.add_all([first, second])
            await db.commit()
            first_id, second_id = first.id, second.id

        async def demote_first() -> None:
            async with factory() as db:
                target = await db.get(User, first_id)
                assert target is not None
                await _ensure_admin_remains(db, target)
                target.role = "user"
                locked.set()
                await release.wait()
                await db.commit()

        async def demote_second() -> None:
            async with factory() as db:
                target = await db.get(User, second_id)
                assert target is not None
                await _ensure_admin_remains(db, target)
                target.role = "user"
                await db.commit()

        first_task = asyncio.create_task(demote_first())
        await locked.wait()
        second_task = asyncio.create_task(demote_second())

        # Without the row lock the second check returns immediately (or raises
        # for the wrong reason); with it, it waits for the first transaction.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(second_task), timeout=0.75)

        release.set()
        await first_task
        # Once the first demotion commits, the second sees itself as the only
        # remaining admin and must refuse.
        with pytest.raises(ApiError) as caught:
            await second_task
        assert caught.value.code == "last_active_admin"

        async with factory() as db:
            remaining = await db.scalar(
                select(func.count())
                .select_from(User)
                .where(User.role == "admin", User.status == "active")
            )
            assert remaining == 1
    finally:
        # A failed assertion above may leave the first transaction parked on
        # ``release``; cancel both before dropping tables or the drop blocks on
        # its row locks.
        release.set()
        tasks = [task for task in (first_task, second_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()
