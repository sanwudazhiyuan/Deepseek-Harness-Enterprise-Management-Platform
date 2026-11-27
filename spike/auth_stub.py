#!/usr/bin/env python3
"""ForwardAuth stub for the M0 edge spike.

SPIKE ONLY — not a security control. The accepted cookie is a fixed literal and
must never be copied into the M1+ runtime.

This process models the platform's session check for the two protected route
families. It has **no Traefik router**: `/internal/forward-auth` is reachable
only from inside the `spike` network (Traefik calls it by service name), so a
host request to `localhost:8080/internal/forward-auth` is a 404 from Traefik.

Contract for `GET /internal/forward-auth`:

- the browser `Cookie` header must carry `spike_session=ok`, otherwise 401;
- `X-Forwarded-Uri` must stay under `/dsh/spike/` or `/sse/`, otherwise 403;
- a match is 200 with `Cache-Control: no-store`.

The cookie value is never logged; only whether the session cookie was present.
Any other path is 404. Stdlib only, threaded so one slow client cannot block
the edge.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SESSION_COOKIE_NAME = "spike_session"
SESSION_COOKIE_VALUE = "ok"
ALLOWED_PREFIXES = ("/dsh/spike/", "/sse/")
FORWARD_AUTH_PATH = "/internal/forward-auth"

# A client that disconnects mid-response is normal for an auth probe; it must
# never surface as a traceback in the container log.
CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


def session_cookie_present(header: str) -> bool:
    """Require an exact `spike_session=ok` cookie pair.

    A substring test would accept `xspike_session=ok` and `spike_session=okay`;
    cookie pairs are therefore split on `;` and compared name and value exactly.
    """
    for pair in header.split(";"):
        name, separator, value = pair.strip().partition("=")
        if separator and name == SESSION_COOKIE_NAME and value == SESSION_COOKIE_VALUE:
            return True
    return False


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        try:
            self._handle()
        except CLIENT_GONE:
            pass

    def _handle(self) -> None:
        cookie = self.headers.get("Cookie", "")
        has_session = session_cookie_present(cookie)

        if self.path != FORWARD_AUTH_PATH:
            status, headers = 404, {}
        elif not has_session:
            status, headers = 401, {}
        elif self.headers.get("X-Forwarded-Uri", "").startswith(ALLOWED_PREFIXES):
            status, headers = 200, {"Cache-Control": "no-store"}
        else:
            status, headers = 403, {}

        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        # Every response is bodyless, including the 401 the client sees.
        self.send_header("Content-Length", "0")
        self.end_headers()

        print(
            f"auth-stub: {self.command} {self.path} -> {status} "
            f"session={'present' if has_session else 'absent'}",
            flush=True,
        )

    def log_message(self, fmt: str, *args: object) -> None:
        # The default line omits the session flag and would double-log.
        pass


def main() -> None:
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


if __name__ == "__main__":
    main()