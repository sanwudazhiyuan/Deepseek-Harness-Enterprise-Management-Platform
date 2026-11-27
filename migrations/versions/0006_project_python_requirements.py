"""Add projects.python_requirements for the per-project runtime environment.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-23 10:00:00.000000

Each project may pin the Python packages its instances install at start
(spec §6.9, §7.1). The column is non-null with an empty-string server default
so projects created before this revision keep booting with no extra
requirements; the API layer validates the stored text before it reaches an
instance.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "projects",
        sa.Column("python_requirements", sa.Text(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("projects", "python_requirements")
