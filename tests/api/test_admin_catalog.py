import asyncio
import base64
import hashlib
import io
import json
import stat
import struct
import tarfile
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.api import admin_catalog
from platform_api.main import build_services, create_public_app
from platform_api.services import plugin_packages
from platform_api.services.plugin_packages import acquire_plugin
from platform_core.config import PlatformConfig
from platform_core.models import (
    AuditEvent,
    Group,
    Instance,
    ModelRoute,
    Plugin,
    Project,
    ProjectModel,
    ProjectSkill,
    Skill,
    UsageRecord,
    User,
)
from platform_core.timeutil import utcnow

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}

ZIP_MANIFEST = b"---\nname: zipskill\ndescription: From a zip\n---\nBody\n"


@pytest.fixture(autouse=True)
def _capture_plugin_spawns(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """Keep B2 API tests deterministic: registration must not run the task.

    B3 wires a real background spawn into both registration seams; these tests
    drive acquisition explicitly (``_acquire``) and would otherwise race it.
    The returned list is where the request's spawn call is recorded.
    """
    calls: list[uuid.UUID] = []

    def fake_spawn(*args: Any, **kwargs: Any) -> None:
        calls.append(args[-1])

    monkeypatch.setattr(admin_catalog, "spawn_plugin_acquisition", fake_spawn)
    return calls


async def _login(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return client.cookies["dshp_csrf"]


def _skill_zip(entries: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, payload, mode in entries:
            info = zipfile.ZipInfo("entry")
            # Assign after construction so ZipInfo cannot sanitise the name.
            info.filename = name
            info.external_attr = mode << 16
            zf.writestr(info, payload)
    return buf.getvalue()


def _corrupt_zip(kind: str) -> bytes:
    """Build a structurally corrupt but well-formed-looking skill zip."""
    data = bytearray(_skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)]))
    if kind == "extract_version":
        # Central-dir "version needed to extract" = 255 -> NotImplementedError.
        i = data.find(b"PK\x01\x02")
        data[i + 6 : i + 8] = b"\xff\x00"
    elif kind == "eocd_offset":
        # EOCD central-dir offset = 0xffffffff -> negative-seek ValueError on read.
        i = data.find(b"PK\x05\x06")
        struct.pack_into("<I", data, i + 16, 0xFFFFFFFF)
    elif kind == "filename_encoding":
        # Set the UTF-8 flag but store an invalid UTF-8 filename byte ->
        # UnicodeDecodeError (a ValueError) while parsing the central directory.
        li = data.find(b"PK\x03\x04")
        ci = data.find(b"PK\x01\x02")
        struct.pack_into("<H", data, li + 6, struct.unpack_from("<H", data, li + 6)[0] | 0x800)
        struct.pack_into("<H", data, ci + 8, struct.unpack_from("<H", data, ci + 8)[0] | 0x800)
        data[li + 30] = 0xFF
        data[ci + 46] = 0xFF
    return bytes(data)


async def _upload_zip(
    client: AsyncClient,
    csrf: str,
    data: bytes,
    *,
    version: str | None = "1.0.0",
    extra: dict[str, str] | None = None,
):
    fields = {} if version is None else {"version": version}
    fields.update(extra or {})
    return await client.post(
        "/api/admin/skills",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("skill.zip", io.BytesIO(data), "application/zip")},
        data=fields,
    )


