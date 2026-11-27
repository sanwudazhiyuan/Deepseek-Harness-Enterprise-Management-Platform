import base64
from pathlib import Path

import pytest
from pydantic import ValidationError

from platform_core.config import PlatformConfig, get_config, load_platform_yaml

VALID_MASTER_KEY = base64.b64encode(b"\x01" * 32).decode("ascii")

CATALOG_ALIASES = ("DSHP_WHEELHOUSE_DIR", "DSHP_PIP_INDEX_URL", "DSHP_NPM_REGISTRY")


@pytest.fixture(autouse=True)
def hermetic_environment(monkeypatch):
    monkeypatch.setenv("DSHP_ENVIRONMENT", "development")
    monkeypatch.setenv("DSHP_PUBLIC_AUTHORITY", "https://dsh.example.com")
    monkeypatch.setenv("PLATFORM_MASTER_KEY", VALID_MASTER_KEY)
    monkeypatch.setenv("PLATFORM_SERVICE_TOKEN", "")
    for alias in (
        *CATALOG_ALIASES,
        "DSHP_PLATFORM_YAML",
        "DSHP_DATABASE_URL",
        "DSHP_LAUNCH_READINESS_TIMEOUT_SECONDS",
        "DSHP_INSTANCE_STUCK_SECONDS",
    ):
        monkeypatch.delenv(alias, raising=False)


@pytest.fixture(autouse=True)
def _clear_get_config_cache(monkeypatch, tmp_path):
    # Run from an empty directory so get_config() cannot read a developer's
    # repo-root .env or platform.yaml; tests that need a file point
    # DSHP_PLATFORM_YAML at tmp_path explicitly.
    monkeypatch.chdir(tmp_path)
    get_config.cache_clear()
    yield
    get_config.cache_clear()


def write_platform_yaml(monkeypatch, tmp_path, body):
    path = tmp_path / "platform.yaml"
    path.write_text(body, encoding="utf-8")
    monkeypatch.setenv("DSHP_PLATFORM_YAML", str(path))
    return path


def write_dotenv(tmp_path, body):
    path = tmp_path / ".env"
    path.write_text(body, encoding="utf-8")
    return path


def test_public_authority_is_normalized(monkeypatch):
    monkeypatch.setenv("DSHP_PUBLIC_AUTHORITY", "https://DSH.Example.com/")
    monkeypatch.setenv("PLATFORM_MASTER_KEY", "a" * 43 + "=")
    cfg = PlatformConfig(_env_file=None)
    assert cfg.public_authority == "https://dsh.example.com"


def test_missing_scheme_is_rejected(monkeypatch):
    monkeypatch.setenv("DSHP_PUBLIC_AUTHORITY", "dsh.example.com")
    monkeypatch.setenv("PLATFORM_MASTER_KEY", "a" * 43 + "=")
    with pytest.raises(ValidationError):
        PlatformConfig(_env_file=None)


def test_master_key_must_decode_to_32_bytes(monkeypatch):
    monkeypatch.setenv("DSHP_PUBLIC_AUTHORITY", "https://dsh.example.com")
    monkeypatch.setenv("PLATFORM_MASTER_KEY", "short")
    with pytest.raises(ValidationError):
        PlatformConfig(_env_file=None)


def test_yaml_seeds_are_loaded(tmp_path):
    p = tmp_path / "platform.yaml"
    p.write_text("settings:\n  scheduler.total_slots: 12\n", encoding="utf-8")
    assert load_platform_yaml(p)["settings"]["scheduler.total_slots"] == 12


def test_service_token_required_outside_development(monkeypatch):
    monkeypatch.setenv("DSHP_ENVIRONMENT", "production")
    monkeypatch.setenv("PLATFORM_SERVICE_TOKEN", "short")
    with pytest.raises(ValidationError):
        PlatformConfig(_env_file=None)


def test_service_token_accepts_32_chars(monkeypatch):
    token = "t" * 32
    monkeypatch.setenv("DSHP_ENVIRONMENT", "production")
    monkeypatch.setenv("PLATFORM_SERVICE_TOKEN", token)
    cfg = PlatformConfig(_env_file=None)
    assert cfg.service_token == token


def test_development_allows_empty_service_token():
    cfg = PlatformConfig(_env_file=None)
    assert cfg.service_token == ""


def test_unknown_environment_is_rejected(monkeypatch):
    monkeypatch.setenv("DSHP_ENVIRONMENT", "qa")
    with pytest.raises(ValidationError):
        PlatformConfig(_env_file=None)


def test_error_message_does_not_leak_master_key(monkeypatch):
    raw_key = "NOT-A-VALID-BASE64-KEY!!"
    monkeypatch.setenv("PLATFORM_MASTER_KEY", raw_key)
    with pytest.raises(ValidationError) as excinfo:
        PlatformConfig(_env_file=None)
    assert raw_key not in str(excinfo.value)


