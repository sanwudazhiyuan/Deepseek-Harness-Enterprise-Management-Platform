"""Offline wheel upload API (catalog §4.2).

The endpoint stages already-built ``.whl`` files into the shared wheelhouse for
hosts with no PyPI access. Content is opaque here: only filenames, archive
structure, and wheel tags are validated. Every test overrides the wheelhouse
directory to a temporary path, so nothing touches the real ``/data`` tree.
"""

from __future__ import annotations

import io
import stat
import struct
import threading
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.api import admin_wheels
from platform_api.main import build_services, create_public_app
from platform_api.services import wheel_packages
from platform_core.config import PlatformConfig
from platform_core.models import AuditEvent, Skill, User

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}

#: Wheel filenames accepted by the cp311/manylinux runtime filter (§4.5).
ACCEPTED_WHEELS = [
    "demo-1.0.0-cp311-cp311-manylinux_2_28_x86_64.whl",
    "demo-1.0.0-cp37-abi3-manylinux2014_x86_64.whl",
    "demo-1.0.0-py3-none-any.whl",
    "demo-1.0.0-py2.py3-none-any.whl",
    "demo-1.0.0-1-cp311-cp311-manylinux_2_28_x86_64.whl",
]

VALID_WHEEL = "demo-1.0.0-py3-none-any.whl"