async def test_skill_upload_validates_frontmatter(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    bad = await client.post(
        "/api/admin/skills",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("bad.md", io.BytesIO(b"no frontmatter"), "text/markdown")},
        data={"name": "bad", "version": "1.0.0"},
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "invalid_skill"

    good = await client.post(
        "/api/admin/skills",
        headers={"X-CSRF-Token": csrf},
        files={
            "file": (
                "SKILL.md",
                io.BytesIO(b"---\nname: reviewer\ndescription: Reviews\n---\nBody"),
                "text/markdown",
            )
        },
        data={"name": "reviewer", "version": "1.0.0"},
    )
    assert good.status_code == 201
    body = good.json()
    assert body["name"] == "reviewer"
    assert body["storage_path"].startswith("/data/skills/")
    assert body["checksum"]


async def test_skill_upload_rejects_a_name_mismatch(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    response = await client.post(
        "/api/admin/skills",
        headers={"X-CSRF-Token": csrf},
        files={
            "file": (
                "SKILL.md",
                io.BytesIO(b"---\nname: reviewer\ndescription: Reviews\n---\nBody"),
                "text/markdown",
            )
        },
        data={"name": "other", "version": "1.0.0"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "skill_name_mismatch"


async def test_model_route_stores_encrypted_key(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/models",
        headers={"X-CSRF-Token": csrf},
        json={
            "key": "deepseek-v4",
            "display_name": "DeepSeek V4",
            "protocol": "anthropic-messages",
            "upstream_base_url": "https://api.example.com",
            "upstream_api_key": "sk-secret-value",
            "upstream_model_id": "deepseek-v4",
            "context_window": 128000,
            "max_output_tokens": 8192,
        },
    )
    assert created.status_code == 201
    assert "sk-secret-value" not in str(created.json())

    listed = await client.get("/api/admin/models")
    assert "sk-secret-value" not in str(listed.json())


async def test_model_route_key_is_encrypted_at_rest(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    from sqlalchemy import select

    csrf = await _login(client)
    await client.post(
        "/api/admin/models",
        headers={"X-CSRF-Token": csrf},
        json={
            "key": "m1",
            "display_name": "M1",
            "protocol": "openai-chat",
            "upstream_base_url": "https://api.example.com/",
            "upstream_api_key": "sk-secret-value",
            "upstream_model_id": "m1",
            "context_window": 4096,
            "max_output_tokens": 1024,
        },
    )
    async with session_factory() as db:
        route = (await db.execute(select(ModelRoute))).scalar_one()
        assert route.upstream_api_key_encrypted != "sk-secret-value"
        assert route.upstream_api_key_encrypted


async def test_plugin_registration(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/plugins",
        headers={"X-CSRF-Token": csrf},
        json={
            "package_name": "@acme/dsh-plugin-a",
            "display_name": "Plugin A",
            "version": "1.0.0",
            "row_ids": ["row-a"],
        },
    )
    assert created.status_code == 201
    listed = await client.get("/api/admin/plugins")
    assert listed.status_code == 200 and len(listed.json()["items"]) == 1


async def test_plugin_registration_is_builtin_and_ready(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    """Image-resident plugins have no bundle to fetch: they register ready.

    The acquisition columns default to ``pending`` for future registry/upload
    sources (catalog spec §5.1); the builtin path must opt out explicitly so
    existing grants stay enableable. The pre-M6 body keys are unchanged; the
    acquisition fields are a DELIBERATE additive change, pinned here exactly so
    an accidental removal or extra key fails the test. The registry token is
    never exposed.
    """
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/plugins",
        headers={"X-CSRF-Token": csrf},
        json={
            "package_name": "@acme/dsh-plugin-builtin",
            "display_name": "Builtin",
            "version": "1.0.0",
            "row_ids": ["row-builtin"],
        },
    )
    assert created.status_code == 201
    body = created.json()
    assert set(body) == {
        "id",
        "package_name",
        "display_name",
        "version",
        "description",
        "row_ids",
        "status",
        "source_type",
        "registry_url",
        "storage_path",
        "bundle_entry",
        "checksum",
        "acquisition_state",
        "acquisition_stage",
        "error_detail",
        "pending_version",
    }
    assert body["status"] == "active"
    assert body["acquisition_state"] == "ready"
    assert body["acquisition_stage"] == ""
    assert "registry_token" not in str(body)

    async with session_factory() as db:
        plugin = (
            await db.execute(
                select(Plugin).where(Plugin.package_name == "@acme/dsh-plugin-builtin")
            )
        ).scalar_one()
        assert plugin.source_type == "builtin"
        assert plugin.acquisition_state == "ready"
        audit = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.target_type == "plugin", AuditEvent.target_id == str(plugin.id)
                )
            )
        ).scalar_one()
        # Pin the deliberate source_type addition to the audit detail.
        assert audit.detail["source_type"] == "builtin"


async def test_duplicate_plugin_is_a_conflict(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    body = {
        "package_name": "@acme/dup",
        "display_name": "Dup",
        "version": "1.0.0",
    }
    assert (
        await client.post("/api/admin/plugins", headers={"X-CSRF-Token": csrf}, json=body)
    ).status_code == 201
    again = await client.post("/api/admin/plugins", headers={"X-CSRF-Token": csrf}, json=body)
    assert again.status_code == 409
    error = again.json()["error"]
    assert error["code"] == "plugin_exists"
    # A Chinese UI toasts the message verbatim; a bare code is not usable text.
    assert error["message"]
    assert error["message"] != error["code"]


async def test_invalid_protocol_is_rejected(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    response = await client.post(
        "/api/admin/models",
        headers={"X-CSRF-Token": csrf},
        json={
            "key": "bad",
            "display_name": "Bad",
            "protocol": "grpc",
            "upstream_base_url": "https://api.example.com",
            "upstream_model_id": "bad",
            "context_window": 4096,
            "max_output_tokens": 1024,
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_protocol"


async def test_skill_version_cannot_escape_the_data_root(
    client: AsyncClient, admin_user: User, tmp_path
):
    csrf = await _login(client)
    body = b"---\nname: reviewer\ndescription: Reviews\n---\nBody"
    for version in ("../../escape", "/absolute", "C:", "C:relative", ".. "):
        response = await client.post(
            "/api/admin/skills",
            headers={"X-CSRF-Token": csrf},
            files={"file": ("SKILL.md", io.BytesIO(body), "text/markdown")},
            data={"name": "reviewer", "version": version},
        )
        assert response.status_code == 400, version
        assert response.json()["error"]["code"] == "invalid_skill"
    assert not (tmp_path / "data" / "escape").exists()


async def test_skill_zip_upload_single_top_dir(
    client: AsyncClient, admin_user: User, test_config: PlatformConfig
):
    csrf = await _login(client)
    data = _skill_zip(
        [
            ("pkg/SKILL.md", ZIP_MANIFEST, 0o644),
            ("pkg/scripts/run.sh", b"#!/bin/sh\n", 0o755),
        ]
    )
    response = await _upload_zip(client, csrf, data)
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "zipskill"
    assert body["description"] == "From a zip"
    assert body["storage_path"] == f"/data/skills/{body['id']}/1.0.0"
    assert body["checksum"]
    assert body["deps_state"] == "none"
    assert body["requirements"] == ""
    stored = test_config.data_root / "skills" / body["id"] / "1.0.0"
    assert (stored / "SKILL.md").read_bytes() == ZIP_MANIFEST
    assert (stored / "scripts/run.sh").read_bytes() == b"#!/bin/sh\n"


async def test_skill_zip_upload_root_level(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    data = _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644), ("data.txt", b"x", 0o644)])
    response = await _upload_zip(client, csrf, data)
    assert response.status_code == 201
    assert response.json()["name"] == "zipskill"


async def _upload_simple_skill(client: AsyncClient, csrf: str) -> dict[str, Any]:
    response = await _upload_zip(
        client, csrf, _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)])
    )
    assert response.status_code == 201
    return response.json()


async def test_skill_patch_toggles_status_and_audits_the_transition(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    skill = await _upload_simple_skill(client, csrf)
    skill_id = skill["id"]

    disabled = await client.patch(
        f"/api/admin/skills/{skill_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled"},
    )
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"

    enabled = await client.patch(
        f"/api/admin/skills/{skill_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "active"},
    )
    assert enabled.status_code == 200
    assert enabled.json()["status"] == "active"

    updated = await client.patch(
        f"/api/admin/skills/{skill_id}",
        headers={"X-CSRF-Token": csrf},
        json={"description": "Updated description"},
    )
    assert updated.status_code == 200
    assert updated.json()["description"] == "Updated description"
    assert updated.json()["status"] == "active"

    async with session_factory() as db:
        actions = (
            await db.execute(
                select(AuditEvent.action).where(
                    AuditEvent.target_type == "skill",
                    AuditEvent.target_id == skill_id,
                )
            )
        ).scalars().all()
    assert "skill.import" in actions
    assert "skill.disable" in actions
    assert "skill.enable" in actions
    assert "skill.update" in actions


async def test_skill_patch_rejects_an_unknown_status(
    client: AsyncClient, admin_user: User
):
    csrf = await _login(client)
    skill = await _upload_simple_skill(client, csrf)
    response = await client.patch(
        f"/api/admin/skills/{skill['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "archived"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_status"


async def test_skill_delete_is_refused_while_a_project_references_it(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    skill = await _upload_simple_skill(client, csrf)
    skill_id = skill["id"]
    async with session_factory() as db:
        project = Project(key="skill-user", name="Skill User")
        db.add(project)
        await db.flush()
        db.add(
            ProjectSkill(
                project_id=project.id,
                skill_id=uuid.UUID(skill_id),
                enabled=True,
            )
        )
        await db.commit()

    response = await client.delete(
        f"/api/admin/skills/{skill_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 409
    body = response.json()["error"]
    assert body["code"] == "skill_in_use"
    assert body["detail"] == {
        "projects": [{"key": "skill-user", "name": "Skill User"}]
    }
    # The row and the stored package both survive the refusal.
    assert (await client.get("/api/admin/skills")).json()["items"][0]["id"] == skill_id
    assert (test_config.data_root / "skills" / skill_id).exists()


async def test_skill_delete_removes_the_row_and_stored_package(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    skill = await _upload_simple_skill(client, csrf)
    skill_id = skill["id"]
    stored = test_config.data_root / "skills" / skill_id
    assert stored.exists()

    response = await client.delete(
        f"/api/admin/skills/{skill_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 204
    assert not stored.exists()
    assert (await client.get("/api/admin/skills")).json()["items"] == []
    async with session_factory() as db:
        assert await db.get(Skill, uuid.UUID(skill_id)) is None
        audit = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.action == "skill.delete",
                    AuditEvent.target_id == skill_id,
                )
            )
        ).scalar_one()
    assert audit.detail == {"name": "zipskill", "version": "1.0.0"}


async def test_skill_zip_ignores_form_name(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    data = _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)])
    response = await _upload_zip(client, csrf, data, extra={"name": "not-the-frontmatter-name"})
    assert response.status_code == 201
    assert response.json()["name"] == "zipskill"


async def test_skill_zip_requirements_go_pending_without_storing_raw_text(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    # Record the A3 kickoff instead of running it: the real task would fetch
    # from the network. The full task path is covered in test_admin_skill_deps.
    spawned: list[object] = []
    monkeypatch.setattr(admin_catalog, "spawn_skill_deps", lambda *args: spawned.append(args[-1]))
    csrf = await _login(client)
    data = _skill_zip(
        [
            ("SKILL.md", ZIP_MANIFEST, 0o644),
            ("requirements.txt", b"requests>=2.0\n", 0o644),
        ]
    )
    response = await _upload_zip(client, csrf, data)
    assert response.status_code == 201
    body = response.json()
    assert body["deps_state"] == "pending"
    assert body["requirements"] == ""
    assert len(spawned) == 1 and str(spawned[0]) == body["id"]
    async with session_factory() as db:
        skill = (await db.execute(select(Skill))).scalar_one()
        assert skill.deps_state == "pending"
        assert skill.requirements == ""
        assert skill.deps_log
    stored = test_config.data_root / "skills" / body["id"] / "1.0.0"
    assert (stored / "requirements.txt").read_bytes() == b"requests>=2.0\n"


async def test_skill_zip_comment_only_requirements_stay_none(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    data = _skill_zip(
        [
            ("SKILL.md", ZIP_MANIFEST, 0o644),
            ("requirements.txt", b"# nothing here\n", 0o644),
        ]
    )
    response = await _upload_zip(client, csrf, data)
    assert response.status_code == 201
    assert response.json()["deps_state"] == "none"


async def test_skill_zip_offline_requires_pins(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path,
):
    # PlatformConfig is frozen; build a second app on the same engine with an
    # empty pip_index_url (offline mode) instead of mutating the fixture. The
    # spawned offline deps task only scans the wheelhouse (no subprocess);
    # point it at the test's temporary directory.
    offline = test_config.model_copy(
        update={"pip_index_url": "", "wheelhouse_dir": tmp_path / "wheelhouse"}
    )
    application = create_public_app(build_services(offline, engine=app_engine, with_docker=False))
    application.state.sessionmaker = session_factory
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        ranged = _skill_zip(
            [
                ("SKILL.md", ZIP_MANIFEST, 0o644),
                ("requirements.txt", b"requests>=2.0\n", 0o644),
            ]
        )
        response = await _upload_zip(client, csrf, ranged)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "requirements_not_pinned"

        pinned = _skill_zip(
            [
                ("SKILL.md", ZIP_MANIFEST, 0o644),
                ("requirements.txt", b"requests==2.32.3\n", 0o644),
            ]
        )
        response = await _upload_zip(client, csrf, pinned)
        assert response.status_code == 201
        body = response.json()
        assert body["deps_state"] == "pending"
        assert body["requirements"] == ""
        # Let the spawned offline deps task finish inside the test (offline
        # branch: pure wheelhouse scan, no subprocess).
        await application.state.tasks.join_all()


async def test_skill_zip_online_rejects_requirement_options(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    data = _skill_zip(
        [
            ("SKILL.md", ZIP_MANIFEST, 0o644),
            ("requirements.txt", b"-r other.txt\n", 0o644),
        ]
    )
    response = await _upload_zip(client, csrf, data)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_requirements"


async def test_skill_zip_duplicate_name_is_a_conflict(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    data = _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)])
    assert (await _upload_zip(client, csrf, data)).status_code == 201
    again = await _upload_zip(client, csrf, data, version="2.0.0")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "skill_name_exists"


@pytest.mark.parametrize(
    "entries",
    [
        [("SKILL.md", ZIP_MANIFEST, 0o644), ("../evil", b"x", 0o644)],
        [("SKILL.md", ZIP_MANIFEST, 0o644), ("a/../../evil", b"x", 0o644)],
        [("SKILL.md", ZIP_MANIFEST, 0o644), ("/etc/passwd", b"x", 0o644)],
        [("SKILL.md", ZIP_MANIFEST, 0o644), ("link", b"SKILL.md", stat.S_IFLNK | 0o777)],
        [("data.txt", b"x", 0o644)],
        [("sub/deeper/SKILL.md", ZIP_MANIFEST, 0o644)],
    ],
)
async def test_skill_zip_unsafe_packages_rejected(
    client: AsyncClient, admin_user: User, test_config: PlatformConfig, entries
):
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _skill_zip(entries))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_skill_package"
    assert not (test_config.data_root / "skills").exists() or not any(
        (test_config.data_root / "skills").iterdir()
    )


async def test_skill_zip_declared_bomb_rejected(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SKILL.md", ZIP_MANIFEST)
        zf.writestr("big.bin", b"x" * 16)
        zf.filelist[-1].file_size = 60 * 1024 * 1024
    response = await _upload_zip(client, csrf, buf.getvalue())
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_skill_package"


async def test_skill_zip_oversize_compressed_is_413(
    client: AsyncClient, admin_user: User, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(admin_catalog, "MAX_COMPRESSED_BYTES", 10)
    csrf = await _login(client)
    data = _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)])
    response = await _upload_zip(client, csrf, data)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "skill_too_large"


