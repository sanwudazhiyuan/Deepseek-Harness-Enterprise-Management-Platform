"""Gateway launcher: one service graph, two listeners, one shutdown decision.

The properties worth protecting are structural, so the servers are fakes:

* both apps are built over the *same* ``GatewayServices`` (the scheduler is
  in-process state, so a second graph would be a second, empty scheduler);
* a stop signal reaches both listeners;
* if either listener fails or exits on its own, the other is stopped too and
  the process exits non-zero.
"""

from __future__ import annotations

import asyncio
import signal
from types import SimpleNamespace

import pytest

from gateway import serve


class FakeServer:
    def __init__(self, name: str, *, raises: Exception | None = None) -> None:
        self.name = name
        self.raises = raises
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self._exit = asyncio.Event()

    # ``should_exit`` is how the launcher addresses a real uvicorn server, so
    # the fake exposes the same attribute and turns it into a wake-up.
    @property
    def should_exit(self) -> bool:
        return self._exit.is_set()

    @should_exit.setter
    def should_exit(self, value: bool) -> None:
        if value:
            self._exit.set()

    async def serve(self) -> None:
        self.started.set()
        if self.raises is not None:
            raise self.raises
        await self._exit.wait()
        self.stopped.set()


@pytest.fixture
def config() -> SimpleNamespace:
    return SimpleNamespace(
        gateway_bind="127.0.0.1",
        gateway_public_port=18000,
        gateway_internal_port=18002,
    )


def _patch_servers(
    monkeypatch: pytest.MonkeyPatch,
    public: FakeServer,
    internal: FakeServer,
    seen: dict[str, object],
) -> None:
    monkeypatch.setattr(
        serve, "create_model_app", lambda services: seen.setdefault("model", services)
    )
    monkeypatch.setattr(
        serve,
        "create_internal_app",
        lambda services, **kwargs: seen.setdefault("internal", services),
    )

    def fake_server(app: object, config: object, port: int) -> FakeServer:
        return public if port == 18000 else internal

    monkeypatch.setattr(serve, "_server", fake_server)


async def test_both_listeners_share_one_service_graph(
    monkeypatch: pytest.MonkeyPatch, config: SimpleNamespace
) -> None:
    public, internal = FakeServer("public"), FakeServer("internal")
    seen: dict[str, object] = {}
    _patch_servers(monkeypatch, public, internal, seen)
    graph = object()

    run = asyncio.create_task(serve._run(config, graph))  # type: ignore[arg-type]
    await public.started.wait()
    await internal.started.wait()
    public.should_exit = internal.should_exit = True

    assert await run == 0
    assert seen["model"] is graph
    assert seen["internal"] is graph


async def test_a_failed_listener_stops_the_other(
    monkeypatch: pytest.MonkeyPatch, config: SimpleNamespace
) -> None:
    public = FakeServer("public", raises=RuntimeError("bind failed"))
    internal = FakeServer("internal")
    _patch_servers(monkeypatch, public, internal, {})

    code = await serve._run(config, object())  # type: ignore[arg-type]

    assert code == 1
    # The surviving listener was told to stop rather than left serving alone.
    assert internal.should_exit


async def test_stop_signal_reaches_both_listeners(
    monkeypatch: pytest.MonkeyPatch, config: SimpleNamespace
) -> None:
    public, internal = FakeServer("public"), FakeServer("internal")
    _patch_servers(monkeypatch, public, internal, {})
    handlers: dict[int, object] = {}

    def fake_add(signum: int, callback: object) -> None:
        handlers[signum] = callback

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", fake_add)
    monkeypatch.setattr(loop, "remove_signal_handler", lambda signum: True)

    run = asyncio.create_task(serve._run(config, object()))  # type: ignore[arg-type]
    await public.started.wait()
    await internal.started.wait()

    handlers[signal.SIGTERM]()  # type: ignore[operator]

    assert await run == 0
    assert public.should_exit and internal.should_exit
    assert public.stopped.is_set() and internal.stopped.is_set()
