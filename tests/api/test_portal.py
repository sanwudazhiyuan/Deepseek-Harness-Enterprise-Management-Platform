import uuid

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.security.passwords import hash_password
from platform_core.models import (
    Conversation,
    Group,
    Instance,
    ModelRoute,
    Project,
    ProjectGroup,
    UsageRecord,
    User,
    UserGroup,
)

USER_LOGIN = {"username": "frank", "password": "FrankPassword123!"}


async def _user_with_project(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, str]:
    async with session_factory() as db:
        user = User(
            username="frank",
            password_hash=hash_password(USER_LOGIN["password"]),
            role="user",
            must_change_password=False,
        )
        group = Group(name="reviewers")
        project = Project(key="contract-review", name="Contract Review", token_quota_monthly=1000)
        db.add_all([user, group, project])
        await db.flush()
        db.add(UserGroup(user_id=user.id, group_id=group.id))
        db.add(ProjectGroup(project_id=project.id, group_id=group.id, weight=3))
        await db.commit()
        return str(project.id), group.name


async def test_portal_lists_only_authorized_projects(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    project_id, _ = await _user_with_project(session_factory)
    # A second project granted to a group the user does not belong to must
    # not leak into the list.
    async with session_factory() as db:
        other_group = Group(name="others")
        other_project = Project(key="other", name="Other")
        db.add_all([other_group, other_project])
        await db.flush()
        db.add(ProjectGroup(project_id=other_project.id, group_id=other_group.id))
        await db.commit()
    await client.post("/api/auth/login", json=USER_LOGIN)
    response = await client.get("/api/portal/projects")
    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["id"] for item in items] == [project_id]
    assert items[0]["group"]["weight"] == 3
    assert items[0]["quota"]["token_limit"] == 1000


async def test_highest_group_weight_wins(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    async with session_factory() as db:
        user = User(
            username="frank",
            password_hash=hash_password(USER_LOGIN["password"]),
            role="user",
            must_change_password=False,
        )
        weak = Group(name="weak")
        strong = Group(name="strong")
        project = Project(key="p", name="P")
        db.add_all([user, weak, strong, project])
        await db.flush()
        db.add(UserGroup(user_id=user.id, group_id=weak.id))
        db.add(UserGroup(user_id=user.id, group_id=strong.id))
        db.add(ProjectGroup(project_id=project.id, group_id=weak.id, weight=2))
        db.add(ProjectGroup(project_id=project.id, group_id=strong.id, weight=7))
        await db.commit()
    await client.post("/api/auth/login", json=USER_LOGIN)
    items = (await client.get("/api/portal/projects")).json()["items"]
    assert len(items) == 1
    assert items[0]["group"]["weight"] == 7


async def test_archived_projects_are_hidden(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    async with session_factory() as db:
        user = User(
            username="frank",
            password_hash=hash_password(USER_LOGIN["password"]),
            role="user",
            must_change_password=False,
        )
        group = Group(name="g")
        project = Project(key="old", name="Old", status="archived")
        db.add_all([user, group, project])
        await db.flush()
        db.add(UserGroup(user_id=user.id, group_id=group.id))
        db.add(ProjectGroup(project_id=project.id, group_id=group.id))
        await db.commit()
    await client.post("/api/auth/login", json=USER_LOGIN)
    assert (await client.get("/api/portal/projects")).json()["items"] == []


async def test_portal_rejects_project_without_membership(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    async with session_factory() as db:
        db.add(
            User(
                username="gina",
                password_hash=hash_password("GinaPassword123!"),
                role="user",
                must_change_password=False,
            )
        )
        await db.commit()
    await client.post("/api/auth/login", json={"username": "gina", "password": "GinaPassword123!"})
    response = await client.get("/api/portal/projects")
    assert response.status_code == 200 and response.json()["items"] == []


async def test_portal_usage_summary_aggregates_and_scopes_rows(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    project_id, _ = await _user_with_project(session_factory)
    async with session_factory() as db:
        frank = (await db.execute(select(User).where(User.username == "frank"))).scalar_one()
        group = (await db.execute(select(Group).where(Group.name == "reviewers"))).scalar_one()
        project = await db.get(Project, uuid.UUID(project_id))
        assert project is not None
        route = ModelRoute(
            key="m",
            display_name="M",
            protocol="openai-chat",
            upstream_base_url="https://example.test",
            upstream_model_id="m",
            context_window=1024,
            max_output_tokens=16,
        )
        db.add(route)
        await db.flush()
        instance = Instance(
            public_id=uuid.uuid4(),
            user_id=frank.id,
            project_id=project.id,
            group_id=group.id,
        )
        other = User(
            username="other",
            password_hash=hash_password("OtherPassword123!"),
            role="user",
            must_change_password=False,
        )
        db.add_all([instance, other])
        await db.flush()
        for index, (owner, tokens) in enumerate([(frank, 10), (frank, 20), (other, 99)]):
            db.add(
                UsageRecord(
                    request_id=f"request-{index}",
                    instance_id=instance.id,
                    user_id=owner.id,
                    project_id=project.id,
                    group_id=group.id,
                    model_route_id=route.id,
                    model_id="m",
                    quota_tokens=tokens,
                )
            )
        await db.commit()

    await client.post("/api/auth/login", json=USER_LOGIN)
    response = await client.get("/api/portal/usage")
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    # Two rows for frank, one for another user: only frank's 10 + 20 count.
    assert items[0]["quota_tokens"] == 30
    assert items[0]["requests"] == 2
    assert items[0]["project_key"] == "contract-review"


async def test_portal_requires_authentication(client: AsyncClient):
    assert (await client.get("/api/portal/projects")).status_code == 401


async def test_recent_sessions_exclude_projects_without_access(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
):
    project_id, _ = await _user_with_project(session_factory)
    async with session_factory() as db:
        frank = (await db.execute(select(User).where(User.username == "frank"))).scalar_one()
        group = (await db.execute(select(Group).where(Group.name == "reviewers"))).scalar_one()
        project = await db.get(Project, uuid.UUID(project_id))
        assert project is not None
        other_group = Group(name="others")
        other_project = Project(key="other", name="Other")
        db.add_all([other_group, other_project])
        await db.flush()
        db.add(ProjectGroup(project_id=other_project.id, group_id=other_group.id))
        visible_instance = Instance(
            public_id=uuid.uuid4(),
            user_id=frank.id,
            project_id=project.id,
            group_id=group.id,
        )
        hidden_instance = Instance(
            public_id=uuid.uuid4(),
            user_id=frank.id,
            project_id=other_project.id,
            group_id=other_group.id,
        )
        db.add_all([visible_instance, hidden_instance])
        await db.flush()
        db.add_all(
            [
                Conversation(
                    project_id=project.id,
                    user_id=frank.id,
                    instance_id=visible_instance.id,
                    dsh_session_id="s1",
                    title="visible",
                ),
                Conversation(
                    project_id=other_project.id,
                    user_id=frank.id,
                    instance_id=hidden_instance.id,
                    dsh_session_id="s2",
                    title="hidden",
                ),
            ]
        )
        await db.commit()

    await client.post("/api/auth/login", json=USER_LOGIN)
    items = (await client.get("/api/portal/sessions")).json()["items"]
    assert [item["title"] for item in items] == ["visible"]
