"""Add the project machine-entry tables.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-20 22:10:00.000000

``project_service_users`` binds each project to one synthetic ``users`` row, and
``project_api_keys`` stores the hashed Bearer credentials of external callers
(spec §7.1, External integration). Both parent foreign keys are ``RESTRICT`` by
default, matching the rest of the runtime schema: deleting a project or a user
that still owns integration state must fail instead of cascading history away.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "project_service_users",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_project_service_users_project_id_projects"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_project_service_users_user_id_users"),
        ),
        sa.PrimaryKeyConstraint("project_id", name=op.f("pk_project_service_users")),
    )
    op.create_index(
        op.f("ix_project_service_users_user_id"),
        "project_service_users",
        ["user_id"],
        unique=True,
    )
    op.create_table(
        "project_api_keys",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("service_user_id", sa.Uuid(), nullable=False),
        sa.Column("label", sa.String(length=128), nullable=False),
        sa.Column("key_prefix", sa.String(length=32), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')",
            name=op.f("ck_project_api_keys_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_project_api_keys_project_id_projects"),
        ),
        sa.ForeignKeyConstraint(
            ["service_user_id"],
            ["users.id"],
            name=op.f("fk_project_api_keys_service_user_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_project_api_keys_created_by_users"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project_api_keys")),
    )
    op.create_index(
        op.f("ix_project_api_keys_project_id"),
        "project_api_keys",
        ["project_id"],
        unique=False,
    )
    op.create_index(
        "ix_project_api_keys_project_status",
        "project_api_keys",
        ["project_id", "status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_project_api_keys_service_user_id"),
        "project_api_keys",
        ["service_user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_project_api_keys_key_prefix"),
        "project_api_keys",
        ["key_prefix"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_project_api_keys_key_prefix"), table_name="project_api_keys")
    op.drop_index(op.f("ix_project_api_keys_service_user_id"), table_name="project_api_keys")
    op.drop_index("ix_project_api_keys_project_status", table_name="project_api_keys")
    op.drop_index(op.f("ix_project_api_keys_project_id"), table_name="project_api_keys")
    op.drop_table("project_api_keys")
    op.drop_index(
        op.f("ix_project_service_users_user_id"),
        table_name="project_service_users",
    )
    op.drop_table("project_service_users")
