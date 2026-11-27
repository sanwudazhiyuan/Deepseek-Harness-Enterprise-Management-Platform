import asyncio
import base64
import json
import subprocess
from pathlib import Path

import httpx
import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.services.docker_runtime import ContainerInfo, ContainerSpec, DockerRuntime
from platform_api.services.instances import InstanceService
from platform_api.services.python_packages import CoverageResult
from platform_api.services.tasks import TaskRegistry
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.ids import uuid7
from platform_core.models import (
    Group,
    Instance,
    Project,
    ProjectGroup,
    ProjectSkill,
    Skill,
    User,
    UserGroup,
)


@pytest.mark.asyncio
async def test_task_registry_deduplicates_by_key():
    registry = TaskRegistry()
    started = []

    async def work():
        started.append(1)
        await asyncio.sleep(0.05)

    registry.spawn("same", work())
    registry.spawn("same", work())
    await registry.join_all()
    assert started == [1]


@pytest.mark.asyncio
async def test_task_registry_joins_all():
    registry = TaskRegistry()
    done = []

    async def work(value):
        await asyncio.sleep(0.01)
        done.append(value)

    registry.spawn("a", work("a"))
    registry.spawn("b", work("b"))
    await registry.join_all()
    assert set(done) == {"a", "b"}


@pytest.mark.asyncio
async def test_task_registry_cancel_all_cancels_and_clears():
    registry = TaskRegistry()

    async def work():
        await asyncio.sleep(10)

    task = registry.spawn("long", work())
    await registry.cancel_all()
    assert task.cancelled()
    assert registry.has("long") is False


@pytest.mark.asyncio
async def test_task_registry_removes_done_tasks():
    registry = TaskRegistry()

    async def work():
        return None

    registry.spawn("quick", work())
    await registry.join_all()
    assert registry.has("quick") is False


@pytest.mark.asyncio
async def test_task_registry_spawn_after_done_runs_again():
    registry = TaskRegistry()
    runs = []

    async def work():
        runs.append(1)

    registry.spawn("key", work())
    await registry.join_all()
    registry.spawn("key", work())
    await registry.join_all()
    assert runs == [1, 1]


# ---------------------------------------------------------------------------
# Start-path wiring: the configured readiness deadline reaches the runtime,
# and the container env carries the writable HOME the entrypoint installs into.
# ---------------------------------------------------------------------------


class ReadinessRecordingRuntime(DockerRuntime):
    """Real start path up to the readiness seam; nothing touches Docker.

    ``wait_for_launch_token`` records the deadline it was called with and then
    raises, so the test exercises the genuine ``_start_locked`` plumbing
    (entitlements, overlay, credentials, spec) without minting cookies.
    """

    def __init__(self) -> None:
        super().__init__(client=None)
        self.readiness_timeouts: list[float] = []
        self.spec: ContainerSpec | None = None

    async def ensure_absent(self, name: str) -> None:
        return None

    async def start(self, spec: ContainerSpec) -> ContainerInfo:
        self.spec = spec
        return ContainerInfo(container_id="cid", ip="172.20.0.5", name="dshp-test")

    async def stop(self, container_id: str, grace_seconds: int = 30) -> None:
        # The error-cleanup path stops the container; there is nothing to stop.
        return None

    async def wait_for_launch_token(
        self,
        container_id: str,
        secrets: tuple[str, ...] | list[str],
        *,
        readiness_timeout: float,
    ) -> str:
        self.readiness_timeouts.append(readiness_timeout)
        raise RuntimeError("readiness seam: stop the start path here")


