"""Allow anonymising a deleted user's audit events, and nothing else.

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-26 13:00:00.000000

Deleting a user now removes everything it owns, but the audit trail must
survive (user decision 2026-11-26). ``audit_events.actor_id`` is a NOT NULL
foreign key to ``users``, so the row has to be released before the user can go;
the append-only trigger rejected every UPDATE, including that one.

The guard is narrowed, not removed: an UPDATE is accepted only when the ONLY
change is ``actor_id`` going to NULL and the delete-side still raises. Content,
timestamps and every other column stay immutable, so the trail keeps its
integrity while a deleted account can be anonymised.
"""

from __future__ import annotations

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | None = None
depends_on: str | None = None


_NARROWED = """
CREATE OR REPLACE FUNCTION public.audit_events_append_only_guard()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
    BEGIN
        IF TG_OP = 'UPDATE'
           AND OLD.actor_id IS NOT NULL
           AND NEW.actor_id IS NULL
           AND (to_jsonb(NEW) - 'actor_id') = (to_jsonb(OLD) - 'actor_id')
        THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'audit_events is append-only (% rejected)', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END;
    $function$;
"""

_ORIGINAL = """
CREATE OR REPLACE FUNCTION public.audit_events_append_only_guard()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
    BEGIN
        RAISE EXCEPTION 'audit_events is append-only (% rejected)', TG_OP
            USING ERRCODE = 'insufficient_privilege';
    END;
    $function$;
"""


def upgrade() -> None:
    op.execute(_NARROWED)


def downgrade() -> None:
    op.execute(_ORIGINAL)