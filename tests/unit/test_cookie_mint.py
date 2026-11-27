import httpx
import pytest

from platform_api.services.cookie_mint import mint_cookie, parse_launch_token


class MockTransport(httpx.AsyncBaseTransport):
    def __init__(self, headers, status=303):
        self.headers = headers
        self.status = status
        self.requests = []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, headers=self.headers)


async def test_mint_cookie_sets_public_host_and_captures_pair():
    transport = MockTransport([("set-cookie", "dsh-auth-abc=secret; Path=/; HttpOnly")])
    async with httpx.AsyncClient(transport=transport) as client:
        pair = await mint_cookie(
            client,
            container_ip="172.20.0.5",
            launch_token="tok",
            authority_host="localhost:8080",
        )
    assert pair == "dsh-auth-abc=secret"
    request = transport.requests[0]
    assert request.headers["host"] == "localhost:8080"
    assert request.url.params["token"] == "tok"


async def test_mint_cookie_rejects_an_unexpected_status():
    transport = MockTransport([], status=500)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(RuntimeError, match="cookie mint returned 500"):
            await mint_cookie(
                client,
                container_ip="172.20.0.5",
                launch_token="tok",
                authority_host="localhost:8080",
            )


async def test_mint_cookie_requires_the_auth_cookie():
    transport = MockTransport([("set-cookie", "session=other; Path=/")])
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(RuntimeError, match="dsh-auth"):
            await mint_cookie(
                client,
                container_ip="172.20.0.5",
                launch_token="tok",
                authority_host="localhost:8080",
            )


def test_parse_launch_token_requires_parameter():
    assert parse_launch_token("http://x/?token=abc") == "abc"
    with pytest.raises(ValueError):
        parse_launch_token("http://x/")
