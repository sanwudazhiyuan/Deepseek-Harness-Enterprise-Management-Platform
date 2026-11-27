"""Admin usage report: totals, buckets, filters, and grouping.

Seeded timestamps are UTC instants chosen around the Asia/Shanghai day boundary
(local = UTC + 8h), so a regression in the bucketing expression shows up as a
record landing in the wrong bucket.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.security.passwords import hash_password
from platform_core.models import Group, Instance, ModelRoute, Project, UsageRecord, User

ADMIN_LOGIN = {"username": "admin", "password": "AdminPassword123!"}


async def _login(client: AsyncClient) -> str:
    await client.post("/api/auth/login", json=ADMIN_LOGIN)
    return client.cookies["dshp_csrf"]


class Seeded:
    def __init__(self, alpha: Project, beta: Project, one: ModelRoute, two: ModelRoute):
        self.alpha = alpha
        self.beta = beta
        self.one = one
        self.two = two


async def _seed(session_factory: async_sessionmaker[AsyncSession]) -> Seeded:
    async with session_factory() as db:
        group = Group(name="usage-group")
        db.add(group)
        await db.flush()
        user = User(
            username="usage-user",
            password_hash=hash_password("UsagePassword123!"),
            role="user",
            must_change_password=False,
        )
        alpha = Project(key="alpha", name="Alpha")
        beta = Project(key="beta", name="Beta")
        db.add_all([user, alpha, beta])
        await db.flush()
        instance_alpha = Instance(
            public_id=uuid.uuid4(), user_id=user.id, project_id=alpha.id, group_id=group.id
        )
        instance_beta = Instance(
            public_id=uuid.uuid4(), user_id=user.id, project_id=beta.id, group_id=group.id
        )
        one = ModelRoute(
            key="m-one",
            display_name="Model One",
            protocol="openai-chat",
            upstream_base_url="https://example.test",
            upstream_model_id="up-one",
            context_window=1024,
            max_output_tokens=16,
        )
        two = ModelRoute(
            key="m-two",
            display_name="Model Two",
            protocol="openai-chat",
            upstream_base_url="https://example.test",
            upstream_model_id="up-two",
            context_window=1024,
            max_output_tokens=16,
        )
        db.add_all([instance_alpha, instance_beta, one, two])
        await db.flush()

        # (route, project, instance, UTC instant, quota tokens, status)
        records = [
            (one, alpha, instance_alpha, datetime(2026, 11, 20, 2, 0, tzinfo=UTC), 100, "ok"),
            # 16:30 UTC is 00:30 on the NEXT local day.
            (one, alpha, instance_alpha, datetime(2026, 11, 20, 16, 30, tzinfo=UTC), 50, "error"),
            (two, beta, instance_beta, datetime(2026, 11, 21, 3, 0, tzinfo=UTC), 200, "ok"),
            # 15:00 UTC is 23:00 the previous local day: outside the range below.
            (two, beta, instance_beta, datetime(2026, 11, 18, 15, 0, tzinfo=UTC), 10, "ok"),
        ]
        for index, (route, project, instance, when, tokens, status) in enumerate(records):
            db.add(
                UsageRecord(
                    request_id=f"usage-{index}",
                    instance_id=instance.id,
                    user_id=user.id,
                    project_id=project.id,
                    group_id=group.id,
                    model_route_id=route.id,
                    model_id=route.key,
                    quota_tokens=tokens,
                    input_tokens=tokens,
                    status=status,
                    created_at=when,
                )
            )
        await db.commit()
        return Seeded(alpha, beta, one, two)


async def test_report_totals_rows_and_buckets(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    await _seed(session_factory)
    await _login(client)
    response = await client.get(
        "/api/admin/usage/report", params={"from": "2026-11-19", "to": "2026-11-21"}
    )
    assert response.status_code == 200
    body = response.json()

    assert body["meta"] == {
        "from": "2026-11-19",
        "to": "2026-11-21",
        "bucket": "day",
        "timezone": "Asia/Shanghai",
        "group_by": "model",
    }
    assert body["buckets"] == ["2026-11-19", "2026-11-20", "2026-11-21"]
    totals = body["totals"]
    assert totals["calls"] == 3
    assert totals["ok_calls"] == 2
    assert totals["failures"] == 1
    assert totals["quota_tokens"] == 350
    assert totals["input_tokens"] == 350
    assert totals["avg_quota_tokens"] == 175.0

    # Sorted by calls descending, not by tokens.
    assert [row["key"] for row in body["rows"]] == ["m-one", "m-two"]
    one, two = body["rows"]
    assert one["calls"] == 2 and one["failures"] == 1 and one["quota_tokens"] == 150
    assert one["share"] == 0.4286
    assert two["calls"] == 1 and two["quota_tokens"] == 200 and two["share"] == 0.5714

    # The 16:30 UTC record belongs to the next local day.
    series = {item["key"]: item for item in body["series"]}
    assert series["m-one"]["calls"] == [0, 1, 1]
    assert series["m-one"]["quota_tokens"] == [0, 100, 50]
    assert series["m-two"]["calls"] == [0, 0, 1]


async def test_report_filters_by_project_and_model_key(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    seeded = await _seed(session_factory)
    await _login(client)
    params = [("from", "2026-11-20"), ("to", "2026-11-21")]

    by_project = await client.get(
        "/api/admin/usage/report",
        params=[*params, ("project_id", str(seeded.alpha.id))],
    )
    assert by_project.status_code == 200
    assert [row["key"] for row in by_project.json()["rows"]] == ["m-one"]
    assert by_project.json()["totals"]["quota_tokens"] == 150

    by_model = await client.get(
        "/api/admin/usage/report", params=[*params, ("model_key", "m-two")]
    )
    assert by_model.status_code == 200
    assert [row["key"] for row in by_model.json()["rows"]] == ["m-two"]

    # Both filters at once are an AND, not a union.
    empty = await client.get(
        "/api/admin/usage/report",
        params=[*params, ("project_id", str(seeded.alpha.id)), ("model_key", "m-two")],
    )
    assert empty.status_code == 200
    assert empty.json()["rows"] == []


async def test_report_groups_by_project_with_uuid_keys(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    seeded = await _seed(session_factory)
    await _login(client)
    response = await client.get(
        "/api/admin/usage/report",
        params={"from": "2026-11-20", "to": "2026-11-21", "group_by": "project"},
    )
    assert response.status_code == 200
    rows = response.json()["rows"]
    assert [row["label"] for row in rows] == ["alpha", "beta"]
    # The key round-trips into the project_id filter.
    assert [row["key"] for row in rows] == [str(seeded.alpha.id), str(seeded.beta.id)]

    by_key = await client.get(
        "/api/admin/usage/report",
        params=[
            ("from", "2026-11-20"),
            ("to", "2026-11-21"),
            ("group_by", "project"),
            ("project_id", str(seeded.beta.id)),
        ],
    )
    assert [row["label"] for row in by_key.json()["rows"]] == ["beta"]


async def test_report_uses_hour_buckets_for_a_two_day_range(
    client: AsyncClient,
    admin_user: User,
    session_factory: async_sessionmaker[AsyncSession],
):
    await _seed(session_factory)
    await _login(client)
    response = await client.get(
        "/api/admin/usage/report", params={"from": "2026-11-21", "to": "2026-11-21"}
    )
    body = response.json()
    assert body["meta"]["bucket"] == "hour"
    assert len(body["buckets"]) == 24
    assert body["buckets"][0] == "2026-11-21 00:00"
    series = {item["key"]: item for item in body["series"]}
    by_bucket = dict(zip(body["buckets"], series["m-one"]["calls"], strict=True))
    assert by_bucket["2026-11-21 00:00"] == 1
    assert sum(series["m-two"]["calls"]) == 1


@pytest.mark.parametrize(
    ("params", "detail"),
    [
        ({"from": "2026-11-21", "to": "2026-11-20"}, "not be earlier"),
        ({"from": "2025-01-01", "to": "2026-11-20"}, "must not exceed"),
    ],
)
async def test_report_rejects_bad_ranges(
    client: AsyncClient,
    admin_user: User,
    params: dict[str, str],
    detail: str,
):
    await _login(client)
    response = await client.get("/api/admin/usage/report", params=params)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_field"
    assert detail in response.json()["error"]["message"]


async def test_report_rejects_an_unknown_grouping(client: AsyncClient, admin_user: User):
    await _login(client)
    response = await client.get("/api/admin/usage/report", params={"group_by": "user"})
    assert response.status_code == 422


async def test_report_rejects_unknown_filters(client: AsyncClient, admin_user: User):
    await _login(client)
    params = [("from", "2026-11-20"), ("to", "2026-11-21")]
    unknown_project = await client.get(
        "/api/admin/usage/report", params=[*params, ("project_id", str(uuid.uuid4()))]
    )
    assert unknown_project.status_code == 400
    assert "unknown project_id" in unknown_project.json()["error"]["message"]

    unknown_model = await client.get(
        "/api/admin/usage/report", params=[*params, ("model_key", "nope")]
    )
    assert unknown_model.status_code == 400
    assert "unknown model_key" in unknown_model.json()["error"]["message"]


async def test_report_requires_an_admin(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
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
    assert (await client.get("/api/admin/usage/report")).status_code == 403