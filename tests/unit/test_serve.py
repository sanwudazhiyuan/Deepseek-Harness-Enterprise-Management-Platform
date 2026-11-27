"""Launcher shutdown logic: exit codes, child reaping, and startup robustness.

Everything is faked (children, signals, sleep, config) so the tests are fast
and deterministic. FakeChild models POSIX semantics: kill() only delivers
the signal and returncode stays None until wait() reaps the child.
"""

import signal
import subprocess
from types import SimpleNamespace

import pytest

from platform_api import serve


class FakeChild:
    def __init__(
        self,
        *,
        returncode: int | None = None,
        ignore_terminate: bool = False,
        terminate_exit: int = 0,
    ) -> None:
        self.returncode = returncode
        self.ignore_terminate = ignore_terminate
        self.terminate_exit = terminate_exit
        self.terminated = False
        self.killed = False
        self.wait_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self.ignore_terminate and self.returncode is None:
            self.returncode = self.terminate_exit

    def kill(self) -> None:
        # POSIX: SIGKILL is delivered, but the exit status is only collected
        # by wait(); returncode must stay None until then.
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self.returncode is None:
            if self.killed:
                self.returncode = -9
            else:
                raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0)
        return self.returncode


def _run_main(monkeypatch: pytest.MonkeyPatch, spawn_results: list[object]):
    """Run serve.main() with faked children, signals, sleep, and config."""
    events: list[tuple[str, object]] = []
    handlers: dict[int, object] = {}
    spawned: list[FakeChild] = []
    results = iter(spawn_results)

    def fake_signal(signum: int, handler: object) -> None:
        events.append(("signal", signum))
        handlers[signum] = handler

    def fake_sleep(seconds: float) -> None:
        # Simulate the operator sending SIGTERM after the first poll round.
        handlers[signal.SIGTERM](signal.SIGTERM, None)  # type: ignore[operator]

    def fake_spawn(module: str, host: str, port: int) -> FakeChild:
        events.append(("spawn", module))
        result = next(results)
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, FakeChild)
        spawned.append(result)
        return result

    monkeypatch.setattr(serve.signal, "signal", fake_signal)
    monkeypatch.setattr(serve.time, "sleep", fake_sleep)
    monkeypatch.setattr(serve, "_spawn", fake_spawn)
    monkeypatch.setattr(
        serve,
        "get_config",
        lambda: SimpleNamespace(public_bind="127.0.0.1", internal_bind="127.0.0.1"),
    )
    code = serve.main()
    return code, spawned, events


def test_clean_exit_when_both_children_exit_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    public = FakeChild(returncode=0)
    internal = FakeChild(returncode=0)
    code, _spawned, _events = _run_main(monkeypatch, [public, internal])
    assert code == 0
    assert not public.terminated and not public.killed
    assert not internal.terminated and not internal.killed


def test_force_killed_child_yields_failure_and_is_reaped(monkeypatch: pytest.MonkeyPatch) -> None:
    public = FakeChild()
    internal = FakeChild(ignore_terminate=True)
    code, _spawned, _events = _run_main(monkeypatch, [public, internal])
    # A SIGKILLed child must read as failure, not as a clean shutdown.
    assert code == 1
    assert internal.killed
    # wait() must follow kill(): the child is reaped (returncode -9, not None)
    # so no zombie is left behind and the exit decision sees a real status.
    assert internal.returncode == -9
    assert internal.wait_calls >= 2
    assert public.returncode == 0


def test_sigterm_terminated_children_count_as_clean_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # uvicorn 0.54 replays SIGTERM, so a graceful child shutdown reports -15
    # (terminated by SIGTERM) rather than 0. The launcher must not turn a clean
    # container stop into exit code 1 (M12).
    public = FakeChild(terminate_exit=-signal.SIGTERM)
    internal = FakeChild(terminate_exit=-signal.SIGTERM)
    code, _spawned, _events = _run_main(monkeypatch, [public, internal])
    assert code == 0
    assert public.returncode == -signal.SIGTERM
    assert internal.returncode == -signal.SIGTERM


@pytest.mark.parametrize(
    ("returncode", "clean"),
    [
        (0, True),
        (-signal.SIGTERM, True),
        (-9, False),  # SIGKILL, spelled numerically: Windows has no SIGKILL
        (1, False),
        (None, False),
    ],
)
def test_clean_exit_interpretation(returncode: int | None, clean: bool) -> None:
    assert serve._clean_exit(returncode) is clean


def test_child_exiting_nonzero_yields_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    public = FakeChild(returncode=2)
    internal = FakeChild(returncode=0)
    code, _spawned, _events = _run_main(monkeypatch, [public, internal])
    assert code == 1


def test_signal_handlers_installed_before_spawning(monkeypatch: pytest.MonkeyPatch) -> None:
    code, _spawned, events = _run_main(
        monkeypatch, [FakeChild(returncode=0), FakeChild(returncode=0)]
    )
    assert code == 0
    # A SIGTERM during startup must hit our handler, not the default
    # disposition that would orphan an already-spawned child.
    assert [kind for kind, _detail in events] == ["signal", "signal", "spawn", "spawn"]


def test_failed_second_spawn_cleans_up_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    public = FakeChild()
    with pytest.raises(OSError, match="resource exhaustion"):
        _run_main(monkeypatch, [public, OSError("resource exhaustion")])
    assert public.terminated
    assert public.returncode == 0  # terminated and reaped, not orphaned
