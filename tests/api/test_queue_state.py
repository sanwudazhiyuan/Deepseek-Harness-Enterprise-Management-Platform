"""Portal status proxies queue state from the gateway (spec §9.7).

Queue order lives in the gateway's scheduler, so the platform API asks for it
instead of inferring it from the database. These tests pin the three answers
the UI can show: the gateway's real state, ``unknown`` when the gateway is
unreachable or rejects the token, and the service token being presented.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.models import Group, Instance, Project, User

PUBLIC_ID = "01990000-0000-7000-8000-000000000009"


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeClient:
    def __init__(self, result: _FakeResponse | Exception, recorded: list[dict[str, Any]]) -> None:
        self._result = result
        self._recorded = recorded

    def __call__(self, *args: Any, **kwargs: Any) -> _FakeClient:
        return self

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self._recorded.append({"url": url, **kwargs})
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


@pytest_asyncio.fixture
async def instance(
    session_factory: async_sessionmaker[AsyncSession], admin_user: User
) -> AsyncIterator[Instance]:
    async with session_factory() as db:
        project = Project(key="p-queue", name="P")
        group = Group(name="g-queue")
        db.add_all([project, group])
        await db.flush()
        row = Instance(
            public_id=uuid.UUID(PUBLIC_ID),
            user_id=admin_user.id,
            project_id=project.id,
            group_id=group.id,
            state="running",
        )
        db.add(row)
        await db.commit()
        yield row


async def _login(client: Any) -> None:
    response = await client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "AdminPassword123!"},
    )
    assert response.status_code in (200, 204)


async def test_queue_state_reports_the_gateway_answer(
    client: Any,
    instance: Instance,
    monkeypatch: pytest.MonkeyPatch,
    app: Any,
) -> None:
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "platform_api.api.portal.httpx.AsyncClient",
        _FakeClient(_FakeResponse(200, {"state": "queued", "position": 2}), recorded),
    )
    await _login(client)

    response = await client.get(f"/api/portal/instances/{PUBLIC_ID}/status")

    assert response.status_code == 200
    assert response.json()["queue"] == {"state": "queued", "position": 2}
    # The gateway is addressed on its internal listener with the shared token.
    assert recorded[0]["url"].endswith("/internal/queue/state")
    assert recorded[0]["params"]["instance_id"] == str(instance.id)
    assert recorded[0]["headers"]["X-Platform-Service-Token"] == app.state.config.service_token


async def test_queue_state_is_unknown_when_the_gateway_is_unreachable(
    client: Any, instance: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "platform_api.api.portal.httpx.AsyncClient",
        _FakeClient(httpx.ConnectError("refused"), []),
    )
    await _login(client)

    response = await client.get(f"/api/portal/instances/{PUBLIC_ID}/status")

    # "unknown" (not "none"): the UI says 未知 instead of claiming the
    # instance is idle when it simply cannot tell.
    assert response.status_code == 200
    assert response.json()["queue"] == {"state": "unknown", "position": None}


async def test_queue_state_is_unknown_when_the_gateway_rejects_the_token(
    client: Any, instance: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "platform_api.api.portal.httpx.AsyncClient",
        _FakeClient(_FakeResponse(401, {"error": {"code": "service_token_invalid"}}), []),
    )
    await _login(client)

    response = await client.get(f"/api/portal/instances/{PUBLIC_ID}/status")

    assert response.status_code == 200
    assert response.json()["queue"] == {"state": "unknown", "position": None}
