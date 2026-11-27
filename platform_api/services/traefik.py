"""Write Traefik dynamic configuration files for shared and instance routes.

The per-instance file injects the instance's platform session cookie, so it is
written atomically with mode 0600 and must never be logged.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

import yaml


def _atomic_write(path: Path, document: dict[str, Any]) -> Path:
    # mkstemp creates the temp file 0600 from the start: the cookie must never
    # sit in a world-readable temp file, even for the instant before a chmod.
    # On any failure the temp file is removed so no secret is left behind.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(yaml.safe_dump(document, sort_keys=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def write_shared(directory: Path, *, public_host: str = "platform-api") -> Path:
    # The public listener binds one address only. In production platform-api
    # is dual-homed (platform + dsh-net), so the service hostname can resolve
    # to the internal IP where nothing listens on :8000 and the edge 502s;
    # callers pass the configured public bind address to remove the ambiguity.
    base_url = f"http://{public_host}:8000"
    document: dict[str, Any] = {
        "http": {
            "routers": {
                "platform-api": {
                    "rule": (
                        "PathPrefix(`/api/`) || PathPrefix(`/admin`) || "
                        "PathPrefix(`/assets/`) || Path(`/`)"
                    ),
                    "priority": 10,
                    "service": "platform-api",
                },
                "platform-spa": {
                    "rule": "PathPrefix(`/`)",
                    "priority": 1,
                    "service": "platform-api",
                },
                # Defense in depth: platform-spa is a catch-all, so without
                # this higher-priority router an external client could reach
                # /internal/forward-auth directly and spoof X-Forwarded-Uri.
                # Black-hole /internal/ at the edge (noop@internal -> 404).
                # Traefik's own forwardAuth subrequest fetches the address
                # directly and never traverses these routers, so it is
                # unaffected (item 4c).
                "internal-deny": {
                    "rule": "PathPrefix(`/internal/`)",
                    "priority": 200,
                    "service": "noop@internal",
                },
            },
            "services": {
                "platform-api": {"loadBalancer": {"servers": [{"url": base_url}]}}
            },
            "middlewares": {
                "platform-auth": {
                    "forwardAuth": {
                        "address": f"{base_url}/internal/forward-auth",
                        "trustForwardHeader": False,
                        "authRequestHeaders": [
                            "Cookie",
                            # M2M callers authenticate with a project Bearer
                            # key; ForwardAuth must receive it to authorize.
                            "Authorization",
                            "X-Forwarded-Uri",
                            "X-Forwarded-Host",
                            "X-Forwarded-Proto",
                            "X-Forwarded-For",
                            "Accept",
                        ],
                    }
                }
            },
        }
    }
    return _atomic_write(directory / "_shared.yml", document)


def write_instance(directory: Path, public_id: str, container_ip: str, cookie: str) -> Path:
    router = f"dsh-{public_id}"
    document: dict[str, Any] = {
        "http": {
            "routers": {
                router: {
                    "rule": f"PathPrefix(`/dsh/{public_id}/`)",
                    "priority": 100,
                    "middlewares": [
                        "platform-auth@file",
                        f"inject-{public_id}",
                        f"strip-{public_id}",
                    ],
                    "service": router,
                },
                f"{router}-redirect": {
                    "rule": f"Path(`/dsh/{public_id}`)",
                    "priority": 110,
                    "middlewares": [f"redirect-{public_id}"],
                    "service": "noop@internal",
                },
            },
            "middlewares": {
                f"redirect-{public_id}": {
                    "redirectRegex": {
                        "regex": f"^.*/dsh/{public_id}$",
                        "replacement": f"/dsh/{public_id}/",
                        "permanent": False,
                    }
                },
                f"inject-{public_id}": {
                    "headers": {
                        "customRequestHeaders": {
                            "Cookie": cookie,
                            # Strip the platform credential before the request
                            # reaches the container: dsh never sees it, and an
                            # empty value removes the header in Traefik v3.
                            "Authorization": "",
                        }
                    }
                },
                f"strip-{public_id}": {"stripPrefix": {"prefixes": [f"/dsh/{public_id}/"]}},
            },
            "services": {
                router: {
                    "loadBalancer": {
                        "passHostHeader": True,
                        "servers": [{"url": f"http://{container_ip}:3080"}],
                    }
                }
            },
        }
    }
    return _atomic_write(directory / f"{public_id}.yml", document)


def remove_instance(directory: Path, public_id: str) -> None:
    (directory / f"{public_id}.yml").unlink(missing_ok=True)
