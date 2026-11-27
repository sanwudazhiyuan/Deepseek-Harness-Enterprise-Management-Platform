"""Make audit_events append-only in the database.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-11 14:00:00.000000

Application code only ever inserts audit rows, so a bug, a compromised request
handler, or an operator with a SQL console could still rewrite history. This
revision puts the invariant in the schema itself:

* A row-level trigger rejects ``UPDATE`` and ``DELETE`` with SQLSTATE 42501.
* A statement-level trigger rejects ``TRUNCATE``, which row triggers do not see.
* When ``DSHP_AUDIT_APP_ROLE`` names a non-owning runtime role, that role loses
  ``UPDATE``, ``DELETE``, and ``TRUNCATE`` as well. PostgreSQL owner privileges
  are implicit and cannot be revoked, so the grant-level half of the guarantee
  only applies to a deployment that runs migrations as an owner and serves
  requests as a separate role.

Neither layer is a defence against a superuser: the owner can drop the triggers.
The trigger exists so no ordinary code path can silently mutate the trail.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: A role name is spliced into DDL, so it must be a plain identifier.
_ROLE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
_APP_ROLE_ENV = "DSHP_AUDIT_APP_ROLE"


def _app_role() -> str | None:
    role = os.environ.get(_APP_ROLE_ENV, "").strip()
    if not role:
        return None
    if _ROLE_RE.fullmatch(role) is None:
        raise RuntimeError(f"{_APP_ROLE_ENV} must be a plain PostgreSQL identifier")
    return role


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        sa.text(
            """
            CREATE FUNCTION audit_events_append_only_guard() RETURNS trigger
            LANGUAGE plpgsql AS $guard$
            BEGIN
                RAISE EXCEPTION 'audit_events is append-only (% rejected)', TG_OP
                    USING ERRCODE = 'insufficient_privilege';
            END;
            $guard$
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE TRIGGER audit_events_reject_update_delete "
            "BEFORE UPDATE OR DELETE ON audit_events "
            "FOR EACH ROW EXECUTE FUNCTION audit_events_append_only_guard()"
        )
    )
    op.execute(
        sa.text(
            "CREATE TRIGGER audit_events_reject_truncate "
            "BEFORE TRUNCATE ON audit_events "
            "FOR EACH STATEMENT EXECUTE FUNCTION audit_events_append_only_guard()"
        )
    )
    role = _app_role()
    if role is not None:
        op.execute(sa.text(f'REVOKE UPDATE, DELETE, TRUNCATE ON audit_events FROM "{role}"'))


def downgrade() -> None:
    """Downgrade schema.

    Removed privileges are not restored: re-granting write access to an audit
    trail is a security decision, not a schema rollback.
    """
    op.execute(sa.text("DROP TRIGGER IF EXISTS audit_events_reject_truncate ON audit_events"))
    op.execute(sa.text("DROP TRIGGER IF EXISTS audit_events_reject_update_delete ON audit_events"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS audit_events_append_only_guard()"))