async def test_skill_zip_requires_version(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    data = _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)])
    response = await _upload_zip(client, csrf, data, version=None)
    assert response.status_code == 422


async def test_skill_zip_version_cannot_escape(client: AsyncClient, admin_user: User, tmp_path):
    csrf = await _login(client)
    data = _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)])
    response = await _upload_zip(client, csrf, data, version="../../escape")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_skill"
    assert not (tmp_path / "data" / "escape").exists()


@pytest.mark.parametrize(
    "entries",
    [
        [("SKILL.md", b"---\nname: [\ndescription: d\n---\nBody", 0o644)],
        [("SKILL.md", b"---\n\tname: r\ndescription: d\n---\nBody", 0o644)],
        [
            (
                "SKILL.md",
                b"---\nname: !!python/object/apply:os.system ['x']\ndescription: d\n---\nBody",
                0o644,
            )
        ],
        [
            (
                "SKILL.md",
                b"---\nname: " + b"[" * 5000 + b"]" * 5000 + b"\ndescription: d\n---\nBody",
                0o644,
            )
        ],
        [("SKILL.md", ZIP_MANIFEST, 0o644), ("a", b"f", 0o644), ("a/b", b"x", 0o644)],
        [
            ("SKILL.md", ZIP_MANIFEST, 0o644),
            ("/".join("c" * 255 for _ in range(20)), b"x", 0o644),
        ],
        [("SKILL.md", ZIP_MANIFEST + b"x" * (2 * 1024 * 1024 + 1), 0o644)],
    ],
)
async def test_skill_zip_malformed_packages_are_400(client: AsyncClient, admin_user: User, entries):
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _skill_zip(entries))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_skill_package"


@pytest.mark.parametrize(
    "manifest",
    [
        b"---\nname: [\ndescription: d\n---\nBody",
        b"---\n\tname: r\ndescription: d\n---\nBody",
        b"---\nname: !!python/object/apply:os.system ['x']\ndescription: d\n---\nBody",
        b"---\nname: " + b"[" * 5000 + b"]" * 5000 + b"\ndescription: d\n---\nBody",
    ],
)
async def test_skill_md_malformed_yaml_is_400(client: AsyncClient, admin_user: User, manifest):
    csrf = await _login(client)
    response = await client.post(
        "/api/admin/skills",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("SKILL.md", io.BytesIO(manifest), "text/markdown")},
        data={"name": "r", "version": "1.0.0"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_skill"


@pytest.mark.parametrize("kind", ["extract_version", "eocd_offset", "filename_encoding"])
async def test_skill_zip_structurally_corrupt_is_400(
    client: AsyncClient, admin_user: User, kind: str
):
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _corrupt_zip(kind))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_skill_package"


