"""Upstream request builders for the model gateway's two protocols.

Each builder produces an ``httpx.Request`` against the route's normalized
base URL: a single trailing ``/v1`` is kept or added, matching dsh's own
normalization. Client credentials (virtual key, cookies, authorization) are
stripped and replaced with the decrypted upstream key; the server-generated
platform request id overwrites any client-supplied value.

The relay forwards raw upstream bytes without decoding, so the builders
force ``Accept-Encoding: identity``: a compressed upstream body would reach
the client without a ``Content-Encoding`` header and be unreadable.
"""

from __future__ import annotations

import json

import httpx

#: Headers that must never be forwarded verbatim: hop-by-hop transport
#: headers, client credentials, and framing the httpx client manages itself.
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "cookie",
    "authorization",
    "x-api-key",
    "accept-encoding",
    # Client-asserted forwarding metadata is spoofable; the platform distrusts
    # forwarded headers by default, so they never reach the upstream.
    "x-forwarded-for",
    "forwarded",
    "x-real-ip",
}


def normalize_base(base_url: str) -> str:
    """Keep an exact trailing ``/v1`` or add one; never double it."""
    trimmed = base_url.rstrip("/")
    if trimmed.endswith("/v1"):
        return trimmed
    return f"{trimmed}/v1"


def _base_headers(incoming: dict[str, str], request_id: str) -> dict[str, str]:
    headers = {name: value for name, value in incoming.items() if name.lower() not in HOP_BY_HOP}
    # Raw byte passthrough: upstream must not compress the relayed body.
    headers["accept-encoding"] = "identity"
    # Overwrites any client-supplied id; metering only trusts this value.
    headers["x-platform-request-id"] = request_id
    return headers


def build_anthropic_request(
    *,
    base_url: str,
    upstream_key: str | None,
    body: bytes,
    incoming_headers: dict[str, str],
    request_id: str,
) -> httpx.Request:
    headers = _base_headers(incoming_headers, request_id)
    # ``None`` means the route was configured without a key (an internal
    # vLLM/SGLang deployment): send no credential header rather than an
    # empty one.
    if upstream_key is not None:
        headers["x-api-key"] = upstream_key
    headers.setdefault("content-type", "application/json")
    for name in ("anthropic-version", "anthropic-beta"):
        value = incoming_headers.get(name)
        if value:
            headers[name] = value
    return httpx.Request(
        "POST",
        f"{normalize_base(base_url)}/messages",
        content=body,
        headers=headers,
    )


def build_openai_request(
    *,
    base_url: str,
    upstream_key: str | None,
    body: bytes,
    request_id: str,
) -> httpx.Request:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        payload = {}
    if isinstance(payload, dict) and payload.get("stream") is True:
        options = payload.get("stream_options")
        if not isinstance(options, dict):
            options = {}
        options["include_usage"] = True
        payload["stream_options"] = options
        body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {
        "content-type": "application/json",
        "accept-encoding": "identity",
        "x-platform-request-id": request_id,
    }
    if upstream_key is not None:
        headers["authorization"] = f"Bearer {upstream_key}"
    return httpx.Request(
        "POST",
        # normalize_base already supplies the single /v1 segment.
        f"{normalize_base(base_url)}/chat/completions",
        content=body,
        headers=headers,
    )


def files_request(
    method: str,
    base_url: str,
    path_suffix: str,
    *,
    upstream_key: str | None,
    incoming_headers: dict[str, str],
    request_id: str,
    content: bytes | None = None,
) -> httpx.Request:
    headers = _base_headers(incoming_headers, request_id)
    if upstream_key is not None:
        headers["x-api-key"] = upstream_key
    return httpx.Request(
        method,
        f"{normalize_base(base_url)}{path_suffix}",
        content=content,
        headers=headers,
    )
