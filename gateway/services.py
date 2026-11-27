"""Shared service graph for the gateway's two listeners.

Built once per process before the apps exist, mirroring
``platform_api.main.build_services``. The model app's lifespan owns shutdown
of the HTTP client and (when it created it) the engine; an injected engine
belongs to the caller (tests).
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from gateway.admission import Admission, ImmediateAdmission, SchedulerAdmission
from gateway.scheduler import Scheduler
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.db import make_engine, make_sessionmaker


@dataclass
class GatewayServices:
    config: PlatformConfig
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    box: SecretBox
    http: httpx.AsyncClient
    admission: Admission
    #: Set only when the process opted into queue/lease admission. The model
    #: app's lifespan drives its stale-lease sweep when present.
    scheduler: Scheduler | None = None
    owns_engine: bool = True


def build_gateway_services(
    config: PlatformConfig,
    engine: AsyncEngine | None = None,
    *,
    admission: Admission | None = None,
    scheduler: Scheduler | None = None,
) -> GatewayServices:
    """Assemble the service graph; ``admission`` defaults to immediate forwarding.

    Passing ``scheduler`` is the M3b opt-in: when no explicit ``admission`` is
    given, a :class:`SchedulerAdmission` shares it. Existing callers (and the
    M3a integration suite) keep :class:`ImmediateAdmission` by default.
    """
    owns_engine = engine is None
    app_engine = engine or make_engine(config.database_url)
    sessionmaker = make_sessionmaker(app_engine)
    box = SecretBox(config.master_key)
    if admission is None:
        if scheduler is not None:
            admission = SchedulerAdmission(
                sessionmaker=sessionmaker,
                scheduler=scheduler,
                box=box,
                config=config,
            )
        else:
            admission = ImmediateAdmission()
    timeout = httpx.Timeout(
        connect=config.upstream_connect_timeout_seconds,
        read=config.upstream_read_timeout_seconds,
        write=config.upstream_total_timeout_seconds,
        pool=config.upstream_connect_timeout_seconds,
    )
    http = httpx.AsyncClient(timeout=timeout, limits=httpx.Limits(max_connections=200))
    return GatewayServices(
        config=config,
        engine=app_engine,
        sessionmaker=sessionmaker,
        box=box,
        http=http,
        admission=admission,
        scheduler=scheduler,
        owns_engine=owns_engine,
    )
