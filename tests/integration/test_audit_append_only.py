"""Postgres proof that ``audit_events`` rejects mutation at the schema level.

The application never updates or deletes audit rows, but that is a convention,
not a guarantee: any code path holding a session could rewrite history. This
module migrates a dedicated database to head and shows that ``UPDATE``,
``DELETE``, and ``TRUNCATE`` fail with SQLSTATE 42501 while inserts keep
working. It builds and drops the schema around itself so the other integration
modules still find an empty ``public`` schema.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("DSHP_TEST_DATABASE_URL")
if TEST_DATABASE_URL is None:
    pytest.skip("DSHP_TEST_DATABASE_URL not set", allow_module_level=True)

# env.py reads DSHP_DATABASE_URL; keep Alembic pointed at the dedicated test DB.
os.environ["DSHP_DATABASE_URL"] = TEST_DATABASE_URL

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"

_INSERT = text(
    "insert into audit_events "
    "(actor_type, action, target_type, target_id, detail, ip, user_agent, created_at) "
    "values ('system', 'test.seed', '', '', '{}'::jsonb, '', '', now()) returning id"
)


def _config() -> Config:
    return Config(str(ALEMBIC_INI))


async def _base_tables() -> set[str]:
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "select table_name from information_schema.tables "
                    "where table_schema = 'public' and table_type = 'BASE TABLE'"
                )
            )
            return set(result.scalars().all())
    finally:
        await engine.dispose()


async def _reset_public_schema() -> None:
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("drop schema public cascade"))
            await connection.execute(text("create schema public authorization pg_database_owner"))
    finally:
        await engine.dispose()


async def _cleanup(config: Config) -> None:
    try:
        await asyncio.to_thread(command.downgrade, config, "base")
        engine = create_async_engine(TEST_DATABASE_URL)
        try:
            async with engine.begin() as connection:
                await connection.execute(text("drop table if exists alembic_version"))
        finally:
            await engine.dispose()
        leftovers = await _base_tables()
        if leftovers:
            raise RuntimeError(f"downgrade left tables behind: {', '.join(sorted(leftovers))}")
    except BaseException:
        await _reset_public_schema()
        raise


async def _insert_event(engine: AsyncEngine) -> int:
    async with engine.begin() as connection:
        return int((await connection.execute(_INSERT)).scalar_one())


async def test_audit_events_reject_update_delete_and_truncate() -> None:
    assert await _base_tables() == set(), "DSHP_TEST_DATABASE_URL must be empty"
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "head")
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        event_id = await _insert_event(engine)

        for statement in (
            f"update audit_events set action = 'tampered' where id = {event_id}",
            "delete from audit_events",
            "truncate audit_events",
        ):
            with pytest.raises(DBAPIError) as caught:
                async with engine.begin() as connection:
                    await connection.execute(text(statement))
            # The guard raises insufficient_privilege; match on the message
            # because asyncpg surfaces the trigger text, not a Python class.
            assert "append-only" in str(caught.value)

        # The failed statements rolled back, and inserts remain the only way in.
        second_id = await _insert_event(engine)
        assert second_id != event_id

        async with engine.connect() as connection:
            actions = (
                (await connection.execute(text("select action from audit_events order by id")))
                .scalars()
                .all()
            )
        assert list(actions) == ["test.seed", "test.seed"]
    finally:
        await engine.dispose()
        await _cleanup(config)
