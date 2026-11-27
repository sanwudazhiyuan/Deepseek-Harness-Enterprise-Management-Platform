import asyncio
import base64
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from platform_api.services import supervisor as supervisor_module
from platform_api.services.activity import ActivityStore
from platform_api.services.credentials import InstanceCredentials
from platform_api.services.docker_runtime import DockerRuntime
from platform_api.services.instances import InstanceService, _instance_env
from platform_api.services.supervisor import (
    STUCK_SECONDS,
    InstanceSupervisor,
    is_idle,
    is_stuck,
    restart_delay,
)
from platform_api.services.tasks import TaskRegistry
from platform_api.services.traefik import write_instance as write_route
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.ids import uuid7
from platform_core.models import Group, Instance, InstanceApiKey, Lease, Project, User
from platform_core.timeutil import utcnow

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


def test_stuck_when_state_is_transitional_and_old():
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    assert is_stuck("provisioning", now - timedelta(seconds=121), now) is True
    assert is_stuck("starting", now - timedelta(seconds=121), now) is True
    assert is_stuck("running", now - timedelta(seconds=121), now) is False
    assert is_stuck("provisioning", now - timedelta(seconds=60), now) is False


def test_stuck_honours_a_custom_deadline():
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    # A slow offline wheel install may legitimately exceed the old 120s.
    assert is_stuck("starting", now - timedelta(seconds=130), now, seconds=600) is False
    assert is_stuck("starting", now - timedelta(seconds=601), now, seconds=600) is True
    assert is_stuck("running", now - timedelta(seconds=601), now, seconds=600) is False
    # The default stays the module constant for back-compat.
    assert is_stuck("starting", now - timedelta(seconds=121), now) is True


def test_idle_requires_no_lease_and_old_activity():
    now = 1_000_000.0
    assert is_idle(active_leases=0, last_active=now - 1801, now=now, timeout=1800) is True
    assert is_idle(active_leases=1, last_active=now - 1801, now=now, timeout=1800) is False
    assert is_idle(active_leases=0, last_active=now - 60, now=now, timeout=1800) is False
    assert is_idle(active_leases=0, last_active=None, now=now, timeout=1800) is False


def test_restart_delay_backs_off_and_caps():
    assert [restart_delay(n) for n in (1, 2, 3)] == [1, 4, 16]
    with pytest.raises(ValueError):
        restart_delay(4)


# ---------------------------------------------------------------------------
# Fakes and helpers for the supervisor class and restart_by_id.
# ---------------------------------------------------------------------------


class FakeInstanceService:
    """Records supervisor-facing calls without touching Docker or the DB."""

    def __init__(self) -> None:
        self.marked: list[tuple[uuid.UUID, str, str]] = []
        self.stopped: list[uuid.UUID] = []
        self.restarted: list[uuid.UUID] = []

    async def mark_error(self, instance_id: uuid.UUID, code: str, detail: str) -> None:
        self.marked.append((instance_id, code, detail))

    async def stop(self, instance: Instance, *, revoke_keys: bool = True) -> None:
        self.stopped.append(instance.id)

    async def restart_by_id(self, instance_id: uuid.UUID) -> None:
        self.restarted.append(instance_id)


class FakeContainer:
    def __init__(self, status: str = "exited", *, stop_raises: bool = False) -> None:
        self.status = status
        self.stop_raises = stop_raises
        self.reloads = 0
        self.stop_timeout: int | None = None
        self.removed = False

    def reload(self) -> None:
        self.reloads += 1

    def stop(self, timeout: int = 30) -> None:
        if self.stop_raises:
            raise RuntimeError("docker daemon unavailable")
        self.stop_timeout = timeout

    def remove(self, force: bool = False) -> None:
        self.removed = True


class FakeContainers:
    def __init__(self, container: FakeContainer | None) -> None:
        self.container = container
        self.requested: list[str] = []

    def get(self, name: str) -> FakeContainer:
        self.requested.append(name)
        if self.container is None:
            raise RuntimeError("not found")
        return self.container


class FakeClient:
    def __init__(self, container: FakeContainer | None) -> None:
        self.containers = FakeContainers(container)


