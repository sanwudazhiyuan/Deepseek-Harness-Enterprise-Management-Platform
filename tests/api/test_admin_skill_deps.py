"""Admin skill deps progress/retry API (catalog §6.1) and the A3 kickoff.

The resolve/fetch step is faked (``skill_deps.resolve_and_fetch``); the real
mirror fetch is recorded in the M6 catalog acceptance note (Task A3). The
offline branch runs for real — it never spawns a subprocess.
"""

from __future__ import annotations

import asyncio
import io
import uuid
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.main import build_services, create_public_app
from platform_api.services import skill_deps
from platform_api.services.python_packages import PinnedResult, ResolveError
from platform_core.config import PlatformConfig
from platform_core.models import Skill, User

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}
ZIP_MANIFEST = b"---\nname: zipskill\ndescription: From a zip\n---\nBody\n"


async def _login(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return client.cookies["dshp_csrf"]


def _skill_zip(entries: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, payload, mode in entries:
            info = zipfile.ZipInfo("entry")
            info.filename = name
            info.external_attr = mode << 16
            zf.writestr(info, payload)
    return buf.getvalue()


def _zip_with_requirements(text: bytes) -> bytes:
    return _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644), ("requirements.txt", text, 0o644)])


async def _upload_zip(client: AsyncClient, csrf: str, data: bytes):
    return await client.post(
        "/api/admin/skills",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("skill.zip", io.BytesIO(data), "application/zip")},
        data={"version": "1.0.0"},
    )


def _fake_success(calls: list[str] | None = None):
    async def fetch(text: str, *, wheelhouse_dir: Path, index_url: str) -> PinnedResult:
        if calls is not None:
            calls.append(text)
        return PinnedResult(
            "six==1.17.0", ("six-1.17.0-py2.py3-none-any.whl",), ("fake fetch line",)
        )

    return fetch


async def test_upload_kicks_off_task_and_reaches_ready(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(skill_deps, "resolve_and_fetch", _fake_success())
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _zip_with_requirements(b"six>=1.16\n"))
    assert response.status_code == 201
    body = response.json()
    assert body["deps_state"] == "pending"
    assert body["requirements"] == ""
    skill_id = body["id"]
    # The upload spawned the background task; let it finish deterministically.
    await app.state.tasks.join_all()

    progress = await client.get(f"/api/admin/skills/{skill_id}/deps")
    assert progress.status_code == 200
    data = progress.json()
    assert data["state"] == "ready"
    assert data["stage"] == "ready"
    assert data["percent"] == 100
    assert data["error"] is None
    assert isinstance(data["log"], list) and data["log"]
    assert any("fake fetch line" in line for line in data["log"])
    # Additive §6.2 field: the fake fetch returned exactly one wheel.
    assert data["wheel_count"] == 1
    # The stored pins ride along so the ready view never flashes empty.
    assert data["requirements"] == "six==1.17.0"

    async with session_factory() as db:
        skill = await db.get(Skill, uuid.UUID(skill_id))
        assert skill is not None
        assert skill.requirements == "six==1.17.0"
        assert skill.deps_attempts == 1


async def test_deps_progress_shape_for_skill_without_requirements(
    client: AsyncClient, admin_user: User
) -> None:
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)]))
    assert response.status_code == 201
    # No requirements file: nothing to preview.
    assert "requirements_preview" not in response.json()
    progress = await client.get(f"/api/admin/skills/{response.json()['id']}/deps")
    assert progress.status_code == 200
    assert progress.json() == {
        "state": "none",
        "stage": "",
        "percent": 100,
        "log": [],
        "error": None,
        "wheel_count": None,
        "requirements": "",
    }


async def test_deps_endpoints_404_for_unknown_skill(client: AsyncClient, admin_user: User) -> None:
    csrf = await _login(client)
    missing = uuid.uuid4()
    progress = await client.get(f"/api/admin/skills/{missing}/deps")
    assert progress.status_code == 404
    assert progress.json()["error"]["code"] == "skill_not_found"
    retry = await client.post(
        f"/api/admin/skills/{missing}/deps/retry", headers={"X-CSRF-Token": csrf}
    )
    assert retry.status_code == 404


async def test_deps_endpoints_require_admin(client: AsyncClient) -> None:
    response = await client.get(f"/api/admin/skills/{uuid.uuid4()}/deps")
    assert response.status_code == 401


