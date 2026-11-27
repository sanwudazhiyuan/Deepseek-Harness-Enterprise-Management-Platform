"""Bind-address validation: production listeners must bind concrete interfaces.

A wildcard bind would expose the internal control listener (and the public
API) on every interface, defeating the network isolation between the two
uvicorn processes launched by ``platform_api.serve``.
"""

import base64

import pytest
from pydantic import ValidationError

from platform_core.config import PlatformConfig


def _base(**overrides: str) -> PlatformConfig:
    values = {
        "public_authority": "https://dsh.example.com",
        "master_key": base64.b64encode(b"k" * 32).decode(),
        "environment": "production",
        "public_bind": "172.28.0.10",
        "internal_bind": "172.29.0.10",
        "service_token": "x" * 40,
    }
    values.update(overrides)
    return PlatformConfig(**values)


def test_production_rejects_wildcard_binds() -> None:
    with pytest.raises(ValidationError):
        _base(public_bind="0.0.0.0")
    with pytest.raises(ValidationError):
        _base(internal_bind="::")


def test_production_accepts_concrete_binds() -> None:
    config = _base()
    assert config.public_bind == "172.28.0.10"
    assert config.internal_bind == "172.29.0.10"


def test_production_rejects_empty_binds() -> None:
    with pytest.raises(ValidationError):
        _base(public_bind="")
    with pytest.raises(ValidationError):
        _base(internal_bind="")


def test_development_allows_wildcard_binds() -> None:
    config = _base(
        environment="development",
        public_bind="0.0.0.0",
        internal_bind="::",
        gateway_bind="0.0.0.0",
    )
    assert config.public_bind == "0.0.0.0"
    assert config.internal_bind == "::"
    assert config.gateway_bind == "0.0.0.0"


@pytest.mark.parametrize("environment", ["production", "test", "staging"])
@pytest.mark.parametrize("field", ["public_bind", "internal_bind", "gateway_bind"])
@pytest.mark.parametrize("value", ["0.0.0.0", "::", ""])
def test_non_development_environments_reject_wildcard_binds(
    environment: str, field: str, value: str
) -> None:
    # test and staging share the != "development" branch with production.
    with pytest.raises(ValidationError):
        _base(environment=environment, **{field: value})
