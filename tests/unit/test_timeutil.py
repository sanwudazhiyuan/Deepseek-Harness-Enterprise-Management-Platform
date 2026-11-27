from datetime import UTC, date, datetime

import pytest

from platform_core.timeutil import (
    period_reset_at,
    period_start,
    timezone_is_valid,
    utcnow,
)


def test_period_start_uses_project_timezone() -> None:
    at = datetime(2026, 1, 31, 20, 0, tzinfo=UTC)
    assert period_start("Asia/Shanghai", at) == date(2026, 2, 1)


def test_period_reset_at_is_next_month_in_project_timezone() -> None:
    expected = datetime(2026, 12, 31, 16, 0, tzinfo=UTC)
    assert period_reset_at("Asia/Shanghai", date(2026, 12, 1)) == expected


def test_period_start_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        period_start("Asia/Shanghai", datetime(2026, 1, 31, 20, 0))


def test_utcnow_is_timezone_aware() -> None:
    assert utcnow().tzinfo is not None


def test_unknown_zone_falls_back_to_utc() -> None:
    # A project row written outside the API must not take every read down.
    at = datetime(2026, 1, 31, 23, 30, tzinfo=UTC)
    assert period_start("Not/AZone", at) == date(2026, 1, 1)
    assert period_start("Asia/Shanghai", at) == date(2026, 2, 1)
    assert period_reset_at("Not/AZone", date(2026, 1, 1)) == datetime(2026, 2, 1, tzinfo=UTC)


def test_timezone_is_valid() -> None:
    assert timezone_is_valid("Asia/Shanghai") is True
    assert timezone_is_valid("Not/AZone") is False
    assert timezone_is_valid("") is False
