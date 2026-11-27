import uuid
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from platform_api.api import admin_instances
from platform_api.main import _UnavailableInstanceService
from platform_api.security.passwords import hash_password
from platform_api.services.instances import OpenResult
from platform_core.crypto import SecretBox
from platform_core.errors import ApiError
from platform_core.models import AuditEvent, Group, Instance, InstanceApiKey, Project, User


async def _login(client: AsyncClient) -> str:
    await client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "AdminPassword123!"},
    )
    return client.cookies["dshp_csrf"]


@pytest.mark.asyncio
async def test_list_instances(client: AsyncClient, admin_user: User, session_factory):
    async with session_factory() as db:
        owner = User(username="owner", password_hash="x", role="user")
        group = Group(name="g")
        project = Project(key="p", name="P")
        db.add_all([owner, group, project])
        await db.flush()
        db.add(
            Instance(
                public_id=uuid.UUID("01990000-0000-7000-8000-000000000001"),
                user_id=owner.id,
                project_id=project.id,
                group_id=group.id,
                state="stopped",
            )
        )
        await db.commit()
    await _login(client)
    response = await client.get("/api/admin/instances")
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert set(item) == {
        "id",
        "public_id",
        "user",
        "project",
        "state",
        "config_hash",
        "image_version",
        "container_id",
        "started_at",
        "updated_at",
        "error_code",
        "error_detail",
    }
    assert item["public_id"] == "01990000-0000-7000-8000-000000000001"
    assert item["user"]["username"] == "owner"
    assert item["project"]["key"] == "p"
    assert item["state"] == "stopped"


@pytest.mark.asyncio
async def test_stop_instance_calls_service(
    client: AsyncClient, admin_user: User, session_factory, app
):
    calls = []

    class FakeService:
        async def stop(self, instance, *, revoke_keys=True):
            calls.append(instance.id)

    app.state.instance_service = FakeService()
    async with session_factory() as db:
        owner = User(username="owner2", password_hash="x", role="user")
        group = Group(name="g2")
        project = Project(key="p2", name="P2")
        db.add_all([owner, group, project])
        await db.flush()
        instance = Instance(
            public_id=uuid.UUID("01990000-0000-7000-8000-000000000002"),
            user_id=owner.id,
            project_id=project.id,
            group_id=group.id,
            state="running",
        )
        db.add(instance)
        await db.commit()
        instance_id = str(instance.id)
    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/instances/{instance_id}/stop", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 202
    assert len(calls) == 1
    async with session_factory() as db:
        event = await db.scalar(select(AuditEvent).where(AuditEvent.action == "instance.stop"))
    assert event is not None
    assert event.actor_id == admin_user.id
    assert event.target_id == instance_id


@pytest.mark.asyncio
async def test_workspace_reset_requires_confirm(
    client: AsyncClient, admin_user: User, session_factory
):
    async with session_factory() as db:
        owner = User(username="owner3", password_hash="x", role="user")
        project = Project(key="p3", name="P3")
        db.add_all([owner, project])
        await db.commit()
        project_id, owner_id = str(project.id), str(owner.id)
    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/projects/{project_id}/workspaces/{owner_id}/reset",
        headers={"X-CSRF-Token": csrf},
        json={"confirm": False},
    )
    assert response.status_code == 400


