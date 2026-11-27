"""Internal control routes: policy, ingest, and status (spec §10.4, §10.5).

Every route authenticates the instance bearer; the two that change state also
require a body signature. The tests below pin the security boundaries rather
than the happy path alone: another instance's id is refused even with a valid
token, an unsigned body is refused, and a gzip body is verified before it is
decompressed.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import uuid
from collections.abc import AsyncIterator

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.main import build_services, create_internal_app
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox, sha256_hex
from platform_core.models import Group, Instance, InstanceApiKey, InstanceEvent, Project, User

TOKEN = "dshp_" + "c" * 40
SECRET = "s3cret"


async def _seed(
    session_factory: async_sessionmaker[AsyncSession], config: PlatformConfig
) -> Instance:
    box = SecretBox(config.master_key)
    async with session_factory() as db:
        user = User(username="u-internal", password_hash="x")
        project = Project(
            key="p-internal",
            name="P",
            token_quota_monthly=1000,
            tool_policy={"mode": "allowlist", "allowed": ["read"]},
        )
        group = Group(name="g-internal")
        db.add_all([user, project, group])
        await db.flush()
        instance = Instance(
            public_id=uuid.uuid4(),
            user_id=user.id,
            project_id=project.id,
            group_id=group.id,
            state="running",
        )
        db.add(instance)
        await db.flush()
        db.add(
            InstanceApiKey(
                instance_id=instance.id,
                key_prefix=TOKEN[:16],
                bearer_hash=sha256_hex(TOKEN),
                hmac_secret_encrypted=box.encrypt(SECRET),
                status="active",
            )
        )
        await db.commit()
        return instance


def _sign(body: bytes) -> str:
    return hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


@pytest_asyncio.fixture
async def internal(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[tuple[AsyncClient, Instance]]:
    instance = await _seed(session_factory, test_config)
    services = build_services(test_config, app_engine, with_docker=False)
    app = create_internal_app(services)
    app.state.sessionmaker = session_factory
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://internal") as client:
        yield client, instance


async def test_policy_requires_the_bearer_and_matches_the_path(
    internal: tuple[AsyncClient, Instance],
) -> None:
    client, instance = internal
    path = f"/internal/instances/{instance.id}/policy"

    assert (await client.get(path)).status_code == 401
    response = await client.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["tools"]["mode"] == "allowlist"
    assert payload["tools"]["allowed"] == ["read"]
    assert payload["project"]["key"] == "p-internal"
    # The gateway is unreachable from the test process: the snapshot must say
    # so rather than inventing a queue position.
    assert payload["queue"]["state"] == "unknown"


async def test_policy_refuses_another_instance_id(
    internal: tuple[AsyncClient, Instance],
) -> None:
    client, _ = internal
    other = uuid.uuid4()

    response = await client.get(
        f"/internal/instances/{other}/policy", headers={"Authorization": f"Bearer {TOKEN}"}
    )

    assert response.status_code == 403


async def test_ingest_requires_a_signature(internal: tuple[AsyncClient, Instance]) -> None:
    client, _ = internal
    body = b'{"schema_version":1,"session_id":"s1","batch_id":"b1","events":[]}'

    unsigned = await client.post(
        "/internal/ingest/events", content=body, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert unsigned.status_code == 401

    signed = await client.post(
        "/internal/ingest/events",
        content=body,
        headers={"Authorization": f"Bearer {TOKEN}", "X-Platform-Signature": _sign(body)},
    )
    assert signed.status_code == 200
    assert signed.json() == {"accepted": 0, "duplicates": 0}


async def test_ingest_verifies_the_compressed_body(
    internal: tuple[AsyncClient, Instance],
) -> None:
    client, _ = internal
    envelope = {
        "schema_version": 1,
        "session_id": "s-gzip",
        "batch_id": "b1",
        "events": [
            {
                "seq": 1,
                "type": "user/message",
                "ts": "2026-11-10T10:00:00Z",
                "data": {"content": [{"type": "text", "text": "hello"}]},
            }
        ],
    }
    body = gzip.compress(json.dumps(envelope).encode())

    response = await client.post(
        "/internal/ingest/events",
        content=body,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "X-Platform-Signature": _sign(body),
            "Content-Encoding": "gzip",
        },
    )

    assert response.status_code == 200
    assert response.json()["accepted"] == 1


async def test_ingest_rejects_an_envelope_claiming_another_instance(
    internal: tuple[AsyncClient, Instance],
) -> None:
    client, _ = internal
    envelope = {
        "schema_version": 1,
        "instance_id": str(uuid.uuid4()),
        "session_id": "s1",
        "batch_id": "b1",
        "events": [],
    }
    body = json.dumps(envelope).encode()

    response = await client.post(
        "/internal/ingest/events",
        content=body,
        headers={"Authorization": f"Bearer {TOKEN}", "X-Platform-Signature": _sign(body)},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "instance_mismatch"


async def test_status_report_is_stored_as_an_observation(
    internal: tuple[AsyncClient, Instance],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client, instance = internal
    body = json.dumps({"plugin_version": "1.0.0", "spool_depth": 3}).encode()

    response = await client.post(
        f"/internal/instances/{instance.id}/status",
        content=body,
        headers={"Authorization": f"Bearer {TOKEN}", "X-Platform-Signature": _sign(body)},
    )

    assert response.status_code == 204
    async with session_factory() as db:
        rows = (await db.execute(select(InstanceEvent))).scalars().all()
    assert rows[-1].event_type == "plugin_status"
    assert rows[-1].detail["spool_depth"] == 3


async def test_health_is_unauthenticated(internal: tuple[AsyncClient, Instance]) -> None:
    client, _ = internal
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_an_oversized_status_report_is_refused(
    internal: tuple[AsyncClient, Instance],
) -> None:
    client, instance = internal
    body = b'{"detail":"' + b"x" * (70 * 1024) + b'"}'

    response = await client.post(
        f"/internal/instances/{instance.id}/status",
        content=body,
        headers={"Authorization": f"Bearer {TOKEN}", "X-Platform-Signature": _sign(body)},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "report_too_large"
