from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

import platform_core.models  # noqa: F401  (registers every table on Base.metadata)
from platform_core.db import Base, UTCDateTime

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging. This line sets up loggers
# basically. Existing loggers are kept enabled so importing them here does not
# silently disable application logging.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def render_item(item_type: str, obj: object, autogen_context: object) -> str | bool:
    """Render custom column types without importing application code.

    ``UTCDateTime`` is a ``TypeDecorator`` whose implementation is exactly
    ``DateTime(timezone=True)``; its custom behavior is Python-side bind/result
    processing, so generated migrations can reference the plain SQLAlchemy type
    and stay self-contained.
    """
    if item_type == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime(timezone=True)"
    return False


def _database_url() -> str:
    """Read the database URL from the environment.

    Deliberately avoids ``PlatformConfig`` so migrations do not require
    start-up-only secrets such as ``PLATFORM_MASTER_KEY``.
    """
    url = os.environ.get("DSHP_DATABASE_URL")
    if not url:
        raise RuntimeError("DSHP_DATABASE_URL must be set to run migrations")
    return url


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        render_item=render_item,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        render_item=render_item,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async engine and associate a connection with the context."""
    section = config.get_section(config.config_ini_section, {}) or {}
    section["sqlalchemy.url"] = _database_url()
    connectable = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    This is CLI-only: ``asyncio.run`` raises ``RuntimeError`` when called from a
    running event loop, so async callers (such as the integration tests) must
    invoke Alembic via ``asyncio.to_thread``.
    """
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
