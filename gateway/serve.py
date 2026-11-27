"""Launcher for the gateway's two network-isolated listeners.

The model app binds ``DSHP_GATEWAY_BIND:DSHP_GATEWAY_PUBLIC_PORT`` and the
internal lease app binds the same interface on
``DSHP_GATEWAY_INTERNAL_PORT``. Both run as two uvicorn servers *in one
process*, over one :class:`GatewayServices` graph.

That co-location is a requirement, not a convenience: the scheduler is the
sole owner of admission slots and it is an in-process asyncio object
(spec §9.7). The heartbeat/release/expiry routes reach a slot directly, so
they must run where the slots live; a separate control process would hold an
empty scheduler and could only ever answer from the database.

uvicorn installs per-server SIGINT/SIGTERM handlers in ``capture_signals``,
so two servers in one loop would overwrite each other's handler and a
termination signal would stop only one listener. :class:`_Listener` therefore
opts out of signal capture and this module owns the handlers: one signal sets
``should_exit`` on both servers, and an unexpected exit of either listener
stops the other. Production config rejects wildcard binds, so the internal
control port stays on its dedicated interface.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Callable, Iterator
from types import FrameType
from typing import Any

import uvicorn
from fastapi import FastAPI

from gateway.config import get_config
from gateway.internal_app import create_internal_app
from gateway.model_app import build_scheduler, create_model_app
from gateway.services import GatewayServices, build_gateway_services
from platform_core.config import PlatformConfig

_STOP_SIGNALS: tuple[signal.Signals, ...] = (signal.SIGTERM, signal.SIGINT)


class _Listener(uvicorn.Server):
    """A uvicorn server that leaves signal handling to the launcher."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # No handlers installed here; ``serve`` owns them so that one signal
        # reaches both listeners.
        yield


def build_services(config: PlatformConfig) -> GatewayServices:
    """Build the one service graph both listeners share."""

    return build_gateway_services(config, scheduler=build_scheduler(config))


def _server(app: FastAPI, config: PlatformConfig, port: int) -> _Listener:
    return _Listener(
        uvicorn.Config(
            app,
            host=config.gateway_bind,
            port=port,
            access_log=False,
        )
    )


async def _run(config: PlatformConfig, services: GatewayServices) -> int:
    model = _server(create_model_app(services), config, config.gateway_public_port)
    internal = _server(
        create_internal_app(services, owns_services=False),
        config,
        config.gateway_internal_port,
    )
    listeners = (model, internal)
    tasks = [asyncio.create_task(server.serve()) for server in listeners]
    loop = asyncio.get_running_loop()

    def _stop(*_: object) -> None:
        for server in listeners:
            server.should_exit = True

    installed: list[signal.Signals] = []
    _Handler = Callable[[int, FrameType | None], Any] | int | signal.Handlers | None
    inherited: list[tuple[signal.Signals, _Handler]] = []
    for signum in _STOP_SIGNALS:
        try:
            loop.add_signal_handler(signum, _stop)
        except NotImplementedError:
            # Windows has no loop-level signal handlers; the process-level
            # handler runs on the main thread, which is where the loop runs.
            # The previous handler is restored on the way out so a test or an
            # embedding process keeps its own disposition.
            try:
                inherited.append((signum, signal.signal(signum, lambda s, f: _stop())))
            except ValueError:
                # Not the main thread: nothing to install, and shutdown then
                # relies on a listener exiting.
                continue
        else:
            installed.append(signum)

    failed = False
    try:
        # Whichever listener finishes first (a signal, a startup failure, or a
        # crash) ends the other: half a gateway is worse than none, and the
        # container healthcheck would otherwise flap forever.
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        _stop()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        failed = any(isinstance(result, BaseException) for result in results)
    finally:
        for signum in installed:
            with contextlib.suppress(NotImplementedError):
                loop.remove_signal_handler(signum)
        for signum, previous in inherited:
            signal.signal(signum, previous)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    return 1 if failed else 0


def main() -> int:
    config = get_config()
    services = build_services(config)
    try:
        return asyncio.run(_run(config, services))
    except KeyboardInterrupt:
        # The loop-level handler normally catches SIGINT first; this keeps a
        # Ctrl-C during startup from surfacing as a traceback.
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
