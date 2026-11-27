"""Thin async wrapper over the Docker SDK for instance containers.

Every SDK call is blocking, so each runs in ``asyncio.to_thread``; the event
loop keeps serving requests while a container starts.

The container spec is where the isolation contract lives: non-root, read-only
root filesystem, all capabilities dropped, ``no-new-privileges``, resource
limits, no published ports, and only the instance's own home and workspace
bind-mounted writable. Skills are mounted read-only, and the instance's own
overlay is bind-mounted as a single file rather than the whole overlay
directory: every container runs as the same uid, so a directory mount would
let one tenant read another tenant's entitlements.

Container logs carry the launch token, the minted cookie, and any secret the
instance prints from its environment. Everything read out of the container
goes through :func:`redact_logs` with the spec's secret values before it can
reach a log file, an error message, or the database.

Ordering contract for the supervisor (M2b): the overlay file (and, when the
project has Python requirements, the requirements file) must be written
*before* the container is created. ``start`` refuses a missing or non-regular
overlay so Docker never auto-creates the bind source as a directory. Because
the overlay is a single-file bind mount and ``overlay_store.write_overlay``
publishes it with ``os.replace`` (which swaps the inode), a running container
keeps reading the document it was created with. Rewriting the file under a
live container does not take effect; applying a configuration change means
recreating/restarting the instance, not editing the overlay in place.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

LAUNCH_LINE = re.compile(r"^dsh web: (https?://\S+)$", re.MULTILINE)
TOKEN_QUERY = re.compile(r"(token=)[^&\s]+")
AUTH_COOKIE = re.compile(r"(dsh-auth-[^=;\s]+)=([^;\s]+)")

#: Environment variables whose values are credentials. They are passed to the
#: container and must never survive into logs or error details.
SECRET_ENV_KEYS = (
    "DSH_PLATFORM_INSTANCE_TOKEN",
    "DSH_PLATFORM_INSTANCE_SECRET",
    "DSH_PLATFORM_LLM_KEY",
)
#: Shorter values are not replaced literally: they would match ordinary words
#: in a log and destroy the diagnostic the message exists for.
MIN_REDACT_LENGTH = 8


def container_name(public_id: str) -> str:
    return f"dshp-{public_id.replace('-', '')}"


def redact_logs(text: str, secrets: tuple[str, ...] | list[str] = ()) -> str:
    """Replace launch tokens, the auth cookie, and known secrets with ``***``.

    Accepted risk (bearer / virtual key): the instance bearer token
    (``DSH_PLATFORM_INSTANCE_TOKEN``) and virtual key (``DSH_PLATFORM_LLM_KEY``)
    are stored hash-only and cannot be recovered, so they are absent from the
    ``secrets`` a caller can reconstruct. If dsh prints either value *bare* to
    stdout (not in a ``token=`` URL), neither the literal replacement nor the
    ``token=``/``dsh-auth-*`` patterns catch it and it would survive into admin
    logs. This is accepted: both are high-entropy random tokens, dsh is not
    expected to echo them bare, and the launch-URL form is covered by the
    ``token=`` pattern. Closing it fully would require recoverable storage or a
    generic secret scanner, neither of which is warranted today.
    """
    for secret in secrets:
        if len(secret) >= MIN_REDACT_LENGTH:
            text = text.replace(secret, "***")
    text = TOKEN_QUERY.sub(r"\1***", text)
    return AUTH_COOKIE.sub(r"\1=***", text)


@dataclass
class ContainerSpec:
    public_id: str
    image: str
    env: dict[str, str]
    home_path: str
    workspace_path: str
    skills_path: str
    overlay_path: str
    network: str
    memory_limit: str = "2g"
    pids_limit: int = 512
    nano_cpus: int = 2_000_000_000
    labels: dict[str, str] = field(default_factory=dict)
    #: Host file with the instance's effective Python requirements (M6).
    #: ``None`` means the project has no requirements: neither the file nor
    #: the wheelhouse is mounted or validated, so a requirements-free project
    #: never needs a wheelhouse directory on the host.
    requirements_path: str | None = None
    #: Host wheelhouse directory (``cfg.wheelhouse_dir``), mounted read-only
    #: at ``/data/wheelhouse`` only alongside a requirements file.
    wheelhouse_path: str | None = None
    #: ``(host_tree, container_path)`` per enabled, ready plugin with a bundle
    #: (§5.4). Each is a read-only per-plugin bind of
    #: ``<data_root>/plugins/<package_name>/<version>`` at
    #: ``/opt/dsh-plugins/<package_name>/<version>`` -- never the whole
    #: plugins root. Empty means no plugin mount at all, so a project without
    #: plugins starts with an unchanged spec.
    plugin_mounts: list[tuple[str, str]] = field(default_factory=list)

    @property
    def overlay_target(self) -> str:
        return f"/data/dsh/overlays/{self.public_id}.yml"

    @property
    def requirements_target(self) -> str | None:
        # Derived from the filename so the entrypoint's fixed path
        # /data/dsh/requirements/<public-id>.txt is addressed regardless of
        # where the host stores the file.
        if self.requirements_path is None:
            return None
        return f"/data/dsh/requirements/{Path(self.requirements_path).name}"

    def check_requirements_consistency(self) -> None:
        """Fail fast on a broken requirements/wheelhouse contract.

        The instance service sets the two fields together; a lone field would
        mount half the contract. The filename must be ``<public_id>.txt``
        because the entrypoint reads exactly that fixed path — any other name
        would silently skip the install instead of failing.
        """
        if (self.requirements_path is None) != (self.wheelhouse_path is None):
            raise ValueError("requirements_path and wheelhouse_path must be set together")
        if self.requirements_path is not None:
            expected = f"{self.public_id}.txt"
            if Path(self.requirements_path).name != expected:
                raise ValueError(
                    f"requirements file must be named {expected}: {self.requirements_path}"
                )

    def secret_values(self) -> list[str]:
        return [
            self.env[key]
            for key in SECRET_ENV_KEYS
            if self.env.get(key) and len(self.env[key]) >= MIN_REDACT_LENGTH
        ]

    def to_kwargs(self) -> dict[str, Any]:
        self.check_requirements_consistency()
        volumes: dict[str, dict[str, str]] = {
            self.home_path: {"bind": "/home/dsh/.dsh", "mode": "rw"},
            self.workspace_path: {"bind": "/workspace", "mode": "rw"},
            self.skills_path: {"bind": "/data/skills", "mode": "ro"},
            # Only this instance's overlay: the directory is shared by all
            # tenants and every container runs as uid 1000.
            self.overlay_path: {"bind": self.overlay_target, "mode": "ro"},
        }
        requirements_target = self.requirements_target
        if self.requirements_path is not None and requirements_target is not None:
            # Single-file bind for the same tenant-isolation reason as the
            # overlay; the wheelhouse is shared read-only package content.
            volumes[self.requirements_path] = {"bind": requirements_target, "mode": "ro"}
        if self.wheelhouse_path is not None:
            volumes[self.wheelhouse_path] = {"bind": "/data/wheelhouse", "mode": "ro"}
        for host_tree, container_path in self.plugin_mounts:
            # Per-plugin read-only binds, exactly where the overlay insert
            # points; the whole plugins root is never mounted.
            volumes[host_tree] = {"bind": container_path, "mode": "ro"}
        return {
            "name": container_name(self.public_id),
            "detach": True,
            "environment": self.env,
            "network": self.network,
            "volumes": volumes,
            "read_only": True,
            "tmpfs": {"/tmp": "rw,noexec,nosuid,size=256m"},
            "mem_limit": self.memory_limit,
            "pids_limit": self.pids_limit,
            "nano_cpus": self.nano_cpus,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "user": "1000:1000",
            "labels": {"dshp.role": "instance", **self.labels},
            "log_config": {
                "type": "json-file",
                "config": {"max-size": "20m", "max-file": "5"},
            },
        }


@dataclass(frozen=True)
class ContainerInfo:
    container_id: str
    ip: str
    name: str


class DockerRuntime:
    def __init__(self, client: Any) -> None:
        self._client = client

    async def start(self, spec: ContainerSpec) -> ContainerInfo:
        spec.check_requirements_consistency()
        # Docker creates a missing bind source as a directory, which would
        # then break every later overlay write for this instance. A path that
        # is already a directory (e.g. left by an earlier missing-file start)
        # is refused for the same reason.
        overlay = Path(spec.overlay_path)
        if not await asyncio.to_thread(overlay.is_file):
            raise RuntimeError(
                f"overlay file is missing or not a regular file: {spec.overlay_path}"
            )
        # The workspace is a directory bind mount. Refuse a missing or
        # non-directory source so Docker never auto-creates it as a root-owned
        # directory the uid-1000 container cannot write. Mirrors the overlay
        # guard; ensure_workspace creates it before start is called.
        workspace = Path(spec.workspace_path)
        if not await asyncio.to_thread(workspace.is_dir):
            raise RuntimeError(
                f"workspace directory is missing or not a directory: {spec.workspace_path}"
            )
        # Requirements and wheelhouse are validated only when present: a
        # project without requirements must not need a wheelhouse directory.
        # Same guards as above — Docker auto-creates missing bind sources.
        if spec.requirements_path is not None:
            requirements = Path(spec.requirements_path)
            if not await asyncio.to_thread(requirements.is_file):
                raise RuntimeError(
                    f"requirements file is missing or not a regular file: {spec.requirements_path}"
                )
        if spec.wheelhouse_path is not None:
            wheelhouse = Path(spec.wheelhouse_path)
            if not await asyncio.to_thread(wheelhouse.is_dir):
                raise RuntimeError(
                    f"wheelhouse directory is missing or not a directory: {spec.wheelhouse_path}"
                )
        # Plugin bundles are directory binds: a missing source would be
        # auto-created by Docker as an empty root-owned directory, and the
        # overlay's insert would then point at nothing. Fail with a clear error
        # instead. No plugin mounts means this loop does nothing at all.
        for host_tree, container_path in spec.plugin_mounts:
            if not await asyncio.to_thread(Path(host_tree).is_dir):
                raise RuntimeError(
                    "plugin bundle directory is missing or not a directory: "
                    f"{host_tree} (mount {container_path})"
                )
        container = await asyncio.to_thread(
            self._client.containers.run, spec.image, **spec.to_kwargs()
        )
        await asyncio.to_thread(container.reload)
        networks = container.attrs["NetworkSettings"]["Networks"]
        if spec.network not in networks or not networks[spec.network]["IPAddress"]:
            await asyncio.to_thread(container.remove, force=True)
            raise RuntimeError(f"container did not join network {spec.network}")
        return ContainerInfo(
            container_id=container.id,
            ip=networks[spec.network]["IPAddress"],
            name=container_name(spec.public_id),
        )

    async def get(self, container_id: str) -> Any:
        return await asyncio.to_thread(self._client.containers.get, container_id)

    async def ensure_absent(self, name: str) -> None:
        """Remove a leaked container with the same fixed name, if one exists."""
        try:
            container = await asyncio.to_thread(self._client.containers.get, name)
        except Exception:
            return
        await asyncio.to_thread(container.remove, force=True)

    async def stop(self, container_id: str, grace_seconds: int = 30) -> None:
        container = await self.get(container_id)
        await asyncio.to_thread(container.stop, timeout=grace_seconds)
        await asyncio.to_thread(container.remove, force=True)

    async def logs(
        self,
        container_id: str,
        secrets: tuple[str, ...] | list[str],
        tail: int = 200,
    ) -> str:
        container = await self.get(container_id)
        raw = await asyncio.to_thread(container.logs, tail=tail)
        return redact_logs(raw.decode("utf-8", errors="replace"), secrets)

    async def wait_for_launch_token(
        self,
        container_id: str,
        secrets: tuple[str, ...] | list[str],
        *,
        readiness_timeout: float,
    ) -> str:
        """Poll the container log until dsh prints its launch URL.

        The URL is the only readiness signal dsh offers; its ``token`` query
        parameter is what the platform exchanges for a browser cookie.
        ``secrets`` are the instance's own credential values, redacted from
        any error message raised here.
        """
        deadline = time.monotonic() + readiness_timeout
        container = await self.get(container_id)
        while time.monotonic() < deadline:
            await asyncio.to_thread(container.reload)
            raw = await asyncio.to_thread(container.logs, tail=200)
            text = raw.decode("utf-8", errors="replace")
            match = LAUNCH_LINE.search(text)
            if match is not None:
                token = parse_qs(urlsplit(match.group(1)).query).get("token", [""])[0]
                if token:
                    return token
            if container.status in {"exited", "dead"}:
                # Redact the full text BEFORE truncating: slicing first could
                # cut a secret at the 2000-char boundary, defeating the literal
                # match and leaving a recoverable fragment in the error detail
                # (visible to admins and the instance owner).
                raise RuntimeError(
                    f"dsh container exited before readiness: {redact_logs(text, secrets)[-2000:]}"
                )
            await asyncio.sleep(0.5)
        raise TimeoutError(f"dsh did not print its launch line within {readiness_timeout:g}s")


def make_docker_runtime() -> DockerRuntime:
    import docker

    return DockerRuntime(docker.from_env())
