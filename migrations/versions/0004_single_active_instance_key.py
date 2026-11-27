"""Allow at most one active bearer key per instance.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-12 09:00:00.000000

Issuing credentials revokes the previous keys first, but two concurrent
issuances could each see no active key and both insert one, leaving two
working bearers for the same instance. The partial unique index makes the
database the arbiter, matching the index ``virtual_keys`` already had.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # A database seeded before the index existed could already hold duplicates;
    # keep the newest active key per instance and revoke the rest so the index
    # can be created. ROW_NUMBER() and CURRENT_TIMESTAMP are used instead of
    # PostgreSQL's DISTINCT ON / now() so the dedup is correct on both
    # PostgreSQL and SQLite rather than relying on a PostgreSQL-only construct.
    op.execute(
        sa.text(
            """
            UPDATE instance_api_keys
            SET status = 'revoked', revoked_at = CURRENT_TIMESTAMP
            WHERE status = 'active'
              AND id IN (
                  SELECT id FROM (
                      SELECT id,
                             ROW_NUMBER() OVER (
                                 PARTITION BY instance_id
                                 ORDER BY created_at DESC, id DESC
                             ) AS rn
                      FROM instance_api_keys
                      WHERE status = 'active'
                  ) ranked
                  WHERE rn > 1
              )
            """
        )
    )
    op.create_index(
        "uq_instance_api_keys_active_instance",
        "instance_api_keys",
        ["instance_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
        sqlite_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    op.drop_index("uq_instance_api_keys_active_instance", table_name="instance_api_keys")