async def test_model_patch_rejects_null_for_required_fields(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/models",
        headers={"X-CSRF-Token": csrf},
        json={
            "key": "m-null",
            "display_name": "M",
            "protocol": "openai-chat",
            "upstream_base_url": "https://example.test",
            "upstream_model_id": "m",
            "context_window": 4096,
            "max_output_tokens": 1024,
        },
    )
    model_id = created.json()["id"]
    response = await client.patch(
        f"/api/admin/models/{model_id}",
        headers={"X-CSRF-Token": csrf},
        json={"context_window": None},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_field"


async def _create_model(client: AsyncClient, csrf: str, key: str = "m-del") -> str:
    created = await client.post(
        "/api/admin/models",
        headers={"X-CSRF-Token": csrf},
        json={
            "key": key,
            "display_name": "M",
            "protocol": "openai-chat",
            "upstream_base_url": "https://example.test",
            "upstream_model_id": "m",
            "context_window": 4096,
            "max_output_tokens": 1024,
        },
    )
    assert created.status_code == 201
    return created.json()["id"]


async def test_model_delete_is_a_hard_delete_and_audits_it(
    client: AsyncClient, admin_user: User, session_factory: async_sessionmaker[AsyncSession]
):
    csrf = await _login(client)
    model_id = await _create_model(client, csrf)

    deleted = await client.delete(
        f"/api/admin/models/{model_id}", headers={"X-CSRF-Token": csrf}
    )
    assert deleted.status_code == 204

    listed = (await client.get("/api/admin/models")).json()["items"]
    assert listed == []
    async with session_factory() as db:
        audit = (
            await db.execute(
                select(AuditEvent).where(AuditEvent.action == "model.delete")
            )
        ).scalar_one()
        assert audit.target_id == model_id
        assert audit.detail == {"key": "m-del"}


async def test_model_delete_is_refused_while_usage_records_reference_it(
    client: AsyncClient, admin_user: User, session_factory: async_sessionmaker[AsyncSession]
):
    csrf = await _login(client)
    model_id = await _create_model(client, csrf)
    async with session_factory() as db:
        group = Group(name="usage-group")
        project = Project(key="usage-project", name="Usage")
        db.add_all([group, project])
        await db.flush()
        instance = Instance(
            public_id=uuid.uuid4(),
            user_id=admin_user.id,
            project_id=project.id,
            group_id=group.id,
        )
        db.add(instance)
        await db.flush()
        db.add(
            UsageRecord(
                request_id=uuid.uuid4().hex,
                instance_id=instance.id,
                user_id=admin_user.id,
                project_id=project.id,
                group_id=group.id,
                model_route_id=uuid.UUID(model_id),
                model_id="m",
            )
        )
        await db.commit()

    response = await client.delete(
        f"/api/admin/models/{model_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 409
    body = response.json()["error"]
    assert body["code"] == "model_in_use"
    assert body["detail"] == {"projects": [], "usage_records": 1}

    assert (await client.get("/api/admin/models")).json()["items"][0]["id"] == model_id


async def test_model_delete_is_refused_while_a_project_grants_it(
    client: AsyncClient, admin_user: User, session_factory: async_sessionmaker[AsyncSession]
):
    csrf = await _login(client)
    model_id = await _create_model(client, csrf)
    async with session_factory() as db:
        project = Project(key="granted-project", name="Granted")
        db.add(project)
        await db.flush()
        db.add(
            ProjectModel(
                project_id=project.id,
                model_route_id=uuid.UUID(model_id),
                enabled=True,
            )
        )
        await db.commit()

    listed = (await client.get("/api/admin/models")).json()["items"]
    assert listed[0]["project_count"] == 1

    response = await client.delete(
        f"/api/admin/models/{model_id}", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 409
    body = response.json()["error"]
    assert body["code"] == "model_in_use"
    assert body["detail"] == {
        "projects": [{"key": "granted-project", "name": "Granted"}],
        "usage_records": 0,
    }
    # No cascade: both the route and the grant survive the refusal.
    assert (await client.get("/api/admin/models")).json()["items"][0]["id"] == model_id
    async with session_factory() as db:
        remaining = (await db.execute(select(ProjectModel))).scalars().all()
        assert len(remaining) == 1


async def test_model_disable_patch_is_unchanged(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    model_id = await _create_model(client, csrf, "m-toggle")

    disabled = await client.patch(
        f"/api/admin/models/{model_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "disabled"},
    )
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"

    enabled = await client.patch(
        f"/api/admin/models/{model_id}",
        headers={"X-CSRF-Token": csrf},
        json={"status": "active"},
    )
    assert enabled.status_code == 200
    assert enabled.json()["status"] == "active"


# --- Plugin acquisition (M6-B B2): registry fetch + local tgz upload ---------

PLUGIN_PACKAGE = "@acme/dsh-plugin-demo"
PLUGIN_VERSION = "1.0.0"
PLUGIN_REGISTRY = "https://registry.npmmirror.com"
PLUGIN_TARBALL = f"{PLUGIN_REGISTRY}/@acme/dsh-plugin-demo/-/dsh-plugin-demo-1.0.0.tgz"
PLUGIN_TOKEN = "registry-secret-token"

PLUGIN_MANIFEST: dict[str, Any] = {
    "name": PLUGIN_PACKAGE,
    "version": PLUGIN_VERSION,
    "main": "lib/index.js",
    "exports": {".": "./lib/index.js", "./client": "./lib/client.js"},
    "dsh": {
        "client": {"platform": "web", "inject": []},
        "bundle": {"patch": "./cordis.patch.yml"},
    },
}


def _plugin_tgz(manifest: dict[str, Any] | None = None) -> bytes:
    declared = PLUGIN_MANIFEST if manifest is None else manifest
    entries: list[tuple[str, bytes | None, bytes]] = [
        ("package/", None, tarfile.DIRTYPE),
        ("package/package.json", json.dumps(declared).encode(), tarfile.REGTYPE),
        ("package/lib/index.js", b"// host bundle\n", tarfile.REGTYPE),
        ("package/lib/client.js", b"// client bundle\n", tarfile.REGTYPE),
        ("package/cordis.patch.yml", b"insert: []\n", tarfile.REGTYPE),
    ]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, payload, kind in entries:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.mode = 0o644
            if payload is None:
                tf.addfile(info)
            else:
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _plugin_sri(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def _install_registry(
    app: FastAPI,
    tgz: bytes,
    *,
    integrity: str | None = None,
    version: str = PLUGIN_VERSION,
) -> None:
    """Point the app's shared http client at an in-memory npm registry."""
    packument = {
        "versions": {
            version: {
                "dist": {
                    "tarball": PLUGIN_TARBALL,
                    "integrity": _plugin_sri(tgz) if integrity is None else integrity,
                }
            }
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".tgz"):
            return httpx.Response(200, content=tgz)
        return httpx.Response(200, json=packument)

    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _register_registry_plugin(
    client: AsyncClient, csrf: str, **overrides: Any
) -> httpx.Response:
    body: dict[str, Any] = {
        "package_name": PLUGIN_PACKAGE,
        "display_name": "Demo Plugin",
        "version": PLUGIN_VERSION,
        "source_type": "registry",
        "registry_token": PLUGIN_TOKEN,
    }
    body.update(overrides)
    return await client.post("/api/admin/plugins", headers={"X-CSRF-Token": csrf}, json=body)


async def _upload_plugin(
    client: AsyncClient,
    csrf: str,
    data: bytes,
    *,
    version: str = PLUGIN_VERSION,
    filename: str = "plugin.tgz",
) -> httpx.Response:
    return await client.post(
        "/api/admin/plugins/upload",
        headers={"X-CSRF-Token": csrf},
        files={"file": (filename, io.BytesIO(data), "application/gzip")},
        data={"version": version, "display_name": "Demo Plugin"},
    )


async def _acquire(
    app: FastAPI,
    session_factory: async_sessionmaker[AsyncSession],
    plugin_id: str | uuid.UUID,
) -> None:
    """Drive the background acquisition service the B3 task will spawn."""
    await acquire_plugin(
        uuid.UUID(str(plugin_id)),
        sessionmaker=session_factory,
        client=app.state.http_client,
        config=app.state.config,
        secret_box=app.state.secret_box,
    )


async def test_registry_plugin_registers_202_then_acquires(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    tgz = _plugin_tgz()
    _install_registry(app, tgz)
    csrf = await _login(client)
    created = await _register_registry_plugin(client, csrf)
    assert created.status_code == 202
    body = created.json()
    assert body["source_type"] == "registry"
    # The request ONLY inserts and returns: acquisition is a background task.
    assert body["acquisition_state"] == "pending"
    assert body["acquisition_stage"] == "fetch"
    assert body["bundle_entry"] == ""
    assert body["storage_path"] == ""
    assert body["checksum"] == ""
    assert PLUGIN_TOKEN not in created.text

    # Nothing is fetched or stored in the request.
    package_dir = test_config.data_root / "plugins" / "@acme" / "dsh-plugin-demo"
    assert not package_dir.exists()

    async with session_factory() as db:
        plugin = (
            await db.execute(select(Plugin).where(Plugin.package_name == PLUGIN_PACKAGE))
        ).scalar_one()
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "fetch"
        # The request records no attempt; `acquire_plugin` owns the counter.
        assert plugin.acquisition_attempts == 0
        assert plugin.acquisition_started_at is None
        assert plugin.registry_token_encrypted != PLUGIN_TOKEN
        assert app.state.secret_box.decrypt(plugin.registry_token_encrypted) == PLUGIN_TOKEN
        audit = (
            (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.target_type == "plugin", AuditEvent.target_id == str(plugin.id)
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [row.action for row in audit] == ["plugin.register"]
        assert PLUGIN_TOKEN not in json.dumps(audit[0].detail)
        assert audit[0].detail["registry"] == PLUGIN_REGISTRY

    await _acquire(app, session_factory, body["id"])

    # Extracted tree on disk. Decision A: a registry tarball is re-fetchable
    # and is NOT retained (no artifact OUTSIDE or inside the tree).
    assert (package_dir / PLUGIN_VERSION / "lib" / "index.js").read_bytes() == b"// host bundle\n"
    assert not (package_dir / f"{PLUGIN_VERSION}.tgz").exists()
    assert not (package_dir / PLUGIN_VERSION / f"{PLUGIN_VERSION}.tgz").exists()
    async with session_factory() as db:
        plugin = (
            await db.execute(select(Plugin).where(Plugin.package_name == PLUGIN_PACKAGE))
        ).scalar_one()
        assert plugin.acquisition_state == "pending"
        assert plugin.acquisition_stage == "discover"
        # The acquisition service owns and recorded the attempt.
        assert plugin.acquisition_attempts == 1
        assert plugin.acquisition_started_at is not None
        assert plugin.storage_path == f"/opt/dsh-plugins/{PLUGIN_PACKAGE}/{PLUGIN_VERSION}"
        assert plugin.bundle_entry == "lib/index.js"
        assert len(plugin.checksum) == 64
        assert PLUGIN_TOKEN not in plugin.acquisition_log
        audits = (
            (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.target_type == "plugin",
                        AuditEvent.target_id == str(plugin.id),
                    )
                )
            )
            .scalars()
            .all()
        )
    assert sorted(row.action for row in audits) == ["plugin.fetch", "plugin.register"]
    assert all(PLUGIN_TOKEN not in json.dumps(row.detail) for row in audits)


async def _plugin_row(
    session_factory: async_sessionmaker[AsyncSession], package_name: str = PLUGIN_PACKAGE
) -> Plugin:
    async with session_factory() as db:
        return (
            await db.execute(select(Plugin).where(Plugin.package_name == package_name))
        ).scalar_one()


async def test_registry_plugin_rejects_plain_npm_package(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    manifest = {"name": PLUGIN_PACKAGE, "version": PLUGIN_VERSION, "main": "lib/index.js"}
    _install_registry(app, _plugin_tgz(manifest))
    csrf = await _login(client)
    response = await _register_registry_plugin(client, csrf)
    assert response.status_code == 202
    await _acquire(app, session_factory, response.json()["id"])
    plugin = await _plugin_row(session_factory)
    assert plugin.acquisition_state == "error"
    assert "dsh" in plugin.error_detail
    # No partial tree.
    assert not (test_config.data_root / "plugins" / "@acme").exists()


async def test_registry_plugin_integrity_mismatch_is_an_error_row(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    _install_registry(app, _plugin_tgz(), integrity=_plugin_sri(b"different bytes"))
    csrf = await _login(client)
    response = await _register_registry_plugin(client, csrf)
    assert response.status_code == 202
    assert PLUGIN_TOKEN not in response.text
    await _acquire(app, session_factory, response.json()["id"])
    plugin = await _plugin_row(session_factory)
    assert plugin.acquisition_state == "error"
    assert "error: invalid_plugin_package: tarball sha512" in plugin.acquisition_log
    assert PLUGIN_TOKEN not in plugin.error_detail
    assert not (test_config.data_root / "plugins" / "@acme").exists()


async def test_registry_plugin_unreachable_is_a_retryable_error(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    csrf = await _login(client)
    response = await _register_registry_plugin(client, csrf)
    assert response.status_code == 202
    assert PLUGIN_TOKEN not in response.text
    await _acquire(app, session_factory, response.json()["id"])
    plugin = await _plugin_row(session_factory)
    assert plugin.acquisition_state == "error"
    assert "error: plugin_fetch_failed" in plugin.acquisition_log
    assert PLUGIN_TOKEN not in plugin.acquisition_log


async def test_registry_plugin_manifest_version_mismatch_is_an_error(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    manifest = {**PLUGIN_MANIFEST, "version": "9.9.9"}
    _install_registry(app, _plugin_tgz(manifest))
    csrf = await _login(client)
    response = await _register_registry_plugin(client, csrf)
    assert response.status_code == 202
    await _acquire(app, session_factory, response.json()["id"])
    plugin = await _plugin_row(session_factory)
    assert plugin.acquisition_state == "error"
    assert "does not match" in plugin.error_detail


@pytest.mark.parametrize("registry_url", ["http://[::1", "https://h:abc"])
async def test_registry_plugin_malformed_registry_url_is_400(
    client: AsyncClient, admin_user: User, registry_url: str
):
    # urlsplit / parts.port raise ValueError; that must be a 4xx, not a 500.
    csrf = await _login(client)
    response = await _register_registry_plugin(client, csrf, registry_url=registry_url)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_plugin"


async def test_concurrent_duplicate_insert_is_409(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    # Simulate losing the duplicate race: another request already committed the
    # same package_name while our pre-check still reports it free.
    async with session_factory() as db:
        db.add(Plugin(package_name="@acme/raced", display_name="Raced", version="1.0.0"))
        await db.commit()

    async def never_taken(db: AsyncSession, package_name: str) -> bool:
        return False

    monkeypatch.setattr(admin_catalog, "_plugin_package_taken", never_taken)
    csrf = await _login(client)
    response = await client.post(
        "/api/admin/plugins",
        headers={"X-CSRF-Token": csrf},
        json={"package_name": "@acme/raced", "display_name": "Raced", "version": "1.0.0"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_exists"


async def test_registry_plugin_duplicate_is_409(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    first = await client.post(
        "/api/admin/plugins",
        headers={"X-CSRF-Token": csrf},
        json={
            "package_name": PLUGIN_PACKAGE,
            "display_name": "Builtin",
            "version": PLUGIN_VERSION,
        },
    )
    assert first.status_code == 201
    again = await _register_registry_plugin(client, csrf)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "plugin_exists"


async def test_builtin_plugin_rejects_registry_fields(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    response = await client.post(
        "/api/admin/plugins",
        headers={"X-CSRF-Token": csrf},
        json={
            "package_name": "@acme/builtin-with-registry",
            "display_name": "Builtin",
            "version": PLUGIN_VERSION,
            "registry_url": PLUGIN_REGISTRY,
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_field"


async def test_plugin_registration_rejects_traversal_name(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    response = await client.post(
        "/api/admin/plugins",
        headers={"X-CSRF-Token": csrf},
        json={
            "package_name": "../evil",
            "display_name": "Evil",
            "version": PLUGIN_VERSION,
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_plugin"


async def test_plugin_upload_retains_artifact_then_acquires(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    tgz = _plugin_tgz()
    csrf = await _login(client)
    created = await _upload_plugin(client, csrf, tgz)
    assert created.status_code == 202
    body = created.json()
    assert body["source_type"] == "upload"
    assert body["acquisition_state"] == "pending"
    assert body["acquisition_stage"] == "extract"
    assert body["bundle_entry"] == ""
    assert body["checksum"] == ""
    package_dir = test_config.data_root / "plugins" / "@acme" / "dsh-plugin-demo"
    # The request retains the ONLY copy of the bytes but does not extract.
    assert (package_dir / f"{PLUGIN_VERSION}.tgz").read_bytes() == tgz
    assert not (package_dir / PLUGIN_VERSION).exists()

    async with session_factory() as db:
        plugin = (
            await db.execute(select(Plugin).where(Plugin.package_name == PLUGIN_PACKAGE))
        ).scalar_one()
        assert plugin.source_type == "upload"
        assert plugin.registry_token_encrypted == ""
        audit = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.target_type == "plugin", AuditEvent.target_id == str(plugin.id)
                )
            )
        ).scalar_one()
        assert audit.action == "plugin.upload"

    await _acquire(app, session_factory, body["id"])
    plugin = await _plugin_row(session_factory)
    assert plugin.acquisition_state == "pending"
    assert plugin.acquisition_stage == "discover"
    assert plugin.bundle_entry == "lib/index.js"
    assert len(plugin.checksum) == 64
    assert (package_dir / PLUGIN_VERSION / "package.json").is_file()
    # The retained artifact must survive acquisition for a retry.
    assert (package_dir / f"{PLUGIN_VERSION}.tgz").read_bytes() == tgz


async def test_plugin_upload_derives_identity_from_manifest(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    # No version or display_name form fields: both come from package.json.
    csrf = await _login(client)
    response = await client.post(
        "/api/admin/plugins/upload",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("plugin.tgz", io.BytesIO(_plugin_tgz()), "application/gzip")},
    )
    assert response.status_code == 202
    body = response.json()
    assert body["package_name"] == PLUGIN_PACKAGE
    assert body["version"] == PLUGIN_VERSION
    assert body["display_name"] == "dsh-plugin-demo"


async def test_plugin_upload_rollback_removes_retained_artifact(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    package_dir = test_config.data_root / "plugins" / "@acme" / "dsh-plugin-demo"

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("audit store down")

    monkeypatch.setattr(admin_catalog, "record", boom)
    csrf = await _login(client)
    with pytest.raises(RuntimeError):
        await _upload_plugin(client, csrf, _plugin_tgz())
    # No orphan artifact/tree and no row survive the failed commit.
    assert not package_dir.exists()
    async with session_factory() as db:
        assert (
            await db.scalar(select(Plugin.id).where(Plugin.package_name == PLUGIN_PACKAGE))
        ) is None


async def test_plugin_upload_cancellation_removes_retained_artifact(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    package_dir = test_config.data_root / "plugins" / "@acme" / "dsh-plugin-demo"

    async def cancelled(*args: Any, **kwargs: Any) -> None:
        # asyncio.CancelledError is a BaseException: ``except Exception`` in the
        # old rollback would have orphaned the retained .tgz here.
        raise asyncio.CancelledError()

    monkeypatch.setattr(admin_catalog, "record", cancelled)
    csrf = await _login(client)
    # ASGITransport surfaces an app-side cancellation as "No response
    # returned."; the discriminating assertion is the cleanup below, which
    # only runs if the rollback catches BaseException (not just Exception).
    with pytest.raises(RuntimeError, match="No response"):
        await _upload_plugin(client, csrf, _plugin_tgz())
    assert not package_dir.exists()
    async with session_factory() as db:
        assert (
            await db.scalar(select(Plugin.id).where(Plugin.package_name == PLUGIN_PACKAGE))
        ) is None


async def test_plugin_upload_requires_tgz_extension(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    response = await _upload_plugin(client, csrf, _plugin_tgz(), filename="plugin.zip")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_plugin_package"


async def test_plugin_upload_size_cap(
    client: AsyncClient, admin_user: User, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(admin_catalog, "PLUGIN_MAX_COMPRESSED_BYTES", 10)
    csrf = await _login(client)
    response = await _upload_plugin(client, csrf, _plugin_tgz())
    assert response.status_code == 413
    error = response.json()["error"]
    assert error["code"] == "plugin_too_large"
    assert error["message"]
    assert error["message"] != error["code"]


async def test_plugin_upload_version_mismatch_is_400(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    response = await _upload_plugin(client, csrf, _plugin_tgz(), version="2.0.0")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_plugin_package"


async def test_plugin_upload_duplicate_is_409(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    assert (await _upload_plugin(client, csrf, _plugin_tgz())).status_code == 202
    again = await _upload_plugin(client, csrf, _plugin_tgz())
    assert again.status_code == 409
    error = again.json()["error"]
    assert error["code"] == "plugin_exists"
    assert error["message"]
    assert error["message"] != error["code"]


async def test_plugin_upload_replaces_a_stale_artifact_without_a_row(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    # Crash between retaining the artifact and the row commit: the .tgz
    # exists but no row does. Re-uploading the same package/version must
    # replace the stale artifact and proceed instead of returning 409.
    package_dir = test_config.data_root / "plugins" / "@acme" / "dsh-plugin-demo"
    package_dir.mkdir(parents=True)
    artifact = package_dir / f"{PLUGIN_VERSION}.tgz"
    artifact.write_bytes(b"stale artifact from a crashed request")
    tgz = _plugin_tgz()
    csrf = await _login(client)
    response = await _upload_plugin(client, csrf, tgz)
    assert response.status_code == 202
    assert artifact.read_bytes() == tgz
    plugin = await _plugin_row(session_factory)
    assert plugin.acquisition_state == "pending"
    assert plugin.acquisition_stage == "extract"


async def test_plugin_upload_keeps_409_when_a_live_row_exists(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    # Force the FileExistsError branch: the request pre-check is raced by a
    # concurrent registration, so the artifact exists AND a row now owns it.
    package_dir = test_config.data_root / "plugins" / "@acme" / "dsh-plugin-demo"
    package_dir.mkdir(parents=True)
    artifact = package_dir / f"{PLUGIN_VERSION}.tgz"
    artifact.write_bytes(b"artifact owned by the live row")
    async with session_factory() as db:
        db.add(
            Plugin(
                package_name=PLUGIN_PACKAGE,
                display_name="Live",
                version=PLUGIN_VERSION,
                source_type="upload",
                acquisition_state="pending",
                acquisition_stage="extract",
            )
        )
        await db.commit()

    calls: list[str] = []

    async def first_free_then_taken(db: AsyncSession, package_name: str) -> bool:
        calls.append(package_name)
        return len(calls) > 1

    monkeypatch.setattr(admin_catalog, "_plugin_package_taken", first_free_then_taken)
    csrf = await _login(client)
    response = await _upload_plugin(client, csrf, _plugin_tgz())
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_exists"
    # The live row's artifact is untouched.
    assert artifact.read_bytes() == b"artifact owned by the live row"


async def test_integrity_error_loser_leaves_the_winner_artifact_and_tree(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    # The critical interleaving: a concurrent registration committed the row
    # and promoted ITS artifact/tree while our pre-check still reported free.
    # Our INSERT loses (IntegrityError); cleanup must touch only our own temp,
    # never the shared canonical artifact or the winner's stored tree (finding 1).
    package_dir = test_config.data_root / "plugins" / "@acme" / "dsh-plugin-demo"
    package_dir.mkdir(parents=True)
    winner_artifact = package_dir / f"{PLUGIN_VERSION}.tgz"
    winner_artifact.write_bytes(b"winner artifact")
    winner_tree = package_dir / PLUGIN_VERSION
    winner_tree.mkdir()
    (winner_tree / "package.json").write_bytes(b"winner tree")
    async with session_factory() as db:
        db.add(
            Plugin(
                package_name=PLUGIN_PACKAGE,
                display_name="Live",
                version=PLUGIN_VERSION,
                source_type="upload",
                acquisition_state="pending",
                acquisition_stage="extract",
            )
        )
        await db.commit()

    async def never_taken(db: AsyncSession, package_name: str) -> bool:
        return False

    monkeypatch.setattr(admin_catalog, "_plugin_package_taken", never_taken)
    csrf = await _login(client)
    response = await _upload_plugin(client, csrf, _plugin_tgz())
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_exists"
    assert winner_artifact.read_bytes() == b"winner artifact"
    assert (winner_tree / "package.json").read_bytes() == b"winner tree"
    # The loser's own temp directory is gone, not just its file.
    assert not (package_dir / ".uploads").exists()


async def test_upload_promote_failure_removes_the_unbacked_row(
    client: AsyncClient,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    # A failure between the row commit and the promote rename used to wedge a
    # `pending` row nothing could clear: there is no plugin DELETE route, a
    # re-upload 409s on the package name, and acquisition cannot recreate
    # bytes that were never stored. The committed row must be compensated away
    # (safe: `acquisition_started_at` is still NULL, so no attempt owns it).
    def explode(temp: Path, target: Path) -> Path:
        raise OSError("disk full")

    # One fixture, reused: the tgz fixture embeds a gzip mtime, so two calls in
    # different seconds are not byte-identical and the final comparison flakes.
    tgz = _plugin_tgz()
    monkeypatch.setattr(admin_catalog, "promote_plugin_artifact", explode)
    csrf = await _login(client)
    with pytest.raises(OSError, match="disk full"):
        await _upload_plugin(client, csrf, tgz)
    async with session_factory() as db:
        assert await db.scalar(select(Plugin.id)) is None
    package_dir = test_config.data_root / "plugins" / "@acme" / "dsh-plugin-demo"
    # The row is gone, so its temp is garbage and must not linger either.
    assert not (package_dir / ".uploads").exists()

    # The compensating delete is what makes retrying the upload work at all.
    monkeypatch.setattr(
        admin_catalog, "promote_plugin_artifact", plugin_packages.promote_plugin_artifact
    )
    retried = await _upload_plugin(client, csrf, tgz)
    assert retried.status_code == 202
    plugin = await _plugin_row(session_factory)
    assert plugin.acquisition_state == "pending"
    assert (package_dir / f"{PLUGIN_VERSION}.tgz").read_bytes() == tgz


async def test_plugin_upload_cancellation_inside_flush_discards_only_its_temp(
    tmp_path: Any,
):
    # Finding 9: cancellation delivered INSIDE db.flush() (the old rollback
    # only wrapped commit) must still unlink this request's temp and never
    # touch the canonical artifact.
    root = tmp_path / "plugins"
    temp = plugin_packages.plugin_artifact_temp_path(root, PLUGIN_PACKAGE, PLUGIN_VERSION)
    plugin_packages.write_plugin_artifact_temp(temp, _plugin_tgz())
    target = plugin_packages.plugin_artifact_path(root, PLUGIN_PACKAGE, PLUGIN_VERSION)

    class _CancelledFlushDb:
        def add(self, obj: Any) -> None:  # pragma: no cover - trivial
            return None

        async def flush(self) -> None:
            raise asyncio.CancelledError()

        async def rollback(self) -> None:
            return None

    app = SimpleNamespace(
        state=SimpleNamespace(config=SimpleNamespace(trust_forwarded_headers=False))
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": admin_catalog.PLUGIN_UPLOAD_PATH,
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1),
            "headers": [],
            "query_string": b"",
            "app": app,
        }
    )
    plugin = Plugin(
        package_name=PLUGIN_PACKAGE,
        display_name="Demo",
        version=PLUGIN_VERSION,
        source_type="upload",
        acquisition_state="pending",
        acquisition_stage="extract",
    )
    with pytest.raises(asyncio.CancelledError):
        await admin_catalog._insert_plugin(
            request,
            _CancelledFlushDb(),  # type: ignore[arg-type]
            SimpleNamespace(id=uuid.uuid4()),  # type: ignore[arg-type]
            plugin,
            action="plugin.upload",
            artifact_temp=temp,
            artifact_target=target,
        )
    assert not temp.exists()
    assert not target.exists()


def _upload_guard_request(
    *, length: str | None, path: str = admin_catalog.PLUGIN_UPLOAD_PATH, method: str = "POST"
) -> Request:
    headers = [] if length is None else [(b"content-length", length.encode())]

    async def _receive() -> Any:
        raise AssertionError("the body must not be read before the early 413")

    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1),
            "headers": headers,
            "query_string": b"",
        },
        _receive,
    )


def test_early_reject_on_oversized_content_length():
    # Finding 8: reject on Content-Length before Starlette spools the body.
    declared = str(
        admin_catalog.PLUGIN_MAX_COMPRESSED_BYTES + admin_catalog.PLUGIN_UPLOAD_ENVELOPE_SLACK + 1
    )
    response = admin_catalog.reject_oversized_plugin_upload(_upload_guard_request(length=declared))
    assert response is not None
    assert response.status_code == 413
    error = json.loads(response.body)["error"]
    assert error["code"] == "plugin_too_large"
    assert error["message"]
    assert error["message"] != error["code"]


def test_early_reject_guard_survives_a_non_ascii_digit_content_length():
    # ``"²".isdigit()`` is True but ``int("²")`` raises ValueError, so a
    # latin-1 superscript once turned an unauthenticated upload into a 500.
    # An unparseable header must fall through to the streamed cap instead.
    async def _receive() -> Any:
        raise AssertionError("the body must never be read")

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": admin_catalog.PLUGIN_UPLOAD_PATH,
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1),
            "headers": [(b"content-length", "²".encode("latin-1"))],
            "query_string": b"",
        },
        _receive,
    )
    assert admin_catalog.reject_oversized_plugin_upload(request) is None


@pytest.mark.parametrize(
    ("length", "path", "method"),
    [
        (None, admin_catalog.PLUGIN_UPLOAD_PATH, "POST"),
        ("not-a-number", admin_catalog.PLUGIN_UPLOAD_PATH, "POST"),
        ("512", admin_catalog.PLUGIN_UPLOAD_PATH, "POST"),
        ("999999999", "/api/admin/plugins", "POST"),
        ("999999999", admin_catalog.PLUGIN_UPLOAD_PATH, "GET"),
    ],
)
def test_early_reject_guard_falls_through(length: str | None, path: str, method: str):
    assert (
        admin_catalog.reject_oversized_plugin_upload(
            _upload_guard_request(length=length, path=path, method=method)
        )
        is None
    )


async def test_upload_middleware_rejects_oversized_declared_body(client: AsyncClient):
    # The guard is wired into the app, so an oversized declared Content-Length
    # is rejected with the plugin_too_large envelope BEFORE authentication or
    # multipart parsing (the tiny body is never read). Without the middleware
    # this request would reach the route/body parser instead of 413.
    declared = str(
        admin_catalog.PLUGIN_MAX_COMPRESSED_BYTES + admin_catalog.PLUGIN_UPLOAD_ENVELOPE_SLACK + 1
    )
    response = await client.post(
        admin_catalog.PLUGIN_UPLOAD_PATH,
        content=b"tiny body, huge declared length",
        headers={
            "Content-Length": declared,
            "Content-Type": "multipart/form-data; boundary=unused",
        },
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "plugin_too_large"


async def test_plugin_upload_invalid_manifest_becomes_error_row(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    test_config: PlatformConfig,
    session_factory: async_sessionmaker[AsyncSession],
):
    # The manifest names the row, so the request 202s; the missing dsh
    # declaration is deferred to the acquisition task as a retryable error.
    manifest = {"name": PLUGIN_PACKAGE, "version": PLUGIN_VERSION}
    csrf = await _login(client)
    response = await _upload_plugin(client, csrf, _plugin_tgz(manifest))
    assert response.status_code == 202
    await _acquire(app, session_factory, response.json()["id"])
    plugin = await _plugin_row(session_factory)
    assert plugin.acquisition_state == "error"
    assert "dsh" in plugin.error_detail
    assert not (
        test_config.data_root / "plugins" / "@acme" / "dsh-plugin-demo" / PLUGIN_VERSION
    ).exists()


# --- Plugin acquisition probe endpoints (M6-B B3) ---------------------------


async def test_plugin_acquisition_view_shape_and_404(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    created = await _register_registry_plugin(client, csrf)
    plugin_id = created.json()["id"]
    response = await client.get(f"/api/admin/plugins/{plugin_id}/acquisition")
    assert response.status_code == 200
    assert response.json() == {
        "id": plugin_id,
        "source_type": "registry",
        # Upgrade rendering for B5 (additive).
        "version": "1.0.0",
        "pending_version": None,
        # §6.1 core shape, same key names as the skill-deps endpoint.
        "state": "pending",
        "stage": "fetch",
        "percent": 10,
        "log": [],
        "error": None,
        # Additive fields.
        "attempts": 0,
        "started_at": None,
        "elapsed_seconds": None,
    }

    missing = await client.get(f"/api/admin/plugins/{uuid.uuid4()}/acquisition")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "plugin_not_found"


async def test_plugin_acquisition_log_tail_is_bounded(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    async with session_factory() as db:
        plugin = Plugin(
            package_name="@acme/tail",
            display_name="Tail",
            version="1.0.0",
            source_type="registry",
            acquisition_state="pending",
            acquisition_stage="discover",
            acquisition_started_at=utcnow(),
            acquisition_log="\n".join(f"line {index}" for index in range(250)),
        )
        db.add(plugin)
        await db.commit()
        plugin_id = str(plugin.id)

    await _login(client)
    response = await client.get(f"/api/admin/plugins/{plugin_id}/acquisition")
    assert response.status_code == 200
    body = response.json()
    assert len(body["log"]) == 200
    assert body["log"][-1] == "line 249"
    assert body["elapsed_seconds"] >= 0


async def test_acquisition_endpoints_never_leak_the_registry_token(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    created = await _register_registry_plugin(client, csrf)
    plugin_id = created.json()["id"]
    seeded_marker = "token=SEEDED-LEAK-MARKER"
    async with session_factory() as db:
        row = (
            await db.execute(select(Plugin).where(Plugin.id == uuid.UUID(plugin_id)))
        ).scalar_one()
        ciphertext = row.registry_token_encrypted
        # Seed a token-bearing line directly, bypassing the writers' own
        # redaction, so this test can actually fail if the endpoint does not
        # redact on read.
        row.acquisition_state = "error"
        row.acquisition_stage = "error"
        row.acquisition_log = f"2026-01-01T00:00:00 [error] {seeded_marker}"
        row.error_detail = seeded_marker
        await db.commit()
    assert ciphertext and ciphertext != PLUGIN_TOKEN

    fetched = await client.get(f"/api/admin/plugins/{plugin_id}/acquisition")
    assert fetched.status_code == 200
    assert PLUGIN_TOKEN not in fetched.text
    assert ciphertext not in fetched.text
    assert "SEEDED-LEAK-MARKER" not in fetched.text
    assert "token=***" in fetched.text

    retried = await client.post(
        f"/api/admin/plugins/{plugin_id}/retry", headers={"X-CSRF-Token": csrf}
    )
    assert retried.status_code == 202
    assert PLUGIN_TOKEN not in retried.text
    assert ciphertext not in retried.text
    assert "SEEDED-LEAK-MARKER" not in retried.text
    assert "token=***" in retried.text


@pytest.mark.parametrize(
    ("source_type", "stage"),
    [("registry", "fetch"), ("upload", "extract")],
)
async def test_retry_resets_an_error_row_and_spawns(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    _capture_plugin_spawns: list[uuid.UUID],
    source_type: str,
    stage: str,
):
    async with session_factory() as db:
        plugin = Plugin(
            package_name=f"@acme/retry-{source_type}",
            display_name="Retry",
            version="1.0.0",
            source_type=source_type,
            acquisition_state="error",
            acquisition_stage="error",
            error_detail="probe failed",
            acquisition_attempts=3,
        )
        db.add(plugin)
        await db.commit()
        plugin_id = plugin.id

    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/plugins/{plugin_id}/retry", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 202
    body = response.json()
    assert body["state"] == "pending"
    assert body["stage"] == stage
    assert body["percent"] == (10 if stage == "fetch" else 40)
    assert body["error"] is None
    assert body["attempts"] == 3  # acquire_plugin owns the counter
    assert body["started_at"] is None
    assert _capture_plugin_spawns == [plugin_id]

    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "pending"
        assert row.acquisition_stage == stage
        assert row.acquisition_started_at is None
        audit = (
            (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.target_type == "plugin",
                        AuditEvent.target_id == str(plugin_id),
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [event.action for event in audit] == ["plugin.retry"]


async def test_retry_refuses_a_ready_plugin(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    _capture_plugin_spawns: list[uuid.UUID],
):
    async with session_factory() as db:
        plugin = Plugin(
            package_name="@acme/ready",
            display_name="Ready",
            version="1.0.0",
            source_type="registry",
            acquisition_state="ready",
            acquisition_stage="ready",
        )
        db.add(plugin)
        await db.commit()
        plugin_id = plugin.id

    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/plugins/{plugin_id}/retry", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_ready"
    assert _capture_plugin_spawns == []


async def test_retry_reruns_a_staged_upgrade(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    _capture_plugin_spawns: list[uuid.UUID],
):
    # B4 probes the staging tree, so a staged upgrade is retryable: the row
    # resets to the first acquisition stage, keeps its target, and the old
    # version keeps serving until promotion.
    async with session_factory() as db:
        plugin = Plugin(
            package_name="@acme/upgrading",
            display_name="Upgrading",
            version="1.0.0",
            storage_path="/opt/dsh-plugins/@acme/upgrading/1.0.0",
            bundle_entry="lib/index.js",
            checksum="a" * 64,
            pending_version="2.0.0",
            staging_path="/opt/dsh-plugins/@acme/upgrading/2.0.0",
            source_type="registry",
            acquisition_state="ready",
            acquisition_stage="ready",
        )
        db.add(plugin)
        await db.commit()
        plugin_id = plugin.id

    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/plugins/{plugin_id}/retry", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 202
    body = response.json()
    assert body["state"] == "pending"
    assert body["stage"] == "fetch"
    assert _capture_plugin_spawns == [plugin_id]
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "pending"
        assert row.pending_version == "2.0.0"
        assert row.staging_path is None  # the new attempt re-stages
        # The serving fields are untouched mid-upgrade.
        assert row.version == "1.0.0"
        assert row.storage_path == "/opt/dsh-plugins/@acme/upgrading/1.0.0"
        assert row.row_ids == []


async def test_terminal_acquisition_has_no_growing_elapsed(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    async with session_factory() as db:
        plugin = Plugin(
            package_name="@acme/terminal",
            display_name="Terminal",
            version="1.0.0",
            source_type="registry",
            acquisition_state="ready",
            acquisition_stage="ready",
            acquisition_started_at=utcnow(),
        )
        db.add(plugin)
        await db.commit()
        plugin_id = str(plugin.id)

    await _login(client)
    response = await client.get(f"/api/admin/plugins/{plugin_id}/acquisition")
    body = response.json()
    assert body["state"] == "ready"
    assert body["percent"] == 100
    assert body["elapsed_seconds"] is None
    assert body["started_at"] is not None


async def test_retry_rejects_a_builtin_plugin(
    client: AsyncClient, admin_user: User, _capture_plugin_spawns: list[uuid.UUID]
):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/plugins",
        headers={"X-CSRF-Token": csrf},
        json={
            "package_name": "@acme/builtin-retry",
            "display_name": "Builtin",
            "version": "1.0.0",
        },
    )
    assert created.status_code == 201
    response = await client.post(
        f"/api/admin/plugins/{created.json()['id']}/retry",
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "plugin_not_retryable"
    assert _capture_plugin_spawns == []


async def test_retry_is_a_noop_while_a_live_task_owns_the_key(
    client: AsyncClient,
    admin_user: User,
    app: FastAPI,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    _capture_plugin_spawns: list[uuid.UUID],
):
    async with session_factory() as db:
        plugin = Plugin(
            package_name="@acme/live",
            display_name="Live",
            version="1.0.0",
            source_type="upload",
            acquisition_state="error",
            acquisition_stage="error",
            error_detail="probe failed",
        )
        db.add(plugin)
        await db.commit()
        plugin_id = plugin.id
    monkeypatch.setattr(app.state.tasks, "has", lambda key: True)

    csrf = await _login(client)
    response = await client.post(
        f"/api/admin/plugins/{plugin_id}/retry", headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 202
    assert response.json()["state"] == "error"
    assert _capture_plugin_spawns == []
    async with session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"


async def test_registry_registration_spawns_acquisition(
    client: AsyncClient,
    admin_user: User,
    _capture_plugin_spawns: list[uuid.UUID],
):
    csrf = await _login(client)
    created = await _register_registry_plugin(client, csrf)
    assert created.status_code == 202
    assert _capture_plugin_spawns == [uuid.UUID(created.json()["id"])]


async def test_upload_registration_spawns_acquisition(
    client: AsyncClient,
    admin_user: User,
    _capture_plugin_spawns: list[uuid.UUID],
):
    csrf = await _login(client)
    created = await _upload_plugin(client, csrf, _plugin_tgz())
    assert created.status_code == 202
    assert _capture_plugin_spawns == [uuid.UUID(created.json()["id"])]