async def test_sdist_only_error_then_retry_to_ready(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing(text: str, *, wheelhouse_dir: Path, index_url: str) -> PinnedResult:
        raise ResolveError("no compatible wheel for sdist-only")

    monkeypatch.setattr(skill_deps, "resolve_and_fetch", failing)
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _zip_with_requirements(b"sdist_only\n"))
    skill_id = response.json()["id"]
    await app.state.tasks.join_all()

    progress = await client.get(f"/api/admin/skills/{skill_id}/deps")
    data = progress.json()
    assert data["state"] == "error"
    assert data["stage"] == "error"
    assert data["percent"] == 100
    assert data["error"] == "no compatible wheel for sdist-only"
    assert data["wheel_count"] is None
    async with session_factory() as db:
        skill = await db.get(Skill, uuid.UUID(skill_id))
        assert skill is not None and skill.requirements == ""

    # Fix the cause and retry: the task re-runs and stores the pins.
    monkeypatch.setattr(skill_deps, "resolve_and_fetch", _fake_success())
    retry = await client.post(
        f"/api/admin/skills/{skill_id}/deps/retry", headers={"X-CSRF-Token": csrf}
    )
    assert retry.status_code == 202
    assert retry.json() == {"state": "pending"}
    await app.state.tasks.join_all()

    progress = await client.get(f"/api/admin/skills/{skill_id}/deps")
    data = progress.json()
    assert data["state"] == "ready"
    assert data["error"] is None
    assert data["wheel_count"] == 1
    async with session_factory() as db:
        skill = await db.get(Skill, uuid.UUID(skill_id))
        assert skill is not None
        assert skill.requirements == "six==1.17.0"
        # Manual retry reset the attempt budget; the re-run counted once.
        assert skill.deps_attempts == 1


async def test_retry_while_pending_is_a_conflict(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)]))
    skill_id = uuid.UUID(response.json()["id"])
    # Force a pending row with no live task (the stranded state the sweep
    # owns); retry must refuse while an attempt is in flight.
    async with session_factory() as db:
        skill = await db.get(Skill, skill_id)
        assert skill is not None
        skill.deps_state = "pending"
        await db.commit()
    retry = await client.post(
        f"/api/admin/skills/{skill_id}/deps/retry", headers={"X-CSRF-Token": csrf}
    )
    assert retry.status_code == 409
    assert retry.json()["error"]["code"] == "deps_pending"


async def test_retry_without_requirements_is_rejected(
    client: AsyncClient, admin_user: User
) -> None:
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)]))
    retry = await client.post(
        f"/api/admin/skills/{response.json()['id']}/deps/retry",
        headers={"X-CSRF-Token": csrf},
    )
    assert retry.status_code == 400
    assert retry.json()["error"]["code"] == "deps_none"


async def test_retry_from_ready_refetches(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(skill_deps, "resolve_and_fetch", _fake_success(calls))
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _zip_with_requirements(b"six>=1.16\n"))
    skill_id = response.json()["id"]
    await app.state.tasks.join_all()
    assert len(calls) == 1
    retry = await client.post(
        f"/api/admin/skills/{skill_id}/deps/retry", headers={"X-CSRF-Token": csrf}
    )
    assert retry.status_code == 202
    await app.state.tasks.join_all()
    assert len(calls) == 2
    progress = await client.get(f"/api/admin/skills/{skill_id}/deps")
    assert progress.json()["state"] == "ready"


