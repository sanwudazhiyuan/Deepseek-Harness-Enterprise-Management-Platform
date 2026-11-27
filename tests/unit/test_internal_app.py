"""Internal lease listener: heartbeat, release, admin expiry, queue state.

The listener and the scheduler share one process (``gateway.serve``), so
these tests mount the app over a real :class:`Scheduler` and assert on both
the HTTP answer and the scheduler's slot counters. That is the property the
routes exist for: releasing or expiring a lease through HTTP must free the
actual slot, not just a row.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import time
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from gateway.internal_app import create_internal_app
from gateway.internal_auth import KEY_PREFIX_LENGTH
from gateway.leases import LeaseStore
from gateway.scheduler import PendingRequest, RunningLease, Scheduler
from gateway.services import build_gateway_services
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox, sha256_hex
from platform_core.models import InstanceApiKey, Lease
from tests.support import seed_gateway

TEST_MASTER_KEY = base64.b64encode(b"k" * 32).decode("ascii")
SERVICE_TOKEN = "service-token-for-tests"
INSTANCE_SECRET = "instance-hmac-secret"


@pytest.fixture
def config() -> PlatformConfig:
    return PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=TEST_MASTER_KEY,
        database_url="sqlite+aiosqlite:///:memory:",
        service_token=SERVICE_TOKEN,
        _env_file=None,
    )


@pytest_asyncio.fixture
async def world(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    config: PlatformConfig,
) -> AsyncIterator[SimpleNamespace]:
    box = SecretBox(config.master_key)
    seeded = await seed_gateway(async_session_factory, box, upstream_key="upstream-key")
    bearer = "dshp_instance_" + "a" * 40
    async with async_session_factory() as db:
        db.add(
            InstanceApiKey(
                instance_id=seeded.instance.id,
                key_prefix=bearer[:KEY_PREFIX_LENGTH],
                bearer_hash=sha256_hex(bearer),
                hmac_secret_encrypted=box.encrypt(INSTANCE_SECRET),
                status="active",
            )
        )
        await db.commit()

    scheduler = Scheduler(total_slots=4)
    # Same engine as the fixtures: a second ``:memory:`` engine would be a
    # different, empty database.
    services = build_gateway_services(config, engine=async_engine, scheduler=scheduler)
    app = create_internal_app(services, owns_services=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw"
    ) as client:
        yield SimpleNamespace(
            factory=async_session_factory,
            box=box,
            scheduler=scheduler,
            services=services,
            client=client,
            bearer=bearer,
            **vars(seeded),
        )
    await services.http.aclose()


def _signed_headers(body: bytes, *, token: str | None = None) -> dict[str, str]:
    signature = hmac.new(INSTANCE_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return {
        "authorization": f"Bearer {token or ''}",
        "x-platform-signature": signature,
    }


async def _running_lease(world: SimpleNamespace, session_id: str) -> Lease:
    async with world.factory() as db:
        lease = await LeaseStore(db).create_queued(
            world.instance, session_id, str(world.anthropic_route.id), uuid.uuid4().hex
        )
        await LeaseStore(db).mark_running(lease.id)
        await db.commit()
    # The gateway registers the lease when it admits it; these tests start from
    # a row, so restore the slot the same way a restart would.
    world.scheduler.restore_running(
        RunningLease(
            lease_id=lease.id,
            user_id=str(world.user.id),
            project_id=str(world.project.id),
            group_id=str(world.group.id),
            session_id=session_id,
            route_id=str(world.anthropic_route.id),
            weight=1,
            started_at=0.0,
            last_heartbeat=time.monotonic(),
        )
    )
    return lease


async def test_healthz_answers_without_authentication(world: SimpleNamespace) -> None:
    response = await world.client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_heartbeat_without_a_lease_reports_none(world: SimpleNamespace) -> None:
    body = b'{"session_id":"s-none"}'

    response = await world.client.post(
        "/internal/leases/heartbeat",
        content=body,
        headers=_signed_headers(body, token=world.bearer),
    )

    assert response.status_code == 200
    assert response.json()["lease_state"] == "none"
    assert response.json()["queue_position"] is None


async def test_heartbeat_reports_running_and_refreshes_the_row(world: SimpleNamespace) -> None:
    lease = await _running_lease(world, "s-heartbeat")
    body = b'{"session_id":"s-heartbeat"}'

    response = await world.client.post(
        "/internal/leases/heartbeat",
        content=body,
        headers=_signed_headers(body, token=world.bearer),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["lease_state"] == "running"
    assert payload["queue_position"] == 0
    async with world.factory() as db:
        refreshed = await db.get(Lease, lease.id, populate_existing=True)
    assert refreshed is not None and refreshed.last_heartbeat_at is not None


async def test_heartbeat_never_creates_a_lease(world: SimpleNamespace) -> None:
    body = b'{"session_id":"s-advisory"}'

    await world.client.post(
        "/internal/leases/heartbeat",
        content=body,
        headers=_signed_headers(body, token=world.bearer),
    )

    async with world.factory() as db:
        assert await LeaseStore(db).find_active_for_instance(world.instance.id) is None


async def test_heartbeat_rejects_a_bad_signature(world: SimpleNamespace) -> None:
    body = b'{"session_id":"s-bad"}'

    response = await world.client.post(
        "/internal/leases/heartbeat",
        content=body,
        headers={"authorization": f"Bearer {world.bearer}", "x-platform-signature": "0" * 64},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_error"


async def test_release_frees_the_slot_and_is_idempotent(world: SimpleNamespace) -> None:
    await _running_lease(world, "s-release")
    body = b'{"session_id":"s-release","reason":"turn_end"}'

    first = await world.client.post(
        "/internal/leases/release",
        content=body,
        headers=_signed_headers(body, token=world.bearer),
    )
    second = await world.client.post(
        "/internal/leases/release",
        content=body,
        headers=_signed_headers(body, token=world.bearer),
    )

    assert first.status_code == 200 and first.json()["released"] is True
    # A repeated turn/end must not error: the plugin retries on network faults.
    assert second.status_code == 200 and second.json()["released"] is False
    assert world.scheduler.running_count == 0
    async with world.factory() as db:
        rows = (await db.execute(select(Lease))).scalars().all()
    assert [row.state for row in rows] == ["released"]


async def test_admin_expire_requires_the_service_token(world: SimpleNamespace) -> None:
    lease = await _running_lease(world, "s-admin")

    response = await world.client.post(f"/internal/admin/leases/{lease.id}/expire")

    assert response.status_code == 401
    assert world.scheduler.running_count == 1


async def test_admin_expire_frees_the_slot(world: SimpleNamespace) -> None:
    lease = await _running_lease(world, "s-admin-ok")

    response = await world.client.post(
        f"/internal/admin/leases/{lease.id}/expire",
        headers={"x-platform-service-token": SERVICE_TOKEN},
    )

    assert response.status_code == 200
    assert world.scheduler.running_count == 0
    async with world.factory() as db:
        row = await db.get(Lease, lease.id, populate_existing=True)
    assert row is not None and row.state == "expired"


async def test_queue_state_requires_the_service_token(world: SimpleNamespace) -> None:
    response = await world.client.get(
        "/internal/queue/state", params={"instance_id": str(world.instance.id)}
    )
    assert response.status_code == 401


async def test_queue_state_reports_none_for_an_idle_instance(world: SimpleNamespace) -> None:
    response = await world.client.get(
        "/internal/queue/state",
        params={"instance_id": str(world.instance.id)},
        headers={"x-platform-service-token": SERVICE_TOKEN},
    )

    assert response.status_code == 200
    assert response.json() == {"state": "none", "position": None}


async def test_queue_state_reports_running_with_a_null_position(world: SimpleNamespace) -> None:
    await _running_lease(world, "s-state")

    response = await world.client.get(
        "/internal/queue/state",
        params={"instance_id": str(world.instance.id), "session_id": "s-state"},
        headers={"x-platform-service-token": SERVICE_TOKEN},
    )

    # The HTTP contract projects a running lease to a null position (§9.5);
    # "running" is carried by the state field, not by position 0.
    assert response.json() == {"state": "running", "position": None}


async def test_queue_state_returns_the_queue_position_from_the_scheduler(
    world: SimpleNamespace,
) -> None:
    # Fill every slot so the next lease has to queue.
    world.scheduler.set_total_slots(1)
    await _running_lease(world, "s-holder")
    async with world.factory() as db:
        queued = await LeaseStore(db).create_queued(
            world.instance, "s-waiting", str(world.anthropic_route.id), uuid.uuid4().hex
        )
        await db.commit()
    pending = PendingRequest(
        lease_id=queued.id,
        user_id=str(world.user.id),
        project_id=str(world.project.id),
        group_id=str(world.group.id),
        session_id="s-waiting",
        route_id=str(world.anthropic_route.id),
        weight=1,
        user_cap=1,
        route_cap=None,
    )
    enqueue = asyncio.create_task(world.scheduler.enqueue(pending, timeout=5))
    for _ in range(200):
        if world.scheduler.queue_depth() == 1:
            break
        await asyncio.sleep(0.01)

    response = await world.client.get(
        "/internal/queue/state",
        params={"instance_id": str(world.instance.id), "session_id": "s-waiting"},
        headers={"x-platform-service-token": SERVICE_TOKEN},
    )

    assert response.json() == {"state": "queued", "position": 1}
    enqueue.cancel()
