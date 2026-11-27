"""Admin API tests for per-project runtime settings (Python requirements).

The GET also returns the read-only dependency picture (skill breakdown,
effective union, wheelhouse-coverage hint); the coverage assertions use a
controlled offline app with a temporary wheelhouse so they never depend on
the host's real wheel directory.
"""

import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.main import build_services, create_public_app
from platform_api.security.passwords import hash_password
from platform_core.config import PlatformConfig
from platform_core.models import AuditEvent, Project, ProjectSkill, Skill, User

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}
BOB_LOGIN = {"username": "bob", "password": "BobPassword123!"}


async def _login(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return client.cookies["dshp_csrf"]


async def _project(
    session_factory: async_sessionmaker[AsyncSession], key: str = "runtime"
) -> Project:
    async with session_factory() as db:
        project = Project(key=key, name=key.upper())
        db.add(project)
        await db.commit()
        await db.refresh(project)
        return project


async def test_get_defaults_to_empty(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    project = await _project(session_factory)
    await _login(client)

    response = await client.get(f"/api/admin/projects/{project.id}/runtime")
    assert response.status_code == 200
    assert response.json() == {
        "python_requirements": "",
        "skills": [],
        "effective_requirements": "",
        "coverage_warnings": [],
        "conflicts": None,
    }


async def test_put_stores_normalised_pins_and_audits_the_diff(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    project = await _project(session_factory)
    csrf = await _login(client)
    text = "# pinned by ops\n\nanthropic==0.40.0\n  requests==2.32.3  # http client\n\n"

    response = await client.put(
        f"/api/admin/projects/{project.id}/runtime",
        headers={"X-CSRF-Token": csrf},
        json={"python_requirements": text},
    )
    assert response.status_code == 200
    normalised = "anthropic==0.40.0\nrequests==2.32.3"
    assert response.json() == {"python_requirements": normalised}

    # The GET round-trips exactly the stored, normalised text. With no skills
    # the effective union equals the manual text; coverage depends on the
    # host wheelhouse, so only its shape is asserted here (the controlled
    # offline tests below pin the exact warnings).
    listed = await client.get(f"/api/admin/projects/{project.id}/runtime")
    body = listed.json()
    assert body["python_requirements"] == normalised
    assert body["skills"] == []
    assert body["effective_requirements"] == normalised
    assert isinstance(body["coverage_warnings"], list)

    async with session_factory() as db:
        stored = await db.get(Project, project.id)
        assert stored is not None
        assert stored.python_requirements == normalised

        rows = (
            (
                await db.execute(
                    select(AuditEvent).where(AuditEvent.action == "project.runtime.update")
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].target_type == "project"
        assert rows[0].target_id == str(project.id)
        assert rows[0].detail == {"before": "", "after": normalised}


async def test_put_audit_diff_is_bounded(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    project = await _project(session_factory)
    csrf = await _login(client)
    # A long but valid pin set: every line is a distinct distribution.
    pins = "\n".join(f"package{i}==1.0.0" for i in range(120))

    response = await client.put(
        f"/api/admin/projects/{project.id}/runtime",
        headers={"X-CSRF-Token": csrf},
        json={"python_requirements": pins},
    )
    assert response.status_code == 200

    async with session_factory() as db:
        row = await db.scalar(
            select(AuditEvent).where(AuditEvent.action == "project.runtime.update")
        )
        assert row is not None
        detail = row.detail
        assert len(detail["after"]) > 2000
        assert detail["after"].startswith("package0==1.0.0\n")
        assert detail["after"].endswith("...[truncated]")


@pytest.mark.parametrize(
    "line",
    [
        "anthropic>=0.40.0",
        "anthropic==1.*",
        "https://example.com/anthropic-0.40.0.whl",
        "-e .",
        "anthropic==0.40.0 --hash=sha256:deadbeef",
    ],
)
async def test_put_rejects_invalid_lines(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    line: str,
):
    project = await _project(session_factory, "invalid")
    csrf = await _login(client)

    response = await client.put(
        f"/api/admin/projects/{project.id}/runtime",
        headers={"X-CSRF-Token": csrf},
        json={"python_requirements": f"flask==3.0.0\n{line}"},
    )
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_requirements"
    assert line in error["message"]

    # A rejected update leaves the stored value untouched.
    listed = await client.get(f"/api/admin/projects/{project.id}/runtime")
    assert listed.json()["python_requirements"] == ""


async def test_put_rejects_an_oversized_payload(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    project = await _project(session_factory, "oversize")
    csrf = await _login(client)

    response = await client.put(
        f"/api/admin/projects/{project.id}/runtime",
        headers={"X-CSRF-Token": csrf},
        json={"python_requirements": "a" * 65537},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"

    # The rejected request never reached the project row.
    listed = await client.get(f"/api/admin/projects/{project.id}/runtime")
    assert listed.json()["python_requirements"] == ""


async def test_unknown_project_is_404(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    missing = uuid.uuid4()

    got = await client.get(f"/api/admin/projects/{missing}/runtime")
    assert got.status_code == 404
    assert got.json()["error"]["code"] == "project_not_found"

    put = await client.put(
        f"/api/admin/projects/{missing}/runtime",
        headers={"X-CSRF-Token": csrf},
        json={"python_requirements": ""},
    )
    assert put.status_code == 404
    assert put.json()["error"]["code"] == "project_not_found"


async def test_non_admin_is_refused(
    app: FastAPI,
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
):
    project = await _project(session_factory)
    async with session_factory() as db:
        db.add(
            User(
                username="bob",
                password_hash=hash_password(BOB_LOGIN["password"]),
                role="user",
                must_change_password=False,
            )
        )
        await db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://dsh.example.com"
    ) as bob:
        await bob.post("/api/auth/login", json=BOB_LOGIN)
        csrf = bob.cookies["dshp_csrf"]

        got = await bob.get(f"/api/admin/projects/{project.id}/runtime")
        assert got.status_code == 403
        assert got.json()["error"]["code"] == "admin_required"

        put = await bob.put(
            f"/api/admin/projects/{project.id}/runtime",
            headers={"X-CSRF-Token": csrf},
            json={"python_requirements": ""},
        )
        assert put.status_code == 403
        assert put.json()["error"]["code"] == "admin_required"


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


async def _skill(
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
    *,
    deps_state: str = "ready",
    requirements: str = "",
    status: str = "active",
) -> Skill:
    async with session_factory() as db:
        skill = Skill(
            name=name,
            description="d",
            version="1.0.0",
            source_type="upload",
            storage_path=f"/data/skills/{name}",
            checksum="",
            deps_state=deps_state,
            requirements=requirements,
            status=status,
        )
        db.add(skill)
        await db.commit()
        await db.refresh(skill)
        return skill


async def test_get_returns_breakdown_effective_union_and_coverage(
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

    project = await _project(session_factory)
    ready = await _skill(session_factory, "ready-skill", requirements="six==1.17.0")
    pending = await _skill(session_factory, "pending-skill", deps_state="pending")
    # Enabled but inactive: excluded from both the breakdown and the union.
    inactive = await _skill(
        session_factory, "inactive-skill", requirements="rich==13.0.0", status="disabled"
    )
    # Active and ready but not granted: excluded as well.
    await _skill(session_factory, "ungranted-skill", requirements="numpy==2.0.0")
    async with session_factory() as db:
        stored = await db.get(Project, project.id)
        assert stored is not None
        stored.python_requirements = "anthropic==0.40.0"
        for skill in (ready, pending, inactive):
            db.add(ProjectSkill(project_id=project.id, skill_id=skill.id, enabled=True))
        await db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        await _login(client)
        response = await client.get(f"/api/admin/projects/{project.id}/runtime")
    assert response.status_code == 200
    body = response.json()
    assert body["python_requirements"] == "anthropic==0.40.0"
    # Breakdown: enabled ACTIVE skills ordered by name, whatever deps_state.
    assert body["skills"] == [
        {
            "name": "pending-skill",
            "deps_state": "pending",
            "requirements": "",
            "contributes": False,
        },
        {
            "name": "ready-skill",
            "deps_state": "ready",
            "requirements": "six==1.17.0",
            "contributes": True,
        },
    ]
    # The pending skill contributes nothing yet; the union dedupes and sorts.
    assert body["effective_requirements"] == "anthropic==0.40.0\nsix==1.17.0"
    # six has a staged wheel; anthropic does not.
    assert body["coverage_warnings"] == ["no compatible wheel staged for anthropic==0.40.0"]
    assert body["conflicts"] is None


async def test_get_coverage_empty_when_every_pin_is_staged(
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
    project = await _project(session_factory)
    skill = await _skill(session_factory, "six-skill", requirements="six==1.17.0")
    async with session_factory() as db:
        db.add(ProjectSkill(project_id=project.id, skill_id=skill.id, enabled=True))
        await db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        await _login(client)
        response = await client.get(f"/api/admin/projects/{project.id}/runtime")
    body = response.json()
    assert body["effective_requirements"] == "six==1.17.0"
    assert body["coverage_warnings"] == []


async def test_get_reports_pin_conflicts_in_the_gate_detail_format(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    application = _offline_app(test_config, app_engine, session_factory, tmp_path / "wheelhouse")
    project = await _project(session_factory)
    skill = await _skill(session_factory, "conflict-skill", requirements="six==1.17.0")
    async with session_factory() as db:
        stored = await db.get(Project, project.id)
        assert stored is not None
        stored.python_requirements = "six==1.16.0"
        db.add(ProjectSkill(project_id=project.id, skill_id=skill.id, enabled=True))
        await db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        await _login(client)
        response = await client.get(f"/api/admin/projects/{project.id}/runtime")
    body = response.json()
    # Same bounded detail as the enable gate and the start gate.
    assert body["conflicts"] == (
        "conflicting python requirements: six (project==1.16.0, skill:conflict-skill==1.17.0)"
    )
    # Conflicting pins are kept verbatim in the union (the gates block on them).
    assert body["effective_requirements"] == "six==1.16.0\nsix==1.17.0"


async def test_get_pending_skill_keeps_last_good_pins_but_does_not_contribute(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    admin_user: User,
    tmp_path: Path,
) -> None:
    # A ready skill retried back to pending keeps its stored pins (last-good
    # resolution) but drops out of the effective set until it resolves again.
    application = _offline_app(test_config, app_engine, session_factory, tmp_path / "wheelhouse")
    project = await _project(session_factory)
    skill = await _skill(
        session_factory, "retried-skill", deps_state="pending", requirements="six==1.17.0"
    )
    async with session_factory() as db:
        db.add(ProjectSkill(project_id=project.id, skill_id=skill.id, enabled=True))
        await db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://dsh.example.com"
    ) as client:
        await _login(client)
        response = await client.get(f"/api/admin/projects/{project.id}/runtime")
    body = response.json()
    assert body["skills"] == [
        {
            "name": "retried-skill",
            "deps_state": "pending",
            "requirements": "six==1.17.0",
            "contributes": False,
        }
    ]
    assert body["effective_requirements"] == ""
    assert body["coverage_warnings"] == []


async def test_put_response_stays_manual_only(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # The PUT contract is unchanged by the additive GET fields: the editor
    # baseline comes from the normalised manual text alone.
    project = await _project(session_factory)
    csrf = await _login(client)
    response = await client.put(
        f"/api/admin/projects/{project.id}/runtime",
        headers={"X-CSRF-Token": csrf},
        json={"python_requirements": "six==1.17.0"},
    )
    assert response.status_code == 200
    assert response.json() == {"python_requirements": "six==1.17.0"}
