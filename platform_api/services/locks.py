"""Postgres advisory locks used to serialise per-instance operations.

The key is a stable signed 64-bit value derived from string parts, so the same
logical resource maps to the same lock across processes. SQLite (unit tests)
has no advisory locks, so holding the lock there is a no-op.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


def advisory_key(*parts: str) -> int:
    digest = hashlib.sha256("\x1f".join(parts).encode()).digest()[:8]
    return int.from_bytes(digest, "big", signed=True)


@asynccontextmanager
async def advisory_lock(engine: AsyncEngine, key: int) -> AsyncIterator[None]:
    """Postgres session-level advisory lock. SQLite (unit tests) is a no-op."""
    if engine.dialect.name != "postgresql":
        yield
        return
    async with engine.connect() as connection:
        await connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
        try:
            yield
        finally:
            await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
