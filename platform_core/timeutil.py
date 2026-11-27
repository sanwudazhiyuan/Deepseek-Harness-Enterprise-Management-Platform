from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def utcnow() -> datetime:
    return datetime.now(UTC)


def timezone_is_valid(name: str) -> bool:
    """Whether ``name`` names a zone the runtime can load."""
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def resolve_timezone(name: str) -> ZoneInfo:
    """Return the zone named by ``name``, falling back to UTC when unknown.

    Project timezones are validated at the API edge, so an unknown value here
    means a row written before that validation existed or outside the API.
    Degrading to UTC is wrong by at most the offset; raising would make every
    read of that project fail and hide the bad row from the operator.
    """
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def period_start(timezone_name: str, at: datetime | None = None) -> date:
    """First day of the calendar month in the project's timezone.

    Naive ``at`` values are rejected rather than guessed: without an explicit
    offset there is no safe way to know which instant the caller meant, and
    assuming the host timezone would make quota periods depend on server
    configuration.
    """
    if at is not None and at.tzinfo is None:
        raise ValueError("at must be timezone-aware")
    local = (at or utcnow()).astimezone(resolve_timezone(timezone_name))
    return date(local.year, local.month, 1)


def period_reset_at(timezone_name: str, start: date) -> datetime:
    """First instant of the next month in the project's timezone, as UTC."""
    if start.month == 12:
        next_month = date(start.year + 1, 1, 1)
    else:
        next_month = date(start.year, start.month + 1, 1)
    local = datetime(next_month.year, next_month.month, 1, tzinfo=resolve_timezone(timezone_name))
    return local.astimezone(UTC)