def test_forwarded_headers_are_not_trusted_by_default():
    import base64

    from platform_core.config import PlatformConfig

    config = PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=base64.b64encode(b"k" * 32).decode(),
    )
    assert config.trust_forwarded_headers is False


def test_catalog_defaults():
    cfg = PlatformConfig(_env_file=None)
    assert cfg.wheelhouse_dir == Path("/data/wheelhouse")
    assert cfg.pip_index_url == "https://pypi.tuna.tsinghua.edu.cn/simple"
    assert cfg.npm_registry == "https://registry.npmmirror.com"


def test_launch_timeout_defaults_pair_readiness_below_stuck():
    cfg = PlatformConfig(_env_file=None)
    assert cfg.launch_readiness_timeout_seconds == 300.0
    assert cfg.instance_stuck_seconds == 600
    assert cfg.instance_stuck_seconds >= cfg.launch_readiness_timeout_seconds + 60


@pytest.mark.parametrize(
    ("alias", "value", "attribute", "expected"),
    [
        (
            "DSHP_LAUNCH_READINESS_TIMEOUT_SECONDS",
            "120.5",
            "launch_readiness_timeout_seconds",
            120.5,
        ),
        ("DSHP_INSTANCE_STUCK_SECONDS", "900", "instance_stuck_seconds", 900),
    ],
)
def test_launch_timeout_env_overrides(monkeypatch, alias, value, attribute, expected):
    monkeypatch.setenv(alias, value)
    cfg = PlatformConfig(_env_file=None)
    assert getattr(cfg, attribute) == expected


@pytest.mark.parametrize(
    ("readiness", "stuck"),
    [
        ("300", "300"),  # equal
        ("600", "300"),  # inverted
        ("300", "359"),  # gap below the 60s safety margin
        ("0", "600"),  # non-positive readiness
        ("300", "-1"),  # non-positive stuck
    ],
)
def test_stuck_deadline_must_exceed_readiness_deadline(monkeypatch, readiness, stuck):
    # The supervisor must outlast the readiness wait by at least 60s: its
    # anchor is the starting commit, earlier than readiness polling begins,
    # so a smaller gap could still reap a slow wheel install mid-flight.
    monkeypatch.setenv("DSHP_LAUNCH_READINESS_TIMEOUT_SECONDS", readiness)
    monkeypatch.setenv("DSHP_INSTANCE_STUCK_SECONDS", stuck)
    with pytest.raises(ValidationError):
        PlatformConfig(_env_file=None)


def test_launch_timeouts_accept_a_consistent_custom_pair(monkeypatch):
    # Exactly readiness + 60 is the smallest accepted gap.
    monkeypatch.setenv("DSHP_LAUNCH_READINESS_TIMEOUT_SECONDS", "450")
    monkeypatch.setenv("DSHP_INSTANCE_STUCK_SECONDS", "510")
    cfg = PlatformConfig(_env_file=None)
    assert cfg.launch_readiness_timeout_seconds == 450.0
    assert cfg.instance_stuck_seconds == 510


@pytest.mark.parametrize(
    ("alias", "value", "attribute", "expected"),
    [
        ("DSHP_WHEELHOUSE_DIR", "/srv/wheels", "wheelhouse_dir", Path("/srv/wheels")),
        (
            "DSHP_PIP_INDEX_URL",
            "https://mirror.example/simple",
            "pip_index_url",
            "https://mirror.example/simple",
        ),
        ("DSHP_NPM_REGISTRY", "https://npm.example", "npm_registry", "https://npm.example"),
    ],
)
def test_catalog_env_overrides(monkeypatch, alias, value, attribute, expected):
    monkeypatch.setenv(alias, value)
    cfg = PlatformConfig(_env_file=None)
    assert getattr(cfg, attribute) == expected


def test_empty_pip_index_url_selects_offline_mode(monkeypatch):
    monkeypatch.setenv("DSHP_PIP_INDEX_URL", "")
    cfg = PlatformConfig(_env_file=None)
    assert cfg.pip_index_url == ""


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("wheelhouse_dir", "/yaml/wheels", Path("/yaml/wheels")),
        ("pip_index_url", "https://yaml.example/simple", "https://yaml.example/simple"),
        ("npm_registry", "https://yaml-npm.example", "https://yaml-npm.example"),
    ],
)
def test_yaml_config_overrides_defaults(monkeypatch, tmp_path, field, value, expected):
    write_platform_yaml(monkeypatch, tmp_path, f"config:\n  {field}: {value}\n")
    cfg = get_config()
    assert getattr(cfg, field) == expected


def test_yaml_empty_pip_index_url_selects_offline_mode(monkeypatch, tmp_path):
    write_platform_yaml(monkeypatch, tmp_path, 'config:\n  pip_index_url: ""\n')
    assert get_config().pip_index_url == ""


