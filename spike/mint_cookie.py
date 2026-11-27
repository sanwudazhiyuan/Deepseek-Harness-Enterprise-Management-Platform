#!/usr/bin/env python3
"""Read the dsh launch token and mint the browser cookie.

On Docker Desktop for Windows the host cannot reach a container's bridge IP,
so the HTTP request runs in a one-shot `mint` helper container on the `spike`
network. This script only orchestrates:

1. poll `docker compose logs dsh` until the `dsh web: <url>` line appears
   (the healthcheck proves the port answers 401, not that the token exists);
2. hand the token to the helper over stdin, so it never appears in argv or the
   container environment;
3. print exactly one `dsh-auth-...=...` pair on stdout.

The helper also probes the cookie against dsh and fails if dsh rejects it, so
an invalid render cannot happen silently. Diagnostics go to stderr and never
include the token or cookie.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PROJECT = "dshp-spike"
SPIKE_DIR = Path(__file__).resolve().parent
COMPOSE_FILE = SPIKE_DIR / "docker-compose.yml"
LAUNCH_LINE = re.compile(r"^dsh web: (https?://\S+)$", re.MULTILINE)
# Compose --no-log-prefix still emits the ANSI erase-line sequence.
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
COOKIE_LINE = re.compile(
    r"^(dsh-auth-[A-Za-z0-9_-]+=v[0-9]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)$",
    re.MULTILINE,
)
DEFAULT_PUBLIC_AUTHORITY = "localhost:8080"
READY_TIMEOUT_SECONDS = 60.0
POLL_INTERVAL_SECONDS = 1.0


def compose(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "-p", PROJECT, "-f", str(COMPOSE_FILE), *args],
        text=True,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )


def public_authority() -> str:
    """Resolve the cookie authority from the same value dsh was started with."""
    override = os.environ.get("DSH_PUBLIC_URL", "").strip()
    if override:
        netloc = urlsplit(override).netloc
        if netloc:
            return netloc

    result = compose("config", "--format", "json", capture_output=True)
    if result.returncode == 0:
        try:
            environment = json.loads(result.stdout)["services"]["dsh"]["environment"] or {}
            netloc = urlsplit(str(environment.get("DSH_PUBLIC_URL", ""))).netloc
            if netloc:
                return netloc
        except (ValueError, KeyError, TypeError):
            pass
    return DEFAULT_PUBLIC_AUTHORITY


def read_launch_token() -> tuple[str, int] | None:
    """Poll the dsh logs and return (token, poll_count) once the URL appears."""
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    polls = 0
    while time.monotonic() < deadline:
        polls += 1
        result = compose("logs", "--no-log-prefix", "dsh", capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "docker compose logs failed")
        matches = LAUNCH_LINE.findall(ANSI_ESCAPE.sub("", result.stdout))
        if matches:
            # The newest line wins: after a restart the retained logs still
            # contain the old (now rejected) token.
            token = parse_qs(urlsplit(matches[-1]).query).get("token", [""])[0]
            if not token:
                raise RuntimeError("launch URL has no token parameter")
            return token, polls
        time.sleep(POLL_INTERVAL_SECONDS)
    return None


def main() -> int:
    try:
        found = read_launch_token()
        if found is None:
            print(
                f"launch line not found within {READY_TIMEOUT_SECONDS:.0f}s",
                file=sys.stderr,
            )
            return 2
        token, polls = found
        helper = compose(
            "run",
            "--rm",
            "-T",
            "-e",
            f"MINT_PUBLIC_AUTHORITY={public_authority()}",
            "mint",
            input=token + "\n",
            capture_output=True,
        )
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"mint failed: {exc}", file=sys.stderr)
        return 2

    if helper.returncode != 0:
        detail = helper.stderr.strip() or "no diagnostic"
        print(f"mint helper failed: {detail}", file=sys.stderr)
        return helper.returncode

    match = COOKIE_LINE.search(helper.stdout)
    if match is None:
        print("mint helper produced no valid dsh-auth cookie", file=sys.stderr)
        return 3

    print(match.group(1))
    print(f"ready after {polls} poll(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
