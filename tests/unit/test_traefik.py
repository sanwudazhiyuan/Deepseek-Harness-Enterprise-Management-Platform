import sys

import pytest
import yaml

from platform_api.services.traefik import (
    remove_instance,
    write_instance,
    write_shared,
)


def test_shared_defines_forward_auth_once(tmp_path):
    write_shared(tmp_path)
    document = yaml.safe_load((tmp_path / "_shared.yml").read_text())
    middleware = document["http"]["middlewares"]["platform-auth"]["forwardAuth"]
    assert middleware["trustForwardHeader"] is False
    assert middleware["address"] == "http://platform-api:8000/internal/forward-auth"


def test_shared_forwards_authorization_to_forward_auth(tmp_path):
    write_shared(tmp_path)
    document = yaml.safe_load((tmp_path / "_shared.yml").read_text())
    forwarded = document["http"]["middlewares"]["platform-auth"]["forwardAuth"][
        "authRequestHeaders"
    ]
    assert "Authorization" in forwarded
    assert "Cookie" in forwarded


def test_shared_targets_the_public_bind_address(tmp_path):
    # platform-api is dual-homed (platform + dsh-net); Docker DNS may resolve
    # the service hostname to the internal IP, where the public listener does
    # not bind, and the edge then 502s. The edge must target the configured
    # public bind address instead of the ambiguous hostname.
    write_shared(tmp_path, public_host="172.28.0.10")
    document = yaml.safe_load((tmp_path / "_shared.yml").read_text())
    server = document["http"]["services"]["platform-api"]["loadBalancer"]["servers"][0]
    assert server["url"] == "http://172.28.0.10:8000"
    middleware = document["http"]["middlewares"]["platform-auth"]["forwardAuth"]
    assert middleware["address"] == "http://172.28.0.10:8000/internal/forward-auth"


def test_shared_black_holes_internal_routes(tmp_path):
    write_shared(tmp_path)
    document = yaml.safe_load((tmp_path / "_shared.yml").read_text())
    routers = document["http"]["routers"]
    deny = routers["internal-deny"]
    assert deny["rule"] == "PathPrefix(`/internal/`)"
    assert deny["service"] == "noop@internal"
    # Must outrank the catch-all SPA router (and the API router) so an external
    # client cannot reach /internal/forward-auth and spoof X-Forwarded-Uri,
    # even though platform-spa matches every path (item 4c).
    assert deny["priority"] > routers["platform-spa"]["priority"]
    assert deny["priority"] > routers["platform-api"]["priority"]


def test_instance_route_injects_cookie_and_strips_prefix(tmp_path):
    write_instance(tmp_path, "abc", "172.20.0.5", "dsh-auth-x=secret")
    document = yaml.safe_load((tmp_path / "abc.yml").read_text())
    router = document["http"]["routers"]["dsh-abc"]
    assert router["rule"] == "PathPrefix(`/dsh/abc/`)"
    assert router["middlewares"] == [
        "platform-auth@file",
        "inject-abc",
        "strip-abc",
    ]
    inject = document["http"]["middlewares"]["inject-abc"]["headers"]["customRequestHeaders"]
    assert inject["Cookie"] == "dsh-auth-x=secret"
    # The platform key must not reach the container; an empty customRequestHeader
    # removes it in Traefik v3.
    assert inject["Authorization"] == ""
    assert (
        document["http"]["services"]["dsh-abc"]["loadBalancer"]["servers"][0]["url"]
        == "http://172.20.0.5:3080"
    )
    assert document["http"]["routers"]["dsh-abc-redirect"]["middlewares"] == ["redirect-abc"]


def test_remove_instance_is_idempotent(tmp_path):
    write_instance(tmp_path, "abc", "172.20.0.5", "dsh-auth-x=secret")
    remove_instance(tmp_path, "abc")
    remove_instance(tmp_path, "abc")
    assert not (tmp_path / "abc.yml").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits only")
def test_instance_file_mode_is_0600(tmp_path):
    target = write_instance(tmp_path, "abc", "172.20.0.5", "dsh-auth-x=secret")
    assert oct(target.stat().st_mode & 0o777) == "0o600"
