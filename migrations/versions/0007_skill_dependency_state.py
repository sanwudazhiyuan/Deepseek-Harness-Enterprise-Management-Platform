"""Add skill Python dependency tracking columns.

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-24 10:00:00.000000

A skill package may ship a ``requirements.txt`` (catalog spec §3.2, §4.1).
Resolution and wheel fetch run as a background task, so the row records their
state: ``requirements`` keeps only the pinned result (``name==version`` or
``name[extra]==version``) — raw range text may appear transiently in
``deps_log`` but is never stored in ``requirements``. ``deps_state`` is
``none`` (no requirements file), ``pending`` (resolve/download in progress),
``ready`` (pins stored and wheels available; offline, pre-staged and verified),
or ``error`` (failed). ``deps_stage``, ``deps_log``, ``deps_attempts``, and
``deps_started_at`` report progress and support crash recovery. Every column is
non-null with a server default except ``deps_started_at``, so skills created
before this revision keep their previous behavior (no requirements, nothing to
resolve).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "skills",
        sa.Column("requirements", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "skills",
        sa.Column("deps_state", sa.String(length=16), nullable=False, server_default="none"),
    )
    op.add_column(
        "skills",
        sa.Column("deps_stage", sa.String(length=32), nullable=False, server_default=""),
    )
    op.add_column(
        "skills",
        sa.Column("deps_log", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "skills",
        sa.Column("deps_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "skills",
        sa.Column("deps_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_skills_deps_state_valid"),
        "skills",
        "deps_state IN ('none', 'pending', 'ready', 'error')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_skills_deps_state_valid"), "skills", type_="check")
    op.drop_column("skills", "deps_started_at")
    op.drop_column("skills", "deps_attempts")
    op.drop_column("skills", "deps_log")
    op.drop_column("skills", "deps_stage")
    op.drop_column("skills", "deps_state")
    op.drop_column("skills", "requirements")
