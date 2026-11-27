import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError as SAIntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_core.models import (
    AuditEvent,
    Group,
    ModelRoute,
    Plugin,
    Project,
    ProjectGroup,
    ProjectModel,
    ProjectPlugin,
    ProjectQuotaPeriod,
    ProjectSkill,
    Skill,
    User,
)

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}


async def _login(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return client.cookies["dshp_csrf"]


async def test_create_project_with_quota(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    response = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={
            "key": "contract-review",
            "name": "Contract Review",
            "description": "Review contracts",
            "token_quota_monthly": 1_000_000,
            "quota_timezone": "Asia/Shanghai",
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["key"] == "contract-review"
    assert body["token_quota_monthly"] == 1_000_000


async def test_replace_project_groups_validates_weight(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    async with session_factory() as db:
        group = Group(name="reviewers")
        db.add(group)
        await db.commit()
        group_id = str(group.id)
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "p1", "name": "P1"},
    )
    project_id = created.json()["id"]

    bad = await client.put(
        f"/api/admin/projects/{project_id}/groups",
        headers={"X-CSRF-Token": csrf},
        json={"groups": [{"group_id": group_id, "weight": 11}]},
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "validation_error"

    good = await client.put(
        f"/api/admin/projects/{project_id}/groups",
        headers={"X-CSRF-Token": csrf},
        json={"groups": [{"group_id": group_id, "weight": 3}]},
    )
    assert good.status_code == 200
    assert good.json()["groups"][0]["weight"] == 3


async def test_replace_rejects_unknown_group(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "p-unknown", "name": "P"},
    )
    project_id = created.json()["id"]
    response = await client.put(
        f"/api/admin/projects/{project_id}/groups",
        headers={"X-CSRF-Token": csrf},
        json={"groups": [{"group_id": "00000000-0000-0000-0000-000000000000", "weight": 1}]},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_group"


async def test_quota_patch_updates_period(
    client: AsyncClient, admin_user: User, session_factory: async_sessionmaker[AsyncSession]
):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "p2", "name": "P2", "token_quota_monthly": 100},
    )
    project_id = created.json()["id"]
    patched = await client.patch(
        f"/api/admin/projects/{project_id}/quota",
        headers={"X-CSRF-Token": csrf},
        json={"token_quota_monthly": 500},
    )
    assert patched.status_code == 200
    # Read the period row directly: a later GET would refresh it through
    # ensure_period even if the PATCH had not touched it.
    async with session_factory() as db:
        period = (await db.execute(select(ProjectQuotaPeriod))).scalar_one()
        assert period.token_limit == 500
    detail = await client.get(f"/api/admin/projects/{project_id}")
    assert detail.json()["quota"]["token_limit"] == 500


async def test_nested_entitlements_roundtrip(
    client: AsyncClient, admin_user: User, session_factory: async_sessionmaker[AsyncSession]
):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "p3", "name": "P3"},
    )
    project_id = created.json()["id"]
    async with session_factory() as db:
        skill = Skill(
            name="s1",
            description="d",
            version="1.0.0",
            source_type="builtin",
            storage_path="/data/skills/s1",
            checksum="",
        )
        db.add(skill)
        await db.commit()
        skill_id = str(skill.id)

    added = await client.put(
        f"/api/admin/projects/{project_id}/skills",
        headers={"X-CSRF-Token": csrf},
        json={"skills": [{"skill_id": skill_id, "enabled": True}]},
    )
    assert added.status_code == 200
    assert [row["skill_id"] for row in added.json()["skills"]] == [skill_id]

    cleared = await client.put(
        f"/api/admin/projects/{project_id}/skills",
        headers={"X-CSRF-Token": csrf},
        json={"skills": []},
    )
    assert cleared.status_code == 200 and cleared.json()["skills"] == []
    async with session_factory() as db:
        assert (await db.execute(select(ProjectSkill))).scalars().all() == []


async def test_archive_project(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "p4", "name": "P4"},
    )
    project_id = created.json()["id"]
    # Archiving moved to POST /archive when DELETE became a real delete.
    assert (
        await client.post(
            f"/api/admin/projects/{project_id}/archive", headers={"X-CSRF-Token": csrf}
        )
    ).status_code == 204
    detail = await client.get(f"/api/admin/projects/{project_id}")
    assert detail.json()["status"] == "archived"


