from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, CheckConstraint, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.db import Base, JSONType, UTCDateTime
from platform_core.timeutil import utcnow


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'archived')", name="status_valid"),
        CheckConstraint(
            "token_quota_monthly IS NULL OR token_quota_monthly >= 0",
            name="token_quota_non_negative",
        ),
        CheckConstraint("queue_timeout_seconds > 0", name="queue_timeout_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="active")
    token_quota_monthly: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    quota_timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai")
    queue_timeout_seconds: Mapped[int] = mapped_column(Integer, default=600)
    workspace_template: Mapped[str | None] = mapped_column(Text, nullable=True)
    workspace_branch: Mapped[str | None] = mapped_column(String(200), nullable=True)
    approval_policy: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    tool_policy: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    redaction_patterns: Mapped[list[Any]] = mapped_column(JSONType, default=list)
    archive_system_prompts: Mapped[bool] = mapped_column(Boolean, default=False)
    python_requirements: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class ProjectGroup(Base):
    __tablename__ = "project_groups"
    __table_args__ = (CheckConstraint("weight BETWEEN 1 AND 10", name="weight_range"),)

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    weight: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ProjectSkill(Base):
    __tablename__ = "project_skills"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    pinned_version: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ProjectPlugin(Base):
    __tablename__ = "project_plugins"

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    plugin_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("plugins.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)


class ProjectModel(Base):
    __tablename__ = "project_models"
    __table_args__ = (CheckConstraint("display_order >= 0", name="display_order_non_negative"),)

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    model_route_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("model_routes.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    display_order: Mapped[int] = mapped_column(Integer, default=0)
