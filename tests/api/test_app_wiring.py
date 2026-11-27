import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_app_has_instance_service(client: AsyncClient, app):
    assert hasattr(app.state, "instance_service")


@pytest.mark.asyncio
async def test_traefik_shared_config_written_on_startup(client: AsyncClient, app, test_config):
    path = test_config.traefik_dynamic_dir / "_shared.yml"
    assert path.exists()
