"""Postgres proof that lease creation is idempotent under a real race.

The unit suite (``tests/unit/test_lease_store.py``) pins SQLite to one
connection, so it cannot show a concurrent INSERT losing the partial unique
index ``uq_leases_active_session``. Here two sessions race: the first holds an
uncommitted queued lease while the second passes the pre-check, blocks in its
INSERT, and then raises once the first commits. The loser must roll back,
re-read the winner by ``(user_id, project_id, session_id)``, and return it.

Following the integration suite's conventions, the schema is built and dropped
around the test and the database must start empty (the migration suite depends
on that). Helpers shared with other suites come from ``tests/support.py``.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.leases import LeaseStore
from platform_core.db import Base, make_engine, make_sessionmaker
from platform_core.models import Group, Instance, Lease, Project, User
from tests.support import base_tables

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("DSHP_TEST_DATABASE_URL")
if TEST_DATABASE_URL is None:
    pytest.skip("DSHP_TEST_DATABASE_URL not set", allow_module_level=True)


@pytest_asyncio.fixture
async def lease_db() -> AsyncIterator[SimpleNamespace]:
    url = TEST_DATABASE_URL
    assert url is not None
    # Same empty-database tripwire as the other integration modules: a schema
    # left behind by a killed run must fail loudly, never be reused.
    leftovers = await base_tables(url)
    if leftovers:
        raise RuntimeError(
            "DSHP_TEST_DATABASE_URL must point at a dedicated empty database; "
            f"public schema already contains: {', '.join(sorted(leftovers))}"
        )
    engine: AsyncEngine | None = None
    try:
        engine = make_engine(url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = make_sessionmaker(engine)
        async with factory() as db:
            user = User(username="lease-race-user", password_hash="x")
            project = Project(key="lease-race-project", name="Lease race")
            group = Group(name="lease-race-group")
            db.add_all([user, project, group])
            await db.flush()
            instance = Instance(
                public_id=uuid.uuid4(),
                user_id=user.id,
                project_id=project.id,
                group_id=group.id,
                state="running",
            )
            db.add(instance)
            await db.commit()
        yield SimpleNamespace(factory=factory, engine=engine, instance=instance)
    finally:
        try:
            if engine is not None:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.drop_all)
        finally:
            if engine is not None:
                await engine.dispose()


async def test_concurrent_create_returns_one_row_to_both_callers(
    lease_db: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    factory = lease_db.factory
    instance = lease_db.instance
    session_id = "race-session"
    first_flushed = asyncio.Event()
    second_inserts = asyncio.Event()
    release_first = asyncio.Event()

    def before_cursor_execute(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        # Fires in the event loop just before the second caller's INSERT is
        # sent. The pre-check has already missed (the winner is uncommitted),
        # so releasing the winner here deterministically forces the unique
        # index to block and then reject this INSERT.
        if first_flushed.is_set() and "INSERT INTO LEASES" in statement.upper():
            second_inserts.set()
            release_first.set()

    async def creator_first() -> uuid.UUID:
        async with factory() as db:
            lease = await LeaseStore(db).create_queued(instance, session_id, "r", "req-first")
            # Hold the insert uncommitted so the second caller's pre-check
            # cannot see it and its INSERT must wait on the unique index.
            first_flushed.set()
            await release_first.wait()
            await db.commit()
            return lease.id

    async def creator_second() -> uuid.UUID:
        await first_flushed.wait()
        async with factory() as db:
            lease = await LeaseStore(db).create_queued(instance, session_id, "r", "req-second")
            await db.commit()
            return lease.id

    event.listen(lease_db.engine.sync_engine, "before_cursor_execute", before_cursor_execute)
    try:
        with caplog.at_level("INFO", logger="gateway.leases"):
            async with asyncio.TaskGroup() as tg:
                first = tg.create_task(creator_first())
                second = tg.create_task(creator_second())
                await asyncio.wait_for(first_flushed.wait(), timeout=10)
                # No sleep: wait for the second caller's INSERT itself. On a
                # regression (no reconciliation) the INSERT still fires, so a
                # timeout here is a real failure rather than a slow machine.
                await asyncio.wait_for(second_inserts.wait(), timeout=10)
    finally:
        event.remove(lease_db.engine.sync_engine, "before_cursor_execute", before_cursor_execute)

    assert first.result() == second.result()
    async with factory() as db:
        rows = list((await db.execute(select(Lease))).scalars().all())
    assert len(rows) == 1
    assert rows[0].id == first.result()
    assert rows[0].session_id == session_id
    # Positive evidence that the IntegrityError path re-read the winner rather
    # than the second caller simply arriving after the first committed.
    assert "lease insert reconciled" in caplog.text
