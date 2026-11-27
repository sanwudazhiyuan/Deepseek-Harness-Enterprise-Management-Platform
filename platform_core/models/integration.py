"""External-integration rows: project service accounts and project API keys.

The machine entry (spec §7.1, extension 2026-11-13) reuses the ordinary
instance model instead of introducing a second runtime concept: each project
gets one synthetic ``users`` row — a *service account* — so entitlement
resolution, quota, and the concurrency cap apply to M2M traffic exactly as
they do to a human. These tables bind that account to its project and store
the hashed project API keys that authenticate external callers.

A project may hold several active keys (several external systems); every key
resolves to the same service account and therefore the same instance. Only the
SHA-256 digest of a key is stored: the plaintext is returned once, at creation.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.db import Base, UTCDateTime
from platform_core.timeutil import utcnow


class ProjectServiceUser(Base):
    """Bind a project to its synthetic service account.

    ``project_id`` is the primary key, so a project can never accumulate a
    second service account; ``user_id`` is unique so one account cannot serve
    two projects. Lookups must go through this table, never by username: a
    derived username could otherwise collide with a real human account.
    """

    __tablename__ = "project_service_users"

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ProjectApiKey(Base):
    """A project-scoped Bearer credential for the external (M2M) entry."""

    __tablename__ = "project_api_keys"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'revoked')", name="status_valid"),
        # Every listing and ForwardAuth lookup filters by project and status.
        Index("ix_project_api_keys_project_status", "project_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    service_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    label: Mapped[str] = mapped_column(String(128), default="")
    #: A short, human-recognizable prefix of the plaintext key. It is the
    #: lookup key for authentication, so it must be unique and indexed.
    key_prefix: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    key_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
