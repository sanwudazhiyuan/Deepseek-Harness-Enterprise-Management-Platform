"""Row-map alias table against the real dsh 0.2.2-rc.1 dump shape.

The ids/names below are taken from ``dsh --profile web --dump-config`` of the
pinned runtime build; the alias table must resolve every logical row the
overlay writes, or the image build fails.
"""

from __future__ import annotations

from scripts.row_map import REQUIRED, build_mapping

REAL_ROWS = [
    {"id": "llm-pi-ai", "name": "@deepseek-ai/dsh-llm-pi-ai"},
    {"id": "skill-filesystem", "name": "@deepseek-ai/dsh-skill-filesystem"},
    {"id": "llm-deepseek", "name": "@deepseek-ai/dsh-llm-deepseek"},
    {"id": "approval", "name": "@deepseek-ai/dsh-user-approval"},
]


def test_aliases_resolve_real_dump_rows() -> None:
    mapping = build_mapping(REAL_ROWS)
    assert set(mapping) == REQUIRED
    assert mapping["approval-policy"] == "approval"
    assert mapping["llm-deepseek"] == "llm-deepseek"


def test_missing_row_fails_the_build() -> None:
    rows = [row for row in REAL_ROWS if row["id"] != "approval"]
    try:
        build_mapping(rows)
    except SystemExit as exc:
        assert "approval-policy" in str(exc)
    else:
        raise AssertionError("missing row must fail the build")