async def test_patch_rejects_null_for_a_required_field(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "p5", "name": "P5"},
    )
    project_id = created.json()["id"]
    response = await client.patch(
        f"/api/admin/projects/{project_id}",
        headers={"X-CSRF-Token": csrf},
        json={"name": None},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_field"


async def test_duplicate_project_key_is_a_conflict(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    body = {"key": "p6", "name": "P6"}
    assert (
        await client.post("/api/admin/projects", headers={"X-CSRF-Token": csrf}, json=body)
    ).status_code == 201
    again = await client.post("/api/admin/projects", headers={"X-CSRF-Token": csrf}, json=body)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "project_key_exists"


async def test_non_admin_cannot_manage_projects(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    from platform_api.security.passwords import hash_password

    async with session_factory() as db:
        db.add(User(username="bob", password_hash=hash_password("BobPassword123!"), role="user"))
        await db.commit()
    await client.post("/api/auth/login", json={"username": "bob", "password": "BobPassword123!"})
    assert (await client.get("/api/admin/projects")).status_code == 403


async def test_admin_usage_is_empty_without_records(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "usage-p", "name": "Usage P"},
    )
    response = await client.get("/api/admin/usage/report")
    assert response.status_code == 200
    body = response.json()
    assert body["rows"] == []
    assert body["series"] == []
    assert body["totals"]["calls"] == 0


async def test_invalid_quota_timezone_is_rejected(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    response = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "tz", "name": "TZ", "quota_timezone": "Mars/Base"},
    )
    assert response.status_code == 422
    # Nothing may be persisted: a stored bad zone would break every later read.
    assert (await client.get("/api/admin/projects")).json()["items"] == []


async def test_quota_patch_requires_a_value(client: AsyncClient, admin_user: User):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "p7", "name": "P7", "token_quota_monthly": 100},
    )
    project_id = created.json()["id"]
    response = await client.patch(
        f"/api/admin/projects/{project_id}/quota",
        headers={"X-CSRF-Token": csrf},
        json={},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "quota_value_required"
    detail = await client.get(f"/api/admin/projects/{project_id}")
    assert detail.json()["quota"]["token_limit"] == 100


async def test_project_creation_starts_the_current_quota_period(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "period-start", "name": "Period", "token_quota_monthly": 500},
    )
    assert created.status_code == 201
    async with session_factory() as db:
        rows = (await db.execute(select(ProjectQuotaPeriod))).scalars().all()
    assert len(rows) == 1
    assert rows[0].token_used == 0
    assert rows[0].token_limit == 500


async def test_project_reads_do_not_create_quota_periods(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    await _login(client)
    async with session_factory() as db:
        project = Project(key="read-only", name="Read Only", token_quota_monthly=900)
        db.add(project)
        await db.commit()
        project_id = project.id

    assert (await client.get("/api/admin/projects")).status_code == 200
    detail = await client.get(f"/api/admin/projects/{project_id}")
    assert detail.status_code == 200
    assert detail.json()["quota"]["token_used"] == 0
    assert detail.json()["quota"]["token_limit"] == 900

    async with session_factory() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(ProjectQuotaPeriod)
            .where(ProjectQuotaPeriod.project_id == project_id)
        )
    assert count == 0


