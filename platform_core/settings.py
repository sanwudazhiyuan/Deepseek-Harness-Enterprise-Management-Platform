"""Runtime-authoritative platform settings.

The ``settings`` table is the source of truth for admin-editable values (see
the design spec, section 14.2). The admin console, the gateway, and
platform-api are separate processes, so values must not be cached in-process:
the spec allows a reader to notice an external edit at most 30 seconds later,
and an in-process cache would keep serving a stale value after another process
writes a row.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Setting

DEFAULT_SETTINGS: dict[str, Any] = {
    # Maximum concurrent agent turns across the platform (count).
    "scheduler.total_slots": 20,
    # Default per-user cap on concurrently active turns (count).
    "scheduler.default_max_active_turns": 3,
    # Idle threshold before an instance is reclaimed (seconds).
    "scheduler.idle_timeout_seconds": 1800,
    # Whether cache read/creation tokens count toward quota usage (flag).
    "quota.include_cache_tokens": False,
    # Conversation data kept in hot storage (days).
    "retention.hot_days": 365,
    # Archived conversations kept before deletion (days).
    "retention.archive_days": 730,
}


@dataclass(frozen=True)
class _SettingRule:
    kind: type[int] | type[bool]
    minimum: int | None = None
    maximum: int | None = None


SETTING_RULES: dict[str, _SettingRule] = {
    "scheduler.total_slots": _SettingRule(int, 1, 1024),
    "scheduler.default_max_active_turns": _SettingRule(int, 1, 64),
    "scheduler.idle_timeout_seconds": _SettingRule(int, 60, 86400),
    # ``bool`` is checked strictly: ``isinstance(True, int)`` is True, and 0/1
    # must not be accepted for a flag.
    "quota.include_cache_tokens": _SettingRule(bool),
    "retention.hot_days": _SettingRule(int, 1, 3650),
    "retention.archive_days": _SettingRule(int, 1, 3650),
}


def validate_setting(key: str, value: Any) -> None:
    """Reject unknown keys and values that break the key's type or bounds."""
    rule = SETTING_RULES.get(key)
    if rule is None:
        raise ValueError(f"unknown setting {key!r}")

    # An int rule must not accept a bool, because bool is a subclass of int.
    if (rule.kind is int and isinstance(value, bool)) or not isinstance(value, rule.kind):
        raise ValueError(
            f"setting {key!r} must be a {rule.kind.__name__}, got {type(value).__name__}"
        )

    if rule.minimum is not None and value < rule.minimum:
        raise ValueError(
            f"setting {key!r} must be between {rule.minimum} and {rule.maximum}, got {value}"
        )
    if rule.maximum is not None and value > rule.maximum:
        raise ValueError(
            f"setting {key!r} must be between {rule.minimum} and {rule.maximum}, got {value}"
        )


class SettingsService:
    """Reads and writes rows in the runtime-authoritative ``settings`` table.

    Values are never cached, not even per instance. Writers run in other
    processes (the admin console, another service), and this service has no
    way to invalidate another process's cache; a cached value would therefore
    be served stale until a restart. The table is tiny, so every read goes to
    the database.

    The service never commits or rolls back: callers own the transaction. It
    does flush after writes so later reads in the same unit of work observe
    them.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _existing_keys(self, keys: list[str]) -> set[str]:
        rows = await self._session.scalars(select(Setting.key).where(Setting.key.in_(keys)))
        return set(rows.all())

    async def seed(self, defaults: Mapping[str, Any] | None = None) -> None:
        """Insert missing settings rows without overwriting existing values.

        ``defaults`` is merged over :data:`DEFAULT_SETTINGS`, so a partial
        caller mapping still seeds the canonical defaults; the caller's values
        win. All merged values are validated before any row is written.
        """
        merged = {**DEFAULT_SETTINGS, **(defaults or {})}
        for key, value in merged.items():
            validate_setting(key, value)

        existing = await self._existing_keys(list(merged))
        for key, value in merged.items():
            if key in existing:
                continue
            try:
                # A savepoint keeps a concurrent seeder's unique violation from
                # poisoning the caller's outer transaction.
                async with self._session.begin_nested():
                    self._session.add(Setting(key=key, value=value))
                    await self._session.flush()
            except IntegrityError:
                # Another process inserted this key between our SELECT and
                # INSERT. Seeding never overwrites, so keep the winner's row.
                continue

    async def get(self, key: str, default: Any = None) -> Any:
        """Return the stored value, or ``default`` when the row is absent.

        A stored JSON null returns ``None``; it is not treated as absent. The
        row is refreshed from the database so an identity-mapped copy cannot
        return a stale value after another process edits it.
        """
        row = await self._session.get(Setting, key, populate_existing=True)
        if row is None:
            return default
        return row.value

    async def set(self, key: str, value: Any, updated_by: uuid.UUID | None) -> None:
        """Validate and upsert one setting; the caller owns the commit."""
        validate_setting(key, value)
        row = await self._session.get(Setting, key, populate_existing=True)
        if row is None:
            try:
                # Same race as seed: the row may appear between the lookup and
                # the INSERT. Keep the outer transaction usable.
                async with self._session.begin_nested():
                    self._session.add(Setting(key=key, value=value, updated_by=updated_by))
                    await self._session.flush()
            except IntegrityError:
                # The INSERT lost a race for the primary key (or hit a real
                # constraint). Re-read to tell the two apart: a row that now
                # exists means this call is still an upsert and the caller's
                # value must win; an absent row means the failure was
                # something else (for example a bad updated_by foreign key)
                # and must surface.
                row = await self._session.get(Setting, key, populate_existing=True)
                if row is None:
                    raise
                row.value = value
                row.updated_by = updated_by
                await self._session.flush()
            return
        row.value = value
        row.updated_by = updated_by
        await self._session.flush()

    async def all(self) -> dict[str, Any]:
        """Return every stored setting row, refreshing identity-map copies.

        Values are returned unvalidated: rows written out of band with SQL are
        not checked against :data:`SETTING_RULES`. Readers of a known key
        should treat a type mismatch as corrupt configuration rather than
        silently coercing it.
        """
        rows = await self._session.scalars(
            select(Setting).execution_options(populate_existing=True)
        )
        return {row.key: row.value for row in rows}
