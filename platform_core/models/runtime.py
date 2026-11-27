"""Runtime rows: instances, their credentials, virtual keys, and leases.

Header-derived columns (``Lease.session_id`` and ``Lease.request_id``) are
inserted as received. PostgreSQL enforces the declared string lengths but
SQLite does not, so oversize values would fail only in production. The
gateway edge must length-validate those headers before insert; this module
neither widens nor validates them.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.db import Base, JSONType, UTCDateTime
from platform_core.timeutil import utcnow


class Instance(Base):
    """A harness container owned by one user within one project.

    ``public_id`` is assigned by the service layer from
    :func:`platform_core.ids.uuid7`; it deliberately has no column default so
    the generator stays replaceable and the model cannot silently fall back to
    an orderless UUIDv4. Foreign keys intentionally have no ``ondelete``:
    deleting a parent row must fail rather than cascade away live runtime
    state.
    """

    __tablename__ = "instances"
    __table_args__ = (
        # The uq convention is column-based, so an explicit full name is the
        # only way to render uq_instances_owner; a bare token would be used
        # verbatim instead of being prefixed with the table name.
        UniqueConstraint("user_id", "project_id", name="uq_instances_owner"),
        CheckConstraint(
            "state IN ('provisioning', 'starting', 'running', 'stale', 'stopping', "
            "'stopped', 'error')",
            name="state_valid",
        ),
        Index(
            "ix_instances_state_updated",
            "state",
            "updated_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    public_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("groups.id"), index=True)
    container_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    container_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(16), default="provisioning")
    config_hash: Mapped[str] = mapped_column(String(64), default="")
    image_version: Mapped[str] = mapped_column(String(64), default="")
    launch_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    upstream_cookie_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_active_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class InstanceApiKey(Base):
    __tablename__ = "instance_api_keys"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'revoked')", name="status_valid"),
        # One bearer per instance: concurrent issuance must fail at the
        # database rather than leave two working tokens behind.
        Index(
            "uq_instance_api_keys_active_instance",
            "instance_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("instances.id"), index=True)
    key_prefix: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    bearer_hash: Mapped[str] = mapped_column(String(64))
    hmac_secret_encrypted: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class VirtualKey(Base):
    __tablename__ = "virtual_keys"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'revoked')", name="status_valid"),
        Index(
            "uq_virtual_keys_active_instance",
            "instance_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("instances.id"), index=True)
    key_prefix: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    key_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class Lease(Base):
    __tablename__ = "leases"
    __table_args__ = (
        CheckConstraint(
            "state IN ('queued', 'running', 'released', 'expired', 'timed_out')",
            name="state_valid",
        ),
        Index(
            "uq_leases_active_session",
            "user_id",
            "project_id",
            "session_id",
            unique=True,
            postgresql_where=text("state IN ('queued', 'running')"),
            sqlite_where=text("state IN ('queued', 'running')"),
        ),
        Index("ix_leases_state_expires", "state", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("groups.id"), index=True)
    session_id: Mapped[str] = mapped_column(String(128), index=True)
    instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("instances.id"), index=True)
    state: Mapped[str] = mapped_column(String(16), default="queued")
    enqueued_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    model_route_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("model_routes.id"), nullable=True, index=True
    )
    request_id: Mapped[str] = mapped_column(
        String(64), index=True, default=lambda: uuid.uuid4().hex
    )


class InstanceEvent(Base):
    __tablename__ = "instance_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("instances.id"), index=True)
    event_type: Mapped[str] = mapped_column(String(64))
    detail: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
