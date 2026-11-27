#!/usr/bin/env python3
"""Write one Traefik dynamic file with the minted dsh cookie injected.

The generated file is a live session credential: it is gitignored and written
with mode 600 on POSIX hosts. `_shared.yml` and the static config are the only
committed Traefik files.

The write is atomic (mkstemp in the target directory + replace). On a Linux
host that is also what the file provider watches for a configuration reload;
on Docker Desktop for Windows bind-mount events do not reach the VM, so
Traefik must be restarted after a re-render.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

import yaml

# dsh 0.2.2-rc.1 emits `v<version>.<base64url(body)>.<base64url(signature)>`.
# fullmatch rejects whitespace, newlines and anything that could not be sent
# as a single Cookie header value.
COOKIE_PATTERN = re.compile(
    r"dsh-auth-[A-Za-z0-9_-]+=v[0-9]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
)
DEFAULT_TARGET = Path(__file__).resolve().parent / "traefik" / "dynamic" / "spike.yml"


def build_template(cookie: str) -> dict:
    return {
        "http": {
            "routers": {
                "dsh-spike": {
                    "rule": "PathPrefix(`/dsh/spike/`)",
                    "priority": 100,
                    "middlewares": ["platform-auth@file", "inject-spike", "strip-spike"],
                    "service": "dsh-spike",
                },
                "dsh-spike-redirect": {
                    "rule": "Path(`/dsh/spike`)",
                    "priority": 110,
                    "middlewares": ["redirect-spike"],
                    "service": "noop@internal",
                },
                "sse": {
                    "rule": "PathPrefix(`/sse/`)",
                    "priority": 50,
                    "middlewares": ["platform-auth@file"],
                    "service": "sse",
                },
            },
            "middlewares": {
                "redirect-spike": {
                    "redirectRegex": {
                        # Keep the query string: `/dsh/spike?token=...` must
                        # become `/dsh/spike/?token=...`, not bare `/dsh/spike/`.
                        "regex": r"^(.*/dsh/spike)(\?.*)?$",
                        "replacement": r"$1/$2",
                        "permanent": False,
                    }
                },
                "inject-spike": {
                    "headers": {"customRequestHeaders": {"Cookie": cookie}}
                },
                "strip-spike": {"stripPrefix": {"prefixes": ["/dsh/spike/"]}},
            },
            "services": {
                "dsh-spike": {"loadBalancer": {"servers": [{"url": "http://dsh:3080"}]}},
                "sse": {"loadBalancer": {"servers": [{"url": "http://sse:9000"}]}},
            },
        }
    }


def write_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=target.parent
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    finally:
        # os.replace() removes tmp on success; this only fires on failure.
        if tmp.exists():
            tmp.unlink()


def main() -> int:
    cookie = os.environ.get("SPIKE_COOKIE", "")
    if COOKIE_PATTERN.fullmatch(cookie) is None:
        print(
            "SPIKE_COOKIE must be a single minted dsh-auth cookie pair "
            "(dsh-auth-<name>=v<N>.<body>.<sig>)",
            file=sys.stderr,
        )
        return 2
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_TARGET
    write_atomic(target, yaml.safe_dump(build_template(cookie), sort_keys=False))
    print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
