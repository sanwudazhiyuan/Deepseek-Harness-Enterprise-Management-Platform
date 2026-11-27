"""Admin lease visibility and expiry (spec §9.5).

Expiry must reach the gateway, which owns the slot: a database-only expiry
would leak capacity. These tests pin the three outcomes — listed, expired
through the gateway with an audit row, and refused with 503 when the gateway
does not answer.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.models import AuditEvent, Group, Instance, Lease, Project, User


class _FakeClient:
    def __init__(self, outcome: Any, recorded: list[dict[str, Any]]) -> None:
        self._outcome = outcome
        self._recorded = recorded

    def __call__(self, *args: Any, **kwargs: Any) -> _FakeClient:
        return self

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def post(self, url: str, **kwargs: Any) -> Any:
        self._recorded.append({"url": url, **kwargs})
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


@pytest_asyncio.fixture
async def lease(session_factory: async_sessionmaker[AsyncSession], admin_user: User) -> Lease:
    async with session_factory() as db:
        project = Project(key="p-lease", name="P")
        group = Group(name="g-lease")
        db.add_all([project, group])
        await db.flush()
        instance = Instance(
            public_id=uuid.uuid4(),
            user_id=admin_user.id,
            project_id=project.id,
            group_id=group.id,
            state="running",
        )
        db.add(instance)
        await db.flush()
        row = Lease(
            user_id=admin_user.id,
            project_id=project.id,
            group_id=group.id,
            instance_id=instance.id,
            session_id="s-lease",
            state="running",
            request_id="r1",
        )
        db.add(row)
        await db.commit()
        return row


@pytest_asyncio.fixture
async def logged_in(client: Any, admin_user: User) -> Any:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "AdminPassword123!"}
    )
    assert response.status_code in (200, 204)
    # State-changing routes are CSRF-protected; the cookie carries the token.
    client.headers["X-CSRF-Token"] = client.cookies["dshp_csrf"]
    return client


async def test_list_shows_enqueue_age_not_queue_position(logged_in: Any, lease: Lease) -> None:
    response = await logged_in.get("/api/admin/leases")

    assert response.status_code == 200
    items = response.json()["items"]
    assert any(item["id"] == str(lease.id) and item["state"] == "running" for item in items)
    # Only the gateway can order the queue; the admin list must not pretend.
    assert "queue_position" not in items[0]


async def test_list_filters_by_state(logged_in: Any, lease: Lease) -> None:
    response = await logged_in.get("/api/admin/leases", params={"state": "running"})
    assert all(item["state"] == "running" for item in response.json()["items"])

    response = await logged_in.get("/api/admin/leases", params={"state": "timed_out"})
    assert response.json()["items"] == []


async def test_expire_calls_the_gateway_and_audits(
    logged_in: Any,
    lease: Lease,
    monkeypatch: Any,
    session_factory: async_sessionmaker[AsyncSession],
    app: Any,
) -> None:
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "platform_api.api.admin_leases.httpx.AsyncClient",
        _FakeClient(_Response(200), recorded),
    )

    response = await logged_in.delete(f"/api/admin/leases/{lease.id}")

    assert response.status_code == 204
    assert recorded[0]["url"].endswith(f"/internal/admin/leases/{lease.id}/expire")
    assert recorded[0]["headers"]["X-Platform-Service-Token"] == app.state.config.service_token
    async with session_factory() as db:
        audits = (
            (await db.execute(select(AuditEvent).where(AuditEvent.action == "lease.expire")))
            .scalars()
            .all()
        )
    assert len(audits) == 1
    assert audits[0].target_id == str(lease.id)


async def test_expire_reports_an_unreachable_gateway(
    logged_in: Any, lease: Lease, monkeypatch: Any
) -> None:
    monkeypatch.setattr(
        "platform_api.api.admin_leases.httpx.AsyncClient",
        _FakeClient(httpx.ConnectError("refused"), []),
    )

    response = await logged_in.delete(f"/api/admin/leases/{lease.id}")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "gateway_unavailable"


async def test_expire_reports_a_gateway_refusal(
    logged_in: Any, lease: Lease, monkeypatch: Any
) -> None:
    monkeypatch.setattr(
        "platform_api.api.admin_leases.httpx.AsyncClient",
        _FakeClient(_Response(401), []),
    )

    response = await logged_in.delete(f"/api/admin/leases/{lease.id}")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "lease_expiry_failed"


async def test_expire_is_admin_only(client: Any, lease: Lease) -> None:
    # No session and no CSRF token: the state-changing route is refused before
    # it ever reaches the admin check.
    response = await client.delete(f"/api/admin/leases/{lease.id}")
    assert response.status_code in (401, 403)
