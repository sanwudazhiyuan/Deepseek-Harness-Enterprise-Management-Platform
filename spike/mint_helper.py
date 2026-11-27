#!/usr/bin/env python3
"""Mint and verify the dsh browser cookie from inside the spike network.

This runs in the one-shot `mint` container. The Windows host cannot reach the
dsh container's bridge IP, so the HTTP request has to originate on the `spike`
network. The launch token is read from stdin, keeping it out of the container's
argv and environment.

dsh answers a valid root token with a redirect carrying `Set-Cookie` (303 in
0.2.2-rc.1), so any status is accepted as long as the cookie header is present.
The cookie is then probed against the index: dsh returns 200 for a valid cookie
and 401 for a rejected one, so a broken mint fails loudly instead of printing
a cookie that can never work. Only `name=value` is printed; the token and the
cookie are never logged.
"""
from __future__ import annotations

import http.client
import os
import sys
from http.cookies import SimpleCookie

DSH_HOST = "dsh"
DSH_PORT = 3080
# The authority dsh binds the cookie to; must match the public URL given to
# dsh and the Host a browser would use through Traefik. mint_cookie.py
# overrides this from the compose `DSH_PUBLIC_URL`.
PUBLIC_AUTHORITY = os.environ.get("MINT_PUBLIC_AUTHORITY", "localhost:8080")
COOKIE_PREFIX = "dsh-auth-"


def read_token() -> str:
    token = sys.stdin.readline().strip()
    if not token:
        raise ValueError("launch token missing on stdin")
    return token


def request(path: str, headers: dict[str, str]) -> tuple[int, list[str], list[str]]:
    """Return (status, header names, Set-Cookie values); values stay local."""
    connection = http.client.HTTPConnection(DSH_HOST, DSH_PORT, timeout=10.0)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        status = response.status
        set_cookies = response.msg.get_all("Set-Cookie") or []
        # Names only: header values may carry secrets.
        header_names = sorted({name.lower() for name, _ in response.msg.items()})
        response.read()
        return status, header_names, set_cookies
    finally:
        connection.close()


def mint(token: str) -> int:
    status, header_names, set_cookies = request(
        "/?token=" + token,
        {"Host": PUBLIC_AUTHORITY, "Connection": "close"},
    )

    parsed = SimpleCookie()
    for raw in set_cookies:
        parsed.load(raw)
    pair = next(
        ((name, morsel.value) for name, morsel in parsed.items()
         if name.startswith(COOKIE_PREFIX)),
        None,
    )
    if pair is None:
        print(
            f"no dsh-auth cookie; status={status} headers={header_names}",
            file=sys.stderr,
        )
        return 3

    name, value = pair
    cookie = f"{name}={value}"
    probe_status, probe_headers, _ = request(
        "/",
        {"Host": PUBLIC_AUTHORITY, "Cookie": cookie, "Connection": "close"},
    )
    if probe_status != 200:
        print(
            f"minted cookie was rejected; status={probe_status} "
            f"headers={probe_headers}",
            file=sys.stderr,
        )
        return 4

    print(cookie)
    return 0


def main() -> int:
    try:
        token = read_token()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    try:
        return mint(token)
    except (OSError, http.client.HTTPException) as exc:
        print(f"request failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
