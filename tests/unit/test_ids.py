from __future__ import annotations

import time
import uuid

import pytest

from platform_core.ids import uuid7


def test_uuid7_sets_version_bits() -> None:
    value = uuid7()
    assert value.version == 7
    assert (value.int >> 76) & 0xF == 7


def test_uuid7_sets_rfc_9562_variant_bits() -> None:
    value = uuid7()
    assert value.variant == uuid.RFC_4122
    assert (value.int >> 62) & 0b11 == 0b10


def test_uuid7_is_unique_across_calls() -> None:
    values = {uuid7() for _ in range(1000)}
    assert len(values) == 1000


def test_uuid7_embeds_current_unix_milliseconds() -> None:
    before = int(time.time() * 1000)
    value = uuid7()
    after = int(time.time() * 1000)

    millis = value.int >> 80
    assert before <= millis <= after
    assert abs(millis - int(time.time() * 1000)) < 1000


def test_uuid7_encodes_timestamp_and_sorts_across_milliseconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_millis = 1_700_000_000_000
    monkeypatch.setattr("platform_core.ids.time.time", lambda: first_millis / 1000)
    earlier = uuid7()
    monkeypatch.setattr("platform_core.ids.time.time", lambda: (first_millis + 1000) / 1000)
    later = uuid7()

    assert earlier.int >> 80 == first_millis
    assert later.int >> 80 == first_millis + 1000
    assert earlier < later
    assert str(earlier) < str(later)
