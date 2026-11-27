"""Background supervision of instance containers: idle stop and crash recovery.

The supervisor runs only in the public API process (single-writer assumption,
see ``instances.py``). ``reap_once`` marks instances stuck in a transitional
state as errored and stops idle ones; ``monitor_once`` restarts containers
that exited unexpectedly, with exponential backoff capped at ``MAX_RESTARTS``.
Error details written to the database are fixed, secret-free strings.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.services.activity import ActivityStore
from platform_api.services.docker_runtime import DockerRuntime
from platform_api.services.instances import InstanceService
from platform_api.services.tasks import TaskRegistry
from platform_core.models import Instance, Lease
from platform_core.timeutil import utcnow

logger = logging.getLogger(__name__)

STUCK_SECONDS = 120
MAX_RESTARTS = 3


def is_stuck(
    state: str, updated_at: datetime, now: datetime, seconds: float = STUCK_SECONDS
) -> bool:
    return state in {"provisioning", "starting"} and now - updated_at > timedelta(seconds=seconds)


def is_idle(*, active_leases: int, last_active: float | None, now: float, timeout: int) -> bool:
    return active_leases == 0 and last_active is not None and now - last_active > timeout


def restart_delay(attempt: int) -> int:
    if attempt < 1 or attempt > MAX_RESTARTS:
        raise ValueError(f"attempt must be 1..{MAX_RESTARTS}")
    # int() keeps the return type concrete: ``**`` is typed Any because a
    # negative exponent would yield float (impossible after the guard above).
    return int(4 ** (attempt - 1))


class InstanceSupervisor:
    def __init__(
        self,
        *,
        instance_service: InstanceService,
        sessionmaker: async_sessionmaker[AsyncSession],
        activity: ActivityStore,
        docker: DockerRuntime | None,
        tasks: TaskRegistry,
        idle_timeout_seconds: int = 1800,
        interval_seconds: float = 30.0,
        stuck_seconds: float = STUCK_SECONDS,
    ) -> None:
        self._service = instance_service
        self._sessionmaker = sessionmaker
        self._activity = activity
        self._docker = docker
        self._tasks = tasks
        self._idle_timeout = idle_timeout_seconds
        self._interval = interval_seconds
        self._stuck_seconds = stuck_seconds
        self._task: asyncio.Task[None] | None = None
        self._attempts: dict[str, int] = {}

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="instance-supervisor")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await self.reap_once()
                await self.monitor_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("instance supervisor iteration failed")
            await asyncio.sleep(self._interval)

    async def reap_once(self, now: datetime | None = None) -> None:
        moment = now or utcnow()
        async with self._sessionmaker() as db:
            stuck = (
                (
                    await db.execute(
                        select(Instance).where(Instance.state.in_(["provisioning", "starting"]))
                    )
                )
                .scalars()
                .all()
            )
            for instance in stuck:
                if is_stuck(
                    instance.state, instance.updated_at, moment, seconds=self._stuck_seconds
                ):
                    await self._service.mark_error(
                        instance.id,
                        "start_timeout",
                        f"instance did not become ready in {self._stuck_seconds:g}s",
                    )
            running = (
                (await db.execute(select(Instance).where(Instance.state.in_(["running", "stale"]))))
                .scalars()
                .all()
            )
            for instance in running:
                active = await db.scalar(
                    select(func.count())
                    .select_from(Lease)
                    .where(Lease.instance_id == instance.id, Lease.state == "running")
                )
                last = await self._activity.last_active(str(instance.id))
                if last is None and instance.last_active_at is not None:
                    last = instance.last_active_at.timestamp()
                if is_idle(
                    active_leases=int(active or 0),
                    last_active=last,
                    now=moment.timestamp(),
                    timeout=self._idle_timeout,
                ):
                    logger.info("stopping idle instance %s", instance.public_id)
                    await self._service.stop(instance)

    async def monitor_once(self) -> None:
        if self._docker is None:
            return
        # Bind a local so the non-optional type survives the await points below.
        docker = self._docker
        async with self._sessionmaker() as db:
            running = (
                (
                    await db.execute(
                        select(Instance).where(
                            Instance.state.in_(["running", "stale"]),
                            Instance.container_id.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            snapshots: list[tuple[uuid.UUID, str, str]] = []
            for instance in running:
                if instance.container_id is None:
                    continue
                snapshots.append((instance.id, str(instance.public_id), instance.container_id))
        for instance_id, public_id, container_id in snapshots:
            try:
                container = await docker.get(container_id)
                await asyncio.to_thread(container.reload)
                status: str = container.status
            except Exception:
                status = "missing"
            if status == "running":
                self._attempts.pop(public_id, None)
                continue
            attempt = self._attempts.get(public_id, 0) + 1
            self._attempts[public_id] = attempt
            if attempt > MAX_RESTARTS:
                self._attempts.pop(public_id, None)
                await self._service.mark_error(
                    instance_id, "restart_exhausted", f"container stayed {status} after 3 restarts"
                )
                continue
            delay = restart_delay(attempt)
            logger.warning("restarting instance %s in %ss (attempt %s)", public_id, delay, attempt)
            self._tasks.spawn(
                f"restart:{public_id}:{attempt}", self._delayed_restart(instance_id, delay)
            )

    async def _delayed_restart(self, instance_id: uuid.UUID, delay: int) -> None:
        await asyncio.sleep(delay)
        await self._service.restart_by_id(instance_id)
