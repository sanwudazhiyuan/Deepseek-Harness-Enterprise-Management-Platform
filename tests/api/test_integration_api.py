"""Integration (M2M) API tests: Bearer-only, project-scoped, audited."""

import uuid

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.services.instances import OpenResult
from platform_api.services.project_keys import ensure_service_user, issue_key, resolve_key
from platform_core.models import (
    AuditEvent,
    Group,
    Instance,
    Project,
    ProjectApiKey,
    ProjectGroup,
)

PUBLIC_ID = "01990000-0000-7000-8000-000000000001"


class RecordingService:
    """Wrap the app's fake instance service and record what it receives."""

    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.opened: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.stopped: list[str] = []

    async def open(self, user, project) -> OpenResult:  # type: ignore[no-untyped-def]
        self.opened.append((user.id, project.id))
        return OpenResult(
            status_code=202,
            public_id=PUBLIC_ID,
            state="provisioning",
            status_url="/api/portal/instances/x/status",
        )

    async def stop(self, instance: Instance, *, revoke_keys: bool = True) -> None:
        self.stopped.append(str(instance.public_id))


async def _seed(
    session_factory: async_sessionmaker[AsyncSession],
    key: str,
    *,
    with_instance: bool = False,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    """Return (project id, group id, service user id, plaintext key)."""
    async with session_factory() as db:
        group = Group(name=f"{key}-g")
        project = Project(key=key, name=key.upper())
        db.add_all([group, project])
        await db.flush()
        db.add(ProjectGroup(project_id=project.id, group_id=group.id, weight=1))
        await db.flush()
        plaintext = await issue_key(db, project, actor_id=None, label="test")
        service_user = await ensure_service_user(db, project)
        if with_instance:
            db.add(
                Instance(
                    public_id=uuid.uuid4(),
                    user_id=service_user.id,
                    project_id=project.id,
                    group_id=group.id,
                    state="running",
                )
            )
        await db.commit()
        return project.id, group.id, service_user.id, plaintext


def _bearer(plaintext: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plaintext}"}


async def test_open_requires_a_bearer_key(client: AsyncClient, admin_user) -> None:
    response = await client.post("/api/integration/open")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_required"

    bad = await client.post("/api/integration/open", headers=_bearer("pkp_nope"))
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "invalid_api_key"


async def test_open_works_without_csrf_and_returns_integration_status_url(
    client: AsyncClient,
    app,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    project_id, _group_id, service_user_id, plaintext = await _seed(session_factory, "open")
    recorder = RecordingService(app.state.instance_service)
    app.state.instance_service = recorder

    # No CSRF cookie/header: the route is Bearer-only and exempt from the
    # double-submit check.
    response = await client.post("/api/integration/open", headers=_bearer(plaintext))
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["public_id"] == PUBLIC_ID
    assert body["status_url"] == "/api/integration/instance"
    assert recorder.opened == [(service_user_id, project_id)]

    async with session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(AuditEvent).where(AuditEvent.action == "instance.start")
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].actor_type == "system"
        assert rows[0].detail["service_user_id"] == str(service_user_id)

        key = await db.scalar(select(ProjectApiKey))
        assert key is not None and key.last_used_at is not None


async def test_key_sees_only_its_own_project(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    project_a, _ga, _ua, key_a = await _seed(session_factory, "alpha", with_instance=True)
    await _seed(session_factory, "beta")

    mine = await client.get("/api/integration/instance", headers=_bearer(key_a))
    assert mine.status_code == 200
    body = mine.json()
    assert body["project"]["id"] == str(project_a)
    assert body["instance"]["state"] == "running"
    assert "quota" in body

    # Project beta has a key but no instance yet; alpha's instance must not be
    # reachable through beta's key.
    _pb, _gb, _ub, key_b = await _seed(session_factory, "gamma")
    theirs = await client.get("/api/integration/instance", headers=_bearer(key_b))
    assert theirs.status_code == 404
    assert theirs.json()["error"]["code"] == "instance_not_found"


async def test_stop_is_scoped_and_audited(
    client: AsyncClient,
    app,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _pa, _ga, _ua, key_a = await _seed(session_factory, "stop-a", with_instance=True)
    _pb, _gb, _ub, key_b = await _seed(session_factory, "stop-b")
    recorder = RecordingService(app.state.instance_service)
    app.state.instance_service = recorder

    other = await client.post("/api/integration/stop", headers=_bearer(key_b))
    assert other.status_code == 404

    stopped = await client.post("/api/integration/stop", headers=_bearer(key_a))
    assert stopped.status_code == 202
    assert stopped.json()["state"] == "stopping"
    assert len(recorder.stopped) == 1

    async with session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(AuditEvent).where(AuditEvent.action == "instance.stop")
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].actor_type == "system"


async def test_revoked_key_is_rejected_and_archived_project_is_forbidden(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _project_id, _group_id, _user_id, plaintext = await _seed(session_factory, "revoked")
    async with session_factory() as db:
        key = await db.scalar(select(ProjectApiKey))
        assert key is not None
        key.status = "revoked"
        await db.commit()

    rejected = await client.post("/api/integration/open", headers=_bearer(plaintext))
    assert rejected.status_code == 401

    # A fresh key on an archived project resolves but is refused at the edge.
    _p2, _g2, _u2, plaintext2 = await _seed(session_factory, "archived")
    async with session_factory() as db:
        project = await db.get(Project, _p2)
        assert project is not None
        project.status = "archived"
        await db.commit()
    forbidden = await client.post("/api/integration/open", headers=_bearer(plaintext2))
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "project_forbidden"

    # Sanity: the live key still resolves through the service; only the API
    # edge refuses an archived project.
    async with session_factory() as db:
        assert await resolve_key(db, plaintext2) is not None