async def test_stored_invalid_timezone_does_not_break_reads(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    created = await client.post(
        "/api/admin/projects",
        headers={"X-CSRF-Token": csrf},
        json={"key": "bad-tz", "name": "Bad TZ"},
    )
    project_id = created.json()["id"]
    # Simulate a row written before validation existed.
    async with session_factory() as db:
        await db.execute(
            update(Project)
            .where(Project.id == uuid.UUID(project_id))
            .values(quota_timezone="Mars/Base")
        )
        await db.commit()

    listed = await client.get("/api/admin/projects")
    assert listed.status_code == 200
    item = next(row for row in listed.json()["items"] if row["id"] == project_id)
    assert item["quota_timezone_valid"] is False

    detail = await client.get(f"/api/admin/projects/{project_id}")
    assert detail.status_code == 200
    assert detail.json()["quota"]["token_used"] == 0


# ---------------------------------------------------------------------------
# Catalog A5: enabling a skill is gated on deps_state and on pin conflicts
# across the prospective effective set (manual + enabled active skills).
# ---------------------------------------------------------------------------


async def _make_project(client: AsyncClient, csrf: str, key: str) -> str:
    created = await client.post(
        "/api/admin/projects", headers={"X-CSRF-Token": csrf}, json={"key": key, "name": key}
    )
    assert created.status_code == 201
    return created.json()["id"]


async def _make_skill(
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
    *,
    requirements: str = "",
    deps_state: str = "none",
    status: str = "active",
) -> str:
    async with session_factory() as db:
        skill = Skill(
            name=name,
            version="1.0.0",
            storage_path=f"/data/skills/{name}/1.0.0",
            requirements=requirements,
            deps_state=deps_state,
            status=status,
        )
        db.add(skill)
        await db.commit()
        return str(skill.id)


async def _set_manual(
    session_factory: async_sessionmaker[AsyncSession], project_id: str, text: str
) -> None:
    async with session_factory() as db:
        project = await db.get(Project, uuid.UUID(project_id))
        project.python_requirements = text
        await db.commit()


async def _put_skills(client: AsyncClient, csrf: str, project_id: str, skills: list[dict]):
    return await client.put(
        f"/api/admin/projects/{project_id}/skills",
        headers={"X-CSRF-Token": csrf},
        json={"skills": skills},
    )


@pytest.mark.parametrize("deps_state", ["pending", "error"])
async def test_enable_not_ready_skill_is_rejected(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    deps_state: str,
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, f"gate-{deps_state}")
    skill_id = await _make_skill(
        session_factory, f"busy-{deps_state}", requirements="six==1.17.0", deps_state=deps_state
    )
    response = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}]
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "skill_deps_not_ready"
    assert f"busy-{deps_state}" in response.json()["error"]["message"]
    # Nothing was persisted: the rejected enable must not add the edge.
    detail = await client.get(f"/api/admin/projects/{project_id}")
    assert detail.json()["skills"] == []


async def test_enable_ready_skill_compatible_is_allowed(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-ready")
    await _set_manual(session_factory, project_id, "six==1.17.0")
    skill_id = await _make_skill(
        session_factory, "ready-skill", requirements="Foo_Bar==2.0", deps_state="ready"
    )
    response = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}]
    )
    assert response.status_code == 200
    assert [row["skill_id"] for row in response.json()["skills"]] == [skill_id]


async def test_enable_none_skill_is_allowed(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-none")
    skill_id = await _make_skill(session_factory, "plain-skill", requirements="", deps_state="none")
    response = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}]
    )
    assert response.status_code == 200


async def test_enable_skill_conflicting_with_manual_is_rejected(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-conflict")
    await _set_manual(session_factory, project_id, "foo==1.0")
    skill_id = await _make_skill(
        session_factory, "conflict-skill", requirements="foo==2.0", deps_state="ready"
    )
    response = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}]
    )
    assert response.status_code == 409
    body = response.json()["error"]
    assert body["code"] == "requirements_conflict"
    # The message names the package and both sources (manual + skill).
    assert "foo" in body["message"]
    assert "project" in body["message"]
    assert "skill:conflict-skill" in body["message"]
    detail = await client.get(f"/api/admin/projects/{project_id}")
    assert detail.json()["skills"] == []


async def test_enable_two_skills_conflicting_with_each_other_is_rejected(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-skill-conflict")
    a_id = await _make_skill(
        session_factory, "skill-a", requirements="foo==1.0", deps_state="ready"
    )
    b_id = await _make_skill(
        session_factory, "skill-b", requirements="foo==2.0", deps_state="ready"
    )
    response = await _put_skills(
        client,
        csrf,
        project_id,
        [{"skill_id": a_id, "enabled": True}, {"skill_id": b_id, "enabled": True}],
    )
    assert response.status_code == 409
    body = response.json()["error"]
    assert body["code"] == "requirements_conflict"
    assert "skill:skill-a" in body["message"]
    assert "skill:skill-b" in body["message"]


async def test_enable_skill_with_identical_manual_pin_is_allowed(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-dedupe")
    await _set_manual(session_factory, project_id, "foo==1.0")
    # Same pin, different spelling: PEP 503 normalisation makes it a duplicate,
    # not a conflict.
    skill_id = await _make_skill(
        session_factory, "same-pin", requirements="Foo==1.0", deps_state="ready"
    )
    response = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}]
    )
    assert response.status_code == 200


