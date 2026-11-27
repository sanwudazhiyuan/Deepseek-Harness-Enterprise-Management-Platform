"""Factory-level guard for supervisor wiring in the public app lifespan.

A spy replaces InstanceSupervisor so no real background task or Docker call
runs; the assertions pin that the supervisor starts only when Docker is
reachable and that its idle timeout comes from the seeded settings.
"""

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

import platform_api.main as main
from platform_core.config import PlatformConfig


def _spy_supervisor(monkeypatch: pytest.MonkeyPatch):
    constructed: list[dict[str, object]] = []
    started: list[bool] = []
    stopped: list[bool] = []

    class SpySupervisor:
        def __init__(self, **kwargs: object) -> None:
            constructed.append(kwargs)

        async def start(self) -> None:
            started.append(True)

        async def stop(self) -> None:
            stopped.append(True)

    monkeypatch.setattr(main, "InstanceSupervisor", SpySupervisor)
    return constructed, started, stopped


async def test_no_supervisor_without_docker(
    test_config: PlatformConfig, app_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructed, started, _stopped = _spy_supervisor(monkeypatch)
    services = main.build_services(test_config, engine=app_engine, with_docker=False)
    app = main.create_public_app(services)
    async with app.router.lifespan_context(app):
        pass
    assert constructed == []
    assert started == []


async def test_supervisor_reads_seeded_idle_timeout(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    yaml_path = tmp_path / "platform.yaml"
    yaml_path.write_text("settings:\n  scheduler.idle_timeout_seconds: 123\n", encoding="utf-8")
    cfg = test_config.model_copy(update={"platform_yaml": yaml_path})
    constructed, started, stopped = _spy_supervisor(monkeypatch)
    services = main.build_services(cfg, engine=app_engine, with_docker=False)
    # Simulate a reachable runtime; the spy ignores the service/docker args.
    services.docker = object()  # type: ignore[assignment]
    app = main.create_public_app(services)
    async with app.router.lifespan_context(app):
        assert len(constructed) == 1
        assert constructed[0]["idle_timeout_seconds"] == 123
        assert constructed[0]["stuck_seconds"] == cfg.instance_stuck_seconds
        assert started == [True]
    assert stopped == [True]


async def test_supervisor_defaults_idle_timeout_without_setting(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg = test_config.model_copy(update={"platform_yaml": tmp_path / "missing.yaml"})
    constructed, started, stopped = _spy_supervisor(monkeypatch)
    services = main.build_services(cfg, engine=app_engine, with_docker=False)
    services.docker = object()  # type: ignore[assignment]
    app = main.create_public_app(services)
    async with app.router.lifespan_context(app):
        assert len(constructed) == 1
        assert constructed[0]["idle_timeout_seconds"] == 1800
        assert constructed[0]["stuck_seconds"] == 600
        assert started == [True]
    assert stopped == [True]


async def test_supervisor_stuck_deadline_comes_from_config(
    test_config: PlatformConfig,
    app_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # The readiness/stuck pair is raised together for slow wheel installs;
    # the supervisor must receive the configured stuck deadline, not 120s.
    cfg = test_config.model_copy(
        update={
            "platform_yaml": tmp_path / "missing.yaml",
            "launch_readiness_timeout_seconds": 450.0,
            "instance_stuck_seconds": 900,
        }
    )
    constructed, started, _stopped = _spy_supervisor(monkeypatch)
    services = main.build_services(cfg, engine=app_engine, with_docker=False)
    services.docker = object()  # type: ignore[assignment]
    app = main.create_public_app(services)
    async with app.router.lifespan_context(app):
        assert len(constructed) == 1
        assert constructed[0]["stuck_seconds"] == 900
        assert started == [True]