async def _mk_instance(
    session: AsyncSession,
    *,
    state: str = "running",
    updated_at: datetime | None = None,
    last_active_at: datetime | None = None,
    container_id: str | None = None,
    container_ip: str | None = None,
) -> Instance:
    user = User(username=f"u-{uuid.uuid4()}", password_hash="x")
    project = Project(key=f"p-{uuid.uuid4()}", name="P")
    group = Group(name=f"g-{uuid.uuid4()}")
    session.add_all([user, project, group])
    await session.flush()
    instance = Instance(
        public_id=uuid7(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
        state=state,
        container_id=container_id,
        container_ip=container_ip,
        last_active_at=last_active_at,
    )
    if updated_at is not None:
        instance.updated_at = updated_at
    session.add(instance)
    await session.commit()
    return instance


def _mk_lease(instance: Instance, *, state: str = "running") -> Lease:
    return Lease(
        user_id=instance.user_id,
        project_id=instance.project_id,
        group_id=instance.group_id,
        session_id=f"s-{uuid.uuid4()}",
        instance_id=instance.id,
        state=state,
    )


def _supervisor(
    session_factory: async_sessionmaker[AsyncSession],
    service: FakeInstanceService,
    *,
    docker: DockerRuntime | None = None,
    tasks: TaskRegistry | None = None,
    activity: ActivityStore | None = None,
    idle_timeout_seconds: int = 1800,
    interval_seconds: float = 30.0,
    stuck_seconds: float = STUCK_SECONDS,
) -> InstanceSupervisor:
    return InstanceSupervisor(
        instance_service=service,
        sessionmaker=session_factory,
        activity=activity if activity is not None else ActivityStore(redis=None),
        docker=docker,
        tasks=tasks if tasks is not None else TaskRegistry(),
        idle_timeout_seconds=idle_timeout_seconds,
        interval_seconds=interval_seconds,
        stuck_seconds=stuck_seconds,
    )


# ---------------------------------------------------------------------------
# reap_once: stuck recovery and idle stop.
# ---------------------------------------------------------------------------


async def test_reap_marks_stuck_transitional_instances_only(
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    old = NOW - timedelta(seconds=130)
    stuck_prov = await _mk_instance(async_session, state="provisioning", updated_at=old)
    stuck_start = await _mk_instance(async_session, state="starting", updated_at=old)
    fresh = await _mk_instance(async_session, state="starting", updated_at=NOW)
    service = FakeInstanceService()
    supervisor = _supervisor(async_session_factory, service)

    await supervisor.reap_once(now=NOW)

    assert {entry[0] for entry in service.marked} == {stuck_prov.id, stuck_start.id}
    for _, code, detail in service.marked:
        assert code == "start_timeout"
        assert detail == "instance did not become ready in 120s"
    assert fresh.id not in {entry[0] for entry in service.marked}


async def test_reap_honours_configured_stuck_deadline(
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # 130s in provisioning is stuck under the old 120s default but must be
    # left alone when the platform raises the deadline for slow wheel installs.
    old = NOW - timedelta(seconds=130)
    installing = await _mk_instance(async_session, state="starting", updated_at=old)
    ancient = await _mk_instance(
        async_session, state="provisioning", updated_at=NOW - timedelta(seconds=601)
    )
    service = FakeInstanceService()
    supervisor = _supervisor(async_session_factory, service, stuck_seconds=600)

    await supervisor.reap_once(now=NOW)

    assert service.marked == [
        (ancient.id, "start_timeout", "instance did not become ready in 600s")
    ]
    assert installing.id not in {entry[0] for entry in service.marked}


async def test_reap_stops_only_idle_running_instances(
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    old = NOW - timedelta(seconds=1801)
    idle = await _mk_instance(async_session, last_active_at=old)
    # A released lease must not count as activity.
    async_session.add(_mk_lease(idle, state="released"))
    busy = await _mk_instance(async_session, last_active_at=old)
    async_session.add(_mk_lease(busy, state="running"))
    recent = await _mk_instance(async_session, last_active_at=NOW - timedelta(seconds=60))
    unknown = await _mk_instance(async_session, last_active_at=None)
    await async_session.commit()
    service = FakeInstanceService()
    supervisor = _supervisor(async_session_factory, service)

    await supervisor.reap_once(now=NOW)

    assert service.stopped == [idle.id]
    assert service.marked == []
    assert {busy.id, recent.id, unknown.id}.isdisjoint(service.stopped)


async def test_reap_prefers_activity_store_over_db_timestamp(
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    instance = await _mk_instance(async_session, last_active_at=NOW - timedelta(seconds=5000))
    activity = ActivityStore(redis=None)
    await activity.touch(str(instance.id), now=NOW.timestamp() - 60)
    service = FakeInstanceService()
    supervisor = _supervisor(async_session_factory, service, activity=activity)

    await supervisor.reap_once(now=NOW)

    assert service.stopped == []


async def test_reap_falls_back_to_db_timestamp_when_activity_missing(
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    instance = await _mk_instance(
        async_session, state="stale", last_active_at=NOW - timedelta(seconds=5000)
    )
    service = FakeInstanceService()
    supervisor = _supervisor(async_session_factory, service)

    await supervisor.reap_once(now=NOW)

    assert service.stopped == [instance.id]


# ---------------------------------------------------------------------------
# monitor_once: unexpected-exit restart with backoff and exhaustion.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("container", "status_word"),
    [(FakeContainer("exited"), "exited"), (None, "missing")],
    ids=["exited", "missing"],
)
async def test_monitor_restarts_with_backoff_then_marks_exhausted(
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    container: FakeContainer | None,
    status_word: str,
) -> None:
    # Zero delay keeps the spawned restart tasks immediate and deterministic.
    monkeypatch.setattr(supervisor_module, "restart_delay", lambda attempt: 0)
    instance = await _mk_instance(async_session, container_id="cid")
    public_id = str(instance.public_id)
    service = FakeInstanceService()
    tasks = TaskRegistry()
    supervisor = _supervisor(
        async_session_factory, service, docker=DockerRuntime(FakeClient(container)), tasks=tasks
    )

    for attempt in (1, 2, 3):
        await supervisor.monitor_once()
        assert tasks.has(f"restart:{public_id}:{attempt}") is True
        await tasks.join_all()
    assert service.restarted == [instance.id] * 3
    assert service.marked == []

    await supervisor.monitor_once()
    await tasks.join_all()
    assert service.marked == [
        (instance.id, "restart_exhausted", f"container stayed {status_word} after 3 restarts")
    ]
    assert service.restarted == [instance.id] * 3
    assert supervisor._attempts == {}


async def test_monitor_resets_attempts_when_container_running_again(
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(supervisor_module, "restart_delay", lambda attempt: 0)
    container = FakeContainer("exited")
    instance = await _mk_instance(async_session, container_id="cid")
    public_id = str(instance.public_id)
    service = FakeInstanceService()
    tasks = TaskRegistry()
    supervisor = _supervisor(
        async_session_factory, service, docker=DockerRuntime(FakeClient(container)), tasks=tasks
    )

    for _ in range(2):
        await supervisor.monitor_once()
        await tasks.join_all()
    container.status = "running"
    await supervisor.monitor_once()
    assert supervisor._attempts == {}
    assert service.marked == []

    container.status = "exited"
    await supervisor.monitor_once()
    # Counter restarted from 1 instead of continuing at 3.
    assert tasks.has(f"restart:{public_id}:1") is True
    await tasks.join_all()
    assert service.restarted == [instance.id] * 3


async def test_monitor_without_docker_is_a_noop(
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _mk_instance(async_session, container_id="cid")
    service = FakeInstanceService()
    supervisor = _supervisor(async_session_factory, service, docker=None)

    await supervisor.monitor_once()

    assert service.marked == []
    assert service.restarted == []


async def test_monitor_ignores_instances_without_container_id(
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _mk_instance(async_session, container_id=None)
    service = FakeInstanceService()
    client = FakeClient(FakeContainer("exited"))
    tasks = TaskRegistry()
    supervisor = _supervisor(
        async_session_factory, service, docker=DockerRuntime(client), tasks=tasks
    )

    await supervisor.monitor_once()
    await tasks.join_all()

    assert client.containers.requested == []
    assert service.restarted == []


# ---------------------------------------------------------------------------
# Supervisor loop lifecycle.
# ---------------------------------------------------------------------------


async def test_supervisor_start_and_stop(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    service = FakeInstanceService()
    supervisor = _supervisor(async_session_factory, service, interval_seconds=3600.0)

    await supervisor.start()
    assert supervisor._task is not None
    await asyncio.sleep(0)
    await supervisor.stop()
    assert supervisor._task is None
    # Stopping twice is safe.
    await supervisor.stop()


async def test_run_loop_survives_iteration_failure(
    async_session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    class FlakySupervisor(InstanceSupervisor):
        def __init__(self, **kwargs: object) -> None:
            super().__init__(**kwargs)  # type: ignore[arg-type]
            self.reap_calls = 0

        async def reap_once(self, now: datetime | None = None) -> None:
            self.reap_calls += 1
            if self.reap_calls == 1:
                raise RuntimeError("transient db failure")

    supervisor = FlakySupervisor(
        instance_service=FakeInstanceService(),
        sessionmaker=async_session_factory,
        activity=ActivityStore(redis=None),
        docker=None,
        tasks=TaskRegistry(),
        interval_seconds=0.0,
    )
    with caplog.at_level(logging.ERROR, logger="platform_api.services.supervisor"):
        await supervisor.start()
        for _ in range(100):
            if supervisor.reap_calls >= 2:
                break
            await asyncio.sleep(0)
        await supervisor.stop()

    assert supervisor.reap_calls >= 2
    assert "instance supervisor iteration failed" in caplog.text


# ---------------------------------------------------------------------------
# InstanceService.restart_by_id (real service, fake Docker client).
# ---------------------------------------------------------------------------


class RecordingInstanceService(InstanceService):
    """Real restart_by_id path; only the heavy _start body is replaced."""

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.start_calls: list[uuid.UUID] = []

    async def _start(self, instance_id: uuid.UUID) -> None:
        self.start_calls.append(instance_id)


def _service(
    tmp_path: Path,
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    client: FakeClient,
    tasks: TaskRegistry,
    http: httpx.AsyncClient,
) -> RecordingInstanceService:
    key = base64.b64encode(b"k" * 32).decode()
    config = PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=key,
        database_url="sqlite+aiosqlite:///:memory:",
        data_root=tmp_path / "data",
        traefik_dynamic_dir=tmp_path / "traefik",
        row_map_path=tmp_path / "row-map.json",
        admin_password="",
    )
    traefik_dir = tmp_path / "traefik"
    traefik_dir.mkdir(parents=True, exist_ok=True)
    return RecordingInstanceService(
        sessionmaker=session_factory,
        engine=engine,
        config=config,
        docker=DockerRuntime(client),
        tasks=tasks,
        http_client=http,
        box=SecretBox(key),
        traefik_dir=traefik_dir,
    )


async def test_restart_by_id_stops_clears_removes_route_and_spawns_start(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    container = FakeContainer("exited")
    tasks = TaskRegistry()
    instance = await _mk_instance(
        async_session, container_id="cid", container_ip="172.20.0.5", last_active_at=utcnow()
    )
    public_id = str(instance.public_id)
    async with httpx.AsyncClient() as http:
        service = _service(
            tmp_path, async_engine, async_session_factory, FakeClient(container), tasks, http
        )
        route_file = write_route(service._traefik_dir, public_id, "172.20.0.5", "cookie-value")
        assert route_file.is_file()

        await service.restart_by_id(instance.id)

        assert container.stop_timeout == 10
        assert container.removed is True
        assert not route_file.exists()
        assert tasks.has(f"start:{instance.id}") is True
        await tasks.join_all()
        assert service.start_calls == [instance.id]

    async with async_session_factory() as db:
        row = await db.get(Instance, instance.id)
        assert row is not None
        assert row.state == "stopped"
        assert row.container_id is None
        assert row.container_ip is None


async def test_restart_by_id_missing_instance_is_a_noop(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    container = FakeContainer("running")
    tasks = TaskRegistry()
    async with httpx.AsyncClient() as http:
        service = _service(
            tmp_path, async_engine, async_session_factory, FakeClient(container), tasks, http
        )
        await service.restart_by_id(uuid.uuid4())
        await tasks.join_all()

    assert container.stop_timeout is None
    assert service.start_calls == []


async def test_restart_by_id_tolerates_container_stop_failure(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    container = FakeContainer("exited", stop_raises=True)
    tasks = TaskRegistry()
    instance = await _mk_instance(async_session, container_id="cid", container_ip="172.20.0.5")
    async with httpx.AsyncClient() as http:
        service = _service(
            tmp_path, async_engine, async_session_factory, FakeClient(container), tasks, http
        )
        route_file = write_route(
            service._traefik_dir, str(instance.public_id), "172.20.0.5", "cookie-value"
        )

        await service.restart_by_id(instance.id)
        await tasks.join_all()

        assert not route_file.exists()
        assert service.start_calls == [instance.id]

    async with async_session_factory() as db:
        row = await db.get(Instance, instance.id)
        assert row is not None
        assert row.state == "stopped"
        assert row.container_id is None
        assert row.container_ip is None


async def test_instance_env_disables_native_cache_to_keep_tmp_noexec(
    tmp_path: Path,
    async_session: AsyncSession,
) -> None:
    instance = await _mk_instance(async_session, state="provisioning")
    project = await async_session.get(Project, instance.project_id)
    assert project is not None
    config = PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=base64.b64encode(b"k" * 32).decode(),
        database_url="sqlite+aiosqlite:///:memory:",
        data_root=tmp_path / "data",
        traefik_dynamic_dir=tmp_path / "traefik",
        row_map_path=tmp_path / "row-map.json",
        admin_password="",
    )
    credentials = InstanceCredentials(
        bearer="dshp_bearer", hmac_secret="hmac-secret", virtual_key="dshp_virtual"
    )

    env = _instance_env(config=config, instance=instance, project=project, credentials=credentials)

    # The native loader must dlopen in place so /tmp can stay noexec (M2a
    # hardening); relaxing the mount is not the fix.
    assert env["NARB_DISABLE_NATIVE_CACHE"] == "1"
    # pip --user and dsh's interpreter must resolve the same writable
    # user-site the entrypoint installs into (M6 Task 4).
    assert env["HOME"] == "/home/dsh/.dsh"
    assert env["DSH_PLATFORM_INSTANCE_TOKEN"] == "dshp_bearer"
    assert env["DSH_PLATFORM_INSTANCE_SECRET"] == "hmac-secret"
    assert env["DSH_PLATFORM_LLM_KEY"] == "dshp_virtual"
    assert env["DSH_PUBLIC_URL"] == f"https://dsh.example.com/dsh/{instance.public_id}/"


async def test_mark_error_redacts_recoverable_secrets(
    tmp_path: Path,
    async_engine: AsyncEngine,
    async_session: AsyncSession,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    instance = await _mk_instance(async_session, state="running", container_id="cid")
    box = SecretBox(base64.b64encode(b"k" * 32).decode())
    launch_token = "launch-token-secret-value"
    cookie = "dsh-auth-cookie-secret-value"
    hmac_secret = "hmac-secret-value-1234"
    instance.launch_token_encrypted = box.encrypt(launch_token)
    instance.upstream_cookie_encrypted = box.encrypt(cookie)
    async_session.add(
        InstanceApiKey(
            instance_id=instance.id,
            key_prefix="dshp_prefix",
            bearer_hash="x" * 64,
            hmac_secret_encrypted=box.encrypt(hmac_secret),
            status="active",
        )
    )
    await async_session.commit()

    tasks = TaskRegistry()
    async with httpx.AsyncClient() as http:
        service = _service(
            tmp_path,
            async_engine,
            async_session_factory,
            FakeClient(FakeContainer("exited")),
            tasks,
            http,
        )
        detail = f"boot failed: {launch_token} {cookie} {hmac_secret}"
        await service.mark_error(instance.id, "start_failed", detail)

    async with async_session_factory() as db:
        row = await db.get(Instance, instance.id)
        assert row is not None
        assert row.state == "error"
        assert row.error_code == "start_failed"
        assert row.error_detail is not None
        # The public entry point must scrub caller-supplied detail itself, not
        # trust the caller: error_detail is shown to admins (item 4b).
        for secret in (launch_token, cookie, hmac_secret):
            assert secret not in row.error_detail
        # Non-secret context survives, so redaction is targeted, not a wipe.
        assert "boot failed" in row.error_detail