async def test_enable_skill_pep440_equivalent_to_manual_is_allowed(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-pep440")
    # Auto-pin takes versions from wheel filenames (0.5); manual text may spell
    # the same version 0.5.0. PEP 440 equality must not raise a false conflict.
    await _set_manual(session_factory, project_id, "foo==0.5")
    skill_id = await _make_skill(
        session_factory, "equiv-pin", requirements="foo==0.5.0", deps_state="ready"
    )
    response = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}]
    )
    assert response.status_code == 200


async def test_disable_ready_skill_is_allowed(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-disable")
    skill_id = await _make_skill(
        session_factory, "to-disable", requirements="six==1.17.0", deps_state="ready"
    )
    assert (
        await _put_skills(client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}])
    ).status_code == 200
    disabled = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": False}]
    )
    assert disabled.status_code == 200
    assert disabled.json()["skills"][0]["enabled"] is False


async def test_disable_skill_that_became_pending_is_allowed(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-disable-pending")
    skill_id = await _make_skill(
        session_factory, "was-ready", requirements="six==1.17.0", deps_state="ready"
    )
    assert (
        await _put_skills(client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}])
    ).status_code == 200
    # An admin retry drops the already-enabled skill back to pending. Disabling
    # it must still be allowed (the deps gate only applies to newly enabling).
    async with session_factory() as db:
        skill = await db.get(Skill, uuid.UUID(skill_id))
        skill.deps_state = "pending"
        await db.commit()
    disabled = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": False}]
    )
    assert disabled.status_code == 200
    assert disabled.json()["skills"][0]["enabled"] is False


async def test_reenable_already_enabled_pending_skill_is_not_gated(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-keep-pending")
    skill_id = await _make_skill(
        session_factory, "stay-enabled", requirements="six==1.17.0", deps_state="ready"
    )
    assert (
        await _put_skills(client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}])
    ).status_code == 200
    async with session_factory() as db:
        skill = await db.get(Skill, uuid.UUID(skill_id))
        skill.deps_state = "pending"
        await db.commit()
    # Restating an already-enabled skill does not re-run the deps gate; the
    # pending skill is simply excluded from the effective set at start.
    kept = await _put_skills(client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}])
    assert kept.status_code == 200


async def test_pure_disable_allowed_despite_manual_internal_conflict(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-disable-manual-conflict")
    # Enable an unrelated skill while the manual text is still empty.
    skill_id = await _make_skill(
        session_factory, "unrelated", requirements="bar==1.0", deps_state="ready"
    )
    assert (
        await _put_skills(client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}])
    ).status_code == 200
    # The runtime endpoint accepts an internally-conflicting manual text; the
    # start gate is the safety net for it, not the skills PUT.
    await _set_manual(session_factory, project_id, "foo==1.0\nfoo==2.0")
    # A pure disable is not an enable, so the pre-existing manual conflict must
    # not block it (spec §4.3 ties the 409 to "project skill enable").
    disabled = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": False}]
    )
    assert disabled.status_code == 200
    assert disabled.json()["skills"][0]["enabled"] is False


