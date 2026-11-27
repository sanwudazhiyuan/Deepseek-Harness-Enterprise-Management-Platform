from types import SimpleNamespace

from starlette.requests import Request

from platform_api.deps import client_ip

ALLOWED_HOST = "9.9.9.9"


def _request(
    headers: dict[str, str], *, trust: bool, client: tuple[str, int] | None = None
) -> Request:
    app = SimpleNamespace(
        state=SimpleNamespace(config=SimpleNamespace(trust_forwarded_headers=trust))
    )
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": [
            (key.encode("latin-1"), value.encode("latin-1")) for key, value in headers.items()
        ],
        "client": client or (ALLOWED_HOST, 1234),
        "server": ("testserver", 80),
        "scheme": "http",
        "app": app,
    }
    return Request(scope)


def test_forwarded_headers_are_ignored_by_default():
    request = _request({"x-forwarded-for": "1.2.3.4"}, trust=False)
    assert client_ip(request) == ALLOWED_HOST


def test_the_last_forwarded_hop_is_used_when_trusted():
    # The last entry is the address the trusted proxy actually saw; earlier
    # entries are whatever the client chose to send.
    request = _request({"x-forwarded-for": "1.2.3.4, 10.0.0.1"}, trust=True)
    assert client_ip(request) == "10.0.0.1"


def test_trusted_without_a_forwarded_header_falls_back_to_the_transport():
    request = _request({}, trust=True)
    assert client_ip(request) == ALLOWED_HOST


def test_missing_transport_peer_is_an_empty_string():
    app = SimpleNamespace(
        state=SimpleNamespace(config=SimpleNamespace(trust_forwarded_headers=False))
    )
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": [],
        "client": None,
        "server": ("testserver", 80),
        "scheme": "http",
        "app": app,
    }
    assert client_ip(Request(scope)) == ""
