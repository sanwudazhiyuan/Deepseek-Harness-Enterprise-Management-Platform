from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from platform_core.db import Base, JSONType, UTCDateTime
from platform_core.timeutil import utcnow

# npm counts the scope prefix against the 214-character package-name limit.
PACKAGE_NAME_MAX_LENGTH = 214


class Skill(Base):
    """An installable skill package and its Python dependency state.

    A skill may ship a ``requirements.txt``. ``requirements`` holds only the
    pinned result (``name==version`` or ``name[extra]==version``); raw range
    text is resolved by a background task and never stored there (it may appear
    transiently in ``deps_log``). A non-empty ``requirements`` is only committed
    once it passes strict validation. ``deps_state`` tracks that task: ``none``
    (no requirements file), ``pending`` (resolve/download in progress),
    ``ready`` (pins stored and wheels available; offline, pre-staged and
    verified), and ``error`` (failed). Enabling a skill (A5) is gated on
    ``deps_state in ('none', 'ready')``.
    """

    __tablename__ = "skills"
    __table_args__ = (
        CheckConstraint("source_type IN ('upload', 'git', 'builtin')", name="source_type_valid"),
        CheckConstraint("status IN ('active', 'disabled')", name="status_valid"),
        CheckConstraint(
            "deps_state IN ('none', 'pending', 'ready', 'error')", name="deps_state_valid"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[str] = mapped_column(String(64))
    source_type: Mapped[str] = mapped_column(String(16), default="upload")
    source_ref: Mapped[str] = mapped_column(Text, default="")
    storage_path: Mapped[str] = mapped_column(Text)
    checksum: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default="active")
    #: Pinned requirements only (``name==version``); raw ranges are never stored.
    requirements: Mapped[str] = mapped_column(Text, default="")
    #: Dependency resolution state; see the class docstring.
    deps_state: Mapped[str] = mapped_column(String(16), default="none")
    deps_stage: Mapped[str] = mapped_column(String(32), default="")
    deps_log: Mapped[str] = mapped_column(Text, default="")
    deps_attempts: Mapped[int] = mapped_column(Integer, default=0)
    deps_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Plugin(Base):
    """A dsh client plugin and its bundle acquisition state.

    ``source_type`` records where the bundle comes from: ``builtin``
    (image-resident, registered as a ``bundle_patch`` with no bundle to
    fetch), ``registry`` (an npm registry tarball), or ``upload`` (a local
    ``npm pack`` ``.tgz``). ``acquisition_state`` tracks the background
    fetch/extract/probe task for non-builtin sources (catalog spec §5.2–§5.3):
    ``pending`` (in progress), ``ready`` (bundle stored and probe passed),
    and ``error`` (failed; ``error_detail`` carries the reason). Enabling a
    plugin is gated on ``ready`` (or on a staged upgrade whose previous ready
    bundle is still serving); ``builtin`` rows are ``ready`` from registration
    and enable/disable as before. ``acquisition_stage``, ``acquisition_log``
    (bounded), ``acquisition_attempts`` and ``acquisition_started_at`` report
    progress and drive the startup sweep and watchdog (§5.6). ``checksum``
    hashes the extracted tree, not the gzip artifact, so re-fetching identical
    content does not flap ``config_hash``.

    Upgrade staging (§5.5): ``pending_version`` and ``staging_path`` hold a
    fetched-but-not-yet-promoted upgrade while the current ``version`` /
    ``storage_path`` bundle keeps serving; promotion swaps them in.

    The behaviour lives in :mod:`platform_api.services.plugin_probe` (probe,
    row discovery, upgrade promotion, startup sweep and watchdog) and
    :mod:`platform_api.services.plugin_packages` (fetch/store).

    ``registry_token_encrypted`` stores the optional private-registry token
    encrypted with :class:`platform_core.crypto.SecretBox` (AES-256-GCM, the
    same mechanism as ``ModelRoute.upstream_api_key_encrypted``). It must
    never appear in API views, audit details, logs, or overlays (§8).
    """

    __tablename__ = "plugins"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled')", name="status_valid"),
        CheckConstraint(
            "source_type IN ('registry', 'upload', 'builtin')", name="source_type_valid"
        ),
        CheckConstraint(
            "acquisition_state IN ('pending', 'ready', 'error')", name="acquisition_state_valid"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    package_name: Mapped[str] = mapped_column(
        String(PACKAGE_NAME_MAX_LENGTH), unique=True, index=True
    )
    display_name: Mapped[str] = mapped_column(String(128))
    version: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text, default="")
    bundle_patch: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    row_ids: Mapped[list[Any]] = mapped_column(JSONType, default=list)
    status: Mapped[str] = mapped_column(String(16), default="active")
    source_type: Mapped[str] = mapped_column(String(16), default="builtin")
    registry_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: SecretBox ciphertext; never in views, audit, logs, or overlays.
    registry_token_encrypted: Mapped[str] = mapped_column(Text, default="")
    storage_path: Mapped[str] = mapped_column(Text, default="")
    bundle_entry: Mapped[str] = mapped_column(Text, default="")
    #: Hash of the extracted tree, not the gzip artifact.
    checksum: Mapped[str] = mapped_column(String(64), default="")
    #: Acquisition state; see the class docstring.
    acquisition_state: Mapped[str] = mapped_column(String(16), default="pending")
    acquisition_stage: Mapped[str] = mapped_column(String(32), default="")
    acquisition_log: Mapped[str] = mapped_column(Text, default="")
    error_detail: Mapped[str] = mapped_column(Text, default="")
    acquisition_attempts: Mapped[int] = mapped_column(Integer, default=0)
    acquisition_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    #: Upgrade staging (§5.5); the current version keeps serving until promoted.
    pending_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    staging_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ModelRoute(Base):
    __tablename__ = "model_routes"
    __table_args__ = (
        CheckConstraint("protocol IN ('anthropic-messages', 'openai-chat')", name="protocol_valid"),
        CheckConstraint("context_window > 0", name="context_window_positive"),
        CheckConstraint("max_output_tokens > 0", name="max_output_tokens_positive"),
        CheckConstraint(
            "max_concurrency IS NULL OR max_concurrency >= 1", name="max_concurrency_positive"
        ),
        CheckConstraint("status IN ('active', 'disabled')", name="status_valid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(128))
    protocol: Mapped[str] = mapped_column(String(32))
    upstream_base_url: Mapped[str] = mapped_column(Text)
    upstream_api_key_encrypted: Mapped[str] = mapped_column(Text, default="")
    upstream_model_id: Mapped[str] = mapped_column(String(200))
    context_window: Mapped[int] = mapped_column(Integer)
    max_output_tokens: Mapped[int] = mapped_column(Integer)
    max_concurrency: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
