"""Live lease round trip against a running gateway (opt-in).

The in-process coverage lives in ``tests/unit/test_internal_app.py``. This
module only proves that the same routes answer over a real socket with a real
instance bearer, which is what the plugin will do. It needs a provisioned
instance, so it skips unless ``GATEWAY_TEST_ENV`` points at the JSON file the
gateway smoke script writes::

    {"base_url": "http://172.29.0.20:8002",
     "instance_token": "dshp_...", "instance_secret": "...", "instance_id": "..."}

``tests/integration`` as a whole is marked ``integration`` and needs the
Compose database; this module is additionally gated on that file because a
fresh stack has no instance before the smoke script runs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.integration

_ENV_PATH = Path(os.environ.get("GATEWAY_TEST_ENV", "/tmp/dshp-gateway-test.json"))


def _config() -> dict[str, str]:
    if not _ENV_PATH.is_file():
        pytest.skip(f"no live gateway config at {_ENV_PATH}")
    data = json.loads(_ENV_PATH.read_text(encoding="utf-8"))
    required = {"base_url", "instance_token", "instance_secret", "instance_id"}
    missing = required - set(data)
    if missing:
        pytest.skip(f"live gateway config is missing {sorted(missing)}")
    return data


def _signed(secret: str, payload: dict[str, object]) -> tuple[bytes, str]:
    body = json.dumps(payload, separators=(",", ":")).encode()
    return body, hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def test_heartbeat_and_release_roundtrip() -> None:
    config = _config()
    session_id = os.environ.get("LEASE_TEST_SESSION", "lease-test")

    async with httpx.AsyncClient(base_url=config["base_url"], timeout=10.0) as client:
        body, signature = _signed(
            config["instance_secret"],
            {"instance_id": config["instance_id"], "session_id": session_id, "turn": 1},
        )
        heartbeat = await client.post(
            "/internal/leases/heartbeat",
            content=body,
            headers={
                "Authorization": f"Bearer {config['instance_token']}",
                "X-Platform-Signature": signature,
                "Content-Type": "application/json",
            },
        )
        assert heartbeat.status_code == 200
        # A turn with no model call reserves nothing: heartbeat is advisory.
        assert heartbeat.json()["lease_state"] in {"none", "queued", "running"}

        body, signature = _signed(
            config["instance_secret"], {"session_id": session_id, "reason": "turn_end"}
        )
        released = await client.post(
            "/internal/leases/release",
            content=body,
            headers={
                "Authorization": f"Bearer {config['instance_token']}",
                "X-Platform-Signature": signature,
                "Content-Type": "application/json",
            },
        )
        assert released.status_code == 200


async def test_unsigned_heartbeat_is_rejected() -> None:
    config = _config()
    async with httpx.AsyncClient(base_url=config["base_url"], timeout=10.0) as client:
        response = await client.post(
            "/internal/leases/heartbeat",
            json={"session_id": "lease-test"},
            headers={"Authorization": f"Bearer {config['instance_token']}"},
        )
    assert response.status_code == 401
