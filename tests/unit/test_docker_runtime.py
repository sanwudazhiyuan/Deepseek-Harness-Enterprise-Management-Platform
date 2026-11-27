import pytest

from platform_api.services.docker_runtime import (
    ContainerSpec,
    DockerRuntime,
    container_name,
    redact_logs,
)
from platform_api.services.instances import plugin_mounts_for
from platform_api.services.overlay import PluginEntitlement


class FakeContainer:
    def __init__(self):
        self.id = "cid"
        self.status = "created"
        self.attrs = {"NetworkSettings": {"Networks": {"dsh-net": {"IPAddress": "172.20.0.5"}}}}
        self.logs_bytes = b"booting\ndsh web: http://localhost:8080/dsh/p/?token=abc\n"
        self.started = False
        self.stopped = False
        self.removed = False

    def start(self):
        self.started = True
        self.status = "running"

    def stop(self, timeout=30):
        self.stopped = True

    def remove(self, force=False):
        self.removed = True

    def reload(self):
        return None

    def logs(self, **kwargs):
        return self.logs_bytes


class FakeContainers:
    def __init__(self, container):
        self.container = container
        self.kwargs = None

    def run(self, image, **kwargs):
        self.kwargs = {"image": image, **kwargs}
        self.container.start()
        return self.container

    def get(self, name):
        if name == "missing":
            raise RuntimeError("not found")
        return self.container


class FakeClient:
    def __init__(self, containers: FakeContainers):
        self.containers = containers


def _spec(**overrides) -> ContainerSpec:
    values = {
        "public_id": "01990000-0000-7000-8000-000000000001",
        "image": "dsh-runtime:0.2.2-rc.1",
        "env": {"A": "B"},
        "home_path": "/data/dsh/homes/u/p",
        "workspace_path": "/data/dsh/workspaces/u/p",
        "skills_path": "/data/skills",
        "overlay_path": "/data/dsh/overlays/01990000-0000-7000-8000-000000000001.yml",
        "network": "dsh-net",
    }
    values.update(overrides)
    return ContainerSpec(**values)


def _start_spec(tmp_path, **overrides) -> ContainerSpec:
    """A spec whose overlay file and workspace dir exist, as the supervisor guarantees."""
    overlay = tmp_path / "overlays" / "01990000-0000-7000-8000-000000000001.yml"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text("- id: x\n", encoding="utf-8")
    workspace = tmp_path / "workspaces" / "u" / "p"
    workspace.mkdir(parents=True, exist_ok=True)
    values = {"overlay_path": str(overlay), "workspace_path": str(workspace)}
    values.update(overrides)
    return _spec(**values)


def test_container_name_is_opaque():
    assert container_name("01990000-0000-7000-8000-000000000001") == (
        "dshp-01990000000070008000000000000001"
    )


def test_spec_mounts_and_isolation():
    kwargs = _spec().to_kwargs()
    assert kwargs["read_only"] is True
    assert kwargs["network"] == "dsh-net"
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges:true"]
    assert kwargs["user"] == "1000:1000"
    assert kwargs["volumes"]["/data/dsh/homes/u/p"]["bind"] == "/home/dsh/.dsh"
    assert kwargs["volumes"]["/data/dsh/workspaces/u/p"]["bind"] == "/workspace"
    assert kwargs["volumes"]["/data/skills"]["mode"] == "ro"
    overlay = "/data/dsh/overlays/01990000-0000-7000-8000-000000000001.yml"
    assert kwargs["volumes"][overlay] == {
        "bind": "/data/dsh/overlays/01990000-0000-7000-8000-000000000001.yml",
        "mode": "ro",
    }
    # Only this instance's overlay is mounted, never the shared directory.
    assert "/data/dsh/overlays" not in kwargs["volumes"]
    assert "ports" not in kwargs
    # /tmp stays noexec,nosuid. The dsh native loader is kept off /tmp via
    # NARB_DISABLE_NATIVE_CACHE (instances._instance_env), not by relaxing the
    # mount, so the read-only-container hardening is preserved.
    assert "noexec" in kwargs["tmpfs"]["/tmp"]
    assert "nosuid" in kwargs["tmpfs"]["/tmp"]


def test_spec_without_requirements_mounts_neither_file_nor_wheelhouse():
    kwargs = _spec().to_kwargs()
    binds = [volume["bind"] for volume in kwargs["volumes"].values()]
    assert "/data/wheelhouse" not in binds
    assert not any(bind.startswith("/data/dsh/requirements/") for bind in binds)


