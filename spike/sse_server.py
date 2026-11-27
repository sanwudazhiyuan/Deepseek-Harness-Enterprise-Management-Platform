#!/usr/bin/env python3
"""SSE keepalive echo server for the M0 edge spike.

SPIKE ONLY — not a security control. Frames are fixed keepalives and the
process is deliberately unhardened; it must not be copied into M1+.

`GET /sse/` (and anything under it) answers 200 with `text/event-stream`,
emits ten `: keepalive` frames one second apart, then closes the connection.
That is enough to prove the edge streams rather than buffers.

Stdlib only, threaded. A client that goes away mid-stream is expected and must
not print a traceback. Only the method and path are logged.
"""
from __future__ import annotations

import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PREFIX = "/sse/"
FRAME_COUNT = 10
FRAME_INTERVAL = 1.0
CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        # The guard must cover the header writes too: a client that resets
        # before the first byte arrives would otherwise print a traceback.
        try:
            self._handle()
        except CLIENT_GONE:
            pass

    def _handle(self) -> None:
        if not self.path.startswith(PREFIX):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            print(f"sse: {self.command} {self.path} -> 404", flush=True)
            return

        # HTTP/1.0 response with no Content-Length: the close delimits the body,
        # so Traefik relays each flushed frame instead of buffering a length.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        print(f"sse: {self.command} {self.path} -> 200", flush=True)

        for _ in range(FRAME_COUNT):
            self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()
            time.sleep(FRAME_INTERVAL)

    def log_message(self, fmt: str, *args: object) -> None:
        # The custom line above already records the method, path and status.
        pass


def main() -> None:
    ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()


if __name__ == "__main__":
    main()