@pytest.mark.parametrize("readiness", [300.0, 123.5])
async def test_start_passes_configured_readiness_timeout_and_writable_home(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    readiness: float,
) -> None:
    user = User(username="u-readiness", password_hash="x")
    project = Project(key="p-readiness", name="P")
    group = Group(name="g-readiness")
    async_session.add_all([user, project, group])
    await async_session.flush()
    async_session.add_all(
        [
            UserGroup(user_id=user.id, group_id=group.id),
            ProjectGroup(project_id=project.id, group_id=group.id, weight=1),
        ]
    )
    instance = Instance(
        public_id=uuid7(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
        state="provisioning",
    )
    async_session.add(instance)
    await async_session.commit()

    row_map_path = tmp_path / "row-map.json"
    row_map_path.write_text(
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
    key = base64.b64encode(b"k" * 32).decode()
    config = PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=key,
        database_url="sqlite+aiosqlite:///:memory:",
        data_root=tmp_path / "data",
        traefik_dynamic_dir=tmp_path / "traefik",
        row_map_path=row_map_path,
        admin_password="",
        launch_readiness_timeout_seconds=readiness,
        # Pin the pair so an ambient .env cannot shift the validator's inputs.
        instance_stuck_seconds=600,
    )
    # Pre-create a finished workspace so the start path takes ensure_workspace's
    # early return instead of building a staging tree (whose long name can
    # exceed Windows MAX_PATH under the pytest tmp dir).
    workspace = tmp_path / "data" / "workspaces" / str(user.id) / str(project.id)
    (workspace / ".dsh-platform").mkdir(parents=True)
    (workspace / ".dsh-platform" / "workspace.json").write_text("{}", encoding="utf-8")
    runtime = ReadinessRecordingRuntime()
    async with httpx.AsyncClient() as http:
        service = InstanceService(
            sessionmaker=async_session_factory,
            engine=async_engine,
            config=config,
            docker=runtime,
            tasks=TaskRegistry(),
            http_client=http,
            box=SecretBox(key),
            traefik_dir=tmp_path / "traefik",
        )
        await service._start(instance.id)

    # The configured deadline — not the old hardcoded 60s — reaches the poll.
    assert runtime.readiness_timeouts == [readiness]
    assert runtime.spec is not None
    # The interpreter dsh spawns must resolve the same user-site the
    # entrypoint's pip --user install writes to (M6 Task 4).
    assert runtime.spec.env["HOME"] == "/home/dsh/.dsh"
    # The seam failure is recorded as a start error, never a partial boot.
    async with async_session_factory() as db:
        row = await db.get(Instance, instance.id)
        assert row is not None
        assert row.state == "error"
        assert row.error_code == "start_failed"


# ---------------------------------------------------------------------------
# M6 Task 5: effective requirements are gated, written, and mounted before the
# container is created; a requirements-free project needs no wheelhouse.
# ---------------------------------------------------------------------------


async def _seed_instance(
    async_session: AsyncSession, *, requirements: str = ""
) -> tuple[User, Project, Instance]:
    user = User(username="u-req", password_hash="x")
    project = Project(key="p-req", name="P", python_requirements=requirements)
    group = Group(name="g-req")
    async_session.add_all([user, project, group])
    await async_session.flush()
    async_session.add_all(
        [
            UserGroup(user_id=user.id, group_id=group.id),
            ProjectGroup(project_id=project.id, group_id=group.id, weight=1),
        ]
    )
    instance = Instance(
        public_id=uuid7(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
        state="provisioning",
    )
    async_session.add(instance)
    await async_session.commit()
    return user, project, instance


def _requirements_config(tmp_path: Path, *, wheelhouse: Path | None = None) -> PlatformConfig:
    row_map_path = tmp_path / "row-map.json"
    row_map_path.write_text(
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
        data_root=tmp_path / "data",
        traefik_dynamic_dir=tmp_path / "traefik",
        row_map_path=row_map_path,
        admin_password="",
        # A fresh host need not have a wheelhouse yet; tests that require one
        # pass an existing directory explicitly.
        wheelhouse_dir=wheelhouse if wheelhouse is not None else tmp_path / "no-wheelhouse",
        launch_readiness_timeout_seconds=300.0,
        instance_stuck_seconds=600,
    )


def _requirements_service(
    tmp_path: Path,
    config: PlatformConfig,
    runtime: DockerRuntime,
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    user: User,
    project: Project,
) -> InstanceService:
    # Pre-create a finished workspace so ensure_workspace takes its early
    # return (the staging tree's long name can exceed Windows MAX_PATH).
    workspace = config.data_root / "workspaces" / str(user.id) / str(project.id)
    (workspace / ".dsh-platform").mkdir(parents=True)
    (workspace / ".dsh-platform" / "workspace.json").write_text("{}", encoding="utf-8")
    return InstanceService(
        sessionmaker=async_session_factory,
        engine=async_engine,
        config=config,
        docker=runtime,
        tasks=TaskRegistry(),
        http_client=http,
        box=SecretBox(config.master_key),
        traefik_dir=tmp_path / "traefik",
    )


class RequirementsOrderRuntime(ReadinessRecordingRuntime):
    """Records whether the requirements file exists at docker.start time."""

    def __init__(self, requirements_file: Path) -> None:
        super().__init__()
        self.requirements_file = requirements_file
        self.existed_at_start: bool | None = None

    async def start(self, spec: ContainerSpec) -> ContainerInfo:
        self.existed_at_start = self.requirements_file.is_file()
        return await super().start(spec)


class OverlayCapturingRuntime(ReadinessRecordingRuntime):
    """Records the overlay document as it stands at docker.start time.

    The error-cleanup path removes the overlay after a failed start, so the
    mount-vs-requirements split must be asserted from the document captured
    before the readiness seam, not read back afterwards.
    """

    def __init__(self) -> None:
        super().__init__()
        self.overlay_at_start: str | None = None

    async def start(self, spec: ContainerSpec) -> ContainerInfo:
        self.overlay_at_start = await asyncio.to_thread(
            Path(spec.overlay_path).read_text, encoding="utf-8"
        )
        return await super().start(spec)


async def test_start_writes_effective_requirements_and_mounts_wheelhouse(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, project, instance = await _seed_instance(
        async_session, requirements="Foo_Bar==2.0\nsix==1.17.0"
    )
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    config = _requirements_config(tmp_path, wheelhouse=wheelhouse)
    coverage_calls: list[str] = []

    def fake_coverage(text: str, directory: Path) -> CoverageResult:
        coverage_calls.append(text)
        return CoverageResult()

    monkeypatch.setattr("platform_api.services.instances.check_coverage", fake_coverage)
    requirements_file = config.data_root / "requirements" / f"{instance.public_id}.txt"
    runtime = RequirementsOrderRuntime(requirements_file)
    async with httpx.AsyncClient() as http:
        service = _requirements_service(
            tmp_path, config, runtime, async_engine, async_session_factory, http, user, project
        )
        await service._start(instance.id)

    # Ordering contract: the file exists at the moment docker.start is called,
    # not merely sometime before the start path returns.
    assert runtime.existed_at_start is True
    # The effective text (normalised, sorted) is on disk before the container
    # is created, and the coverage check saw exactly that text.
    assert requirements_file.read_text(encoding="utf-8") == "foo-bar==2.0\nsix==1.17.0"
    assert coverage_calls == ["foo-bar==2.0\nsix==1.17.0"]
    assert runtime.spec is not None
    assert runtime.spec.requirements_path == str(requirements_file)
    assert runtime.spec.wheelhouse_path == str(wheelhouse)


async def test_start_without_requirements_needs_no_wheelhouse_and_removes_stale_file(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, project, instance = await _seed_instance(async_session, requirements="")
    config = _requirements_config(tmp_path)  # wheelhouse_dir does not exist
    stale = config.data_root / "requirements" / f"{instance.public_id}.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("old==1.0\n", encoding="utf-8")

    def fail_coverage(text: str, directory: Path) -> CoverageResult:
        raise AssertionError("coverage must not run for empty requirements")

    monkeypatch.setattr("platform_api.services.instances.check_coverage", fail_coverage)
    runtime = ReadinessRecordingRuntime()
    async with httpx.AsyncClient() as http:
        service = _requirements_service(
            tmp_path, config, runtime, async_engine, async_session_factory, http, user, project
        )
        await service._start(instance.id)

    assert not stale.exists()
    assert runtime.spec is not None
    assert runtime.spec.requirements_path is None
    assert runtime.spec.wheelhouse_path is None
    kwargs = runtime.spec.to_kwargs()
    assert "/data/wheelhouse" not in [v["bind"] for v in kwargs["volumes"].values()]


async def test_start_pin_conflict_blocks_before_container_creation(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, project, instance = await _seed_instance(async_session, requirements="foo==1.0\nfoo==2.0")
    config = _requirements_config(tmp_path)

    def fail_coverage(text: str, directory: Path) -> CoverageResult:
        raise AssertionError("coverage must not run after a conflict")

    monkeypatch.setattr("platform_api.services.instances.check_coverage", fail_coverage)
    runtime = ReadinessRecordingRuntime()
    async with httpx.AsyncClient() as http:
        service = _requirements_service(
            tmp_path, config, runtime, async_engine, async_session_factory, http, user, project
        )
        await service._start(instance.id)

    # docker.start was never reached: no spec was recorded.
    assert runtime.spec is None
    assert not (config.data_root / "requirements" / f"{instance.public_id}.txt").exists()
    async with async_session_factory() as db:
        row = await db.get(Instance, instance.id)
        assert row is not None
        assert row.state == "error"
        assert row.error_code == "requirements_conflict"
        # Detail names the package and the conflicting sources, not contents.
        assert "foo" in (row.error_detail or "")
        assert "project==1.0" in (row.error_detail or "")
        assert "project==2.0" in (row.error_detail or "")


async def test_start_wheel_coverage_gap_marks_wheel_missing(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, project, instance = await _seed_instance(async_session, requirements="six==1.17.0")
    config = _requirements_config(tmp_path)
    monkeypatch.setattr(
        "platform_api.services.instances.check_coverage",
        lambda text, directory: CoverageResult(
            missing_direct=("six==1.17.0",), unresolved=("transitive-dep",), pip_failed=True
        ),
    )
    runtime = ReadinessRecordingRuntime()
    async with httpx.AsyncClient() as http:
        service = _requirements_service(
            tmp_path, config, runtime, async_engine, async_session_factory, http, user, project
        )
        await service._start(instance.id)

    assert runtime.spec is None
    assert not (config.data_root / "requirements" / f"{instance.public_id}.txt").exists()
    async with async_session_factory() as db:
        row = await db.get(Instance, instance.id)
        assert row is not None
        assert row.state == "error"
        assert row.error_code == "wheel_missing"
        assert "six==1.17.0" in (row.error_detail or "")
        assert "transitive-dep" in (row.error_detail or "")


async def test_wheel_missing_detail_never_leaks_pip_output(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, project, instance = await _seed_instance(async_session, requirements="six==1.17.0")
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    # The direct pin has a wheel, so the closure dry-run runs (faked here).
    (wheelhouse / "six-1.17.0-py3-none-any.whl").write_bytes(b"")
    config = _requirements_config(tmp_path, wheelhouse=wheelhouse)

    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(
            args=command,
            returncode=1,
            stdout="SECRET-STDOUT-MARKER",
            stderr="SECRET-STDERR-MARKER\nERROR: No matching distribution found for six==1.17.0\n",
        )

    monkeypatch.setattr("platform_api.services.python_packages.subprocess.run", fake_run)
    runtime = ReadinessRecordingRuntime()
    async with httpx.AsyncClient() as http:
        service = _requirements_service(
            tmp_path, config, runtime, async_engine, async_session_factory, http, user, project
        )
        await service._start(instance.id)

    assert runtime.spec is None
    async with async_session_factory() as db:
        row = await db.get(Instance, instance.id)
        assert row is not None
        assert row.state == "error"
        assert row.error_code == "wheel_missing"
        detail = row.error_detail or ""
        # Names only: neither pip output nor its raw error lines may surface.
        assert "six" in detail
        assert "SECRET-STDOUT-MARKER" not in detail
        assert "SECRET-STDERR-MARKER" not in detail
        assert "No matching distribution" not in detail


# ---------------------------------------------------------------------------
# Catalog A5: enabled active skills with deps_state none/ready contribute their
# pins to the effective set, so a skill-only project writes/mounts exactly like
# a manual one, and a skill pin conflict is named with its skill source.
# ---------------------------------------------------------------------------


async def _grant_skill(
    async_session: AsyncSession,
    project: Project,
    name: str,
    *,
    requirements: str,
    deps_state: str = "ready",
    enabled: bool = True,
    status: str = "active",
) -> Skill:
    skill = Skill(
        name=name,
        version="1.0.0",
        storage_path=f"/data/skills/{name}/1.0.0",
        requirements=requirements,
        deps_state=deps_state,
        status=status,
    )
    async_session.add(skill)
    await async_session.flush()
    async_session.add(ProjectSkill(project_id=project.id, skill_id=skill.id, enabled=enabled))
    await async_session.commit()
    return skill


async def test_start_skill_only_requirements_written_and_mounted(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Manual requirements are empty: the effective set comes only from a skill.
    user, project, instance = await _seed_instance(async_session, requirements="")
    await _grant_skill(
        async_session, project, "dep-skill", requirements="Foo_Bar==2.0\nsix==1.17.0"
    )
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    config = _requirements_config(tmp_path, wheelhouse=wheelhouse)
    coverage_calls: list[str] = []

    def fake_coverage(text: str, directory: Path) -> CoverageResult:
        coverage_calls.append(text)
        return CoverageResult()

    monkeypatch.setattr("platform_api.services.instances.check_coverage", fake_coverage)
    requirements_file = config.data_root / "requirements" / f"{instance.public_id}.txt"
    runtime = RequirementsOrderRuntime(requirements_file)
    async with httpx.AsyncClient() as http:
        service = _requirements_service(
            tmp_path, config, runtime, async_engine, async_session_factory, http, user, project
        )
        await service._start(instance.id)

    # A skill-only-deps project must write, coverage-check, and mount exactly
    # like a manual-deps project (catalog §4.3 amends Task 5's condition).
    assert runtime.existed_at_start is True
    assert requirements_file.read_text(encoding="utf-8") == "foo-bar==2.0\nsix==1.17.0"
    assert coverage_calls == ["foo-bar==2.0\nsix==1.17.0"]
    assert runtime.spec is not None
    assert runtime.spec.requirements_path == str(requirements_file)
    assert runtime.spec.wheelhouse_path == str(wheelhouse)


async def test_start_skill_pin_conflict_names_skill_source(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, project, instance = await _seed_instance(async_session, requirements="foo==1.0")
    await _grant_skill(async_session, project, "conflict-skill", requirements="foo==2.0")
    config = _requirements_config(tmp_path)

    def fail_coverage(text: str, directory: Path) -> CoverageResult:
        raise AssertionError("coverage must not run after a conflict")

    monkeypatch.setattr("platform_api.services.instances.check_coverage", fail_coverage)
    runtime = ReadinessRecordingRuntime()
    async with httpx.AsyncClient() as http:
        service = _requirements_service(
            tmp_path, config, runtime, async_engine, async_session_factory, http, user, project
        )
        await service._start(instance.id)

    # Blocked before container creation; the detail names the manual and the
    # skill source so the admin can see which grant to change.
    assert runtime.spec is None
    assert not (config.data_root / "requirements" / f"{instance.public_id}.txt").exists()
    async with async_session_factory() as db:
        row = await db.get(Instance, instance.id)
        assert row is not None
        assert row.state == "error"
        assert row.error_code == "requirements_conflict"
        detail = row.error_detail or ""
        assert "foo" in detail
        assert "project==1.0" in detail
        assert "skill:conflict-skill==2.0" in detail


@pytest.mark.parametrize("deps_state", ["pending", "error"])
async def test_start_excludes_not_ready_skill_from_requirements_but_still_mounts_it(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    deps_state: str,
) -> None:
    # An already-enabled skill that was retried is pending/error again: its
    # stored pins must drop out of the effective set, leaving no requirements.
    user, project, instance = await _seed_instance(async_session, requirements="")
    await _grant_skill(
        async_session, project, "retrying", requirements="six==1.17.0", deps_state=deps_state
    )
    config = _requirements_config(tmp_path)

    def fail_coverage(text: str, directory: Path) -> CoverageResult:
        raise AssertionError("coverage must not run for empty effective requirements")

    monkeypatch.setattr("platform_api.services.instances.check_coverage", fail_coverage)
    runtime = OverlayCapturingRuntime()
    async with httpx.AsyncClient() as http:
        service = _requirements_service(
            tmp_path, config, runtime, async_engine, async_session_factory, http, user, project
        )
        await service._start(instance.id)

    assert runtime.spec is not None
    assert runtime.spec.requirements_path is None
    assert runtime.spec.wheelhouse_path is None
    assert not (config.data_root / "requirements" / f"{instance.public_id}.txt").exists()
    # The mount-vs-requirements split: the skill's pins are excluded from the
    # effective requirements, but its files are STILL mounted — the overlay's
    # customSkillDirs keeps the enabled active skill regardless of deps_state.
    assert runtime.overlay_at_start is not None
    overlay = yaml.safe_load(runtime.overlay_at_start)
    skill_row = next(row for row in overlay if row.get("id") == "row-skill")
    assert "/data/skills/retrying" in skill_row["config"]["customSkillDirs"]