async def test_enable_still_surfaces_manual_internal_conflict(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-enable-manual-conflict")
    await _set_manual(session_factory, project_id, "foo==1.0\nfoo==2.0")
    skill_id = await _make_skill(
        session_factory, "compatible", requirements="bar==1.0", deps_state="ready"
    )
    # An enable DOES run the prospective-set check, so the broken manual set is
    # surfaced even though the new skill itself is compatible.
    response = await _put_skills(
        client, csrf, project_id, [{"skill_id": skill_id, "enabled": True}]
    )
    assert response.status_code == 409
    body = response.json()["error"]
    assert body["code"] == "requirements_conflict"
    assert "foo" in body["message"]
    assert "project" in body["message"]
    detail = await client.get(f"/api/admin/projects/{project_id}")
    assert detail.json()["skills"] == []


async def test_disabling_conflicting_skill_clears_conflict_for_later_enable(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-clear-conflict")
    # Enable a skill while manual is empty, then make manual conflict with it.
    conflict_id = await _make_skill(
        session_factory, "conflicting", requirements="foo==2.0", deps_state="ready"
    )
    assert (
        await _put_skills(client, csrf, project_id, [{"skill_id": conflict_id, "enabled": True}])
    ).status_code == 200
    await _set_manual(session_factory, project_id, "foo==1.0")
    compatible_id = await _make_skill(
        session_factory, "compatible-after", requirements="bar==1.0", deps_state="ready"
    )
    # Disabling the conflicting skill is a pure disable: allowed, and it removes
    # the conflict source from the effective set.
    disabled = await _put_skills(
        client, csrf, project_id, [{"skill_id": conflict_id, "enabled": False}]
    )
    assert disabled.status_code == 200
    # A subsequent enable of a compatible skill now succeeds: the prospective
    # effective set (manual foo==1.0 + bar==1.0) is conflict-free.
    enabled = await _put_skills(
        client, csrf, project_id, [{"skill_id": compatible_id, "enabled": True}]
    )
    assert enabled.status_code == 200
    assert [row["skill_id"] for row in enabled.json()["skills"]] == [compatible_id]


async def _count_skills_replaced_audits(
    session_factory: async_sessionmaker[AsyncSession], project_id: str
) -> int:
    async with session_factory() as db:
        return (
            await db.execute(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.action == "project.skills_replaced",
                    AuditEvent.target_id == project_id,
                )
            )
        ).scalar_one()


async def test_conflicting_enable_keeps_existing_grants_and_writes_no_audit(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "gate-rollback")
    await _set_manual(session_factory, project_id, "foo==1.0")
    compatible_id = await _make_skill(
        session_factory, "compatible", requirements="bar==1.0", deps_state="ready"
    )
    conflicting_id = await _make_skill(
        session_factory, "conflicting", requirements="foo==2.0", deps_state="ready"
    )
    # Pre-enable a compatible skill so the grant set is non-empty: starting from
    # an empty set, a rejected enable that wrongly cleared grants would look
    # identical to a correct rejection.
    assert (
        await _put_skills(client, csrf, project_id, [{"skill_id": compatible_id, "enabled": True}])
    ).status_code == 200
    assert await _count_skills_replaced_audits(session_factory, project_id) == 1
    # Keeping compatible and adding conflicting must 409 on the foo conflict.
    response = await _put_skills(
        client,
        csrf,
        project_id,
        [
            {"skill_id": compatible_id, "enabled": True},
            {"skill_id": conflicting_id, "enabled": True},
        ],
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "requirements_conflict"
    # Contract: a rejected enable preserves the existing grants — the original
    # edge stays enabled and the conflicting skill is not added.
    detail = await client.get(f"/api/admin/projects/{project_id}")
    skills = detail.json()["skills"]
    assert [row["skill_id"] for row in skills] == [compatible_id]
    assert skills[0]["enabled"] is True
    # No skills_replaced audit row was written for the rejected PUT.
    assert await _count_skills_replaced_audits(session_factory, project_id) == 1


# ---------------------------------------------------------------------------
# Atomic grants endpoint: all four edge sets in one transaction
# ---------------------------------------------------------------------------


async def _make_group(session_factory: async_sessionmaker[AsyncSession], name: str) -> str:
    async with session_factory() as db:
        group = Group(name=name)
        db.add(group)
        await db.commit()
        return str(group.id)


async def _make_plugin(
    session_factory: async_sessionmaker[AsyncSession],
    package_name: str,
    *,
    status: str = "active",
    acquisition_state: str = "ready",
) -> str:
    async with session_factory() as db:
        plugin = Plugin(
            package_name=package_name,
            display_name=package_name,
            version="1.0.0",
            status=status,
            acquisition_state=acquisition_state,
            acquisition_stage="ready" if acquisition_state == "ready" else "fetch",
            storage_path="",
            bundle_entry="",
            checksum="",
        )
        db.add(plugin)
        await db.commit()
        return str(plugin.id)


async def _make_model(session_factory: async_sessionmaker[AsyncSession], key: str) -> str:
    async with session_factory() as db:
        route = ModelRoute(
            key=key,
            display_name=key,
            protocol="openai-chat",
            upstream_base_url="https://example.test",
            upstream_model_id=key,
            context_window=4096,
            max_output_tokens=1024,
        )
        db.add(route)
        await db.commit()
        return str(route.id)


async def _seed_edges(
    session_factory: async_sessionmaker[AsyncSession],
    project_id: str,
    *,
    groups: list[tuple[str, int]] | None = None,
    skills: list[tuple[str, bool, str | None]] | None = None,
    plugins: list[tuple[str, bool, dict[str, object]]] | None = None,
    models: list[tuple[str, bool, int]] | None = None,
) -> None:
    pid = uuid.UUID(project_id)
    async with session_factory() as db:
        for group_id, weight in groups or []:
            db.add(ProjectGroup(project_id=pid, group_id=uuid.UUID(group_id), weight=weight))
        for skill_id, enabled, pinned in skills or []:
            db.add(
                ProjectSkill(
                    project_id=pid,
                    skill_id=uuid.UUID(skill_id),
                    enabled=enabled,
                    pinned_version=pinned,
                )
            )
        for plugin_id, enabled, config in plugins or []:
            db.add(
                ProjectPlugin(
                    project_id=pid,
                    plugin_id=uuid.UUID(plugin_id),
                    enabled=enabled,
                    config=config,
                )
            )
        for model_route_id, enabled, order in models or []:
            db.add(
                ProjectModel(
                    project_id=pid,
                    model_route_id=uuid.UUID(model_route_id),
                    enabled=enabled,
                    display_order=order,
                )
            )
        await db.commit()


async def _edge_snapshot(
    session_factory: async_sessionmaker[AsyncSession], project_id: str
) -> dict[str, list[tuple[object, ...]]]:
    """Read every edge row directly, so a partial write is visible as a diff."""
    pid = uuid.UUID(project_id)
    async with session_factory() as db:
        groups = (
            await db.execute(
                select(ProjectGroup.group_id, ProjectGroup.weight).where(
                    ProjectGroup.project_id == pid
                )
            )
        ).all()
        skills = (
            await db.execute(
                select(
                    ProjectSkill.skill_id,
                    ProjectSkill.enabled,
                    ProjectSkill.pinned_version,
                ).where(ProjectSkill.project_id == pid)
            )
        ).all()
        plugins = (
            await db.execute(
                select(
                    ProjectPlugin.plugin_id,
                    ProjectPlugin.enabled,
                    ProjectPlugin.config,
                ).where(ProjectPlugin.project_id == pid)
            )
        ).all()
        models = (
            await db.execute(
                select(
                    ProjectModel.model_route_id,
                    ProjectModel.enabled,
                    ProjectModel.display_order,
                ).where(ProjectModel.project_id == pid)
            )
        ).all()
    return {
        "groups": sorted((row[0], row[1]) for row in groups),
        "skills": sorted((row[0], row[1], row[2]) for row in skills),
        "plugins": sorted(
            (row[0], row[1], json.dumps(row[2], sort_keys=True)) for row in plugins
        ),
        "models": sorted((row[0], row[1], row[2]) for row in models),
    }


async def _put_grants(
    client: AsyncClient, csrf: str, project_id: str, payload: dict[str, object]
):
    return await client.put(
        f"/api/admin/projects/{project_id}/grants",
        headers={"X-CSRF-Token": csrf},
        json=payload,
    )


async def _grant_atoms(
    session_factory: async_sessionmaker[AsyncSession], prefix: str
) -> dict[str, str]:
    return {
        "group": await _make_group(session_factory, f"{prefix}-group"),
        "skill": await _make_skill(session_factory, f"{prefix}-skill", deps_state="ready"),
        "plugin": await _make_plugin(session_factory, f"@acme/{prefix}-plugin"),
        "model": await _make_model(session_factory, f"{prefix}-model"),
    }


def _valid_grants(atoms: dict[str, str]) -> dict[str, list[dict[str, object]]]:
    return {
        "groups": [{"group_id": atoms["group"], "weight": 1}],
        "skills": [{"skill_id": atoms["skill"], "enabled": True}],
        "plugins": [{"plugin_id": atoms["plugin"], "enabled": True}],
        "models": [{"model_route_id": atoms["model"], "enabled": True}],
    }


async def test_replace_grants_writes_all_four_lists_and_audits_before_after(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "grants-all")
    group_id = await _make_group(session_factory, "grants-group")
    skill_id = await _make_skill(session_factory, "grants-skill", deps_state="none")
    plugin_id = await _make_plugin(session_factory, "@acme/grants-plugin")
    model_id = await _make_model(session_factory, "grants-model")

    response = await _put_grants(
        client,
        csrf,
        project_id,
        {
            "groups": [{"group_id": group_id, "weight": 4}],
            "skills": [{"skill_id": skill_id, "enabled": True}],
            "plugins": [{"plugin_id": plugin_id, "enabled": True, "config": {"mode": "on"}}],
            "models": [{"model_route_id": model_id, "enabled": True, "display_order": 3}],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["groups"] == [{"group_id": group_id, "weight": 4}]
    assert [row["skill_id"] for row in body["skills"]] == [skill_id]
    assert body["plugins"][0]["config"] == {"mode": "on"}
    assert body["models"] == [
        {"model_route_id": model_id, "enabled": True, "display_order": 3}
    ]

    async with session_factory() as db:
        audit = (
            await db.execute(
                select(AuditEvent).where(AuditEvent.action == "project.grants_replaced")
            )
        ).scalar_one()
    assert audit.target_type == "project"
    assert audit.target_id == project_id
    # Every list carries its before (ids) and after (edge shape) state.
    assert audit.detail["groups"] == {
        "before": [],
        "after": [{"group_id": group_id, "weight": 4}],
    }
    assert audit.detail["skills"] == {
        "before": [],
        "after": [{"skill_id": skill_id, "enabled": True, "pinned_version": None}],
    }
    assert audit.detail["plugins"] == {
        "before": [],
        "after": [{"plugin_id": plugin_id, "enabled": True, "config": {"mode": "on"}}],
    }
    assert audit.detail["models"] == {
        "before": [],
        "after": [{"model_route_id": model_id, "enabled": True, "display_order": 3}],
    }


async def test_grants_skill_gate_409_leaves_every_other_list_unchanged(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    """A rejected save must roll back groups/plugins/models, not just skills."""
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "grants-atomic")
    old_group = await _make_group(session_factory, "atomic-old-group")
    new_group = await _make_group(session_factory, "atomic-new-group")
    ready_skill = await _make_skill(session_factory, "atomic-ready", deps_state="ready")
    busy_skill = await _make_skill(session_factory, "atomic-busy", deps_state="pending")
    old_plugin = await _make_plugin(session_factory, "@acme/atomic-old-plugin")
    new_plugin = await _make_plugin(session_factory, "@acme/atomic-new-plugin")
    old_model = await _make_model(session_factory, "atomic-old-model")
    new_model = await _make_model(session_factory, "atomic-new-model")
    await _seed_edges(
        session_factory,
        project_id,
        groups=[(old_group, 2)],
        skills=[(ready_skill, True, None)],
        plugins=[(old_plugin, True, {"keep": True})],
        models=[(old_model, True, 1)],
    )
    before = await _edge_snapshot(session_factory, project_id)

    response = await _put_grants(
        client,
        csrf,
        project_id,
        {
            # Each of these other lists is a real change; none may be applied.
            "groups": [{"group_id": new_group, "weight": 9}],
            "skills": [
                {"skill_id": ready_skill, "enabled": True},
                {"skill_id": busy_skill, "enabled": True},
            ],
            "plugins": [{"plugin_id": new_plugin, "enabled": True}],
            "models": [{"model_route_id": new_model, "enabled": True, "display_order": 7}],
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "skill_deps_not_ready"

    after = await _edge_snapshot(session_factory, project_id)
    # Row-by-row before/after, not a status-code check: the whole save rolled
    # back. Each explicit assertion names the list that would have drifted.
    assert after == before
    assert after["groups"] == [(uuid.UUID(old_group), 2)]
    assert after["skills"] == [(uuid.UUID(ready_skill), True, None)]
    assert after["plugins"] == [
        (uuid.UUID(old_plugin), True, json.dumps({"keep": True}, sort_keys=True))
    ]
    assert after["models"] == [(uuid.UUID(old_model), True, 1)]
    async with session_factory() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.action == "project.grants_replaced")
        )
    assert count == 0


@pytest.mark.parametrize(
    ("field", "code"),
    [
        ("groups", "duplicate_group"),
        ("skills", "duplicate_skill"),
        ("plugins", "duplicate_plugin"),
        ("models", "duplicate_model"),
    ],
)
async def test_grants_reject_duplicate_ids_before_any_write(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    field: str,
    code: str,
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, f"dup-{field}")
    atoms = await _grant_atoms(session_factory, f"dup-{field}")
    # A pre-existing edge set so a wrongly applied write is visible.
    seed_group = await _make_group(session_factory, f"dup-{field}-old")
    await _seed_edges(session_factory, project_id, groups=[(seed_group, 3)])
    before = await _edge_snapshot(session_factory, project_id)

    payload = _valid_grants(atoms)
    duplicate = payload[field][0]
    payload[field] = [duplicate, duplicate]
    response = await _put_grants(client, csrf, project_id, payload)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == code
    assert await _edge_snapshot(session_factory, project_id) == before


@pytest.mark.parametrize(
    ("field", "code", "id_field"),
    [
        ("groups", "unknown_group", "group_id"),
        ("skills", "unknown_skill", "skill_id"),
        ("plugins", "unknown_plugin", "plugin_id"),
        ("models", "unknown_model", "model_route_id"),
    ],
)
async def test_grants_reject_unknown_ids_before_any_write(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    field: str,
    code: str,
    id_field: str,
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, f"unknown-{field}")
    atoms = await _grant_atoms(session_factory, f"unknown-{field}")
    seed_group = await _make_group(session_factory, f"unknown-{field}-old")
    await _seed_edges(session_factory, project_id, groups=[(seed_group, 3)])
    before = await _edge_snapshot(session_factory, project_id)

    payload = _valid_grants(atoms)
    entry: dict[str, object] = {id_field: str(uuid.uuid4())}
    if field == "groups":
        entry["weight"] = 1
    else:
        entry["enabled"] = True
    payload[field] = [entry]
    response = await _put_grants(client, csrf, project_id, payload)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == code
    assert await _edge_snapshot(session_factory, project_id) == before


async def test_grants_reject_a_disabled_plugin_and_write_nothing(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "grants-disabled-plugin")
    old_group = await _make_group(session_factory, "disabled-old-group")
    new_group = await _make_group(session_factory, "disabled-new-group")
    disabled_plugin = await _make_plugin(
        session_factory, "@acme/disabled-grant", status="disabled", acquisition_state="ready"
    )
    await _seed_edges(session_factory, project_id, groups=[(old_group, 2)])
    before = await _edge_snapshot(session_factory, project_id)

    response = await _put_grants(
        client,
        csrf,
        project_id,
        {
            "groups": [{"group_id": new_group, "weight": 6}],
            "skills": [],
            "plugins": [{"plugin_id": disabled_plugin, "enabled": True}],
            "models": [],
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_disabled"
    assert await _edge_snapshot(session_factory, project_id) == before


async def test_grants_integrity_error_rolls_back_every_list(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    """The flush backstop (a raced catalog delete) must undo every list."""
    csrf = await _login(client)
    project_id = await _make_project(client, csrf, "grants-race")
    old_group = await _make_group(session_factory, "race-old-group")
    new_group = await _make_group(session_factory, "race-new-group")
    plugin_id = await _make_plugin(session_factory, "@acme/race-plugin")
    await _seed_edges(session_factory, project_id, groups=[(old_group, 2)])
    before = await _edge_snapshot(session_factory, project_id)

    # Inject the FK/PK failure a concurrent catalog delete raises at the
    # endpoint's single flush, after every list has been staged.
    original_flush = AsyncSession.flush
    tripped = {"once": False}

    async def fail_first_edge_flush(
        self: AsyncSession, *args: object, **kwargs: object
    ) -> None:
        if not tripped["once"] and self.new:
            tripped["once"] = True
            raise SAIntegrityError("INSERT", {}, Exception("concurrent delete"))
        await original_flush(self, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "flush", fail_first_edge_flush)
    response = await _put_grants(
        client,
        csrf,
        project_id,
        {
            "groups": [{"group_id": new_group, "weight": 8}],
            "skills": [],
            "plugins": [{"plugin_id": plugin_id, "enabled": True}],
            "models": [],
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "plugin_grant_conflict"
    # The group replacement was rolled back with the failed plugin insert.
    assert await _edge_snapshot(session_factory, project_id) == before


async def test_grants_require_an_existing_active_project(
    client: AsyncClient,
    admin_user: User,
):
    csrf = await _login(client)
    empty = {"groups": [], "skills": [], "plugins": [], "models": []}

    missing = await _put_grants(client, csrf, str(uuid.uuid4()), empty)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "project_not_found"

    project_id = await _make_project(client, csrf, "grants-archived")
    archived = await client.post(
        f"/api/admin/projects/{project_id}/archive", headers={"X-CSRF-Token": csrf}
    )
    assert archived.status_code == 204
    rejected = await _put_grants(client, csrf, project_id, empty)
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "project_archived"
