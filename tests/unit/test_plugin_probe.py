"""Unit tests for the sandboxed compatibility probe and row discovery.

No Docker is needed for the contract tests: a fake Docker client records the
``containers.run`` kwargs and replays canned dumps. The final test is
image-level and only runs when ``DSHP_PROBE_IMAGE`` names a reachable image.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from sqlalchemy import select

from platform_api.services import plugin_probe as plugin_probe_module
from platform_api.services.plugin_packages import plugin_package_dir, plugin_root
from platform_api.services.plugin_probe import (
    MAX_OUTPUT_BYTES,
    PROBE_ENV,
    PROBE_OVERLAY_TARGET,
    PluginProbe,
    ProbeActivationError,
    ProbeBootError,
    ProbeDumpError,
    ProbeExitError,
    ProbeGateError,
    ProbeResult,
    ProbeTimeoutError,
    ProbeUnavailableError,
    acquisition_percent,
    deterministic_plugin_id,
    dump_row_ids,
    parse_dump,
    plugin_acquisition_task_key,
    render_probe_overlay,
    run_plugin_acquisition,
)
from platform_core.models import AuditEvent, Plugin
from platform_core.timeutil import utcnow

PACKAGE = "@acme/dsh-plugin-demo"
VERSION = "1.0.0"
ENTRY = "lib/index.js"
BOOT_READY = b"dsh web: http://127.0.0.1:4321/?token=live-readiness-token\n"


def _dump(*ids: str) -> str:
    """A dump-shaped YAML list (row dicts with ids)."""
    return yaml.safe_dump([{"id": row_id} for row_id in ids], sort_keys=False)


def _boot_ok(*, stderr: bytes = b"") -> dict[str, Any]:
    return {"stdout": BOOT_READY, "stderr": stderr}


class FakeContainer:
    def __init__(
        self,
        harness: FakeContainers,
        *,
        exit_status: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        block: bool = False,
        sleep_seconds: float = 0.0,
        container_status: str = "running",
        statuses: list[str] | None = None,
        logs_block: bool = False,
        remove_fails: bool = False,
    ) -> None:
        self.harness = harness
        self.exit_status = exit_status
        self.stdout = stdout
        self.stderr = stderr
        self.block = block
        self.sleep_seconds = sleep_seconds
        # Docker's ``container.status`` string, read by the boot poller.
        self.status = container_status
        # Optional per-reload status sequence (e.g. running -> exited).
        self._statuses = list(statuses) if statuses is not None else None
        self._reloads = 0
        self.logs_block = logs_block
        self.remove_fails = remove_fails
        self.removed = False
        self._gate = threading.Event()
        self._logs_gate = threading.Event()

    def reload(self) -> None:
        if self._statuses:
            index = min(self._reloads, len(self._statuses) - 1)
            self.status = self._statuses[index]
            self._reloads += 1

    def wait(self) -> dict[str, int]:
        self.harness.enter()
        try:
            if self.block:
                self._gate.wait(timeout=30)
            if self.sleep_seconds:
                time.sleep(self.sleep_seconds)
            return {"StatusCode": self.exit_status}
        finally:
            self.harness.exit()

    def logs(self, stdout: bool = True, stderr: bool = False, **kwargs: Any) -> bytes:
        if self.logs_block and not self.removed:
            self._logs_gate.wait(timeout=30)
        return self.stdout if stdout else self.stderr

    def remove(self, force: bool = False) -> None:
        self.removed = True
        self._gate.set()
        self._logs_gate.set()
        if self.remove_fails:
            raise RuntimeError("daemon refused to remove the container")


class FakeContainers:
    """Replays one script per ``containers.run`` call and records its kwargs."""

    def __init__(self, scripts: list[dict[str, Any]] | None = None) -> None:
        self.scripts = list(scripts or [])
        self.runs: list[dict[str, Any]] = []
        self.containers_started: list[FakeContainer] = []
        self.live = 0
        self.max_live = 0
        self._lock = threading.Lock()

    def enter(self) -> None:
        with self._lock:
            self.live += 1
            self.max_live = max(self.max_live, self.live)

    def exit(self) -> None:
        with self._lock:
            self.live -= 1

    def run(self, image: str, **kwargs: Any) -> FakeContainer:
        self.runs.append({"image": image, **kwargs})
        script = self.scripts.pop(0) if self.scripts else {}
        container = FakeContainer(self, **script)
        self.containers_started.append(container)
        return container


class FakeClient:
    def __init__(self, scripts: list[dict[str, Any]] | None = None) -> None:
        self.containers = FakeContainers(scripts)


def _probe(
    client: FakeClient,
    *,
    data_root: Path | None = None,
    cache_baseline: bool = False,
    timeout: float = 60.0,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    docker_call_timeout: float = 5.0,
    image: str = "dsh-runtime:test",
) -> PluginProbe:
    return PluginProbe(
        client,
        SimpleNamespace(
            dsh_image=image,
            data_root=data_root or Path(tempfile.gettempdir()) / "dsh-probe-unit",
        ),
        timeout=timeout,
        cache_baseline=cache_baseline,
        max_output_bytes=max_output_bytes,
        docker_call_timeout=docker_call_timeout,
    )


def test_deterministic_id_matches_the_spec_formula() -> None:
    for package in ("@acme/dsh-plugin-demo", "plain-plugin", "@scope/name"):
        expected = "plugin-" + hashlib.sha256(package.encode()).hexdigest()[:12]
        assert deterministic_plugin_id(package) == expected
    # Stable across calls and distinct across packages.
    assert deterministic_plugin_id(PACKAGE) == deterministic_plugin_id(PACKAGE)
    assert deterministic_plugin_id("a") != deterministic_plugin_id("b")


def test_overlay_document_is_one_insert_row() -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    document = render_probe_overlay(
        inserted_id=inserted,
        bundle_path="/opt/dsh-plugins/@acme/dsh-plugin-demo/1.0.0/lib/index.js",
    )
    rows = yaml.safe_load(document)
    assert rows == [
        {
            "insert": [
                {
                    "id": inserted,
                    "name": "/opt/dsh-plugins/@acme/dsh-plugin-demo/1.0.0/lib/index.js",
                    "config": {},
                }
            ]
        }
    ]


def test_parse_dump_tolerates_tagged_javascript_scalars() -> None:
    text = (
        "# == base\n"
        "- id: timer\n"
        "  name: '@deepseek-ai/cordis-plugin-timer'\n"
        "- id: hmr\n"
        "  disabled: !!js '!ctx.get(''profileContext'')'\n"
    )
    rows = parse_dump(text)
    assert [row["id"] for row in rows] == ["timer", "hmr"]
    assert dump_row_ids(text) == frozenset({"timer", "hmr"})


def test_parse_dump_rejects_non_list() -> None:
    with pytest.raises(ProbeDumpError):
        parse_dump("id: timer\n")


async def test_probe_diff_returns_new_ids_and_inserted_id(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    client = FakeClient(
        [
            {"stdout": _dump("a", "b").encode()},  # baseline
            {"stdout": _dump("a", "b", inserted, "c").encode()},  # candidate
            _boot_ok(),  # boot phase
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    result = await _probe(client, data_root=tmp_path).probe(
        package_name=PACKAGE,
        version=VERSION,
        bundle_entry=ENTRY,
        bundle_path=str(bundle),
    )
    assert result == ProbeResult(
        inserted_id=inserted, row_ids=tuple(sorted({inserted, "c"}))
    )


async def test_probe_gate_fails_when_a_baseline_row_disappears(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    client = FakeClient(
        [
            {"stdout": _dump("a", "b").encode()},
            {"stdout": _dump("a", inserted).encode()},  # b disappeared
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(ProbeGateError, match="disappeared"):
        await _probe(client).probe(
            package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
        )


async def test_probe_gate_fails_when_the_inserted_id_is_absent(tmp_path: Path) -> None:
    client = FakeClient(
        [
            {"stdout": _dump("a", "b").encode()},
            {"stdout": _dump("a", "b", "c").encode()},
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(ProbeGateError, match="did not load"):
        await _probe(client).probe(
            package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
        )


async def test_probe_rejects_a_missing_bundle_directory(tmp_path: Path) -> None:
    with pytest.raises(ProbeGateError, match="missing"):
        await _probe(FakeClient()).probe(
            package_name=PACKAGE,
            version=VERSION,
            bundle_entry=ENTRY,
            bundle_path=str(tmp_path / "nope"),
        )


async def test_probe_applies_the_exact_container_contract(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            _boot_ok(),
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    await _probe(client, data_root=tmp_path).probe(
        package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
    )
    baseline, candidate, boot = client.containers.runs
    # Baseline: no bundle/overlay mounts, no patch flag.
    assert baseline["command"] == ["--profile", "web", "--dump-config"]
    assert baseline["volumes"] == {}
    assert baseline["user"] == "1000:1000"
    assert baseline["read_only"] is True
    assert baseline["network_mode"] == "none"
    assert baseline["cap_drop"] == ["ALL"]
    assert baseline["security_opt"] == ["no-new-privileges:true"]
    assert baseline["entrypoint"] == ["dsh"]
    assert baseline["tmpfs"]["/tmp"] == "rw,noexec,nosuid,size=64m"
    assert baseline["tmpfs"]["/home/dsh/.dsh"] == "rw,nosuid,nodev,noexec,size=64m"
    assert baseline["mem_limit"] == "1g"
    assert baseline["nano_cpus"] == 1_000_000_000
    assert baseline["pids_limit"] == 256
    assert baseline["labels"] == {"dshp.role": "plugin-probe"}

    # Candidate: bundle + overlay mounted read-only at the documented targets.
    assert candidate["command"] == [
        "--profile",
        "web",
        "--patch",
        "/probe/overlay.yml",
        "--dump-config",
    ]
    mounts = candidate["volumes"]
    bundle_mount = mounts[str(bundle)]
    assert bundle_mount == {
        "bind": f"/opt/dsh-plugins/{PACKAGE}/{VERSION}",
        "mode": "ro",
    }
    overlay_mounts = [value for key, value in mounts.items() if key != str(bundle)]
    assert len(overlay_mounts) == 1
    assert overlay_mounts[0] == {"bind": PROBE_OVERLAY_TARGET, "mode": "ro"}

    # Boot phase: same sandbox, the boot command, and the same read-only mounts.
    assert boot["command"] == [
        "--profile",
        "web",
        "--patch",
        "/probe/overlay.yml",
        "--no-open",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
    ]
    assert boot["user"] == "1000:1000"
    assert boot["read_only"] is True
    assert boot["network_mode"] == "none"
    assert boot["cap_drop"] == ["ALL"]
    assert boot["security_opt"] == ["no-new-privileges:true"]
    assert boot["mem_limit"] == "1g"
    assert boot["nano_cpus"] == 1_000_000_000
    assert boot["pids_limit"] == 256
    assert boot["volumes"] == candidate["volumes"]
    assert boot["environment"] == PROBE_ENV


async def test_env_is_exactly_three_keys_and_ignores_os_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DSH_PLATFORM_INSTANCE_TOKEN", "super-secret-token")
    monkeypatch.setenv("DSH_PLATFORM_LLM_KEY", "sk-platform")
    monkeypatch.setenv("DSH_PLATFORM_CONTROL_URL", "http://internal")
    inserted = deterministic_plugin_id(PACKAGE)
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            _boot_ok(),
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    await _probe(client, data_root=tmp_path).probe(
        package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
    )
    for run in client.containers.runs:
        env = run["environment"]
        assert env == PROBE_ENV
        assert set(env) == {"DSH_HOME", "DSH_TELEMETRY_DISABLED", "NARB_DISABLE_NATIVE_CACHE"}
        assert not any(key.startswith("DSH_PLATFORM_") for key in env)


async def test_probe_overlay_lives_under_data_root_and_is_removed(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            _boot_ok(),
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    await _probe(client, data_root=tmp_path).probe(
        package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
    )
    candidate = client.containers.runs[1]
    overlay_sources = [Path(key) for key in candidate["volumes"] if key != str(bundle)]
    assert len(overlay_sources) == 1
    overlay = overlay_sources[0]
    # Bind sources are resolved on the HOST daemon: the overlay must live in
    # the host-shared data root, never in the platform-api container's /tmp.
    assert overlay.parent == tmp_path / "plugins" / ".probe"
    assert not overlay.exists()


def test_acquisition_percent_is_stage_based() -> None:
    assert acquisition_percent("pending", "fetch") == 10
    assert acquisition_percent("pending", "extract") == 40
    assert acquisition_percent("pending", "discover") == 70
    assert acquisition_percent("ready", "ready") == 100
    assert acquisition_percent("error", "error") == 100
    # The window right after _begin_attempt: state pending, stage error.
    assert acquisition_percent("pending", "error") == 0
    assert acquisition_percent("pending", "") == 0


async def test_boot_exit_before_readiness_fails_and_redacts_the_token(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            {
                "stdout": b"",
                "stderr": b"fatal: http://127.0.0.1:1/?token=live-readiness-token\n",
                "container_status": "exited",
            },
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(ProbeBootError) as excinfo:
        await _probe(client, data_root=tmp_path).probe(
            package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
        )
    assert excinfo.value.code == "probe_boot_failed"
    assert "live-readiness-token" not in excinfo.value.detail
    assert "token=***" in excinfo.value.detail
    assert client.containers.containers_started[-1].removed is True


async def test_boot_activation_warning_fails_the_probe(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    storage = f"/opt/dsh-plugins/{PACKAGE}/{VERSION}"
    warning = (
        "dsh: warning: 1 entry did not activate\n"
        f"{inserted} (file://{storage}/lib/index.js): failed to import: "
        "Error [ERR_MODULE_NOT_FOUND]: Cannot find package\n"
    ).encode()
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            _boot_ok(stderr=warning),
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(ProbeActivationError) as excinfo:
        await _probe(client, data_root=tmp_path).probe(
            package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
        )
    assert excinfo.value.code == "probe_activation_failed"
    assert inserted in excinfo.value.detail


async def test_boot_apply_failure_without_a_keyword_fails_the_probe(tmp_path: Path) -> None:
    """An ``apply()`` failure prints the id and a stack, with no error keyword.

    dsh reports an import failure as ``...: failed to import: ...`` but a
    plugin that imports and then throws in ``apply()`` as ``<id> (<url>):
    Error: boom in apply``. Attribution must be by identity alone, or the most
    common real incompatibility passes the gate as ``ready``.
    """
    inserted = deterministic_plugin_id(PACKAGE)
    storage = f"/opt/dsh-plugins/{PACKAGE}/{VERSION}"
    warning = (
        "dsh: warning: 1 entry did not activate\n"
        f"{inserted} (file://{storage}/lib/index.js): Error: boom in apply\n"
        f"    at new apply (file://{storage}/lib/index.js:2:32)\n"
    ).encode()
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            _boot_ok(stderr=warning),
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(ProbeActivationError) as excinfo:
        await _probe(client, data_root=tmp_path).probe(
            package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
        )
    assert excinfo.value.code == "probe_activation_failed"
    assert "boom in apply" in excinfo.value.detail


async def test_boot_ignores_unattributable_profile_warnings(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    other = (
        b"dsh: warning: 1 entry did not activate\n"
        b"plugin-ffffffffffff (file:///opt/dsh-plugins/@other/thing/1.0.0/lib/index.js): "
        b"failed to import: Error [ERR_MODULE_NOT_FOUND]\n"
    )
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            _boot_ok(stderr=other),
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    result = await _probe(client, data_root=tmp_path).probe(
        package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
    )
    assert result.inserted_id == inserted


async def test_boot_timeout_removes_the_container(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            {"stdout": b"", "container_status": "running"},
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(ProbeTimeoutError):
        await _probe(client, data_root=tmp_path, timeout=0.25).probe(
            package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
        )
    assert client.containers.containers_started[-1].removed is True


async def test_post_readiness_nonzero_exit_fails_after_the_settle_window(
    tmp_path: Path,
) -> None:
    # A plugin that throws on nextTick/a timer right after listen must be
    # caught: readiness alone is not enough.
    inserted = deterministic_plugin_id(PACKAGE)
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            {
                "stdout": BOOT_READY,
                "stderr": b"crash after listen\n",
                "statuses": ["running", "running", "exited"],
                "exit_status": 3,
            },
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(ProbeBootError, match="after readiness") as excinfo:
        await _probe(client, data_root=tmp_path).probe(
            package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
        )
    assert excinfo.value.code == "probe_boot_failed"
    assert "status 3" in excinfo.value.detail
    assert client.containers.containers_started[-1].removed is True


async def test_docker_sdk_failure_maps_to_probe_unavailable(tmp_path: Path) -> None:
    docker = pytest.importorskip("docker")

    class RaisingContainers:
        def run(self, *args: Any, **kwargs: Any) -> Any:
            raise docker.errors.ImageNotFound("no such image: dsh-runtime:test")

    class RaisingClient:
        containers = RaisingContainers()

    probe = _probe(RaisingClient(), data_root=tmp_path)  # type: ignore[arg-type]
    with pytest.raises(ProbeUnavailableError) as excinfo:
        await probe.baseline_row_ids()
    assert excinfo.value.code == "probe_unavailable"
    assert "ImageNotFound" in excinfo.value.detail


async def test_a_hung_logs_call_is_bounded_and_removed(tmp_path: Path) -> None:
    client = FakeClient([{"stdout": b"", "logs_block": True}])
    probe = _probe(client, docker_call_timeout=0.05)
    with pytest.raises(ProbeTimeoutError, match="docker call did not return"):
        await probe._run_dump(command=("--profile", "web", "--dump-config"), volumes={})
    # remove() releases the blocked logs gate, so the worker thread exits.
    assert client.containers.containers_started[0].removed is True


async def test_a_failing_remove_does_not_mask_the_activation_error(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    storage = f"/opt/dsh-plugins/{PACKAGE}/{VERSION}"
    warning = (
        f"{inserted} (file://{storage}/lib/index.js): Error: boom in apply\n"
    ).encode()
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            _boot_ok(stderr=warning) | {"remove_fails": True},
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with pytest.raises(ProbeActivationError):
        await _probe(client, data_root=tmp_path).probe(
            package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
        )


async def test_cancellation_during_the_overlay_write_still_removes_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            _boot_ok(),
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    started = threading.Event()
    release = threading.Event()
    real_write = plugin_probe_module.write_probe_overlay

    def slow_write(target: Path, document: str) -> Path:
        started.set()
        release.wait(timeout=10)
        return real_write(target, document)

    monkeypatch.setattr(plugin_probe_module, "write_probe_overlay", slow_write)
    probe = _probe(client, data_root=tmp_path)
    task = asyncio.create_task(
        probe.probe(
            package_name=PACKAGE,
            version=VERSION,
            bundle_entry=ENTRY,
            bundle_path=str(bundle),
        )
    )
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.005)
    assert started.is_set()
    task.cancel()
    # Let the cancellation reach the probe's finally (which awaits the
    # shielded write); the worker is still blocked, so the probe cannot sail
    # past into the dump phase.
    await asyncio.sleep(0.02)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    probe_dir = tmp_path / "plugins" / ".probe"
    assert not probe_dir.exists() or list(probe_dir.iterdir()) == []


async def test_readiness_line_is_never_attributed_as_activation(tmp_path: Path) -> None:
    inserted = deterministic_plugin_id(PACKAGE)
    storage = f"/opt/dsh-plugins/{PACKAGE}/{VERSION}"
    ready_line = (
        f"dsh web: http://127.0.0.1:1/?token=x file://{storage}/lib/index.js\n"
    ).encode()
    client = FakeClient(
        [
            {"stdout": _dump("a").encode()},
            {"stdout": _dump("a", inserted).encode()},
            {"stdout": ready_line},
        ]
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    result = await _probe(client, data_root=tmp_path).probe(
        package_name=PACKAGE, version=VERSION, bundle_entry=ENTRY, bundle_path=str(bundle)
    )
    assert result.inserted_id == inserted


def test_bounded_keeps_head_by_default_and_tail_for_boot() -> None:
    probe = _probe(FakeClient(), max_output_bytes=4)
    assert probe._bounded(b"abcdefgh") == "abcd"
    assert probe._bounded(b"abcdefgh", tail=True) == "efgh"


async def test_baseline_is_cached_per_image_and_opt_out_able() -> None:
    client = FakeClient(
        [
            {"stdout": _dump("a", "b").encode()},
            {"stdout": _dump("a", "b").encode()},
            {"stdout": _dump("a", "b").encode()},
        ]
    )
    cached = _probe(client, cache_baseline=True)
    first = await cached.baseline_row_ids()
    second = await cached.baseline_row_ids()
    assert first == second == frozenset({"a", "b"})
    assert len(client.containers.runs) == 1
    assert cached.baseline_cache == {"dsh-runtime:test": frozenset({"a", "b"})}

    uncached = _probe(client, cache_baseline=False)
    await uncached.baseline_row_ids()
    await uncached.baseline_row_ids()
    assert len(client.containers.runs) == 3
    # Opting out must not populate the cache either.
    assert uncached.baseline_cache == {}


async def test_concurrent_baselines_serialize_the_first_dump() -> None:
    client = FakeClient([{"stdout": _dump("a").encode(), "sleep_seconds": 0.01}])
    probe = _probe(client, cache_baseline=True)
    results = await asyncio.gather(*(probe.baseline_row_ids() for _ in range(5)))
    assert all(result == frozenset({"a"}) for result in results)
    assert len(client.containers.runs) == 1


async def test_timeout_removes_the_container() -> None:
    client = FakeClient([{"block": True}])
    probe = _probe(client, timeout=0.05)
    with pytest.raises(ProbeTimeoutError, match="did not finish"):
        await probe._run_dump(command=("--profile", "web", "--dump-config"), volumes={})
    container = client.containers.containers_started[0]
    assert container.removed is True


async def test_nonzero_exit_is_a_typed_error_and_is_cleaned_up() -> None:
    client = FakeClient([{"exit_status": 3, "stderr": b"boom: missing lib\n"}])
    probe = _probe(client)
    with pytest.raises(ProbeExitError) as excinfo:
        await probe._run_dump(command=("--profile", "web", "--dump-config"), volumes={})
    assert excinfo.value.code == "probe_exit_failed"
    assert "boom" in excinfo.value.detail
    assert client.containers.containers_started[0].removed is True


async def test_unparsable_dump_is_a_typed_error() -> None:
    client = FakeClient([{"stdout": b"not: a list\n"}])
    probe = _probe(client)
    output = await probe._run_dump(command=("--profile", "web", "--dump-config"), volumes={})
    with pytest.raises(ProbeDumpError):
        dump_row_ids(output)
    assert client.containers.containers_started[0].removed is True


async def test_output_is_bounded() -> None:
    client = FakeClient([{"stdout": b"0123456789ABCDEF\n"}])
    probe = _probe(client, max_output_bytes=10)
    output = await probe._run_dump(command=("--profile", "web", "--dump-config"), volumes={})
    assert output == "0123456789"


async def test_semaphore_caps_concurrent_containers() -> None:
    client = FakeClient([{"stdout": _dump("a").encode(), "sleep_seconds": 0.05} for _ in range(5)])
    probe = _probe(client)
    await asyncio.gather(
        *(
            probe._run_dump(command=("--profile", "web", "--dump-config"), volumes={})
            for _ in range(5)
        )
    )
    assert client.containers.max_live <= 2
    assert client.containers.max_live == 2


async def test_cancellation_removes_the_container() -> None:
    client = FakeClient([{"block": True}])
    probe = _probe(client)
    task = asyncio.create_task(
        probe._run_dump(command=("--profile", "web", "--dump-config"), volumes={})
    )
    # Wait until the worker thread actually created the container, so the
    # cancellation lands while it is waiting (the finally must remove it).
    for _ in range(200):
        if client.containers.containers_started:
            break
        await asyncio.sleep(0.005)
    assert client.containers.containers_started
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Cancelling during creation removes the container from a done-callback;
    # give the loop a moment to run it (the future may complete just after).
    for _ in range(200):
        if client.containers.containers_started[0].removed:
            break
        await asyncio.sleep(0.005)
    assert client.containers.containers_started[0].removed is True


def test_acquisition_task_key_is_namespaced() -> None:
    plugin_id = uuid.uuid4()
    assert plugin_acquisition_task_key(plugin_id) == f"plugin-acquire:{plugin_id}"


# --- Probe outcome applied to a row (no Docker, DB only) ---------------------


class StubProbe:
    def __init__(self, result: ProbeResult) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def probe(self, **kwargs: Any) -> ProbeResult:
        self.calls.append(kwargs)
        return self.result


class FailingProbe:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def probe(self, **kwargs: Any) -> ProbeResult:
        raise self.exc


async def _insert_discover_row(
    session_factory: Any, tmp_path: Path
) -> tuple[uuid.UUID, Any]:
    token = utcnow()
    package_dir = plugin_package_dir(plugin_root(tmp_path), PACKAGE) / VERSION
    package_dir.mkdir(parents=True)
    async with session_factory() as db:
        row = Plugin(
            package_name=PACKAGE,
            display_name="Demo",
            version=VERSION,
            source_type="upload",
            acquisition_state="pending",
            acquisition_stage="discover",
            acquisition_attempts=1,
            acquisition_started_at=token,
            storage_path=f"/opt/dsh-plugins/{PACKAGE}/{VERSION}",
            bundle_entry=ENTRY,
        )
        db.add(row)
        await db.commit()
        return row.id, token


def _config(tmp_path: Path) -> Any:
    return SimpleNamespace(data_root=tmp_path, dsh_image="dsh-runtime:test")


async def test_run_acquisition_marks_ready_and_audits_discovery(
    async_session_factory: Any, tmp_path: Path
) -> None:
    plugin_id, _token = await _insert_discover_row(async_session_factory, tmp_path)
    inserted = deterministic_plugin_id(PACKAGE)
    probe = StubProbe(ProbeResult(inserted_id=inserted, row_ids=(inserted, "auto-row")))
    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=async_session_factory,
        client=None,
        config=_config(tmp_path),
        secret_box=None,
        probe=probe,
    )
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "ready"
        assert row.acquisition_stage == "ready"
        assert row.row_ids == [inserted, "auto-row"]
        assert "[ready]" in row.acquisition_log
        audits = (
            (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.target_type == "plugin",
                        AuditEvent.target_id == str(plugin_id),
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [event.action for event in audits] == ["plugin.discovery"]
    assert audits[0].detail["row_ids"] == [inserted, "auto-row"]
    assert probe.calls and probe.calls[0]["bundle_entry"] == ENTRY


async def test_run_acquisition_records_a_redacted_probe_error(
    async_session_factory: Any, tmp_path: Path
) -> None:
    plugin_id, _token = await _insert_discover_row(async_session_factory, tmp_path)
    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=async_session_factory,
        client=None,
        config=_config(tmp_path),
        secret_box=None,
        probe=FailingProbe(ProbeGateError("bundle did not load")),
    )
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"
        assert row.acquisition_stage == "error"
        assert "bundle did not load" in row.error_detail
        assert "error: probe_gate_failed:" in row.acquisition_log


async def test_run_acquisition_genuine_bug_is_probe_failed(
    async_session_factory: Any, tmp_path: Path
) -> None:
    # A non-Docker, non-PluginProbe exception is a genuine bug: the generic
    # branch records probe_failed instead of mislabelling it unavailable.
    plugin_id, _token = await _insert_discover_row(async_session_factory, tmp_path)

    class BuggyProbe:
        async def probe(self, **kwargs: Any) -> ProbeResult:
            raise RuntimeError("a real bug")

    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=async_session_factory,
        client=None,
        config=_config(tmp_path),
        secret_box=None,
        probe=BuggyProbe(),
    )
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"
        assert "probe_failed" in row.acquisition_log
        assert "a real bug" in row.error_detail


async def test_run_acquisition_db_error_after_probe_marks_error(
    async_session_factory: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A DB error between a successful probe and _finish_ready must not escape
    # the task and strand the row pending/discover.
    plugin_id, _token = await _insert_discover_row(async_session_factory, tmp_path)

    async def boom(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("database went away")

    monkeypatch.setattr(plugin_probe_module, "_finish_ready", boom)
    inserted = deterministic_plugin_id(PACKAGE)
    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=async_session_factory,
        client=None,
        config=_config(tmp_path),
        secret_box=None,
        probe=StubProbe(ProbeResult(inserted_id=inserted, row_ids=(inserted,))),
    )
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"
        assert row.acquisition_stage == "error"
        assert "acquisition phase failed unexpectedly" in row.acquisition_log


async def test_run_acquisition_without_a_probe_records_unavailable(
    async_session_factory: Any, tmp_path: Path
) -> None:
    plugin_id, _token = await _insert_discover_row(async_session_factory, tmp_path)
    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=async_session_factory,
        client=None,
        config=_config(tmp_path),
        secret_box=None,
        probe=None,
    )
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        assert row.acquisition_state == "error"
        assert "probe_unavailable" in row.acquisition_log


async def test_run_acquisition_abandons_a_superseded_attempt(
    async_session_factory: Any, tmp_path: Path
) -> None:
    plugin_id, _token = await _insert_discover_row(async_session_factory, tmp_path)

    class SupersedingProbe:
        async def probe(self, **kwargs: Any) -> ProbeResult:
            async with async_session_factory() as db:
                row = await db.get(Plugin, plugin_id)
                assert row is not None
                row.acquisition_started_at = utcnow()
                await db.commit()
            return ProbeResult(inserted_id="plugin-x", row_ids=("plugin-x",))

    await run_plugin_acquisition(
        plugin_id,
        sessionmaker=async_session_factory,
        client=None,
        config=_config(tmp_path),
        secret_box=None,
        probe=SupersedingProbe(),
    )
    async with async_session_factory() as db:
        row = await db.get(Plugin, plugin_id)
        assert row is not None
        # The fenced write matched zero rows: the newer attempt owns the row.
        assert row.acquisition_state == "pending"
        assert row.row_ids == []
        assert (
            await db.scalar(
                select(AuditEvent.id).where(AuditEvent.action == "plugin.discovery")
            )
        ) is None


# --- Image-level contract (opt-in) ------------------------------------------


def _docker_client(image: str) -> Any:
    # Only an unset env var skips. Once the operator opts in, an unreachable
    # daemon or a missing image is a FAILURE: a skipped "PASS" would be a lie.
    if not os.environ.get("DSHP_PROBE_IMAGE"):
        pytest.skip("DSHP_PROBE_IMAGE is not set")
    try:
        import docker
    except ImportError:
        pytest.fail("DSHP_PROBE_IMAGE is set but the docker SDK is not installed")
    try:
        client = docker.from_env()
        client.ping()
    except Exception as exc:  # noqa: BLE001 - surface, never skip
        pytest.fail(f"DSHP_PROBE_IMAGE is set but Docker is not reachable: {exc!r}")
    from docker.errors import ImageNotFound

    try:
        client.images.get(image)
    except ImageNotFound:
        pytest.fail(f"DSHP_PROBE_IMAGE names an image that is not present: {image!r}")
    return client


def _write_fixture_bundle(root: Path) -> Path:
    """A minimal, genuinely loadable cordis host bundle (no external imports).

    Image-resident packages cannot be repacked here: ``cordis-plugin-timer``
    imports ``@deepseek-ai/cordis`` and the platform plugin requires
    ``projectKey`` config, so neither activates from a mount with the probe's
    empty insert config. A tiny self-contained plugin is the real loadable
    bundle this test needs.
    """
    lib = root / "lib"
    lib.mkdir(parents=True)
    (root / "package.json").write_text(
        '{"name": "probe-fixture", "version": "1.0.0", "type": "module", '
        '"main": "lib/index.js"}',
        encoding="utf-8",
    )
    (lib / "index.js").write_text(
        'export const name = "probe-fixture";\nexport function apply() {}\n',
        encoding="utf-8",
    )
    return root


async def test_probe_against_the_real_image() -> None:
    image = os.environ.get("DSHP_PROBE_IMAGE") or "dsh-runtime:0.2.3-alpha.2-m6.1"
    client = _docker_client(image)
    with tempfile.TemporaryDirectory(prefix="dsh-probe-image-test-") as tmp:
        root = Path(tmp)
        probe = PluginProbe(
            client,
            SimpleNamespace(dsh_image=image, data_root=root / "data"),
            timeout=90.0,
        )
        baseline = await probe.baseline_row_ids()
        # A real profile dump is a substantial row list, not an empty/partial one.
        assert len(baseline) > 10
        assert "timer" in baseline

        # Positive: a real bundle that imports and applies cleanly.
        bundle = _write_fixture_bundle(root / "bundle")
        result = await probe.probe(
            package_name="probe-fixture",
            version="1.0.0",
            bundle_entry="lib/index.js",
            bundle_path=str(bundle),
        )
        inserted = deterministic_plugin_id("probe-fixture")
        assert result.inserted_id == inserted
        # No runtime row surface exists, so discovery is the insert id only.
        assert result.row_ids == (inserted,)

        # Negative: dsh still BOOTS and exits 0 when the entry cannot import,
        # so only the boot phase's activation warning can catch this.
        missing = root / "missing-bundle"
        missing.mkdir()
        with pytest.raises(ProbeActivationError) as excinfo:
            await probe.probe(
                package_name="@acme/missing",
                version="1.0.0",
                bundle_entry="lib/does-not-exist.js",
                bundle_path=str(missing),
            )
        assert excinfo.value.code == "probe_activation_failed"
        assert "does-not-exist.js" in excinfo.value.detail

        # Negative (the case a keyword heuristic misses): the module imports
        # and then throws inside ``apply()``. dsh prints ``<id> (<url>):
        # Error: boom in apply`` with no error keyword at all, which is the
        # most common real incompatibility — a plugin assuming a ctx API the
        # pinned build lacks. The gate must reject it on identity alone.
        throwing = root / "throwing-bundle"
        (throwing / "lib").mkdir(parents=True)
        (throwing / "package.json").write_text(
            '{"name": "probe-fixture-throws", "version": "1.0.0", "type": "module", '
            '"main": "lib/index.js"}',
            encoding="utf-8",
        )
        (throwing / "lib" / "index.js").write_text(
            'export const name = "probe-fixture-throws";\n'
            "export function apply() { throw new Error('boom in apply') }\n",
            encoding="utf-8",
        )
        with pytest.raises(ProbeActivationError) as excinfo:
            await probe.probe(
                package_name="probe-fixture-throws",
                version="1.0.0",
                bundle_entry="lib/index.js",
                bundle_path=str(throwing),
            )
        assert excinfo.value.code == "probe_activation_failed"
        assert "boom in apply" in excinfo.value.detail


class _SlowListContainers:
    def list(self, **kwargs: Any) -> list[Any]:
        time.sleep(0.4)
        return []


class _SlowListClient:
    def __init__(self) -> None:
        self.containers = _SlowListContainers()


async def test_reaping_orphans_is_bounded_by_the_docker_call_timeout() -> None:
    # The startup sweep runs before yield, so a wedged daemon must not hold
    # the lifespan open: every reap call goes through the 5 s-bounded _docker.
    probe = _probe(_SlowListClient(), docker_call_timeout=0.05)  # type: ignore[arg-type]
    started = time.monotonic()
    assert await probe.reap_orphaned_containers() == 0
    assert time.monotonic() - started < 0.3
