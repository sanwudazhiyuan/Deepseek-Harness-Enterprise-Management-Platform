from __future__ import annotations

import base64
import binascii
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from dotenv import dotenv_values
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class PlatformConfig(BaseSettings):
    """Process configuration. Startup-only values come from env, never the admin UI."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,
        frozen=True,
    )

    environment: Literal["development", "test", "staging", "production"] = Field(
        default="development", validation_alias="DSHP_ENVIRONMENT"
    )
    database_url: str = Field(
        default="postgresql+asyncpg://dshp:dshp@localhost:5432/dshp",
        validation_alias="DSHP_DATABASE_URL",
    )
    redis_url: str = Field(default="redis://localhost:6379/0", validation_alias="DSHP_REDIS_URL")
    public_authority: str = Field(validation_alias="DSHP_PUBLIC_AUTHORITY")
    data_root: Path = Field(default=Path("/data/dsh"), validation_alias="DSHP_DATA_ROOT")
    traefik_dynamic_dir: Path = Field(
        default=Path("/data/traefik/dynamic"),
        validation_alias="DSHP_TRAEFIK_DYNAMIC_DIR",
    )
    row_map_path: Path = Field(
        default=Path("/opt/dsh-platform/row-map.json"),
        validation_alias="DSHP_ROW_MAP_PATH",
    )
    #: Host directory of ``.whl`` files, mounted read-only into instances at
    #: ``/data/wheelhouse`` and the target of wheelhouse sync and uploads. It
    #: need not exist yet on a fresh host, so it is not checked at load time.
    wheelhouse_dir: Path = Field(
        default=Path("/data/wheelhouse"), validation_alias="DSHP_WHEELHOUSE_DIR"
    )
    #: Package index used when resolving requirements. An empty value selects
    #: offline mode: already-pinned requirements only, no network fetch.
    pip_index_url: str = Field(
        default="https://pypi.tuna.tsinghua.edu.cn/simple",
        validation_alias="DSHP_PIP_INDEX_URL",
    )
    #: Default registry for plugin and skill package installs.
    npm_registry: str = Field(
        default="https://registry.npmmirror.com", validation_alias="DSHP_NPM_REGISTRY"
    )
    #: How long the platform waits for dsh's launch line after container
    #: start. The entrypoint may install per-project wheels before dsh boots,
    #: so this can be much larger than the old fixed 60s. It must stay below
    #: ``instance_stuck_seconds`` (enforced below) or the supervisor would
    #: kill a container that is still legitimately installing.
    launch_readiness_timeout_seconds: float = Field(
        default=300.0, gt=0, validation_alias="DSHP_LAUNCH_READINESS_TIMEOUT_SECONDS"
    )
    #: How long an instance may sit in provisioning/starting before the
    #: supervisor marks it errored. Must exceed the readiness timeout by at
    #: least 60s (enforced below) so a slow wheel install is never reaped
    #: mid-flight.
    instance_stuck_seconds: int = Field(
        default=600, gt=0, validation_alias="DSHP_INSTANCE_STUCK_SECONDS"
    )
    dsh_image: str = Field(
        default="dsh-runtime:0.2.3-alpha.2-m6.1", validation_alias="DSHP_DSH_IMAGE"
    )
    network_name: str = Field(default="dsh-net", validation_alias="DSHP_NETWORK_NAME")
    master_key: str = Field(validation_alias="PLATFORM_MASTER_KEY")
    #: Only enable behind a proxy that overwrites or appends X-Forwarded-For.
    #: When false, the client address comes from the transport, so a caller
    #: cannot choose its own IP for rate limiting or audit rows.
    trust_forwarded_headers: bool = Field(
        default=False, validation_alias="DSHP_TRUST_FORWARDED_HEADERS"
    )
    service_token: str = Field(default="", validation_alias="PLATFORM_SERVICE_TOKEN")
    admin_username: str = Field(default="admin", validation_alias="DSHP_ADMIN_USERNAME")
    admin_password: str = Field(default="", validation_alias="DSHP_ADMIN_PASSWORD")
    #: The bootstrap admin must rotate the password on first use. Only test
    #: fixtures turn this off; a deployment should leave the default.
    admin_force_password_change: bool = Field(
        default=True, validation_alias="DSHP_ADMIN_FORCE_PASSWORD_CHANGE"
    )
    platform_yaml: Path = Field(
        default=Path("platform.yaml"), validation_alias="DSHP_PLATFORM_YAML"
    )
    #: Interface addresses for the two isolated listeners. Production must
    #: bind concrete interfaces so the internal control port is never
    #: exposed on every network the host happens to have.
    public_bind: str = Field(default="127.0.0.1", validation_alias="DSHP_PUBLIC_BIND")
    internal_bind: str = Field(default="127.0.0.1", validation_alias="DSHP_INTERNAL_BIND")
    #: The model gateway is a separate process with its own public and internal
    #: listeners; its bind address follows the same production rule.
    gateway_bind: str = Field(default="127.0.0.1", validation_alias="DSHP_GATEWAY_BIND")
    gateway_public_port: int = Field(default=8000, validation_alias="DSHP_GATEWAY_PUBLIC_PORT")
    #: Base URL of the gateway's internal lease listener, used by the
    #: platform API for queue state and admin lease expiry (spec §9.7).
    gateway_internal_url: str = Field(
        default="http://llm-gateway:8002",
        validation_alias="DSHP_GATEWAY_INTERNAL_URL",
    )
    gateway_internal_port: int = Field(default=8002, validation_alias="DSHP_GATEWAY_INTERNAL_PORT")
    upstream_connect_timeout_seconds: float = 10.0
    upstream_read_timeout_seconds: float = 300.0
    upstream_total_timeout_seconds: float = 1800.0
    queue_keepalive_seconds: float = 10.0
    #: Startup defaults for the in-process scheduler. The runtime value for
    #: ``scheduler.total_slots`` is the settings row (spec §9.1, §14.2); this
    #: value seeds the scheduler before the lifespan reads that row.
    scheduler_total_slots: int = Field(
        default=20, ge=1, le=1024, validation_alias="DSHP_SCHEDULER_TOTAL_SLOTS"
    )
    scheduler_default_cap: int = Field(
        default=3, ge=1, le=64, validation_alias="DSHP_SCHEDULER_DEFAULT_CAP"
    )

    @field_validator("public_authority")
    @classmethod
    def normalize_authority(cls, value: str) -> str:
        if any(character.isspace() for character in value):
            raise ValueError("DSHP_PUBLIC_AUTHORITY must not contain whitespace")
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("DSHP_PUBLIC_AUTHORITY must be an absolute http(s) URL")
        if parts.username is not None or parts.password is not None:
            raise ValueError("DSHP_PUBLIC_AUTHORITY must not contain userinfo")
        try:
            _ = parts.port
        except ValueError as exc:
            raise ValueError("DSHP_PUBLIC_AUTHORITY must contain a valid port") from exc
        if parts.path not in {"", "/"} or parts.query or parts.fragment:
            raise ValueError("DSHP_PUBLIC_AUTHORITY must not contain a path, query, or fragment")
        return f"{parts.scheme}://{parts.netloc.lower()}"

    @field_validator("master_key")
    @classmethod
    def validate_master_key(cls, value: str) -> str:
        value = value.strip()
        try:
            raw = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("PLATFORM_MASTER_KEY must be base64") from exc
        if len(raw) != 32:
            raise ValueError("PLATFORM_MASTER_KEY must decode to 32 bytes")
        return value

    @model_validator(mode="after")
    def validate_service_token(self) -> PlatformConfig:
        if self.environment != "development" and len(self.service_token) < 32:
            raise ValueError("PLATFORM_SERVICE_TOKEN must be at least 32 characters")
        if self.environment != "development":
            for name, value in (
                ("DSHP_PUBLIC_BIND", self.public_bind),
                ("DSHP_INTERNAL_BIND", self.internal_bind),
                ("DSHP_GATEWAY_BIND", self.gateway_bind),
            ):
                if value in {"0.0.0.0", "::", ""}:
                    raise ValueError(f"{name} must be a concrete interface address")
        return self

    @model_validator(mode="after")
    def validate_launch_timeouts(self) -> PlatformConfig:
        # The supervisor reaps stuck provisioning/starting instances; if its
        # deadline were not above the readiness deadline, a slow offline wheel
        # install would be killed before the platform stopped waiting for it.
        # Require a 60s safety margin on top: the supervisor's anchor is the
        # ``starting`` commit, which happens BEFORE readiness polling begins
        # (container create + start + commit), so equal deadlines would still
        # reap a legitimately installing instance. Fail fast on misconfig.
        if self.instance_stuck_seconds < self.launch_readiness_timeout_seconds + 60:
            raise ValueError(
                "DSHP_INSTANCE_STUCK_SECONDS must be at least "
                "DSHP_LAUNCH_READINESS_TIMEOUT_SECONDS + 60"
            )
        return self

    @property
    def master_key_bytes(self) -> bytes:
        return base64.b64decode(self.master_key)

    @property
    def authority_host(self) -> str:
        return urlsplit(self.public_authority).netloc


def load_platform_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping")
    return data


#: ``config:`` entries in platform.yaml that override these fields, mapped to
#: their environment aliases. Only the catalog settings are yaml-overridable;
#: secrets and infrastructure addresses stay environment-only on purpose.
_YAML_OVERRIDABLE_CONFIG: dict[str, str] = {
    "wheelhouse_dir": "DSHP_WHEELHOUSE_DIR",
    "pip_index_url": "DSHP_PIP_INDEX_URL",
    "npm_registry": "DSHP_NPM_REGISTRY",
}


def _yaml_config_overrides() -> dict[str, Any]:
    """Return the yaml-overridable ``config:`` values that env leaves unset.

    Precedence is env > platform.yaml > default. "Env" means the process
    environment plus the ``.env`` file pydantic-settings reads (process values
    win). pydantic-settings loads ``.env`` through python-dotenv without
    populating ``os.environ``, so both sources are consulted here. Explicit
    init kwargs beat both sources in pydantic-settings, so a yaml value is
    passed only when its ``DSHP_*`` alias is absent from that combined view;
    ``DSHP_PLATFORM_YAML`` is resolved from the same view. Unknown keys and a
    missing or non-mapping ``config:`` section are ignored, and a missing
    ``.env`` is tolerated.
    """
    env: dict[str, str] = {
        key: value for key, value in dotenv_values(".env").items() if value is not None
    }
    env.update(os.environ)
    path = Path(env.get("DSHP_PLATFORM_YAML") or "platform.yaml")
    section = load_platform_yaml(path).get("config")
    if not isinstance(section, dict):
        return {}
    return {
        field: section[field]
        for field, alias in _YAML_OVERRIDABLE_CONFIG.items()
        if field in section and alias not in env
    }


@lru_cache(maxsize=1)
def get_config() -> PlatformConfig:
    return PlatformConfig(**_yaml_config_overrides())