async def _login(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return client.cookies["dshp_csrf"]


def _wheels_zip(entries: list[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, payload, mode in entries:
            info = zipfile.ZipInfo("entry")
            # Assign after construction so ZipInfo cannot sanitise the name.
            info.filename = name
            info.external_attr = mode << 16
            zf.writestr(info, payload)
    return buf.getvalue()


async def _upload(client: AsyncClient, csrf: str, data: bytes):
    return await client.post(
        "/api/admin/wheels/upload",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("wheels.zip", io.BytesIO(data), "application/zip")},
    )


def _wheel_app(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    wheelhouse: Path,
) -> FastAPI:
    config = test_config.model_copy(update={"wheelhouse_dir": wheelhouse})
    application = create_public_app(build_services(config, engine=app_engine, with_docker=False))
    application.state.sessionmaker = session_factory
    return application


def _corrupt_zip() -> bytes:
    """Valid-looking wheel zip whose EOCD central-directory offset is bogus."""
    data = bytearray(_wheels_zip([(VALID_WHEEL, b"wheel", 0o644)]))
    i = data.find(b"PK\x05\x06")
    struct.pack_into("<I", data, i + 16, 0xFFFFFFFF)
    return bytes(data)


async def test_upload_accepts_compatible_wheels_and_writes_bytes(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    payloads = {name: b"payload:" + name.encode() for name in ACCEPTED_WHEELS}
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        data = _wheels_zip([(name, payloads[name], 0o644) for name in ACCEPTED_WHEELS])
        response = await _upload(client, csrf, data)
    assert response.status_code == 201
    body = response.json()
    assert body["count"] == len(ACCEPTED_WHEELS)
    assert body["filenames"] == sorted(ACCEPTED_WHEELS)
    for name in ACCEPTED_WHEELS:
        assert (wheelhouse / name).read_bytes() == payloads[name]
    async with session_factory() as db:
        audit = (
            await db.execute(select(AuditEvent).where(AuditEvent.action == "wheels.upload"))
        ).scalar_one()
        assert audit.detail["count"] == len(ACCEPTED_WHEELS)
        assert audit.detail["filenames"] == sorted(ACCEPTED_WHEELS)
        # Short stable id: the host path can exceed the audit column width.
        assert audit.target_id == "shared"
        assert audit.target_type == "wheelhouse"


async def test_upload_offloads_validation_off_the_event_loop(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    real_validate = admin_wheels.validate_wheel_package
    threads: list[threading.Thread] = []

    def recording_validate(data: bytes):
        threads.append(threading.current_thread())
        return real_validate(data)

    monkeypatch.setattr(admin_wheels, "validate_wheel_package", recording_validate)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload(client, csrf, _wheels_zip([(VALID_WHEEL, b"x", 0o644)]))
    assert response.status_code == 201
    assert threads
    assert threads[0] is not threading.main_thread()


async def test_upload_overwrites_same_filename_idempotently(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        first = await _upload(client, csrf, _wheels_zip([(VALID_WHEEL, b"first", 0o644)]))
        second = await _upload(client, csrf, _wheels_zip([(VALID_WHEEL, b"second", 0o644)]))
    assert first.status_code == 201
    assert second.status_code == 201
    assert (wheelhouse / VALID_WHEEL).read_bytes() == b"second"


@pytest.mark.filterwarnings("ignore:Duplicate name")
@pytest.mark.parametrize(
    "bad_entries",
    [
        # Tag incompatible with the cp311 / manylinux runtime (§4.5).
        [("demo-1.0.0-cp312-cp312-manylinux_2_28_x86_64.whl", b"x", 0o644)],
        [("demo-1.0.0-cp311-cp311-musllinux_1_2_x86_64.whl", b"x", 0o644)],
        [("demo-1.0.0-cp311-cp311-win_amd64.whl", b"x", 0o644)],
        [("demo-1.0.0-cp311-cp311-macosx_11_0_arm64.whl", b"x", 0o644)],
        # Traversal / absolute / nested paths: wheels live at the archive root.
        [("../evil.whl", b"x", 0o644)],
        [("/etc/evil.whl", b"x", 0o644)],
        [(f"sub/{VALID_WHEEL}", b"x", 0o644)],
        [("nested/", b"", 0o755)],
        # Symlinks, stray non-wheel files, malformed and duplicate names.
        [(f"link-{VALID_WHEEL}", b"x", stat.S_IFLNK | 0o777)],
        [("readme.txt", b"x", 0o644)],
        [("notawheel.whl", b"x", 0o644)],
        [(VALID_WHEEL, b"a", 0o644), (VALID_WHEEL, b"b", 0o644)],
        # Case-fold collision: one physical file on a case-insensitive FS.
        [(VALID_WHEEL, b"a", 0o644), ("DEMO-1.0.0-py3-none-any.whl", b"b", 0o644)],
    ],
)
async def test_upload_rejects_invalid_entries(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
    bad_entries,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload(client, csrf, _wheels_zip(bad_entries))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_wheel_package"
    assert not wheelhouse.exists()


async def test_rejected_upload_writes_no_valid_entries(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    # Fail-closed all-or-nothing: one bad entry rejects the whole archive, so
    # the valid wheel alongside it is never written.
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    entries = [
        (VALID_WHEEL, b"good", 0o644),
        ("demo-1.0.0-cp312-cp312-manylinux_2_28_x86_64.whl", b"bad", 0o644),
    ]
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload(client, csrf, _wheels_zip(entries))
    assert response.status_code == 400
    assert not wheelhouse.exists()


async def test_incompatible_tag_error_names_the_entry(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    bad = "demo-1.0.0-cp312-cp312-manylinux_2_28_x86_64.whl"
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload(client, csrf, _wheels_zip([(bad, b"x", 0o644)]))
    assert response.status_code == 400
    assert bad in response.json()["error"]["message"]


async def test_empty_zip_is_rejected(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload(client, csrf, _wheels_zip([]))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_wheel_package"


async def test_structural_corruption_is_a_400_not_a_500(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload(client, csrf, _corrupt_zip())
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_wheel_package"


async def test_compressed_oversize_is_413(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    data = _wheels_zip([(VALID_WHEEL, b"payload", 0o644)])
    monkeypatch.setattr(wheel_packages, "MAX_COMPRESSED_BYTES", len(data) - 1)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload(client, csrf, data)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "wheel_too_large"
    assert not wheelhouse.exists()


async def test_per_entry_oversize_is_rejected(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    monkeypatch.setattr(wheel_packages, "MAX_ENTRY_BYTES", 4)
    data = _wheels_zip([(VALID_WHEEL, b"too-large", 0o644)])
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await _upload(client, csrf, data)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_wheel_package"
    assert not wheelhouse.exists()


async def test_non_admin_cannot_upload_wheels(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        db.add(
            User(
                username="bob",
                password_hash=hash_password("BobPassword123!"),
                role="user",
                must_change_password=False,
            )
        )
        await db.commit()
    wheelhouse = tmp_path / "wheelhouse"
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        await client.post(
            "/api/auth/login", json={"username": "bob", "password": "BobPassword123!"}
        )
        csrf = client.cookies["dshp_csrf"]
        response = await _upload(client, csrf, _wheels_zip([(VALID_WHEEL, b"x", 0o644)]))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "admin_required"
    assert not wheelhouse.exists()


# --- Wheelhouse listing and deletion ---------------------------------------


async def _skill(
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
    requirements: str,
    status: str = "active",
) -> None:
    async with session_factory() as db:
        db.add(
            Skill(
                name=name,
                description="",
                version="1.0.0",
                storage_path="",
                requirements=requirements,
                status=status,
                deps_state="ready",
            )
        )
        await db.commit()


def _wheelhouse_with_files(wheelhouse: Path) -> None:
    wheelhouse.mkdir(parents=True, exist_ok=True)
    (wheelhouse / "demo-1.0.0-py3-none-any.whl").write_bytes(b"demo")
    (wheelhouse / "demo-2.0.0-cp311-cp311-manylinux_2_28_x86_64.whl").write_bytes(b"two")
    (wheelhouse / "demo-3.0.0-cp312-cp312-manylinux_2_28_x86_64.whl").write_bytes(b"three")
    (wheelhouse / "notawheel.whl").write_bytes(b"broken")


async def test_list_wheels_reports_fields_compatibility_and_enabled_pins(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _wheelhouse_with_files(wheelhouse)
    # The extras spelling (``name[extra]==version``) pins the same wheel.
    await _skill(session_factory, "pinner", "demo[cli]==1.0.0")
    # A disabled skill's pins do not block anything and are not a reference.
    await _skill(session_factory, "retired", "demo==2.0.0", status="disabled")

    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        await _login(client)
        response = await client.get("/api/admin/wheels")
    assert response.status_code == 200
    items = {item["filename"]: item for item in response.json()["items"]}
    assert set(items) == {
        "demo-1.0.0-py3-none-any.whl",
        "demo-2.0.0-cp311-cp311-manylinux_2_28_x86_64.whl",
        "demo-3.0.0-cp312-cp312-manylinux_2_28_x86_64.whl",
        "notawheel.whl",
    }
    first = items["demo-1.0.0-py3-none-any.whl"]
    assert first["package"] == "demo"
    assert first["version"] == "1.0.0"
    assert first["size"] == 4
    assert first["python_tag"] == "py3"
    assert first["compatible"] is True
    assert first["referenced_by"] == ["pinner"]
    assert first["modified_at"]

    incompatible = items["demo-3.0.0-cp312-cp312-manylinux_2_28_x86_64.whl"]
    assert incompatible["python_tag"] == "cp312"
    assert incompatible["compatible"] is False
    # The disabled skill does not count as a reference.
    assert items["demo-2.0.0-cp311-cp311-manylinux_2_28_x86_64.whl"]["referenced_by"] == []

    malformed = items["notawheel.whl"]
    assert (malformed["package"], malformed["version"], malformed["python_tag"]) == ("", "", "")
    assert malformed["compatible"] is False


async def test_delete_wheel_removes_the_file_and_audits(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _wheelhouse_with_files(wheelhouse)
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await client.delete(
            "/api/admin/wheels/demo-1.0.0-py3-none-any.whl",
            headers={"X-CSRF-Token": csrf},
        )
    assert response.status_code == 204
    assert not (wheelhouse / "demo-1.0.0-py3-none-any.whl").exists()

    async with session_factory() as db:
        audit = (
            await db.execute(select(AuditEvent).where(AuditEvent.action == "wheels.delete"))
        ).scalar_one()
        assert audit.target_type == "wheelhouse"
        assert audit.target_id == "shared"
        assert audit.detail == {
            "filename": "demo-1.0.0-py3-none-any.whl",
            "package": "demo",
            "version": "1.0.0",
        }


async def test_delete_wheel_is_refused_when_an_enabled_skill_pins_it(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _wheelhouse_with_files(wheelhouse)
    await _skill(session_factory, "pinner", "demo==1.0.0")
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await client.delete(
            "/api/admin/wheels/demo-1.0.0-py3-none-any.whl",
            headers={"X-CSRF-Token": csrf},
        )
    assert response.status_code == 409
    body = response.json()["error"]
    assert body["code"] == "wheel_in_use"
    assert body["detail"] == {"skills": ["pinner"]}
    assert (wheelhouse / "demo-1.0.0-py3-none-any.whl").exists()


async def test_delete_unknown_wheel_is_a_404(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir(parents=True)
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await client.delete(
            "/api/admin/wheels/missing-1.0.0-py3-none-any.whl",
            headers={"X-CSRF-Token": csrf},
        )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "wheel_not_found"


@pytest.mark.parametrize(
    "filename",
    ["..%5Csecret.whl", "not-a-wheel.txt"],
)
async def test_delete_validates_the_filename_before_touching_the_filesystem(
    filename: str,
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir(parents=True)
    (tmp_path / "secret.whl").write_bytes(b"outside")
    application = _wheel_app(test_config, app_engine, session_factory, wheelhouse)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        csrf = await _login(client)
        response = await client.delete(
            f"/api/admin/wheels/{filename}", headers={"X-CSRF-Token": csrf}
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_wheel_filename"
    # Nothing outside (or inside) the wheelhouse was removed.
    assert (tmp_path / "secret.whl").exists()
