"""Add plugin bundle acquisition tracking columns.

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-25 10:00:00.000000

Plugins may be fetched from an npm registry or an uploaded ``.tgz`` instead of
being image-resident (catalog spec §5.1). ``source_type`` records the origin
(``registry``, ``upload``, ``builtin``); ``acquisition_state`` tracks the
background fetch/extract/probe task (``pending``, ``ready``, ``error``).
``acquisition_stage``, ``acquisition_log``, ``error_detail``,
``acquisition_attempts`` and ``acquisition_started_at`` report progress and
support crash recovery; ``pending_version`` and ``staging_path`` stage an
upgrade while the current bundle keeps serving (§5.5). Every column is
non-null with a server default except ``registry_url``,
``acquisition_started_at``, ``pending_version`` and ``staging_path``.

The backfill is mandatory: every pre-existing row was registered through the
image-resident builtin path, so it is set to ``source_type='builtin'`` and
``acquisition_state='ready'``. Without it the new ``pending`` default would
make every existing grant un-enableable once the ready-only gate lands.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "plugins",
        sa.Column("source_type", sa.String(length=16), nullable=False, server_default="builtin"),
    )
    op.add_column("plugins", sa.Column("registry_url", sa.Text(), nullable=True))
    op.add_column(
        "plugins",
        sa.Column("registry_token_encrypted", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "plugins",
        sa.Column("storage_path", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "plugins",
        sa.Column("bundle_entry", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "plugins",
        sa.Column("checksum", sa.String(length=64), nullable=False, server_default=""),
    )
    op.add_column(
        "plugins",
        sa.Column(
            "acquisition_state", sa.String(length=16), nullable=False, server_default="pending"
        ),
    )
    op.add_column(
        "plugins",
        sa.Column("acquisition_stage", sa.String(length=32), nullable=False, server_default=""),
    )
    op.add_column(
        "plugins",
        sa.Column("acquisition_log", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "plugins",
        sa.Column("error_detail", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "plugins",
        sa.Column("acquisition_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "plugins",
        sa.Column("acquisition_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "plugins",
        sa.Column("pending_version", sa.String(length=64), nullable=True),
    )
    op.add_column("plugins", sa.Column("staging_path", sa.Text(), nullable=True))
    # Mandatory backfill: pre-existing rows are image-resident builtin plugins
    # with no bundle to fetch, so they must stay enableable (spec §5.1).
    op.execute("UPDATE plugins SET source_type = 'builtin', acquisition_state = 'ready'")
    op.create_check_constraint(
        op.f("ck_plugins_source_type_valid"),
        "plugins",
        "source_type IN ('registry', 'upload', 'builtin')",
    )
    op.create_check_constraint(
        op.f("ck_plugins_acquisition_state_valid"),
        "plugins",
        "acquisition_state IN ('pending', 'ready', 'error')",
    )


def downgrade() -> None:
    # Dropping these columns discards the acquisition provenance: a re-upgrade
    # re-runs the backfill, which assumes every row is an image-resident builtin.
    # That holds only until B2 introduces registry/upload rows; downgrading after
    # that would relabel them builtin/ready with no stored bundle.
    op.drop_constraint(op.f("ck_plugins_acquisition_state_valid"), "plugins", type_="check")
    op.drop_constraint(op.f("ck_plugins_source_type_valid"), "plugins", type_="check")
    op.drop_column("plugins", "staging_path")
    op.drop_column("plugins", "pending_version")
    op.drop_column("plugins", "acquisition_started_at")
    op.drop_column("plugins", "acquisition_attempts")
    op.drop_column("plugins", "error_detail")
    op.drop_column("plugins", "acquisition_log")
    op.drop_column("plugins", "acquisition_stage")
    op.drop_column("plugins", "acquisition_state")
    op.drop_column("plugins", "checksum")
    op.drop_column("plugins", "bundle_entry")
    op.drop_column("plugins", "storage_path")
    op.drop_column("plugins", "registry_token_encrypted")
    op.drop_column("plugins", "registry_url")
    op.drop_column("plugins", "source_type")
