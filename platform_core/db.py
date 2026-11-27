"""Shared async SQLAlchemy setup for the platform.

JSON columns are replace-only. SQLAlchemy cannot detect in-place mutation of
a dict or list, so callers must assign a new object (``row.payload = {...}``)
instead of mutating the existing one; mutating in place silently loses the
change.

All ORM timestamp columns must use :class:`UTCDateTime`: it rejects naive
values on write and re-attaches UTC on read because SQLite drops the offset.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, Integer, MetaData, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import Pool
from sqlalchemy.types import TypeDecorator

JSONType = JSON().with_variant(JSONB, "postgresql")

BigIntPKType = BigInteger().with_variant(Integer, "sqlite")


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware datetime with consistent UTC semantics across backends.

    Naive datetimes are rejected on bind because their instant is ambiguous.
    Aware non-UTC values are normalized to UTC on bind so a backend that drops
    the offset (SQLite) cannot round-trip the wall-clock time under a different
    zone. On read, naive values (SQLite) are tagged as UTC and aware non-UTC
    values are converted to UTC.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("datetime must be timezone-aware")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ix": "ix_%(column_0_label)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )
    type_annotation_map = {dict[str, Any]: JSONType, list[Any]: JSONType}


def _enable_sqlite_foreign_keys(dbapi_connection: Any, connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def make_engine(
    url: str, echo: bool = False, *, poolclass: type[Pool] | None = None
) -> AsyncEngine:
    """Create an async engine with connection health checks enabled.

    ``poolclass`` is exposed so tests can pin ``StaticPool`` for in-memory
    SQLite; production callers leave it unset.

    SQLite connections enable ``PRAGMA foreign_keys=ON`` so unit tests enforce
    foreign keys the same way Postgres does.
    """
    engine = create_async_engine(url, pool_pre_ping=True, echo=echo, poolclass=poolclass)
    if url.lower().startswith("sqlite"):
        event.listen(engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Build the shared session factory.

    ``autoflush=False`` means queries do not flush pending changes implicitly,
    so callers must flush explicitly before reading pending state.
    ``expire_on_commit=False`` keeps attributes usable after commit, avoiding
    implicit I/O when returning committed objects.
    """
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@asynccontextmanager
async def session_scope(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Commit when the block succeeds; roll back and re-raise on error."""
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
