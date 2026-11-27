"""Model allowlist resolution and quota admission for the model gateway.

A requested model string must match an active route that is enabled for the
requesting project, by route key or upstream model id. Quota admission is a
read-only decision: checking it must never create ledger rows.
"""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.quota_gate import check_quota
from gateway.routes import allowed_models, resolve_route
from platform_api.services.quota import add_tokens
from platform_core.errors import ApiError
from platform_core.models import ModelRoute, Project, ProjectModel, ProjectQuotaPeriod


async def _project_with_route(session: AsyncSession, enabled: bool = True):
    project = Project(key="p", name="P")
    route = ModelRoute(
        key="deepseek-v4",
        display_name="DeepSeek V4",
        protocol="anthropic-messages",
        upstream_base_url="https://upstream.example.com",
        upstream_api_key_encrypted="enc",
        upstream_model_id="deepseek-v4-upstream",
        context_window=128000,
        max_output_tokens=8192,
    )
    session.add_all([project, route])
    await session.flush()
    session.add(ProjectModel(project_id=project.id, model_route_id=route.id, enabled=enabled))
    await session.commit()
    return project, route


def _route(key: str, *, status: str = "active", upstream_model_id: str | None = None) -> ModelRoute:
    return ModelRoute(
        key=key,
        display_name=key,
        protocol="anthropic-messages",
        upstream_base_url="https://upstream.example.com",
        upstream_api_key_encrypted="enc",
        upstream_model_id=upstream_model_id if upstream_model_id is not None else f"{key}-upstream",
        context_window=128000,
        max_output_tokens=8192,
        status=status,
    )


@pytest.mark.asyncio
async def test_route_by_key_or_upstream_id(async_session: AsyncSession):
    project, route = await _project_with_route(async_session)
    assert (await resolve_route(async_session, project.id, "deepseek-v4")).id == route.id
    assert (await resolve_route(async_session, project.id, "deepseek-v4-upstream")).id == route.id


@pytest.mark.asyncio
async def test_disabled_route_is_rejected(async_session: AsyncSession):
    project, _ = await _project_with_route(async_session, enabled=False)
    with pytest.raises(ApiError) as exc:
        await resolve_route(async_session, project.id, "deepseek-v4")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_unknown_model_is_rejected(async_session: AsyncSession):
    project, _ = await _project_with_route(async_session)
    with pytest.raises(ApiError) as exc:
        await resolve_route(async_session, project.id, "unknown")
    assert exc.value.code == "model_not_allowed"


@pytest.mark.asyncio
async def test_inactive_route_is_rejected(async_session: AsyncSession):
    project = Project(key="p", name="P")
    route = _route("deepseek-v4", status="disabled")
    async_session.add_all([project, route])
    await async_session.flush()
    async_session.add(ProjectModel(project_id=project.id, model_route_id=route.id))
    await async_session.commit()
    with pytest.raises(ApiError) as exc:
        await resolve_route(async_session, project.id, "deepseek-v4")
    assert exc.value.status_code == 403
    assert exc.value.code == "model_not_allowed"


@pytest.mark.asyncio
async def test_allowed_models_sorted_and_filtered(async_session: AsyncSession):
    project = Project(key="p", name="P")
    other = Project(key="q", name="Q")
    zeta = _route("zeta")
    alpha = _route("alpha")
    link_disabled = _route("link-disabled")
    inactive = _route("inactive", status="disabled")
    foreign = _route("foreign")
    async_session.add_all([project, other, zeta, alpha, link_disabled, inactive, foreign])
    await async_session.flush()
    async_session.add_all(
        [
            ProjectModel(project_id=project.id, model_route_id=zeta.id),
            ProjectModel(project_id=project.id, model_route_id=alpha.id),
            ProjectModel(project_id=project.id, model_route_id=link_disabled.id, enabled=False),
            ProjectModel(project_id=project.id, model_route_id=inactive.id),
            ProjectModel(project_id=other.id, model_route_id=foreign.id),
        ]
    )
    await async_session.commit()
    models = await allowed_models(async_session, project.id)
    assert [m.key for m in models] == ["alpha", "zeta"]
    # A route enabled for another project must not resolve for this one.
    with pytest.raises(ApiError) as exc:
        await resolve_route(async_session, project.id, "foreign")
    assert exc.value.code == "model_not_allowed"


@pytest.mark.asyncio
async def test_exact_key_wins_over_other_routes_upstream_id(async_session: AsyncSession):
    project = Project(key="p", name="P")
    # Several shadows carry the requested string as their upstream id and
    # sort before the exact key. All are inserted first, so an unordered
    # or_ query has only one winning candidate out of six and an accidental
    # pass is unlikely rather than a coin flip.
    shadows = [_route(f"aaa-shadow-{i}", upstream_model_id="gpt-4") for i in range(5)]
    exact = _route("gpt-4")
    async_session.add_all([project, *shadows, exact])
    await async_session.flush()
    async_session.add_all(
        [ProjectModel(project_id=project.id, model_route_id=r.id) for r in [*shadows, exact]]
    )
    await async_session.commit()
    assert (await resolve_route(async_session, project.id, "gpt-4")).id == exact.id


@pytest.mark.asyncio
async def test_shared_upstream_id_resolves_to_smallest_key(async_session: AsyncSession):
    project = Project(key="p", name="P")
    # Five routes share one upstream id; insertion order is descending by
    # key so the smallest key is last. An unordered query would usually
    # return one of the earlier rows instead of the deterministic winner.
    routes = [_route(f"route-{suffix}", upstream_model_id="shared-upstream") for suffix in "edcba"]
    async_session.add_all([project, *routes])
    await async_session.flush()
    async_session.add_all(
        [ProjectModel(project_id=project.id, model_route_id=r.id) for r in routes]
    )
    await async_session.commit()
    smallest = routes[-1]
    assert smallest.key == "route-a"
    for _ in range(2):
        resolved = await resolve_route(async_session, project.id, "shared-upstream")
        assert resolved.id == smallest.id


@pytest.mark.parametrize("limit", [100, None])
@pytest.mark.asyncio
async def test_quota_gate_allows_when_not_exhausted(async_session: AsyncSession, limit):
    project = Project(key="p", name="P", token_quota_monthly=limit)
    async_session.add(project)
    await async_session.commit()
    decision = await check_quota(async_session, project)
    assert decision.allowed
    assert decision.snapshot.token_used == 0
    decision.reject()  # no-op when allowed


@pytest.mark.asyncio
async def test_quota_gate_rejects_exhausted(async_session: AsyncSession):
    project = Project(key="p", name="P", token_quota_monthly=10)
    async_session.add(project)
    await async_session.flush()
    await add_tokens(async_session, project, 10)
    await async_session.commit()
    decision = await check_quota(async_session, project)
    assert not decision.allowed
    with pytest.raises(ApiError) as exc:
        decision.reject()
    assert exc.value.status_code == 429
    assert exc.value.code == "insufficient_quota"
    assert decision.snapshot.reset_at.isoformat() in exc.value.message


@pytest.mark.asyncio
async def test_quota_gate_does_not_create_period_rows(async_session: AsyncSession):
    project = Project(key="p", name="P", token_quota_monthly=100)
    async_session.add(project)
    await async_session.commit()
    await check_quota(async_session, project)
    rows = (await async_session.execute(select(ProjectQuotaPeriod))).scalars().all()
    assert rows == []