@pytest.mark.parametrize(
    ("field", "yaml_value", "env_alias", "env_value", "expected"),
    [
        (
            "wheelhouse_dir",
            "/yaml/wheels",
            "DSHP_WHEELHOUSE_DIR",
            "/env/wheels",
            Path("/env/wheels"),
        ),
        (
            "pip_index_url",
            "https://yaml.example/simple",
            "DSHP_PIP_INDEX_URL",
            "https://env.example/simple",
            "https://env.example/simple",
        ),
        (
            "npm_registry",
            "https://yaml-npm.example",
            "DSHP_NPM_REGISTRY",
            "https://env-npm.example",
            "https://env-npm.example",
        ),
    ],
)
def test_env_beats_yaml(monkeypatch, tmp_path, field, yaml_value, env_alias, env_value, expected):
    write_platform_yaml(monkeypatch, tmp_path, f"config:\n  {field}: {yaml_value}\n")
    monkeypatch.setenv(env_alias, env_value)
    assert getattr(get_config(), field) == expected


def test_empty_env_pip_index_url_beats_yaml(monkeypatch, tmp_path):
    # An empty env value is still a configured value: it must suppress the
    # yaml override and select offline mode.
    write_platform_yaml(
        monkeypatch, tmp_path, "config:\n  pip_index_url: https://yaml.example/simple\n"
    )
    monkeypatch.setenv("DSHP_PIP_INDEX_URL", "")
    assert get_config().pip_index_url == ""


def test_dotenv_value_beats_yaml(monkeypatch, tmp_path):
    write_platform_yaml(
        monkeypatch, tmp_path, "config:\n  pip_index_url: https://yaml.example/simple\n"
    )
    write_dotenv(tmp_path, "DSHP_PIP_INDEX_URL=https://dotenv.example/simple\n")
    assert get_config().pip_index_url == "https://dotenv.example/simple"


def test_dotenv_empty_pip_index_url_forces_offline(monkeypatch, tmp_path):
    write_platform_yaml(
        monkeypatch, tmp_path, "config:\n  pip_index_url: https://yaml.example/simple\n"
    )
    write_dotenv(tmp_path, "DSHP_PIP_INDEX_URL=\n")
    assert get_config().pip_index_url == ""


def test_dotenv_platform_yaml_is_honoured(monkeypatch, tmp_path):
    other = tmp_path / "other.yaml"
    other.write_text("config:\n  npm_registry: https://dotenv-yaml.example\n", encoding="utf-8")
    write_dotenv(tmp_path, f"DSHP_PLATFORM_YAML={other.as_posix()}\n")
    assert get_config().npm_registry == "https://dotenv-yaml.example"


def test_process_env_beats_dotenv(monkeypatch, tmp_path):
    write_platform_yaml(
        monkeypatch, tmp_path, "config:\n  npm_registry: https://yaml-npm.example\n"
    )
    write_dotenv(tmp_path, "DSHP_NPM_REGISTRY=https://dotenv-npm.example\n")
    monkeypatch.setenv("DSHP_NPM_REGISTRY", "https://env-npm.example")
    assert get_config().npm_registry == "https://env-npm.example"


@pytest.mark.parametrize("body", ["config: [1, 2]\n", "config: not-a-mapping\n"])
def test_non_mapping_yaml_config_section_is_ignored(monkeypatch, tmp_path, body):
    write_platform_yaml(monkeypatch, tmp_path, body)
    cfg = get_config()
    assert cfg.wheelhouse_dir == Path("/data/wheelhouse")
    assert cfg.npm_registry == "https://registry.npmmirror.com"


def test_wrong_typed_yaml_config_value_fails_fast(monkeypatch, tmp_path):
    write_platform_yaml(monkeypatch, tmp_path, "config:\n  wheelhouse_dir: 123\n")
    with pytest.raises(ValidationError):
        get_config()


def test_unknown_yaml_config_keys_are_ignored(monkeypatch, tmp_path):
    write_platform_yaml(
        monkeypatch,
        tmp_path,
        "config:\n"
        "  database_url: postgresql+asyncpg://evil/dshp\n"
        "  master_key: Zm9v\n"
        "  npm_registry: https://yaml-npm.example\n",
    )
    cfg = get_config()
    assert cfg.database_url == "postgresql+asyncpg://dshp:dshp@localhost:5432/dshp"
    assert cfg.master_key == VALID_MASTER_KEY
    assert cfg.npm_registry == "https://yaml-npm.example"


@pytest.mark.parametrize("body", [None, ""])
def test_missing_or_empty_platform_yaml_is_tolerated(monkeypatch, tmp_path, body):
    path = tmp_path / "platform.yaml"
    if body is not None:
        path.write_text(body, encoding="utf-8")
    monkeypatch.setenv("DSHP_PLATFORM_YAML", str(path))
    cfg = get_config()
    assert cfg.wheelhouse_dir == Path("/data/wheelhouse")
    assert cfg.npm_registry == "https://registry.npmmirror.com"