def test_spec_mounts_requirements_and_wheelhouse_read_only():
    spec = _spec(
        requirements_path="/host/reqs/01990000-0000-7000-8000-000000000001.txt",
        wheelhouse_path="/host/wheelhouse",
    )
    volumes = spec.to_kwargs()["volumes"]
    # The container target is derived from the filename, not the host dir.
    assert volumes["/host/reqs/01990000-0000-7000-8000-000000000001.txt"] == {
        "bind": "/data/dsh/requirements/01990000-0000-7000-8000-000000000001.txt",
        "mode": "ro",
    }
    assert volumes["/host/wheelhouse"] == {"bind": "/data/wheelhouse", "mode": "ro"}
    # Only the single requirements file is mounted, never its directory.
    assert "/host/reqs" not in volumes


def _entitlement_plugin(**overrides) -> PluginEntitlement:
    values = {
        "row_ids": ["plugin-abc"],
        "enabled": True,
        "config": {},
        "package_name": "@acme/demo",
        "version": "1.0.0",
        "storage_path": "/opt/dsh-plugins/@acme/demo/1.0.0",
        "bundle_entry": "lib/index.js",
        "checksum": "c" * 64,
        "insert_id": "plugin-abc",
    }
    values.update(overrides)
    return PluginEntitlement(**values)


def _base_volumes() -> dict[str, dict[str, str]]:
    return {
        "/data/dsh/homes/u/p": {"bind": "/home/dsh/.dsh", "mode": "rw"},
        "/data/dsh/workspaces/u/p": {"bind": "/workspace", "mode": "rw"},
        "/data/skills": {"bind": "/data/skills", "mode": "ro"},
        "/data/dsh/overlays/01990000-0000-7000-8000-000000000001.yml": {
            "bind": "/data/dsh/overlays/01990000-0000-7000-8000-000000000001.yml",
            "mode": "ro",
        },
    }


def test_spec_mounts_plugin_bundles_read_only():
    spec = _spec(
        plugin_mounts=[
            ("/host/plugins/@acme/demo/1.0.0", "/opt/dsh-plugins/@acme/demo/1.0.0"),
            ("/host/plugins/other/2.0.0", "/opt/dsh-plugins/other/2.0.0"),
        ]
    )
    volumes = spec.to_kwargs()["volumes"]
    assert volumes == {
        **_base_volumes(),
        "/host/plugins/@acme/demo/1.0.0": {
            "bind": "/opt/dsh-plugins/@acme/demo/1.0.0",
            "mode": "ro",
        },
        "/host/plugins/other/2.0.0": {
            "bind": "/opt/dsh-plugins/other/2.0.0",
            "mode": "ro",
        },
    }
    # Per-plugin binds only: the shared plugins root is never mounted.
    assert "/host/plugins" not in volumes


def test_spec_without_plugins_mounts_no_plugin_tree():
    assert _spec().to_kwargs()["volumes"] == _base_volumes()


async def test_start_refuses_a_missing_plugin_tree(tmp_path):
    runtime = DockerRuntime(FakeClient(FakeContainers(FakeContainer())))
    spec = _start_spec(
        tmp_path,
        plugin_mounts=[
            (str(tmp_path / "plugins" / "@acme" / "demo" / "1.0.0"), "/opt/dsh-plugins/x")
        ],
    )
    with pytest.raises(RuntimeError, match="plugin bundle"):
        await runtime.start(spec)


def test_plugin_mounts_follow_the_overlay_load_predicate(tmp_path):
    plugins = [
        _entitlement_plugin(),
        _entitlement_plugin(enabled=False),
        _entitlement_plugin(insert_id=""),
        # A builtin has no bundle at all.
        PluginEntitlement(row_ids=["row-builtin"], enabled=True, config={}),
    ]
    mounts = plugin_mounts_for(plugins, tmp_path)
    host_tree = str(tmp_path / "plugins" / "@acme" / "demo" / "1.0.0")
    assert mounts == [(host_tree, "/opt/dsh-plugins/@acme/demo/1.0.0")]


def _requirements_spec(tmp_path, **overrides) -> ContainerSpec:
    """A start-ready spec with a requirements file and wheelhouse directory."""
    requirements = tmp_path / "requirements" / "01990000-0000-7000-8000-000000000001.txt"
    requirements.parent.mkdir(parents=True, exist_ok=True)
    requirements.write_text("six==1.17.0\n", encoding="utf-8")
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir(parents=True, exist_ok=True)
    values = {
        "requirements_path": str(requirements),
        "wheelhouse_path": str(wheelhouse),
    }
    values.update(overrides)
    return _start_spec(tmp_path, **values)


