#!/usr/bin/env python3
"""Post one signed ingest batch from inside the platform-api container.

The acceptance smoke needs an event batch that is signed exactly the way the
plugin signs one. Running this inside the container puts it on the internal
network, where the internal listener is reachable, without publishing that
port to the host.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True, help="instance primary key")
    parser.add_argument("--token", required=True, help="instance bearer")
    parser.add_argument("--secret", required=True, help="instance HMAC secret")
    parser.add_argument("--session", default="acceptance-session")
    args = parser.parse_args()

    events = [
        {
            "seq": 1,
            "type": "user/message",
            "ts": "2026-11-10T10:00:00.000Z",
            "data": {"role": "user", "content": [{"type": "text", "text": "这是验收对话"}]},
        },
        {
            "seq": 2,
            "type": "assistant/message",
            "ts": "2026-11-10T10:00:01.000Z",
            "data": {
                "role": "assistant",
                "content": [{"type": "text", "text": "收到"}],
                "usage": {"inputTokens": 12, "outputTokens": 3},
            },
        },
    ]
    body = json.dumps(
        {
            "schema_version": 1,
            "instance_id": args.instance,
            "session_id": args.session,
            "batch_id": "acceptance-batch",
            "events": events,
        },
        separators=(",", ":"),
    ).encode()
    signature = hmac.new(args.secret.encode(), body, hashlib.sha256).hexdigest()

    # The internal listener binds the internal interface inside the container
    # network; DSHP_INTERNAL_BIND lets the smoke point at it explicitly.
    bind = os.environ.get("DSHP_INTERNAL_BIND", "127.0.0.1")
    response = httpx.post(
        f"http://{bind}:8001/internal/ingest/events",
        content=body,
        headers={
            "Authorization": f"Bearer {args.token}",
            "X-Platform-Signature": signature,
            "Content-Type": "application/json",
        },
        timeout=30.0,
    )
    print(response.status_code, response.text)
    return 0 if response.status_code == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
