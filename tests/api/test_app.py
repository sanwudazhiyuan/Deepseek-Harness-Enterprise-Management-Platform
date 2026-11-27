import base64

import sqlalchemy
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from platform_api.cli import create_admin
from platform_api.main import build_services, create_public_app
from platform_api.security.passwords import verify_password
from platform_core.config import PlatformConfig
from platform_core.db import Base, make_engine, make_sessionmaker
from platform_core.models import Setting, User


async def test_unknown_api_route_returns_json_404(client: AsyncClient):
    response = await client.get("/api/does-not-exist")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_validation_error_uses_envelope(client: AsyncClient):
    response = await client.post("/api/auth/login", json={"username": ""})
    assert response.status_code == 422
    body = response.json()["error"]
    assert body["code"] == "validation_error"
    assert any(field["loc"][-1] == "username" for field in body["fields"])


async def test_request_id_header_is_echoed(client: AsyncClient):
    response = await client.get("/api/auth/me", headers={"x-platform-request-id": "req-123"})
    assert response.headers["x-platform-request-id"] == "req-123"


async def test_request_id_is_generated_when_absent(client: AsyncClient):
    response = await client.get("/api/auth/me")
    assert response.headers["x-platform-request-id"]


async def test_unsafe_request_id_is_replaced(client: AsyncClient):
    response = await client.get(
        "/api/auth/me", headers={"x-platform-request-id": "bad id with spaces"}
    )
    echoed = response.headers["x-platform-request-id"]
    assert echoed != "bad id with spaces"
    assert echoed


async def test_error_body_carries_the_request_id(client: AsyncClient):
    response = await client.get("/api/auth/me", headers={"x-platform-request-id": "req-456"})
    assert response.json()["error"]["request_id"] == "req-456"


async def test_lifespan_seeds_admin_and_settings(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
):
    cfg = test_config.model_copy(update={"admin_password": "BootstrapPassword123!"})
    # No Docker probe: this test pins admin/settings seeding, and a real
    # supervisor could poison the shared in-memory connection between boots.
    application = create_public_app(build_services(cfg, engine=app_engine, with_docker=False))

    async with application.router.lifespan_context(application):
        async with application.state.sessionmaker() as db:
            admin = (
                await db.execute(sqlalchemy.select(User).where(User.username == "admin"))
            ).scalar_one()
            assert admin.role == "admin"
            assert admin.must_change_password is True
            settings_count = (
                await db.execute(sqlalchemy.select(sqlalchemy.func.count()).select_from(Setting))
            ).scalar_one()
            assert settings_count > 0

    # A second boot must not duplicate the admin or fail on existing settings.
    async with application.router.lifespan_context(application):
        async with application.state.sessionmaker() as db:
            count = (
                await db.execute(sqlalchemy.select(sqlalchemy.func.count()).select_from(User))
            ).scalar_one()
            assert count == 1


async def test_cli_create_admin(monkeypatch, tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}"
    engine = make_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()

    cfg = PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=base64.b64encode(b"k" * 32).decode(),
        database_url=url,
        admin_password="",
    )
    monkeypatch.setattr("platform_api.cli.get_config", lambda: cfg)

    assert await create_admin("root", "RootPassword123!") == 0
    assert await create_admin("root", "RootPassword123!") == 1

    engine = make_engine(url)
    try:
        async with make_sessionmaker(engine)() as db:
            user = (
                await db.execute(sqlalchemy.select(User).where(User.username == "root"))
            ).scalar_one()
            assert user.role == "admin"
            assert verify_password(user.password_hash, "RootPassword123!")
    finally:
        await engine.dispose()


async def test_docs_are_public_in_development(test_config: PlatformConfig):
    application = create_public_app(build_services(test_config, with_docker=False))
    assert application.openapi_url == "/openapi.json"


async def test_docs_are_disabled_in_production(test_config: PlatformConfig):
    cfg = test_config.model_copy(update={"environment": "production"})
    application = create_public_app(build_services(cfg, with_docker=False))
    assert application.openapi_url is None
    assert application.docs_url is None
    assert application.redoc_url is None
