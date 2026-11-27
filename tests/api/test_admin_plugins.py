"""Plugin lifecycle: only-ready gating, upgrade staging/promotion, delete guards.

The background acquisition task is always stubbed at the request seam (the
module-autouse fixture), so these tests assert the request-side contract and
then drive promotion explicitly through ``run_plugin_acquisition`` with a fake
probe. Real Docker is never touched.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.api import admin_projects
from platform_api.api.admin_projects import PluginEdge
from platform_api.services.plugin_packages import (
    plugin_artifact_path,
    plugin_package_dir,
    plugin_root,
    skill_tree_checksum,
)
from platform_api.services.plugin_probe import (
    ProbeGateError,
    ProbeResult,
    deterministic_plugin_id,
    plugin_acquisition_sweep,
    plugin_acquisition_task_key,
    run_plugin_acquisition,
)
from platform_api.services.tasks import TaskRegistry
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.errors import ApiError
from platform_core.models import AuditEvent, Plugin, Project, ProjectPlugin, User
from platform_core.timeutil import utcnow

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}
PACKAGE = "@acme/demo"
DET_ID = deterministic_plugin_id(PACKAGE)


@pytest.fixture(autouse=True)
def _capture_plugin_spawns(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """Record request-time spawns instead of running acquisition."""
    from platform_api.api import admin_catalog

    calls: list[uuid.UUID] = []

    def fake_spawn(*args: Any, **kwargs: Any) -> None:
        calls.append(args[-1])

    monkeypatch.setattr(admin_catalog, "spawn_plugin_acquisition", fake_spawn)
    return calls


async def _login(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return client.cookies["dshp_csrf"]


async def _create_project(client: AsyncClient, csrf: str, key: str = "p1") -> str:
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": key, "name": key.upper()},
    )
    assert created.status_code == 201
    return created.json()["id"]


async def _add_plugin(
    session_factory: async_sessionmaker[AsyncSession], **overrides: Any
) -> uuid.UUID:
    values: dict[str, Any] = {
        "package_name": PACKAGE,
        "display_name": "Demo",
        "version": "1.0.0",
        "description": "",
        "source_type": "registry",
        "status": "active",
        "acquisition_state": "ready",
        "acquisition_stage": "ready",
        "storage_path": "/opt/dsh-plugins/@acme/demo/1.0.0",
        "bundle_entry": "lib/index.js",
        "checksum": "a" * 64,
        "row_ids": [DET_ID],
    }
    values.update(overrides)
    async with session_factory() as db:
        plugin = Plugin(**values)
        db.add(plugin)
        await db.commit()
        return plugin.id


async def _grant(
    session_factory: async_sessionmaker[AsyncSession], project_id: str, plugin_id: uuid.UUID
) -> None:
    async with session_factory() as db:
        db.add(
            ProjectPlugin(
                project_id=uuid.UUID(project_id), plugin_id=plugin_id, enabled=True, config={}
            )
        )
        await db.commit()


def _write_bundle_tree(
    data_root: Path,
    package_name: str,
    version: str,
    *,
    manifest_name: str | None = None,
    manifest_version: str | None = None,
) -> Path:
    tree = plugin_package_dir(plugin_root(data_root), package_name) / version
    (tree / "lib").mkdir(parents=True)
    (tree / "package.json").write_text(
        json.dumps(
            {
                "name": manifest_name or package_name,
                "version": manifest_version or version,
                "dsh": {"client": {"platform": "web"}},
                "exports": {".": "./lib/index.js", "./client": "./lib/client.js"},
            }
        ),
        encoding="utf-8",
    )
    (tree / "lib" / "index.js").write_text("module.exports = {}\n", encoding="utf-8")
    (tree / "lib" / "client.js").write_text("export {}\n", encoding="utf-8")
    return tree


class FakeProbe:
    def __init__(self, *, result: ProbeResult | None = None, error: Exception | None = None):
        self.calls: list[dict[str, Any]] = []
        self._result = result or ProbeResult(inserted_id=DET_ID, row_ids=(DET_ID,))
        self._error = error

    async def probe(self, **kwargs: Any) -> ProbeResult:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


# --- Only-ready gating (replace_plugins) ------------------------------------


async def test_new_enable_of_a_not_ready_plugin_is_a_conflict(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _create_project(client, csrf)
    pending_id = await _add_plugin(
        session_factory,
        package_name="@acme/pending",
        acquisition_state="pending",
        acquisition_stage="fetch",
        storage_path="",
        bundle_entry="",
        checksum="",
        row_ids=[],
    )
    response = await client.put(
        f"/api/admin/projects/{project_id}/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"plugins": [{"plugin_id": str(pending_id), "enabled": True}]},
    )
    assert response.status_code == 409
    body = response.json()["error"]
    assert body["code"] == "plugin_not_ready"
    assert "@acme/pending" in body["message"]
    assert "pending" in body["message"]


async def test_only_ready_plugins_are_newly_grantable_but_disable_always_works(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _create_project(client, csrf)
    ready_id = await _add_plugin(session_factory, package_name="@acme/ready")
    error_id = await _add_plugin(
        session_factory,
        package_name="@acme/broken",
        acquisition_state="error",
        acquisition_stage="error",
        error_detail="probe failed",
    )
    enabled = await client.put(
        f"/api/admin/projects/{project_id}/plugins",
        headers={"X-CSRF-Token": csrf},
        json={
            "plugins": [
                {"plugin_id": str(ready_id), "enabled": True},
                {"plugin_id": str(error_id), "enabled": False},
            ]
        },
    )
    assert enabled.status_code == 200
    # Disabling the failed plugin (and the ready one) is always allowed.
    disabled = await client.put(
        f"/api/admin/projects/{project_id}/plugins",
        headers={"X-CSRF-Token": csrf},
        json={
            "plugins": [
                {"plugin_id": str(ready_id), "enabled": False},
                {"plugin_id": str(error_id), "enabled": False},
            ]
        },
    )
    assert disabled.status_code == 200


async def test_an_already_enabled_link_re_sent_unchanged_never_fails(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    # The plugin was enabled while ready, then dropped to pending (a retry).
    # Re-sending the SAME link must not be treated as a NEW enable.
    csrf = await _login(client)
    project_id = await _create_project(client, csrf)
    plugin_id = await _add_plugin(
        session_factory,
        acquisition_state="pending",
        acquisition_stage="extract",
        storage_path="",
        bundle_entry="",
        checksum="",
        row_ids=[],
    )
    await _grant(session_factory, project_id, plugin_id)
    response = await client.put(
        f"/api/admin/projects/{project_id}/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"plugins": [{"plugin_id": str(plugin_id), "enabled": True}]},
    )
    assert response.status_code == 200


# --- PATCH: upgrade staging ------------------------------------------------


async def test_patch_stages_an_upgrade_without_touching_the_serving_fields(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    _capture_plugin_spawns: list[uuid.UUID],
):
    plugin_id = await _add_plugin(session_factory)
    csrf = await _login(client)
    response = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"version": "2.0.0"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["pending_version"] == "2.0.0"
    assert body["acquisition_state"] == "pending"
    assert body["acquisition_stage"] == "fetch"
    # Serving fields are untouched until promotion.
    assert body["version"] == "1.0.0"
    assert body["storage_path"] == "/opt/dsh-plugins/@acme/demo/1.0.0"
    assert body["bundle_entry"] == "lib/index.js"
    assert _capture_plugin_spawns == [plugin_id]

    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.pending_version == "2.0.0"
        assert row.staging_path is None
        assert row.version == "1.0.0"
        audit = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.target_type == "plugin",
                    AuditEvent.target_id == str(plugin_id),
                )
            )
        ).scalar_one()
    assert audit.action == "plugin.upgrade"
    assert audit.detail["upgrade"] == {"from": "1.0.0", "to": "2.0.0"}


async def test_patch_upgrade_rejects_the_same_version(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    _capture_plugin_spawns: list[uuid.UUID],
):
    plugin_id = await _add_plugin(session_factory)
    csrf = await _login(client)
    response = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"version": "1.0.0"},
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "plugin_version_unchanged"
    assert "1.0.0" in error["message"]
    assert _capture_plugin_spawns == []


async def test_patch_upgrade_is_refused_while_an_acquisition_is_live(
    client: AsyncClient,
    admin_user: User,
    app: FastAPI,
    session_factory: async_sessionmaker[AsyncSession],
    _capture_plugin_spawns: list[uuid.UUID],
):
    plugin_id = await _add_plugin(session_factory)
    app.state.tasks.spawn(plugin_acquisition_task_key(plugin_id), asyncio.sleep(30))
    try:
        csrf = await _login(client)
        response = await client.patch(
            f"/api/admin/plugins/{plugin_id}",
            headers={"X-CSRF-Token": csrf},
            json={"version": "2.0.0"},
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "plugin_upgrade_in_progress"
        assert _capture_plugin_spawns == []
    finally:
        await app.state.tasks.cancel_all()


async def test_patch_refuses_a_builtin_upgrade(
    client: AsyncClient, admin_user: User, _capture_plugin_spawns: list[uuid.UUID]
):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"package_name": "@acme/builtin", "display_name": "B", "version": "1.0.0"},
    )
    assert created.status_code == 201
    response = await client.patch(
        f"/api/admin/plugins/{created.json()['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"version": "2.0.0"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "plugin_not_upgradable"
    assert _capture_plugin_spawns == []


async def test_patch_toggles_status_and_metadata(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    plugin_id = await _add_plugin(session_factory)
    csrf = await _login(client)
    response = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled", "display_name": "Renamed", "description": "Notes"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "disabled"
    assert body["display_name"] == "Renamed"
    assert body["description"] == "Notes"
    assert body["acquisition_state"] == "ready"  # no instance mutation here

    enabled = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "active"},
    )
    assert enabled.status_code == 200 and enabled.json()["status"] == "active"

    bad = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "archived"},
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "invalid_status"

    nulled = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"display_name": None},
    )
    assert nulled.status_code == 400
    assert nulled.json()["error"]["code"] == "invalid_field"


# --- Promotion / failure keeps the old bundle serving ----------------------


def _secret_box(config: PlatformConfig) -> SecretBox:
    return SecretBox(config.master_key)


async def test_upgrade_probe_promotes_the_staged_tree(
    app: FastAPI,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    client: AsyncClient,
    admin_user: User,
):
    staged_tree = _write_bundle_tree(test_config.data_root, PACKAGE, "2.0.0")
    checksum = skill_tree_checksum(staged_tree)
    plugin_id = await _add_plugin(
        session_factory,
        acquisition_state="pending",
        acquisition_stage="discover",
        acquisition_started_at=utcnow(),
        pending_version="2.0.0",
        staging_path="/opt/dsh-plugins/@acme/demo/2.0.0",
        row_ids=[],
    )
    probe = FakeProbe()
    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=session_factory,
        client=app.state.http_client,
        config=test_config,
        secret_box=_secret_box(test_config),
        probe=probe,
    )
    assert probe.calls == [
        {
            "package_name": PACKAGE,
            "version": "2.0.0",
            "bundle_entry": "lib/index.js",
            "bundle_path": str(staged_tree),
        }
    ]
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "ready"
        assert row.acquisition_stage == "ready"
        assert row.version == "2.0.0"
        assert row.storage_path == "/opt/dsh-plugins/@acme/demo/2.0.0"
        assert row.bundle_entry == "lib/index.js"
        assert row.checksum == checksum
        assert row.row_ids == [DET_ID]
        assert row.pending_version is None
        assert row.staging_path is None
        audit = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.target_type == "plugin",
                    AuditEvent.target_id == str(plugin_id),
                    AuditEvent.action == "plugin.discovery",
                )
            )
        ).scalar_one()
    assert audit.detail["upgraded_from"] == "1.0.0"
    assert audit.detail["version"] == "2.0.0"


async def test_failed_upgrade_leaves_the_old_bundle_serving(
    app: FastAPI,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    client: AsyncClient,
    admin_user: User,
):
    _write_bundle_tree(test_config.data_root, PACKAGE, "2.0.0")
    plugin_id = await _add_plugin(
        session_factory,
        acquisition_state="pending",
        acquisition_stage="discover",
        acquisition_started_at=utcnow(),
        pending_version="2.0.0",
        staging_path="/opt/dsh-plugins/@acme/demo/2.0.0",
        row_ids=[],
    )
    probe = FakeProbe(error=ProbeGateError("the bundle did not load"))
    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=session_factory,
        client=app.state.http_client,
        config=test_config,
        secret_box=_secret_box(test_config),
        probe=probe,
    )
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"
        assert row.acquisition_stage == "error"
        # The serving fields are untouched, and the target stays retryable.
        assert row.version == "1.0.0"
        assert row.storage_path == "/opt/dsh-plugins/@acme/demo/1.0.0"
        assert row.checksum == "a" * 64
        assert row.pending_version == "2.0.0"
        assert row.staging_path == "/opt/dsh-plugins/@acme/demo/2.0.0"
        assert "keeps serving" in row.error_detail


async def test_upgrade_probe_rejects_a_mismatched_manifest(
    app: FastAPI,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    client: AsyncClient,
    admin_user: User,
):
    # The staged tree claims a different version; the probe is never started.
    _write_bundle_tree(test_config.data_root, PACKAGE, "2.0.0", manifest_version="9.9.9")
    plugin_id = await _add_plugin(
        session_factory,
        acquisition_state="pending",
        acquisition_stage="discover",
        acquisition_started_at=utcnow(),
        pending_version="2.0.0",
        staging_path="/opt/dsh-plugins/@acme/demo/2.0.0",
        row_ids=[],
    )
    probe = FakeProbe()
    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=session_factory,
        client=app.state.http_client,
        config=test_config,
        secret_box=_secret_box(test_config),
        probe=probe,
    )
    assert probe.calls == []
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"
        assert row.version == "1.0.0"
        assert row.pending_version == "2.0.0"


# --- DELETE guards ---------------------------------------------------------


async def test_delete_refuses_a_builtin_plugin(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"package_name": "@acme/builtin-del", "display_name": "B", "version": "1.0.0"},
    )
    response = await client.delete(
        f"/api/admin/plugins/{created.json()['id']}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_builtin"


async def test_delete_refuses_a_referenced_plugin(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _create_project(client, csrf)
    plugin_id = await _add_plugin(session_factory)
    await _grant(session_factory, project_id, plugin_id)
    response = await client.delete(
        f"/api/admin/plugins/{plugin_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_in_use"


async def test_delete_refuses_while_an_acquisition_is_live(
    client: AsyncClient,
    admin_user: User,
    app: FastAPI,
    session_factory: async_sessionmaker[AsyncSession],
):
    plugin_id = await _add_plugin(session_factory)
    app.state.tasks.spawn(plugin_acquisition_task_key(plugin_id), asyncio.sleep(30))
    try:
        csrf = await _login(client)
        response = await client.delete(
            f"/api/admin/plugins/{plugin_id}", headers={"X-CSRF-Token": csrf}
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "plugin_acquisition_running"
    finally:
        await app.state.tasks.cancel_all()


async def test_delete_removes_the_row_and_stored_tree(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    tree = _write_bundle_tree(test_config.data_root, PACKAGE, "1.0.0")
    artifact = plugin_artifact_path(plugin_root(test_config.data_root), PACKAGE, "1.0.0")
    artifact.write_bytes(b"tgz")
    plugin_id = await _add_plugin(session_factory)
    csrf = await _login(client)
    response = await client.delete(
        f"/api/admin/plugins/{plugin_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 204
    assert not tree.exists()
    assert not artifact.exists()
    async with session_factory() as db:
        assert await db.get(Plugin, plugin_id) is None
        audit = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.target_type == "plugin",
                    AuditEvent.target_id == str(plugin_id),
                )
            )
        ).scalar_one()
    assert audit.action == "plugin.delete"


async def test_delete_keeps_a_tree_another_row_still_shares(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    tree = _write_bundle_tree(test_config.data_root, PACKAGE, "1.0.0")
    plugin_id = await _add_plugin(session_factory)
    # It cannot happen with one row per package, but the removal is guarded
    # anyway: another row naming the same container path keeps the tree.
    await _add_plugin(
        session_factory,
        package_name="@acme/other",
        storage_path="/opt/dsh-plugins/@acme/demo/1.0.0",
    )
    csrf = await _login(client)
    response = await client.delete(
        f"/api/admin/plugins/{plugin_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 204
    assert tree.exists()


async def test_delete_requires_auth(client: AsyncClient):
    # Sanity: the route is admin-only like the rest of the catalog.
    response = await client.delete(f"/api/admin/plugins/{uuid.uuid4()}")
    assert response.status_code in {401, 403}


# --- Additional lifecycle guards (review round 1) --------------------------


async def test_patch_refuses_an_upload_upgrade_with_actionable_reason(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    _capture_plugin_spawns: list[uuid.UUID],
):
    plugin_id = await _add_plugin(session_factory, source_type="upload")
    csrf = await _login(client)
    response = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"version": "2.0.0"},
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "plugin_upgrade_unsupported"
    assert "new package name" in error["message"]
    assert _capture_plugin_spawns == []
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.pending_version is None
        assert row.acquisition_state == "ready"
    # Upload rows still accept plain metadata/status edits.
    edited = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"display_name": "Renamed", "status": "disabled"},
    )
    assert edited.status_code == 200
    assert edited.json()["display_name"] == "Renamed"


async def test_patch_refuses_an_upgrade_from_an_unprobed_first_acquisition(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    _capture_plugin_spawns: list[uuid.UUID],
):
    # A first acquisition stranded at ``discover`` never passed the probe; the
    # entitlement exception would otherwise render/mount that unprobed tree.
    plugin_id = await _add_plugin(
        session_factory,
        acquisition_state="pending",
        acquisition_stage="discover",
        storage_path="",
        bundle_entry="",
        checksum="",
        row_ids=[],
    )
    csrf = await _login(client)
    response = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"version": "2.0.0"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_upgrade_not_ready"
    assert _capture_plugin_spawns == []
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.pending_version is None


async def test_new_enable_of_a_disabled_plugin_is_a_conflict(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _create_project(client, csrf)
    plugin_id = await _add_plugin(session_factory, status="disabled")
    response = await client.put(
        f"/api/admin/projects/{project_id}/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"plugins": [{"plugin_id": str(plugin_id), "enabled": True}]},
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "plugin_disabled"
    assert PACKAGE in error["message"]
    # After re-enabling the catalog row the grant succeeds.
    enabled = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "active"},
    )
    assert enabled.status_code == 200
    granted = await client.put(
        f"/api/admin/projects/{project_id}/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"plugins": [{"plugin_id": str(plugin_id), "enabled": True}]},
    )
    assert granted.status_code == 200


async def test_registry_upgrade_runs_from_patch_through_promotion(
    app: FastAPI,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    client: AsyncClient,
    admin_user: User,
    _capture_plugin_spawns: list[uuid.UUID],
):
    staged_tree = _write_bundle_tree(test_config.data_root, PACKAGE, "2.0.0")
    checksum = skill_tree_checksum(staged_tree)
    plugin_id = await _add_plugin(session_factory)
    csrf = await _login(client)
    patched = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"version": "2.0.0"},
    )
    assert patched.status_code == 200
    assert patched.json()["pending_version"] == "2.0.0"
    assert _capture_plugin_spawns == [plugin_id]

    # Simulate the background acquisition completing: a registry fetch stores
    # the staged tree and advances to ``discover`` (no real network here).
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        row.acquisition_stage = "discover"
        row.acquisition_started_at = utcnow()
        row.staging_path = "/opt/dsh-plugins/@acme/demo/2.0.0"
        await db.commit()

    probe = FakeProbe()
    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=session_factory,
        client=app.state.http_client,
        config=test_config,
        secret_box=_secret_box(test_config),
        probe=probe,
    )
    assert probe.calls[0]["version"] == "2.0.0"
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "ready"
        assert row.version == "2.0.0"
        assert row.storage_path == "/opt/dsh-plugins/@acme/demo/2.0.0"
        assert row.checksum == checksum
        assert row.pending_version is None
        assert row.staging_path is None


# --- Quality review round 1 -----------------------------------------------


async def test_new_enable_of_a_mid_upgrade_plugin_is_refused(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    # §5.1/§6.2: NEW grants require ready. Existing grants keep serving the old
    # bundle mid-upgrade (§5.5), but a new project must wait for promotion or
    # cancel the staged upgrade.
    csrf = await _login(client)
    project_id = await _create_project(client, csrf)
    plugin_id = await _add_plugin(
        session_factory,
        acquisition_state="pending",
        acquisition_stage="fetch",
        pending_version="2.0.0",
        staging_path="/opt/dsh-plugins/@acme/demo/2.0.0",
    )
    response = await client.put(
        f"/api/admin/projects/{project_id}/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"plugins": [{"plugin_id": str(plugin_id), "enabled": True}]},
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "plugin_not_ready"
    assert "cancel_upgrade" in error["message"]
    assert "2.0.0" in error["message"]


async def test_cancelling_a_staged_upgrade_makes_the_plugin_grantable(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _create_project(client, csrf)
    plugin_id = await _add_plugin(
        session_factory,
        acquisition_state="pending",
        acquisition_stage="fetch",
        pending_version="2.0.0",
        staging_path="/opt/dsh-plugins/@acme/demo/2.0.0",
    )
    cancelled = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"cancel_upgrade": True},
    )
    assert cancelled.status_code == 200
    granted = await client.put(
        f"/api/admin/projects/{project_id}/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"plugins": [{"plugin_id": str(plugin_id), "enabled": True}]},
    )
    assert granted.status_code == 200


async def test_upgrade_starts_a_fresh_attempt_budget_and_is_respawned(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    _capture_plugin_spawns: list[uuid.UUID],
):
    # Lifetime attempts=3 must not make the NEXT upgrade look exhausted when
    # the process dies mid-fetch (the startup sweep would refuse to respawn).
    plugin_id = await _add_plugin(session_factory, acquisition_attempts=3)
    csrf = await _login(client)
    response = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"version": "2.0.0"},
    )
    assert response.status_code == 200
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_attempts == 0
        assert row.acquisition_state == "pending"
        assert row.acquisition_stage == "fetch"

    spawned: list[uuid.UUID] = []

    def fake_spawn(*args: Any, **kwargs: Any) -> None:
        spawned.append(args[-1])

    from platform_api.services import plugin_probe as probe_module

    monkeypatch.setattr(probe_module, "spawn_plugin_acquisition", fake_spawn)
    await plugin_acquisition_sweep(
        session_factory,
        TaskRegistry(),
        test_config,
        SecretBox(test_config.master_key),
        None,
        None,
    )
    assert spawned == [plugin_id]


async def _seed_staged_upgrade(
    session_factory: async_sessionmaker[AsyncSession], **overrides: Any
) -> uuid.UUID:
    values: dict[str, Any] = {
        "acquisition_state": "pending",
        "acquisition_stage": "fetch",
        "pending_version": "2.0.0",
        "staging_path": "/opt/dsh-plugins/@acme/demo/2.0.0",
        "acquisition_started_at": utcnow(),
    }
    values.update(overrides)
    return await _add_plugin(session_factory, **values)


async def test_cancel_upgrade_restores_the_serving_row(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    plugin_id = await _seed_staged_upgrade(session_factory)
    csrf = await _login(client)
    response = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"cancel_upgrade": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["pending_version"] is None
    assert body["acquisition_state"] == "ready"
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.pending_version is None
        assert row.staging_path is None
        assert row.acquisition_state == "ready"
        assert row.acquisition_stage == "ready"
        # The serving fields are untouched.
        assert row.version == "1.0.0"
        assert row.storage_path == "/opt/dsh-plugins/@acme/demo/1.0.0"
        assert row.checksum == "a" * 64
        audit = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.target_type == "plugin",
                    AuditEvent.target_id == str(plugin_id),
                )
            )
        ).scalar_one()
    assert audit.action == "plugin.upgrade_cancel"
    assert audit.detail["cancel_upgrade"] == {"abandoned_version": "2.0.0"}


async def test_cancel_upgrade_refuses_a_live_acquisition(
    client: AsyncClient,
    admin_user: User,
    app: FastAPI,
    session_factory: async_sessionmaker[AsyncSession],
):
    plugin_id = await _seed_staged_upgrade(session_factory)
    app.state.tasks.spawn(plugin_acquisition_task_key(plugin_id), asyncio.sleep(30))
    try:
        csrf = await _login(client)
        response = await client.patch(
            f"/api/admin/plugins/{plugin_id}",
            headers={"X-CSRF-Token": csrf},
            json={"cancel_upgrade": True},
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "plugin_upgrade_in_progress"
        async with session_factory() as db:
            row = await db.get(Plugin, plugin_id)
            assert row is not None
            assert row.pending_version == "2.0.0"
    finally:
        await app.state.tasks.cancel_all()


async def test_cancel_upgrade_requires_a_staged_upgrade(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    plugin_id = await _add_plugin(session_factory)  # ready, no pending_version
    csrf = await _login(client)
    response = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"cancel_upgrade": True},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_no_upgrade"


async def test_cancel_upgrade_cannot_be_combined_with_a_version(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    plugin_id = await _add_plugin(session_factory)
    csrf = await _login(client)
    response = await client.patch(
        f"/api/admin/plugins/{plugin_id}",
        headers={"X-CSRF-Token": csrf},
        json={"version": "2.0.0", "cancel_upgrade": True},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_field"


async def test_delete_removes_the_whole_package_directory(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    # A superseded upgrade tree is residue once the last row is gone; deleting
    # only {version} would orphan it forever.
    package_dir = plugin_package_dir(plugin_root(test_config.data_root), PACKAGE)
    _write_bundle_tree(test_config.data_root, PACKAGE, "1.0.0")
    _write_bundle_tree(test_config.data_root, PACKAGE, "2.0.0")
    plugin_artifact_path(plugin_root(test_config.data_root), PACKAGE, "1.0.0").write_bytes(b"a")
    plugin_artifact_path(plugin_root(test_config.data_root), PACKAGE, "2.0.0").write_bytes(b"b")
    plugin_id = await _add_plugin(session_factory)
    csrf = await _login(client)
    response = await client.delete(
        f"/api/admin/plugins/{plugin_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 204
    assert not package_dir.exists()


async def test_grant_insert_fk_race_is_a_conflict(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    # The row lock only serializes on Postgres; the FK is the last line of
    # defence. SQLite enforces the same FK, so the 409 mapping is testable.
    async with session_factory() as db:
        project = Project(key="race", name="Race")
        db.add(project)
        await db.commit()
        project_id = project.id
    async with session_factory() as db:
        project = await db.get(Project, project_id)
        assert project is not None
        with pytest.raises(ApiError) as excinfo:
            await admin_projects._replace_plugin_edges(
                db, project, [PluginEdge(plugin_id=uuid.uuid4(), enabled=True)]
            )
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "plugin_grant_conflict"