async def test_start_with_requirements_and_wheelhouse(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    info = await runtime.start(_requirements_spec(tmp_path))
    assert info.container_id == "cid"
    assert container.started is True


async def test_start_refuses_a_missing_requirements_file(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    missing = tmp_path / "01990000-0000-7000-8000-000000000001.txt"
    with pytest.raises(RuntimeError, match="requirements file is missing"):
        await runtime.start(_requirements_spec(tmp_path, requirements_path=str(missing)))
    assert container.started is False


async def test_start_refuses_a_requirements_path_that_is_a_directory(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    directory = tmp_path / "01990000-0000-7000-8000-000000000001.txt"
    directory.mkdir()
    with pytest.raises(RuntimeError, match="not a regular file"):
        await runtime.start(_requirements_spec(tmp_path, requirements_path=str(directory)))
    assert container.started is False


async def test_start_refuses_a_missing_wheelhouse(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    with pytest.raises(RuntimeError, match="wheelhouse directory is missing"):
        await runtime.start(
            _requirements_spec(tmp_path, wheelhouse_path=str(tmp_path / "gone-wheelhouse"))
        )
    assert container.started is False


async def test_start_refuses_a_wheelhouse_that_is_a_file(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    not_a_dir = tmp_path / "wheelhouse-file"
    not_a_dir.write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not a directory"):
        await runtime.start(_requirements_spec(tmp_path, wheelhouse_path=str(not_a_dir)))
    assert container.started is False


def test_spec_rejects_requirements_without_wheelhouse():
    spec = _spec(requirements_path="/host/reqs/01990000-0000-7000-8000-000000000001.txt")
    with pytest.raises(ValueError, match="must be set together"):
        spec.to_kwargs()


def test_spec_rejects_wheelhouse_without_requirements():
    spec = _spec(wheelhouse_path="/host/wheelhouse")
    with pytest.raises(ValueError, match="must be set together"):
        spec.to_kwargs()


def test_spec_rejects_a_requirements_filename_that_is_not_the_public_id():
    # The entrypoint reads /data/dsh/requirements/<public-id>.txt exactly; a
    # differently named file would silently skip the install.
    spec = _spec(
        requirements_path="/host/reqs/some-other-name.txt",
        wheelhouse_path="/host/wheelhouse",
    )
    with pytest.raises(ValueError, match="must be named"):
        spec.to_kwargs()


async def test_start_rejects_an_unpaired_requirements_field(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    spec = _start_spec(tmp_path, requirements_path=str(tmp_path / "x.txt"))
    with pytest.raises(ValueError, match="must be set together"):
        await runtime.start(spec)
    assert container.started is False


async def test_start_rejects_a_misnamed_requirements_file(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    misnamed = tmp_path / "requirements" / "not-the-public-id.txt"
    misnamed.parent.mkdir(parents=True, exist_ok=True)
    misnamed.write_text("six==1.17.0\n", encoding="utf-8")
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    spec = _start_spec(tmp_path, requirements_path=str(misnamed), wheelhouse_path=str(wheelhouse))
    with pytest.raises(ValueError, match="must be named"):
        await runtime.start(spec)
    assert container.started is False


def test_redact_logs_removes_token_and_cookie():
    text = "dsh web: http://x/?token=secret-value\ndsh-auth-abc=cookie-value\n"
    redacted = redact_logs(text)
    assert "secret-value" not in redacted
    assert "cookie-value" not in redacted
    assert "token=***" in redacted
    assert "dsh-auth-abc=***" in redacted


def test_redact_logs_removes_the_instances_own_secrets():
    spec = _spec(
        env={
            "DSH_PLATFORM_INSTANCE_TOKEN": "dshp_verysecretbearer",
            "DSH_PLATFORM_INSTANCE_SECRET": "hmacsecretvalue",
            "DSH_PLATFORM_LLM_KEY": "dshp_abcd_verysecretkey",
            "DSH_PLATFORM_PROJECT_KEY": "not-a-secret",
        }
    )
    text = "env: dshp_verysecretbearer hmacsecretvalue dshp_abcd_verysecretkey not-a-secret"
    redacted = redact_logs(text, spec.secret_values())
    for secret in ("dshp_verysecretbearer", "hmacsecretvalue", "dshp_abcd_verysecretkey"):
        assert secret not in redacted
    assert "not-a-secret" in redacted


async def test_runtime_starts_and_reads_ip(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    info = await runtime.start(_start_spec(tmp_path))
    assert info.container_id == "cid"
    assert info.ip == "172.20.0.5"
    assert container.started is True


async def test_start_refuses_a_missing_overlay(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    # Docker would create the missing bind source as a directory.
    with pytest.raises(RuntimeError, match="overlay file is missing"):
        await runtime.start(_start_spec(tmp_path, overlay_path=str(tmp_path / "gone.yml")))
    assert container.started is False


async def test_start_refuses_an_overlay_that_is_a_directory(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    # An earlier missing-file start let Docker create the bind source as a dir;
    # starting against it must still be refused, not silently mounted.
    directory = tmp_path / "overlays" / "01990000-0000-7000-8000-000000000001.yml"
    directory.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="not a regular file"):
        await runtime.start(_spec(overlay_path=str(directory)))
    assert container.started is False


async def test_start_refuses_a_missing_workspace(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    # Docker would auto-create the missing bind source as a root-owned
    # directory the uid-1000 container cannot write.
    with pytest.raises(RuntimeError, match="workspace directory is missing"):
        await runtime.start(_start_spec(tmp_path, workspace_path=str(tmp_path / "gone")))
    assert container.started is False


async def test_start_refuses_a_workspace_that_is_a_file(tmp_path):
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    not_a_dir = tmp_path / "workspace-file"
    not_a_dir.write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not a directory"):
        await runtime.start(_start_spec(tmp_path, workspace_path=str(not_a_dir)))
    assert container.started is False


async def test_start_removes_a_container_that_missed_the_network(tmp_path):
    container = FakeContainer()
    container.attrs = {"NetworkSettings": {"Networks": {"dsh-net": {"IPAddress": ""}}}}
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    with pytest.raises(RuntimeError, match="did not join"):
        await runtime.start(_start_spec(tmp_path))
    assert container.removed is True


async def test_wait_for_launch_token_returns_token():
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    assert await runtime.wait_for_launch_token("cid", [], readiness_timeout=2.0) == "abc"


async def test_wait_for_launch_token_fails_when_the_container_exits():
    container = FakeContainer()
    container.status = "exited"
    container.logs_bytes = b"error: no token today\n"
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    with pytest.raises(RuntimeError, match="exited before readiness"):
        await runtime.wait_for_launch_token("cid", [], readiness_timeout=2.0)


async def test_wait_for_launch_token_timeout_names_the_configured_deadline():
    container = FakeContainer()
    container.status = "running"
    container.logs_bytes = b"still installing wheels\n"
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    # A zero deadline skips the poll loop entirely; the error must report the
    # configured value, not a hardcoded 60s (M6 made readiness configurable).
    with pytest.raises(TimeoutError, match="within 0s"):
        await runtime.wait_for_launch_token("cid", [], readiness_timeout=0.0)


async def test_launch_failure_redacts_the_instances_secrets():
    container = FakeContainer()
    container.status = "exited"
    container.logs_bytes = b"crash dshp_verysecretbearer\n"
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    spec = _spec(env={"DSH_PLATFORM_INSTANCE_TOKEN": "dshp_verysecretbearer"})
    with pytest.raises(RuntimeError) as error:
        await runtime.wait_for_launch_token("cid", spec.secret_values(), readiness_timeout=2.0)
    assert "dshp_verysecretbearer" not in str(error.value)


async def test_launch_failure_redacts_secret_straddling_the_truncation_boundary():
    container = FakeContainer()
    container.status = "exited"
    secret = "dshp_verysecretbearer"
    leading, trailing = 100, 1990
    container.logs_bytes = b"A" * leading + secret.encode() + b"B" * trailing
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    spec = _spec(env={"DSH_PLATFORM_INSTANCE_TOKEN": secret})
    with pytest.raises(RuntimeError) as error:
        await runtime.wait_for_launch_token("cid", spec.secret_values(), readiness_timeout=2.0)
    message = str(error.value)
    # The 2000-char tail begins inside the secret, so truncating BEFORE
    # redacting would leave this suffix fragment in the error detail.
    cut = (leading + len(secret) + trailing) - 2000
    fragment = secret[cut - leading :]
    assert secret not in message
    assert fragment not in message
    assert "***" in message


async def test_ensure_absent_ignores_a_missing_container():
    runtime = DockerRuntime(FakeClient(FakeContainers(FakeContainer())))
    await runtime.ensure_absent("missing")


async def test_ensure_absent_removes_a_leaked_container():
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    await runtime.ensure_absent("cid")
    assert container.removed is True


async def test_stop_removes_the_container():
    container = FakeContainer()
    runtime = DockerRuntime(FakeClient(FakeContainers(container)))
    await runtime.stop("cid")
    assert container.stopped is True
    assert container.removed is True
