"""PostgreSQL branch of the usage report's bucket expression.

The API suite runs on SQLite, where ``date_trunc``/``AT TIME ZONE`` do not
exist and the service falls back to ``strftime`` with a fixed offset. This
module exercises the production expression and asserts the labels against
hardcoded expectations, so the two branches cannot drift unnoticed.

Requires ``DSHP_TEST_DATABASE_URL`` (a dedicated, empty database). The schema is
created for the test and dropped again, leaving the database empty for the
other integration modules.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from platform_api.services.usage_report import build_usage_report
from platform_core.db import Base
from platform_core.models import Group, Instance, ModelRoute, Project, UsageRecord, User

pytestmark = pytest.mark.integration

_raw_database_url = os.environ.get("DSHP_TEST_DATABASE_URL")
if _raw_database_url is None:
    pytest.skip("DSHP_TEST_DATABASE_URL not set", allow_module_level=True)
assert _raw_database_url is not None
TEST_DATABASE_URL: str = _raw_database_url


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine(TEST_DATABASE_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            yield db
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


async def _seed(db: AsyncSession) -> ModelRoute:
    group = Group(name="usage-pg-group")
    user = User(username="usage-pg-user", password_hash="x", role="user")
    project = Project(key="usage-pg", name="Usage PG")
    db.add_all([group, user, project])
    await db.flush()
    instance = Instance(
        public_id=uuid.uuid4(), user_id=user.id, project_id=project.id, group_id=group.id
    )
    route = ModelRoute(
        key="m-pg",
        display_name="Model PG",
        protocol="openai-chat",
        upstream_base_url="https://example.test",
        upstream_model_id="up-pg",
        context_window=1024,
        max_output_tokens=16,
    )
    db.add_all([instance, route])
    await db.flush()
    db.add_all(
        [
            UsageRecord(
                request_id="pg-1",
                instance_id=instance.id,
                user_id=user.id,
                project_id=project.id,
                group_id=group.id,
                model_route_id=route.id,
                model_id=route.key,
                quota_tokens=100,
                created_at=datetime(2026, 11, 20, 2, 0, tzinfo=UTC),
            ),
            # 16:30 UTC is 00:30 on the next Asia/Shanghai day.
            UsageRecord(
                request_id="pg-2",
                instance_id=instance.id,
                user_id=user.id,
                project_id=project.id,
                group_id=group.id,
                model_route_id=route.id,
                model_id=route.key,
                quota_tokens=50,
                created_at=datetime(2026, 11, 20, 16, 30, tzinfo=UTC),
            ),
        ]
    )
    await db.commit()
    return route


async def test_day_buckets_use_the_shanghai_boundary(session):
    await _seed(session)
    report = await build_usage_report(
        session, start=date(2026, 11, 19), end=date(2026, 11, 21)
    )
    assert report["meta"]["bucket"] == "day"
    assert report["buckets"] == ["2026-11-19", "2026-11-20", "2026-11-21"]
    series = report["series"][0]
    assert series["key"] == "m-pg"
    assert series["calls"] == [0, 1, 1]
    assert series["quota_tokens"] == [0, 100, 50]


async def test_hour_buckets_use_the_shanghai_boundary(session):
    await _seed(session)
    report = await build_usage_report(session, start=date(2026, 11, 20), end=date(2026, 11, 21))
    assert report["meta"]["bucket"] == "hour"
    assert len(report["buckets"]) == 48
    calls = dict(zip(report["buckets"], report["series"][0]["calls"], strict=True))
    # 02:00 UTC is 10:00 local; 16:30 UTC is 00:30 on the next local day.
    assert calls["2026-11-20 10:00"] == 1
    assert calls["2026-11-21 00:00"] == 1
    assert sum(calls.values()) == 2