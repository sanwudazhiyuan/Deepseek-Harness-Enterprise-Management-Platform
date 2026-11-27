"""Per-request metering and monthly project quota accounting.

``UsageRecord`` is append-only usage telemetry: one row per gateway request.
``request_id`` arrives in the caller-controlled ``x-platform-request-id``
header, so the gateway MUST generate or overwrite it server-side before
forwarding and MUST reject a duplicate id for the same instance. The column
stays globally unique because the design spec requires it.

Recording a usage row and incrementing the matching
``ProjectQuotaPeriod.token_used`` MUST happen in one transaction. Token
counters MUST be advanced with an atomic
``UPDATE ... SET token_used = token_used + n`` rather than an ORM
read-modify-write, so concurrent requests cannot lose quota charges.

Token counters and the derived quota charge must never be negative, so the
database enforces the floor even if application code regresses.
``usage_complete = False`` means the upstream stream ended before final usage
was known; reconciliation excludes those rows.

Every usage foreign key is indexed because this is an aggregation table:
per-instance, per-user, per-project, per-group, and per-route rollups scan
those columns directly.

Header-derived strings (``request_id`` and ``session_id``) are inserted as
received. PostgreSQL enforces the declared lengths but SQLite does not, so
oversize values would fail only in production. The gateway edge must
length-validate the headers before insert, as in ``runtime.py``.

``ProjectQuotaPeriod`` rolls usage up per project and calendar month. The
(project_id, period_start) primary key makes the rollup idempotent: workers can
upsert a period without creating duplicates.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Integer,
    String,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.db import Base, UTCDateTime
from platform_core.timeutil import utcnow


class UsageRecord(Base):
    __tablename__ = "usage_records"
    __table_args__ = (
        CheckConstraint(
            "status IN ('ok', 'error', 'quota_rejected', 'queue_timeout', 'client_disconnected')",
            name="status_valid",
        ),
        CheckConstraint("input_tokens >= 0", name="input_tokens_non_negative"),
        CheckConstraint("output_tokens >= 0", name="output_tokens_non_negative"),
        CheckConstraint("cache_read_tokens >= 0", name="cache_read_tokens_non_negative"),
        CheckConstraint("cache_write_tokens >= 0", name="cache_write_tokens_non_negative"),
        CheckConstraint("quota_tokens >= 0", name="quota_tokens_non_negative"),
        CheckConstraint(
            "first_token_ms IS NULL OR first_token_ms >= 0",
            name="first_token_ms_non_negative",
        ),
        CheckConstraint(
            "latency_ms IS NULL OR latency_ms >= 0",
            name="latency_ms_non_negative",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    request_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("instances.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("groups.id"), index=True)
    session_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    model_route_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("model_routes.id"), index=True)
    model_id: Mapped[str] = mapped_column(String(200))
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    quota_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    usage_complete: Mapped[bool] = mapped_column(Boolean, default=True)
    http_status: Mapped[int] = mapped_column(Integer, default=200)
    status: Mapped[str] = mapped_column(String(24), default="ok")
    first_token_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)


class ProjectQuotaPeriod(Base):
    __tablename__ = "project_quota_periods"
    __table_args__ = (
        CheckConstraint(
            "token_limit IS NULL OR token_limit >= 0",
            name="token_limit_non_negative",
        ),
        CheckConstraint("token_used >= 0", name="token_used_non_negative"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    period_start: Mapped[date] = mapped_column(Date, primary_key=True)
    token_limit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    token_used: Mapped[int] = mapped_column(BigInteger, default=0)
    warned_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
