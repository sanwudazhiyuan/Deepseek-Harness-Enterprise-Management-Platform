"""Exchange a dsh launch token for the browser cookie.

``dsh`` gates its web UI with a per-instance ``dsh-auth-*`` cookie minted from
a launch token printed on stdout. The platform performs the exchange itself,
from inside the network, and stores the resulting pair: the browser never sees
the token, and Traefik injects the cookie into the upstream request.

The container listener is always plain HTTP regardless of the public scheme;
TLS terminates at Traefik. The ``Host`` header must be the configured public
authority because dsh validates it against ``--trusted-host``.
"""

from __future__ import annotations

from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

import httpx


def parse_launch_token(launch_url: str) -> str:
    token = parse_qs(urlsplit(launch_url).query).get("token", [""])[0]
    if not token:
        raise ValueError("launch URL has no token parameter")
    return token


async def mint_cookie(
    client: httpx.AsyncClient,
    *,
    container_ip: str,
    launch_token: str,
    authority_host: str,
) -> str:
    response = await client.get(
        f"http://{container_ip}:3080/",
        params={"token": launch_token},
        headers={"Host": authority_host},
        follow_redirects=False,
        timeout=10.0,
    )
    if response.status_code not in {302, 303, 200}:
        raise RuntimeError(f"cookie mint returned {response.status_code}")
    for raw in response.headers.get_list("set-cookie"):
        if not raw.startswith("dsh-auth-"):
            continue
        parsed = SimpleCookie()
        parsed.load(raw)
        for name, morsel in parsed.items():
            if name.startswith("dsh-auth-") and morsel.value:
                return f"{name}={morsel.value}"
    raise RuntimeError("cookie mint did not return a dsh-auth-* pair")
