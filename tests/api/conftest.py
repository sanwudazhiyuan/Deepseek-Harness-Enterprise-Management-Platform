from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.main import build_services, create_public_app
from platform_api.security.passwords import hash_password
from platform_api.services.instances import OpenResult
from platform_core.config import PlatformConfig
from platform_core.db import Base, make_engine, make_sessionmaker
from platform_core.models import Instance, Project, User


class FakeInstanceService:
    """Stand-in for InstanceService so API tests never start containers."""

    def __init__(self) -> None:
        self.stopped: list[str] = []

    async def open(self, user: User, project: Project) -> OpenResult:
        return OpenResult(
            status_code=202,
            public_id="01990000-0000-7000-8000-000000000001",
            state="provisioning",
            status_url="/api/portal/instances/01990000-0000-7000-8000-000000000001/status",
        )

    async def stop(self, instance: Instance, *, revoke_keys: bool = True) -> None:
        self.stopped.append(str(instance.public_id))


@pytest.fixture
def test_config(tmp_path) -> PlatformConfig:
    # create_public_app writes the shared Traefik config at construction; keep
    # it inside the test's temporary directory instead of the real /data path.
    (tmp_path / "row-map.json").write_text(
        json.dumps(
            {
                "skill-filesystem": "row-skill",
                "llm-deepseek": "row-anthropic",
                "llm-pi-ai": "row-openai",
                "approval-policy": "row-approval",
            }
        ),
        encoding="utf-8",
    )
    return PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=base64.b64encode(b"k" * 32).decode(),
        database_url="sqlite+aiosqlite:///:memory:",
        # Skill uploads write under the data root; keep them inside the
        # test's temporary directory instead of the real /data path.
        data_root=tmp_path / "data",
        traefik_dynamic_dir=tmp_path / "traefik",
        row_map_path=tmp_path / "row-map.json",
        admin_password="",
    )


@pytest_asyncio.fixture
async def app_engine(test_config: PlatformConfig) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(test_config.database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def session_factory(
    app_engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return make_sessionmaker(app_engine)


@pytest_asyncio.fixture
async def app(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> FastAPI:
    # The ASGI transport does not run lifespan, so the fixture installs the
    # session factory itself; everything else comes from the real factory.
    # with_docker=False: API tests never use real Docker (instance_service is
    # faked below), and probing it would slow the suite when Docker is
    # unreachable and could start a real supervisor in lifespan tests.
    application = create_public_app(
        build_services(test_config, engine=app_engine, with_docker=False)
    )
    application.state.sessionmaker = session_factory
    application.state.instance_service = FakeInstanceService()
    return application


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://dsh.example.com",
    ) as http:
        yield http


@pytest_asyncio.fixture
async def admin_user(session_factory: async_sessionmaker[AsyncSession]) -> User:
    async with session_factory() as db:
        user = User(
            username="admin",
            display_name="Administrator",
            password_hash=hash_password("AdminPassword123!"),
            role="admin",
            must_change_password=False,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user
