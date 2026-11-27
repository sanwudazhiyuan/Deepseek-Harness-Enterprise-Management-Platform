"""Two-process launcher for the network-isolated API listeners.

The public app binds ``DSHP_PUBLIC_BIND:8000`` and the internal app binds
``DSHP_INTERNAL_BIND:8001``, each in its own uvicorn process. Production
config rejects wildcard binds, so the internal control port stays on its
dedicated interface. If either process exits, both are shut down.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from types import FrameType

from platform_core.config import get_config


def _spawn(module: str, host: str, port: int) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            module,
            "--factory",
            "--host",
            host,
            "--port",
            str(port),
            "--no-access-log",
        ]
    )


def _clean_exit(returncode: int | None) -> bool:
    """Whether a child's exit status is a clean shutdown.

    uvicorn 0.54 replays SIGTERM, so a graceful shutdown can surface as
    ``-15`` (terminated by SIGTERM) instead of ``0``. Treat that as success;
    a force-kill (``-9``) or any other non-zero status stays a failure.
    """
    return returncode in (0, -signal.SIGTERM)


def _shutdown(proc: subprocess.Popen[bytes]) -> None:
    """Terminate a child, force-killing and reaping it if it does not exit."""
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        # kill() only delivers the signal; wait() reaps the child so its
        # returncode becomes an int (e.g. -9 on POSIX) instead of staying
        # None, and no zombie is left behind. The exit decision below must
        # see the real status, not mistake a force-kill for a clean shutdown.
        proc.wait()


def main() -> int:
    config = get_config()
    stopping: bool = False

    def _stop(signum: int, frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = True

    # Handlers go in before any child exists so a SIGTERM during startup
    # cannot orphan an already-spawned listener.
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    children: list[subprocess.Popen[bytes]] = []
    try:
        children.append(_spawn("platform_api.main:public_app", config.public_bind, 8000))
        children.append(_spawn("platform_api.main:internal_app", config.internal_bind, 8001))
    except BaseException:
        # A failed spawn (e.g. resource exhaustion on the second listener)
        # must not leave the first child running unmanaged.
        for proc in children:
            _shutdown(proc)
        raise
    public, internal = children
    while not stopping:
        if public.poll() is not None or internal.poll() is not None:
            break
        time.sleep(0.5)
    for proc in children:
        _shutdown(proc)
    # Every child has been waited on, so both returncodes are real exit
    # statuses here; a SIGTERM-terminated child (-15) is a clean uvicorn
    # shutdown, while a force-killed child (-9) correctly yields failure.
    return 0 if _clean_exit(public.returncode) and _clean_exit(internal.returncode) else 1


if __name__ == "__main__":
    raise SystemExit(main())