async def test_offline_upload_reaches_ready_with_missing_wheel_warning(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    # Offline mode: no subprocess, wheels must be pre-staged; a missing wheel
    # is a warning, not an error (start-time coverage stays authoritative).
    offline = test_config.model_copy(
        update={"pip_index_url": "", "wheelhouse_dir": tmp_path / "wheelhouse"}
    )
    application = create_public_app(build_services(offline, engine=app_engine, with_docker=False))
    application.state.sessionmaker = session_factory
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload_zip(client, csrf, _zip_with_requirements(b"six==1.17.0\n"))
        assert response.status_code == 201
        skill_id = response.json()["id"]
        await application.state.tasks.join_all()
        progress = await client.get(f"/api/admin/skills/{skill_id}/deps")
        data = progress.json()
        assert data["state"] == "ready"
        assert data["error"] is None
        assert any("no compatible wheel staged" in line for line in data["log"])
        # Offline: no staged wheel for the single pin -> zero wheels.
        assert data["wheel_count"] == 0
        async with session_factory() as db:
            skill = (
                await db.execute(select(Skill).where(Skill.id == uuid.UUID(skill_id)))
            ).scalar_one()
            assert skill.requirements == "six==1.17.0"


def _offline_app(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    wheelhouse: Path,
) -> FastAPI:
    offline = test_config.model_copy(update={"pip_index_url": "", "wheelhouse_dir": wheelhouse})
    application = create_public_app(build_services(offline, engine=app_engine, with_docker=False))
    application.state.sessionmaker = session_factory
    return application


async def test_offline_upload_response_warns_about_missing_wheels(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    # §4.2: the UPLOAD response itself warns about pins lacking a wheel.
    application = _offline_app(test_config, app_engine, session_factory, tmp_path / "wheelhouse")
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload_zip(
            client, csrf, _zip_with_requirements(b"Foo_Bar==2.0\nsix==1.17.0\n")
        )
        assert response.status_code == 201
        body = response.json()
        assert body["warnings"] == [
            "no compatible wheel staged for foo-bar==2.0",
            "no compatible wheel staged for six==1.17.0",
        ]
        # §6.2: the validated upload text is echoed for the upload-time
        # preview while the pinned column is still empty (pending). The
        # preview keeps the uploaded spelling; PEP 503 normalisation happens
        # when the pins are resolved and stored.
        assert body["requirements_preview"] == "Foo_Bar==2.0\nsix==1.17.0"
        assert body["requirements"] == ""
        await application.state.tasks.join_all()


async def test_offline_upload_response_no_warnings_when_wheels_staged(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    (wheelhouse / "six-1.17.0-py2.py3-none-any.whl").write_bytes(b"fake wheel")
    application = _offline_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload_zip(client, csrf, _zip_with_requirements(b"six==1.17.0\n"))
        assert response.status_code == 201
        assert response.json()["warnings"] == []
        await application.state.tasks.join_all()
        progress = await client.get(f"/api/admin/skills/{response.json()['id']}/deps")
        assert progress.json()["state"] == "ready"
        # The one staged wheel is counted for this skill.
        assert progress.json()["wheel_count"] == 1


async def test_online_upload_response_has_no_offline_warnings(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(skill_deps, "resolve_and_fetch", _fake_success())
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _zip_with_requirements(b"six>=1.16\n"))
    assert response.status_code == 201
    assert "warnings" not in response.json()
    # Online mode keeps ranges in the preview (what was uploaded); the pinned
    # column only fills once the background resolve finishes.
    assert response.json()["requirements_preview"] == "six>=1.16"
    await app.state.tasks.join_all()


async def test_retry_with_live_task_is_absorbed_by_dedupe(
    client: AsyncClient,
    app: FastAPI,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Q11: the watchdog can mark a row error while its fetch task is still
    # alive; retry then returns 202 but TaskRegistry dedupe absorbs the spawn
    # — the live task is unchanged and no second attempt runs.
    csrf = await _login(client)
    response = await _upload_zip(client, csrf, _skill_zip([("SKILL.md", ZIP_MANIFEST, 0o644)]))
    skill_id = uuid.UUID(response.json()["id"])
    async with session_factory() as db:
        skill = await db.get(Skill, skill_id)
        assert skill is not None
        skill.deps_state = "error"
        skill.deps_attempts = 2
        await db.commit()
    blocker = app.state.tasks.spawn(skill_deps.task_key(skill_id), asyncio.sleep(30))
    try:
        retry = await client.post(
            f"/api/admin/skills/{skill_id}/deps/retry", headers={"X-CSRF-Token": csrf}
        )
        assert retry.status_code == 202
        assert retry.json() == {"state": "pending"}
        assert app.state.tasks.has(skill_deps.task_key(skill_id))
        async with session_factory() as db:
            skill = await db.get(Skill, skill_id)
            assert skill is not None
            # Reset by the retry; _run never executed, so no double attempt.
            assert skill.deps_attempts == 0
            assert skill.deps_state == "pending"
    finally:
        blocker.cancel()
        await asyncio.gather(blocker, return_exceptions=True)