async def _seed_instance(
    session_factory,
    suffix: str,
    *,
    state: str = "stopped",
    instance_fields: dict | None = None,
    project_fields: dict | None = None,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Seed one owner/group/project/instance; return (instance, owner, project) ids."""
    async with session_factory() as db:
        owner = User(username=f"owner-{suffix}", password_hash="x", role="user")
        group = Group(name=f"group-{suffix}")
        project = Project(key=f"proj-{suffix}", name="P", **(project_fields or {}))
        db.add_all([owner, group, project])
        await db.flush()
        instance = Instance(
            public_id=uuid.UUID("01990000-0000-7000-8000-" + suffix.rjust(12, "0")),
            user_id=owner.id,
            project_id=project.id,
            group_id=group.id,
            state=state,
            **(instance_fields or {}),
        )
        db.add(instance)
        # Flush so the Python-side uuid default populates instance.id.
        await db.flush()
        ids = (instance.id, owner.id, project.id)
        await db.commit()
        return ids


@pytest.mark.asyncio
async def test_start_instance_calls_service(
    client: AsyncClient, admin_user: User, session_factory, app
):
    opened = []

    class FakeService:
        async def open(self, user, project):
            opened.append((user.id, project.id))
            return OpenResult(
                status_code=202,
                public_id="01990000-0000-7000-8000-0000000000a1",
                state="provisioning",
                status_url="/api/portal/instances/01990000-0000-7000-8000-0000000000a1/status",
            )

    app.state.instance_service = FakeService()
    instance_id, owner_id, project_id = await _seed_instance(session_factory, "a1")
    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/instances/{instance_id}/start", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 202
    body = response.json()
    assert body["public_id"] == "01990000-0000-7000-8000-0000000000a1"
    assert body["state"] == "provisioning"
    assert body["status_url"] == (
        "/api/portal/instances/01990000-0000-7000-8000-0000000000a1/status"
    )
    assert opened == [(owner_id, project_id)]
    async with session_factory() as db:
        event = await db.scalar(select(AuditEvent).where(AuditEvent.action == "instance.start"))
    assert event is not None
    assert event.actor_id == admin_user.id
    assert event.target_id == str(instance_id)


@pytest.mark.asyncio
async def test_logs_passes_decrypted_secrets(
    client: AsyncClient, admin_user: User, session_factory, app, test_config
):
    box = SecretBox(test_config.master_key)
    instance_id, _owner_id, _project_id = await _seed_instance(
        session_factory,
        "b1",
        state="running",
        instance_fields={
            "container_id": "container-b1",
            "launch_token_encrypted": box.encrypt("launch-token-plaintext-b1"),
            "upstream_cookie_encrypted": box.encrypt("cookie-plaintext-b1"),
        },
    )
    async with session_factory() as db:
        db.add(
            InstanceApiKey(
                instance_id=instance_id,
                key_prefix="prefix-b1",
                bearer_hash="b" * 64,
                hmac_secret_encrypted=box.encrypt("hmac-secret-plaintext-b1"),
            )
        )
        await db.commit()

    class FakeDocker:
        def __init__(self):
            self.calls = []

        async def logs(self, container_id, secrets, tail=200):
            self.calls.append((container_id, list(secrets), tail))
            return "redacted line"

    docker = FakeDocker()
    app.state.docker = docker
    await _login(client)
    response = await client.get(f"/api/admin/instances/{instance_id}/logs")
    assert response.status_code == 200
    assert response.json() == {"lines": "redacted line"}
    assert len(docker.calls) == 1
    container_id, secrets, tail = docker.calls[0]
    assert container_id == "container-b1"
    assert tail == 200
    # The runtime must receive the decrypted plaintexts, not the ciphertexts.
    assert set(secrets) == {
        "launch-token-plaintext-b1",
        "cookie-plaintext-b1",
        "hmac-secret-plaintext-b1",
    }


@pytest.mark.asyncio
async def test_logs_corrupt_secret_falls_back(
    client: AsyncClient, admin_user: User, session_factory, app, test_config
):
    box = SecretBox(test_config.master_key)
    instance_id, _owner_id, _project_id = await _seed_instance(
        session_factory,
        "b2",
        state="running",
        instance_fields={
            "container_id": "container-b2",
            # Corrupt payload: decryption must not 500 the logs request.
            "launch_token_encrypted": "!!!not-valid-base64!!!",
            "upstream_cookie_encrypted": box.encrypt("cookie-plaintext-b2"),
        },
    )

    class FakeDocker:
        def __init__(self):
            self.calls = []

        async def logs(self, container_id, secrets, tail=200):
            self.calls.append((container_id, list(secrets), tail))
            return "ok"

    docker = FakeDocker()
    app.state.docker = docker
    await _login(client)
    response = await client.get(f"/api/admin/instances/{instance_id}/logs")
    assert response.status_code == 200
    assert docker.calls[0][1] == ["cookie-plaintext-b2"]


@pytest.mark.asyncio
async def test_logs_docker_unavailable(client: AsyncClient, admin_user: User, session_factory, app):
    instance_id, _owner_id, _project_id = await _seed_instance(
        session_factory, "b3", state="running", instance_fields={"container_id": "container-b3"}
    )
    app.state.docker = None
    await _login(client)
    response = await client.get(f"/api/admin/instances/{instance_id}/logs")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "docker_unavailable"


@pytest.mark.asyncio
async def test_logs_without_container_returns_empty(
    client: AsyncClient, admin_user: User, session_factory, app
):
    instance_id, _owner_id, _project_id = await _seed_instance(session_factory, "b4")
    app.state.docker = None
    await _login(client)
    response = await client.get(f"/api/admin/instances/{instance_id}/logs")
    assert response.status_code == 200
    assert response.json() == {"lines": ""}


@pytest.mark.asyncio
async def test_workspace_reset_stops_then_resets(
    client: AsyncClient, admin_user: User, session_factory, app, monkeypatch, tmp_path
):
    order = []

    class FakeService:
        async def stop(self, instance, *, revoke_keys=True):
            order.append(("stop", instance.id))

    app.state.instance_service = FakeService()
    instance_id, owner_id, project_id = await _seed_instance(
        session_factory,
        "c1",
        state="running",
        project_fields={
            "workspace_template": "https://example.com/template.git",
            "workspace_branch": "main",
        },
    )
    reset_path = tmp_path / "workspace"
    reset_calls = []

    def fake_reset(root, user_id, project_id, *, template, branch, confirm):
        order.append(("reset", user_id, project_id))
        reset_calls.append((root, template, branch, confirm))
        return reset_path

    monkeypatch.setattr(admin_instances, "reset_workspace", fake_reset)
    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/projects/{project_id}/workspaces/{owner_id}/reset",
        headers={"X-CSRF-Token": csrf},
        json={"confirm": True},
    )
    assert response.status_code == 202
    body = response.json()
    assert body["workspace"] == str(reset_path)
    assert body["reset_at"]
    # The instance must be stopped before the workspace is replaced.
    assert order == [("stop", instance_id), ("reset", str(owner_id), str(project_id))]
    assert reset_calls == [
        (app.state.config.data_root, "https://example.com/template.git", "main", True)
    ]
    async with session_factory() as db:
        event = await db.scalar(select(AuditEvent).where(AuditEvent.action == "workspace.reset"))
    assert event is not None
    assert event.actor_id == admin_user.id
    assert event.target_id == str(project_id)
    assert event.detail["user_id"] == str(owner_id)
    assert event.detail["path"] == str(reset_path)


@pytest.mark.asyncio
async def test_reset_proceeds_when_docker_unavailable(
    client: AsyncClient, admin_user: User, session_factory, app, monkeypatch, tmp_path
):
    # The stub raises 503 on stop; reset needs no Docker and must proceed.
    app.state.instance_service = _UnavailableInstanceService()
    _instance_id, owner_id, project_id = await _seed_instance(
        session_factory, "e2", state="running"
    )
    reset_path = tmp_path / "workspace"
    reset_calls = []

    def fake_reset(root, user_id, project_id, *, template, branch, confirm):
        reset_calls.append((user_id, project_id, confirm))
        return reset_path

    monkeypatch.setattr(admin_instances, "reset_workspace", fake_reset)
    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/projects/{project_id}/workspaces/{owner_id}/reset",
        headers={"X-CSRF-Token": csrf},
        json={"confirm": True},
    )
    assert response.status_code == 202
    assert response.json()["workspace"] == str(reset_path)
    assert reset_calls == [(str(owner_id), str(project_id), True)]


@pytest.mark.asyncio
async def test_reset_propagates_non_503_stop_error(
    client: AsyncClient, admin_user: User, session_factory, app, monkeypatch
):
    # A non-503 stop failure must propagate: the instance may still be live,
    # so resetting its workspace would destroy data under a running container.
    class FakeService:
        async def stop(self, instance, *, revoke_keys=True):
            raise ApiError(409, "instance_busy")

    app.state.instance_service = FakeService()
    _instance_id, owner_id, project_id = await _seed_instance(
        session_factory, "f1", state="running"
    )
    reset_calls = []

    def fake_reset(root, user_id, project_id, *, template, branch, confirm):
        reset_calls.append((user_id, project_id))
        return Path("ws")

    monkeypatch.setattr(admin_instances, "reset_workspace", fake_reset)
    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/projects/{project_id}/workspaces/{owner_id}/reset",
        headers={"X-CSRF-Token": csrf},
        json={"confirm": True},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "instance_busy"
    assert reset_calls == []


@pytest.mark.asyncio
async def test_stop_docker_unavailable_returns_503(
    client: AsyncClient, admin_user: User, session_factory, app
):
    app.state.instance_service = _UnavailableInstanceService()
    instance_id, _owner_id, _project_id = await _seed_instance(
        session_factory, "e1", state="running"
    )
    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/instances/{instance_id}/stop", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "docker_unavailable"


@pytest.mark.asyncio
async def test_admin_instances_require_admin(
    client: AsyncClient, admin_user: User, session_factory, app, monkeypatch
):
    assert (await client.get("/api/admin/instances")).status_code == 401

    # Install fakes so every route would succeed if the admin gate were dropped.
    class FakeService:
        async def open(self, user, project):
            return OpenResult(
                status_code=202,
                public_id="01990000-0000-7000-8000-0000000000d1",
                state="provisioning",
                status_url="/api/portal/instances/01990000-0000-7000-8000-0000000000d1/status",
            )

        async def stop(self, instance, *, revoke_keys=True):
            return None

    app.state.instance_service = FakeService()
    monkeypatch.setattr(admin_instances, "reset_workspace", lambda *a, **k: Path("ws"))
    instance_id, owner_id, project_id = await _seed_instance(session_factory, "d1", state="running")
    async with session_factory() as db:
        db.add(
            User(
                username="plain",
                password_hash=hash_password("PlainPassword123!"),
                role="user",
                must_change_password=False,
            )
        )
        await db.commit()
    await client.post(
        "/api/auth/login", json={"username": "plain", "password": "PlainPassword123!"}
    )
    headers = {"X-CSRF-Token": client.cookies["dshp_csrf"]}
    responses = [
        await client.get("/api/admin/instances", headers=headers),
        await client.post(f"/api/admin/instances/{instance_id}/start", headers=headers),
        await client.post(f"/api/admin/instances/{instance_id}/stop", headers=headers),
        await client.get(f"/api/admin/instances/{instance_id}/logs", headers=headers),
        await client.post(
            f"/api/admin/projects/{project_id}/workspaces/{owner_id}/reset",
            headers=headers,
            json={"confirm": True},
        ),
    ]
    for response in responses:
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "admin_required"


@pytest.mark.asyncio
async def test_unknown_targets_return_404(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    missing = uuid.UUID("01990000-0000-7000-8000-00000000ffff")
    headers = {"X-CSRF-Token": csrf}
    assert (
        await client.post(f"/api/admin/instances/{missing}/start", headers=headers)
    ).status_code == 404
    assert (
        await client.post(f"/api/admin/instances/{missing}/stop", headers=headers)
    ).status_code == 404
    assert (await client.get(f"/api/admin/instances/{missing}/logs")).status_code == 404
    assert (
        await client.post(
            f"/api/admin/projects/{missing}/workspaces/{missing}/reset",
            headers=headers,
            json={"confirm": True},
        )
    ).status_code == 404
