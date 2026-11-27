"""Gateway upstream adapters, apps, and launcher.

Covers the request builders (URL normalization, key replacement, usage
injection), the model app's real request path against a respx-faked upstream
(no network), and the carry-forward guards from the M3a.3 reviews:

- metering never blocks or breaks the response, even on malformed usage or a
  storage outage (spec 8.7);
- ``request_id`` is server-generated; a client-supplied id never reaches the
  persisted row;
- a concurrent-finalize race is absorbed at the call site (savepoint +
  re-read) instead of surfacing as a 500 or losing the usage row.

Streaming tests assert byte-exact passthrough; the disconnect test drives the
ASGI app directly so a real ``http.disconnect`` cancels the relay.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from gateway.admission import ImmediateAdmission, StreamingWait
from gateway.internal_app import create_internal_app
from gateway.model_app import create_model_app
from gateway.services import GatewayServices
from gateway.streaming import GuardedStreamResponse
from gateway.upstream import (
    build_anthropic_request,
    build_openai_request,
    files_request,
    normalize_base,
)
from platform_core.config import PlatformConfig
from platform_core.crypto import SecretBox
from platform_core.db import Base, make_engine, make_sessionmaker
from platform_core.errors import ApiError
from platform_core.models import AuditEvent, ModelRoute, Project
from platform_core.settings import SettingsService
from platform_core.timeutil import period_start
from tests.support import (
    CHARGED_TOTAL,
    auth_headers,
    http_scope,
    period_row,
    seed_gateway,
    sse_response,
    usage_rows,
)

TEST_MASTER_KEY = base64.b64encode(b"k" * 32).decode()
UPSTREAM_KEY = "sk-upstream-secret"
ANTHROPIC_URL = "https://upstream.test/v1/messages"
OPENAI_URL = "https://upstream.test/v1/chat/completions"


# ---------------------------------------------------------------------------
# Request builders
# ---------------------------------------------------------------------------


def test_normalize_base_keeps_or_adds_v1() -> None:
    assert normalize_base("https://api.example.com") == "https://api.example.com/v1"
    assert normalize_base("https://api.example.com/v1") == "https://api.example.com/v1"
    assert normalize_base("https://api.example.com/v1/") == "https://api.example.com/v1"


def test_anthropic_request_replaces_key_and_keeps_version() -> None:
    request = build_anthropic_request(
        base_url="https://api.example.com",
        upstream_key="sk-upstream",
        body=b'{"model":"m","stream":true}',
        incoming_headers={"anthropic-version": "2023-06-01", "anthropic-beta": "x"},
        request_id="rid",
    )
    assert str(request.url) == "https://api.example.com/v1/messages"
    assert request.headers["x-api-key"] == "sk-upstream"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert request.headers["anthropic-beta"] == "x"
    assert request.headers["x-platform-request-id"] == "rid"


def test_anthropic_request_strips_client_credentials_and_forces_identity() -> None:
    request = build_anthropic_request(
        base_url="https://api.example.com/v1",
        upstream_key="sk-upstream",
        body=b"{}",
        incoming_headers={
            "x-api-key": "dshp_virtual_key",
            "authorization": "Bearer dshp_virtual_key",
            "cookie": "dsh-auth-session=secret",
            "x-platform-request-id": "client-supplied",
            "accept-encoding": "gzip",
            "content-type": "application/json",
        },
        request_id="server-rid",
    )
    assert request.headers["x-api-key"] == "sk-upstream"
    assert "authorization" not in request.headers
    assert "cookie" not in request.headers
    # The server-generated id overwrites any client value.
    assert request.headers["x-platform-request-id"] == "server-rid"
    # Raw byte passthrough must never receive a compressed body.
    assert request.headers["accept-encoding"] == "identity"
    assert request.headers["content-type"] == "application/json"


def test_openai_request_injects_stream_usage() -> None:
    request = build_openai_request(
        base_url="https://api.example.com",
        upstream_key="sk-upstream",
        body=b'{"model":"m","stream":true}',
        request_id="rid",
    )
    # Regression: normalize_base already adds /v1; the path must not double it.
    assert str(request.url) == "https://api.example.com/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-upstream"
    assert b'"include_usage":true' in request.content.replace(b" ", b"")


def test_openai_request_preserves_existing_stream_options() -> None:
    request = build_openai_request(
        base_url="https://api.example.com/v1/",
        upstream_key="sk-upstream",
        body=b'{"model":"m","stream":true,"stream_options":{"other":1}}',
        request_id="rid",
    )
    assert str(request.url) == "https://api.example.com/v1/chat/completions"
    payload = json.loads(request.content)
    assert payload["stream_options"] == {"other": 1, "include_usage": True}


def test_openai_request_leaves_non_stream_body_untouched() -> None:
    body = b'{"model":"m","stream":false}'
    request = build_openai_request(
        base_url="https://api.example.com",
        upstream_key="sk-upstream",
        body=body,
        request_id="rid",
    )
    assert request.content == body


def test_anthropic_request_without_key_omits_credentials() -> None:
    request = build_anthropic_request(
        base_url="https://api.example.com",
        upstream_key=None,
        body=b"{}",
        incoming_headers={"x-api-key": "dshp_virtual", "authorization": "Bearer virtual"},
        request_id="rid",
    )
    # A keyless internal upstream gets no credential header at all — neither
    # the route's (absent) key nor the client's virtual key.
    assert "x-api-key" not in request.headers
    assert "authorization" not in request.headers


def test_openai_request_without_key_omits_authorization() -> None:
    request = build_openai_request(
        base_url="https://api.example.com",
        upstream_key=None,
        body=b"{}",
        request_id="rid",
    )
    assert "authorization" not in request.headers


def test_files_request_without_key_omits_key() -> None:
    request = files_request(
        "GET",
        "https://api.example.com",
        "/files/file_123",
        upstream_key=None,
        incoming_headers={"x-api-key": "dshp_virtual"},
        request_id="rid",
    )
    assert "x-api-key" not in request.headers


def test_files_request_builds_url_and_replaces_key() -> None:
    request = files_request(
        "GET",
        "https://api.example.com",
        "/files/file_123",
        upstream_key="sk-upstream",
        incoming_headers={"x-api-key": "dshp_virtual"},
        request_id="rid",
    )
    assert request.method == "GET"
    assert str(request.url) == "https://api.example.com/v1/files/file_123"
    assert request.headers["x-api-key"] == "sk-upstream"


# ---------------------------------------------------------------------------
# App fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def gw_config() -> PlatformConfig:
    return PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=TEST_MASTER_KEY,
        database_url="sqlite+aiosqlite:///:memory:",
        _env_file=None,
    )


def _services(
    config: PlatformConfig,
    engine: AsyncEngine,
    factory: async_sessionmaker[AsyncSession],
    box: SecretBox,
) -> GatewayServices:
    return GatewayServices(
        config=config,
        engine=engine,
        sessionmaker=factory,
        box=box,
        http=httpx.AsyncClient(),
        admission=ImmediateAdmission(),
        owns_engine=False,
    )


@pytest_asyncio.fixture
async def gw(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    gw_config: PlatformConfig,
    respx_mock: respx.MockRouter,
) -> AsyncIterator[SimpleNamespace]:
    box = SecretBox(gw_config.master_key)
    seeded = await seed_gateway(async_session_factory, box, upstream_key=UPSTREAM_KEY)
    services = _services(gw_config, async_engine, async_session_factory, box)
    app = create_model_app(services)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw"
    ) as client:
        yield SimpleNamespace(
            client=client, services=services, box=box, factory=async_session_factory, **vars(seeded)
        )
    await services.http.aclose()


# ---------------------------------------------------------------------------
# Health, models list, auth, allowlist
# ---------------------------------------------------------------------------


async def test_healthz(gw: SimpleNamespace) -> None:
    response = await gw.client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_models_list_projects_only_safe_fields(gw: SimpleNamespace) -> None:
    for path in ("/gw/v1/models", "/gw/openai/v1/models"):
        response = await gw.client.get(path, headers={"x-api-key": gw.key})
        assert response.status_code == 200
        body = response.json()
        assert body["object"] == "list"
        assert {item["id"] for item in body["data"]} == {"claude-route", "gpt-route"}
        for item in body["data"]:
            assert set(item) == {"id", "object", "owned_by", "context_window"}
        # Full ORM rows carry secrets and the upstream URL; neither may leak.
        assert "upstream_api_key_encrypted" not in response.text
        assert "upstream.test" not in response.text


async def test_models_list_requires_a_key(gw: SimpleNamespace) -> None:
    response = await gw.client.get("/gw/v1/models")
    assert response.status_code == 401


async def test_models_list_storage_failure_is_503(gw: SimpleNamespace, caplog: Any) -> None:
    # A storage outage while authenticating must use the same fail-closed 503
    # as the request path, not the generic 502 unhandled-error envelope.
    def _boom(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if "virtual_keys" in statement:
            raise OperationalError(statement, None, RuntimeError("storage down"))

    event.listen(gw.services.engine.sync_engine, "before_cursor_execute", _boom)
    try:
        with caplog.at_level("WARNING", logger="gateway.model_app"):
            response = await gw.client.get("/gw/v1/models", headers={"x-api-key": gw.key})
    finally:
        event.remove(gw.services.engine.sync_engine, "before_cursor_execute", _boom)
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "api_error"
    assert body["error"]["message"] == "platform storage is unavailable"
    assert response.headers["x-platform-request-id"]
    assert "storage unavailable" in caplog.text
    # Redaction: the log carries the exception type, never the SQL or table.
    assert "virtual_keys" not in caplog.text
    assert "SELECT" not in caplog.text
    assert "storage down" not in caplog.text


async def test_models_list_connection_failure_is_503(
    gw: SimpleNamespace, caplog: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # SQLAlchemy 2.1 + asyncpg raise raw OSError subclasses (here
    # ConnectionRefusedError) for a stopped/unreachable Postgres; they are not
    # SQLAlchemyError, so the guard must catch them explicitly or the outage
    # surfaces as a 502. The failure is injected at the session boundary.
    class _BrokenSession:
        async def __aenter__(self) -> Any:
            raise ConnectionRefusedError("connection refused")

        async def __aexit__(self, *exc_info: Any) -> bool:
            return False

    monkeypatch.setattr(gw.services, "sessionmaker", lambda: _BrokenSession())
    with caplog.at_level("WARNING", logger="gateway.model_app"):
        response = await gw.client.get("/gw/v1/models", headers={"x-api-key": gw.key})
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "api_error"
    assert body["error"]["message"] == "platform storage is unavailable"
    assert response.headers["x-platform-request-id"]
    assert "storage unavailable" in caplog.text
    assert "error=ConnectionRefusedError" in caplog.text
    # Redaction: no statement, DSN, or password text leaks into the log.
    assert "virtual_keys" not in caplog.text
    assert "SELECT" not in caplog.text
    assert "dshp" not in caplog.text


async def test_invalid_key_error_envelopes(gw: SimpleNamespace) -> None:
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers={"x-api-key": "dshp_abcd1234_wrong"},
        json={"model": "claude-route"},
    )
    assert response.status_code == 401
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "authentication_error"
    assert body["error"]["code"] == "authentication_error"
    assert response.headers["x-platform-request-id"]

    response = await gw.client.post(
        "/gw/openai/v1/chat/completions",
        headers={"authorization": "Bearer dshp_abcd1234_wrong"},
        json={"model": "gpt-route"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


async def test_model_not_allowed_error_envelopes(gw: SimpleNamespace) -> None:
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "nope"}
    )
    assert response.status_code == 403
    body = response.json()
    assert body["error"]["type"] == "permission_error"
    assert body["error"]["code"] == "model_not_allowed"

    response = await gw.client.post(
        "/gw/openai/v1/chat/completions", headers=auth_headers(gw), json={"model": "nope"}
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"


async def test_oversize_body_is_413(gw: SimpleNamespace) -> None:
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        content=b"x" * (32 * 1024 * 1024 + 1),
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"


async def test_malformed_content_length_is_400(gw: SimpleNamespace) -> None:
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw, {"content-length": "not-a-number"}),
        content=b"{}",
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request_error"


async def test_unknown_route_uses_protocol_envelope(gw: SimpleNamespace) -> None:
    response = await gw.client.get("/gw/anthropic/v1/nope", headers={"x-api-key": gw.key})
    assert response.status_code == 404
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "not_found_error"
    assert body["error"]["code"] == "not_found"
    assert response.headers["x-platform-request-id"]


async def test_invalid_body_is_400(gw: SimpleNamespace) -> None:
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), content=b"not json"
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request_error"
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"messages": []}
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Successful forwarding and metering
# ---------------------------------------------------------------------------


async def test_anthropic_non_stream_passthrough_and_charge(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    upstream_body = {
        "id": "msg_1",
        "content": [{"type": "text", "text": "hello"}],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    route = respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json=upstream_body)
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw, {"anthropic-version": "2023-06-01"}),
        json={"model": "claude-route", "messages": []},
    )
    assert response.status_code == 200
    assert response.json() == upstream_body
    assert response.headers["x-platform-request-id"]

    sent = route.calls[0].request
    assert sent.headers["x-api-key"] == UPSTREAM_KEY
    assert sent.headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in sent.headers
    assert "cookie" not in sent.headers

    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "ok" and row.usage_complete is True
    assert row.quota_tokens == CHARGED_TOTAL
    assert row.model_id == "claude-route"
    assert row.instance_id == gw.instance.id
    assert row.latency_ms is not None
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == CHARGED_TOTAL


async def test_anthropic_stream_is_byte_exact_and_charges(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    # Split an SSE event across chunks to exercise line reassembly.
    chunks = [
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":10,',
        b'"output_tokens":1}}}\n\ndata: {"type":"content_block_delta"}\n\n',
        b'data: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
    ]
    respx_mock.post(ANTHROPIC_URL).mock(side_effect=lambda request: sse_response(chunks))
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        json={"model": "claude-upstream", "stream": True, "messages": []},
    )
    assert response.status_code == 200
    assert response.content == b"".join(chunks)
    assert response.headers["content-type"] == "text/event-stream"

    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.usage_complete is True and row.quota_tokens == CHARGED_TOTAL
    assert row.first_token_ms is not None and row.first_token_ms >= 0
    assert row.latency_ms is not None
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == CHARGED_TOTAL


async def test_openai_stream_injects_include_usage_and_charges(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    chunks = [
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
        b'data: {"usage":{"prompt_tokens":7,"completion_tokens":3}}\n\n',
        b"data: [DONE]\n\n",
    ]
    route = respx_mock.post(OPENAI_URL).mock(side_effect=lambda request: sse_response(chunks))
    response = await gw.client.post(
        "/gw/openai/v1/chat/completions",
        headers=auth_headers(gw),
        json={"model": "gpt-route", "stream": True, "messages": []},
    )
    assert response.status_code == 200
    assert response.content == b"".join(chunks)
    sent_payload = json.loads(route.calls[0].request.content)
    assert sent_payload["stream_options"]["include_usage"] is True
    assert route.calls[0].request.headers["authorization"] == f"Bearer {UPSTREAM_KEY}"

    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].quota_tokens == 10 and rows[0].usage_complete is True
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == 10


async def test_openai_non_stream_passthrough_and_charge(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    upstream_body = {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 6}}
    respx_mock.post(OPENAI_URL).mock(return_value=httpx.Response(200, json=upstream_body))
    response = await gw.client.post(
        "/gw/openai/v1/chat/completions",
        headers=auth_headers(gw),
        json={"model": "gpt-route", "messages": []},
    )
    assert response.status_code == 200
    assert response.json() == upstream_body
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1 and rows[0].quota_tokens == 10
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == 10


async def test_cache_tokens_join_quota_only_when_setting_enabled(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    async with gw.factory() as db:
        await SettingsService(db).set("quota.include_cache_tokens", True, None)
        await db.commit()
    upstream_body = {
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 2,
        }
    }
    respx_mock.post(ANTHROPIC_URL).mock(return_value=httpx.Response(200, json=upstream_body))
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 200
    rows = await usage_rows(gw.factory)
    assert rows[0].quota_tokens == 117
    assert (rows[0].cache_read_tokens, rows[0].cache_write_tokens) == (100, 2)
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == 117


async def test_upstream_model_id_resolves_to_route(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(OPENAI_URL).mock(
        return_value=httpx.Response(
            200, json={"usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        )
    )
    response = await gw.client.post(
        "/gw/openai/v1/chat/completions", headers=auth_headers(gw), json={"model": "gpt-upstream"}
    )
    assert response.status_code == 200
    rows = await usage_rows(gw.factory)
    assert rows[0].model_id == "gpt-route"


# ---------------------------------------------------------------------------
# Carry-forward 2: request_id trust boundary
# ---------------------------------------------------------------------------


async def test_client_request_id_never_reaches_metering(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json={"usage": {"input_tokens": 1, "output_tokens": 1}})
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw, {"x-platform-request-id": "client-supplied-rid"}),
        json={"model": "claude-route", "request_id": "body-supplied-rid"},
    )
    assert response.status_code == 200
    rid = response.headers["x-platform-request-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", rid)
    assert rid not in {"client-supplied-rid", "body-supplied-rid"}
    assert len(rid) <= 64
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1 and rows[0].request_id == rid
    assert route.calls[0].request.headers["x-platform-request-id"] == rid


async def test_oversize_client_request_id_is_replaced_not_persisted(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json={"usage": {"input_tokens": 1, "output_tokens": 1}})
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw, {"x-platform-request-id": "x" * 200}),
        json={"model": "claude-route"},
    )
    assert response.status_code == 200
    rid = response.headers["x-platform-request-id"]
    assert len(rid) <= 64 and rid != "x" * 200
    rows = await usage_rows(gw.factory)
    assert rows[0].request_id == rid


async def test_session_header_is_truncated_to_column_length(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json={"usage": {"input_tokens": 1, "output_tokens": 1}})
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw, {"x-deepseek-harness-session-id": "s" * 200}),
        json={"model": "claude-route"},
    )
    assert response.status_code == 200
    rows = await usage_rows(gw.factory)
    assert rows[0].session_id == "s" * 128


# ---------------------------------------------------------------------------
# Carry-forward 1: metering never breaks the response
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_usage",
    [
        {"prompt_tokens": "abc", "completion_tokens": 5},
    ],
    ids=["value-error"],
)
async def test_malformed_stream_usage_does_not_break_response(
    gw: SimpleNamespace, respx_mock: respx.MockRouter, bad_usage: dict[str, Any], caplog: Any
) -> None:
    chunks = [
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
        b"data: " + json.dumps({"usage": bad_usage}).encode() + b"\n\n",
        b"data: [DONE]\n\n",
    ]
    respx_mock.post(OPENAI_URL).mock(side_effect=lambda request: sse_response(chunks))
    with caplog.at_level("WARNING", logger="gateway.model"):
        response = await gw.client.post(
            "/gw/openai/v1/chat/completions",
            headers=auth_headers(gw),
            json={"model": "gpt-route", "stream": True},
        )
    assert response.status_code == 200
    assert response.content == b"".join(chunks)
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].usage_complete is False and rows[0].quota_tokens == 0
    assert await period_row(gw.factory, gw.project) is None
    assert "usage parsing failed" in caplog.text
    # The exception type is logged (redacted: no values or message text).
    assert "error=" in caplog.text
    # Redaction: neither key material nor the malformed value is logged.
    assert UPSTREAM_KEY not in caplog.text and gw.key not in caplog.text


async def test_null_usage_details_still_charges(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    # SGLang (and other OpenAI-compatible servers) send
    # "prompt_tokens_details": null. That is an absent detail object, not
    # malformed usage: the request must be metered, not zeroed.
    usage = {"prompt_tokens": 53, "completion_tokens": 8, "prompt_tokens_details": None}
    respx_mock.post(OPENAI_URL).mock(
        return_value=httpx.Response(200, json={"choices": [], "usage": usage})
    )
    response = await gw.client.post(
        "/gw/openai/v1/chat/completions", headers=auth_headers(gw), json={"model": "gpt-route"}
    )
    assert response.status_code == 200
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].usage_complete is True
    assert rows[0].quota_tokens == 61


async def test_malformed_non_stream_usage_does_not_break_response(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    upstream_body = {"choices": [], "usage": {"prompt_tokens": "abc"}}
    respx_mock.post(OPENAI_URL).mock(return_value=httpx.Response(200, json=upstream_body))
    response = await gw.client.post(
        "/gw/openai/v1/chat/completions", headers=auth_headers(gw), json={"model": "gpt-route"}
    )
    assert response.status_code == 200
    assert response.json() == upstream_body
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].usage_complete is False and rows[0].quota_tokens == 0


async def test_metering_storage_failure_does_not_break_response(
    gw: SimpleNamespace, respx_mock: respx.MockRouter, caplog: Any
) -> None:
    chunks = [b'data: {"usage":{"prompt_tokens":9,"completion_tokens":2}}\n\n']
    respx_mock.post(OPENAI_URL).mock(side_effect=lambda request: sse_response(chunks))

    def _boom(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if "usage_records" in statement:
            raise OperationalError(statement, None, RuntimeError("storage down"))

    event.listen(gw.services.engine.sync_engine, "before_cursor_execute", _boom)
    try:
        with caplog.at_level("WARNING", logger="gateway.model"):
            response = await gw.client.post(
                "/gw/openai/v1/chat/completions",
                headers=auth_headers(gw),
                json={"model": "gpt-route", "stream": True},
            )
    finally:
        event.remove(gw.services.engine.sync_engine, "before_cursor_execute", _boom)
    assert response.status_code == 200
    assert response.content == b"".join(chunks)
    assert "metering failed" in caplog.text
    assert await usage_rows(gw.factory) == []


async def test_admission_storage_failure_fails_closed(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.post(ANTHROPIC_URL)

    def _boom(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if "virtual_keys" in statement:
            raise OperationalError(statement, None, RuntimeError("storage down"))

    event.listen(gw.services.engine.sync_engine, "before_cursor_execute", _boom)
    try:
        response = await gw.client.post(
            "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
        )
    finally:
        event.remove(gw.services.engine.sync_engine, "before_cursor_execute", _boom)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "api_error"
    assert route.calls.call_count == 0


# ---------------------------------------------------------------------------
# Quota admission and rejection
# ---------------------------------------------------------------------------


async def _exhaust_quota(gw: SimpleNamespace) -> None:
    async with gw.factory() as db:
        project = await db.get(Project, gw.project.id)
        assert project is not None
        from platform_api.services.quota import add_tokens

        await add_tokens(db, project, 1000)
        await db.commit()


async def test_quota_rejection_anthropic_envelope_and_row(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    await _exhaust_quota(gw)
    route = respx_mock.post(ANTHROPIC_URL)
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 429
    body = response.json()
    assert body["error"]["type"] == "rate_limit_error"
    assert body["error"]["code"] == "insufficient_quota"
    assert "resets at" in body["error"]["message"]
    assert route.calls.call_count == 0

    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].status == "quota_rejected" and rows[0].quota_tokens == 0
    assert rows[0].usage_complete is False
    async with gw.factory() as db:
        audit = await db.scalar(select(AuditEvent).where(AuditEvent.action == "quota.rejected"))
    assert audit is not None and audit.actor_type == "system"
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == 1000  # rejection never charges


async def test_quota_rejection_openai_envelope(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    await _exhaust_quota(gw)
    respx_mock.post(OPENAI_URL)
    response = await gw.client.post(
        "/gw/openai/v1/chat/completions", headers=auth_headers(gw), json={"model": "gpt-route"}
    )
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "insufficient_quota"


async def test_inflight_overshoot_completes_then_next_request_rejected(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    # Charge close to the limit; the in-flight request may overshoot.
    async with gw.factory() as db:
        project = await db.get(Project, gw.project.id)
        assert project is not None
        from platform_api.services.quota import add_tokens

        await add_tokens(db, project, 990)
        await db.commit()
    respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json={"usage": {"input_tokens": 10, "output_tokens": 5}})
    )
    first = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert first.status_code == 200
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == 1005  # overshoot completes
    second = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert second.status_code == 429


# ---------------------------------------------------------------------------
# Upstream failures
# ---------------------------------------------------------------------------


async def test_upstream_error_status_passes_through(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    upstream_body = {"type": "error", "error": {"type": "api_error", "message": "boom"}}
    respx_mock.post(ANTHROPIC_URL).mock(return_value=httpx.Response(500, json=upstream_body))
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 500
    assert response.json() == upstream_body
    assert response.headers["x-platform-request-id"]
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].status == "error" and rows[0].http_status == 500
    assert await period_row(gw.factory, gw.project) is None  # errors never charge


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
async def test_upstream_connect_failure_is_502_and_recorded(
    gw: SimpleNamespace, respx_mock: respx.MockRouter, stream: bool
) -> None:
    respx_mock.post(ANTHROPIC_URL).mock(side_effect=httpx.ConnectError("connection refused"))
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        json={"model": "claude-route", "stream": stream},
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "api_error"
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].status == "error" and rows[0].http_status == 502
    assert rows[0].usage_complete is False


async def test_keyless_route_forwards_without_credentials(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    upstream_body = {"id": "msg_1", "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}
    route = respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json=upstream_body)
    )
    async with gw.factory() as db:
        stored = await db.get(ModelRoute, gw.anthropic_route.id)
        assert stored is not None
        # An operator-configured empty key means "this upstream takes no
        # credentials" (local vLLM/SGLang), not a missing secret.
        stored.upstream_api_key_encrypted = ""
        await db.commit()
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 200
    sent = route.calls[0].request
    assert "x-api-key" not in sent.headers
    assert "authorization" not in sent.headers
    assert UPSTREAM_KEY not in response.text


async def test_corrupt_upstream_key_is_502_without_leaking(gw: SimpleNamespace) -> None:
    recording = _RecordingAdmission()
    gw.services.admission = recording
    async with gw.factory() as db:
        route = await db.get(ModelRoute, gw.anthropic_route.id)
        assert route is not None
        route.upstream_api_key_encrypted = "not-valid-base64!!"
        await db.commit()
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "api_error"
    assert recording.handles == []


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
async def test_non_httperror_send_failure_releases_handle(
    gw: SimpleNamespace, respx_mock: respx.MockRouter, stream: bool
) -> None:
    # An unexpected internal error from send (not an httpx.HTTPError) must
    # still release the admission handle exactly once.
    recording = _RecordingAdmission()
    gw.services.admission = recording
    respx_mock.post(ANTHROPIC_URL).mock(side_effect=RuntimeError("unexpected internal error"))
    app = create_model_app(gw.services)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://gw"
    ) as client:
        response = await client.post(
            "/gw/anthropic/v1/messages",
            headers=auth_headers(gw),
            json={"model": "claude-route", "stream": stream},
        )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "api_error"
    assert len(recording.handles) == 1
    assert recording.handles[0].releases == 1


# ---------------------------------------------------------------------------
# Files passthrough
# ---------------------------------------------------------------------------


async def test_files_upload_passthrough_and_audit(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.post("https://upstream.test/v1/files").mock(
        return_value=httpx.Response(200, json={"id": "file_123"})
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/files",
        headers={"x-api-key": gw.key, "content-type": "application/octet-stream"},
        content=b"file-bytes",
    )
    assert response.status_code == 200
    assert response.json() == {"id": "file_123"}
    sent = route.calls[0].request
    assert sent.content == b"file-bytes"
    assert sent.headers["x-api-key"] == UPSTREAM_KEY
    async with gw.factory() as db:
        audit = await db.scalar(select(AuditEvent).where(AuditEvent.action == "gateway.files"))
    assert audit is not None
    assert audit.detail["model"] == "claude-route"
    # Files consume no model tokens: no usage row is written.
    assert await usage_rows(gw.factory) == []


async def test_files_get_passthrough(gw: SimpleNamespace, respx_mock: respx.MockRouter) -> None:
    route = respx_mock.get("https://upstream.test/v1/files/file_123").mock(
        return_value=httpx.Response(200, json={"id": "file_123", "filename": "x.png"})
    )
    response = await gw.client.get("/gw/anthropic/v1/files/file_123", headers={"x-api-key": gw.key})
    assert response.status_code == 200
    assert response.json()["id"] == "file_123"
    assert route.calls[0].request.headers["x-api-key"] == UPSTREAM_KEY


async def test_files_requires_anthropic_route(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    async with gw.factory() as db:
        route = await db.get(ModelRoute, gw.anthropic_route.id)
        assert route is not None
        route.status = "disabled"
        await db.commit()
    response = await gw.client.get("/gw/anthropic/v1/files/file_123", headers={"x-api-key": gw.key})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"


# ---------------------------------------------------------------------------
# Streaming cancellation (spec 8.3 / 8.5)
# ---------------------------------------------------------------------------


async def test_client_disconnect_cancels_upstream_and_records_status(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    first_chunk = (
        b'data: {"type":"message_start",'
        b'"message":{"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
    )

    class _StallingStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield first_chunk
            await asyncio.sleep(3600)  # cancelled by the client disconnect
            yield b"data: never\n\n"

        async def aclose(self) -> None:
            self.closed = True

    stream = _StallingStream()
    respx_mock.post(ANTHROPIC_URL).mock(
        side_effect=lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stream
        )
    )
    app = create_model_app(gw.services)
    body = json.dumps({"model": "claude-route", "stream": True}).encode()
    first_body_sent = asyncio.Event()
    request_sent = False
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await first_body_sent.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("more_body"):
            first_body_sent.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": "/gw/anthropic/v1/messages",
        "raw_path": b"/gw/anthropic/v1/messages",
        "query_string": b"",
        "headers": [
            (b"x-api-key", gw.key.encode()),
            (b"content-type", b"application/json"),
        ],
        "scheme": "http",
        "server": ("gw", 80),
        "client": ("127.0.0.1", 123),
        "root_path": "",
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=15)

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 200
    assert stream.closed is True  # upstream cancelled and closed
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "client_disconnected"
    # Usage arrived before the disconnect: it is recorded but never charged.
    assert row.usage_complete is True and row.input_tokens == 10
    assert await period_row(gw.factory, gw.project) is None


# ---------------------------------------------------------------------------
# Carry-forward 3: concurrent finalize race
# ---------------------------------------------------------------------------


async def test_finalize_race_loser_keeps_winner_row(
    tmp_path: Any, gw_config: PlatformConfig, respx_mock: respx.MockRouter, caplog: Any
) -> None:
    """Force the SELECT-then-INSERT race deterministically.

    A ``before_cursor_execute`` hook commits a competing usage row (and its
    quota charge) through a separate raw SQLite connection right before the
    app's INSERT executes, then raises the ``IntegrityError`` Postgres would
    raise for the unique violation. SQLite cannot reproduce Postgres's
    block-then-violate sequence natively (its WAL write upgrade fails with
    ``SQLITE_BUSY_SNAPSHOT`` instead), so the exception type is injected at
    the DB boundary while the winner's committed data is real. The app must
    absorb the violation via its savepoint, re-read the winner's row in a
    fresh snapshot, and never double-charge.
    """
    db_path = tmp_path / "race.db"
    raw_setup = sqlite3.connect(db_path)
    raw_setup.execute("PRAGMA journal_mode=WAL")
    raw_setup.close()
    engine = make_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = make_sessionmaker(engine)
    box = SecretBox(gw_config.master_key)
    seeded = await seed_gateway(factory, box, upstream_key=UPSTREAM_KEY)

    def _winner(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if not statement.startswith("INSERT INTO usage_records"):
            return
        # SQLite ORM flushes pass positional params; map via the column list.
        if isinstance(parameters, dict):
            rid = parameters["request_id"]
        else:
            cols_match = re.search(r"\(([^)]*)\)\s*VALUES", statement)
            assert cols_match is not None
            cols = [col.strip() for col in cols_match.group(1).split(",")]
            rid = parameters[cols.index("request_id")]
        now = datetime.now(UTC).isoformat()
        raw = sqlite3.connect(db_path)
        try:
            raw.execute(
                "INSERT INTO usage_records (id, request_id, instance_id, user_id, project_id,"
                " group_id, model_route_id, model_id, input_tokens, output_tokens,"
                " cache_read_tokens, cache_write_tokens, quota_tokens, usage_complete,"
                " http_status, status, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex,
                    rid,
                    seeded.instance.id.hex,
                    seeded.user.id.hex,
                    seeded.project.id.hex,
                    seeded.group.id.hex,
                    seeded.anthropic_route.id.hex,
                    "claude-route",
                    10,
                    5,
                    0,
                    0,
                    CHARGED_TOTAL,
                    1,
                    200,
                    "ok",
                    now,
                ),
            )
            raw.execute(
                "INSERT INTO project_quota_periods (project_id, period_start, token_limit,"
                " token_used, updated_at) VALUES (?,?,?,?,?)",
                (
                    seeded.project.id.hex,
                    period_start("Asia/Shanghai").isoformat(),
                    1000,
                    CHARGED_TOTAL,
                    now,
                ),
            )
            raw.commit()
        finally:
            raw.close()
        # The exact exception the loser sees on Postgres after the winner
        # commits: a unique violation on usage_records.request_id.
        raise IntegrityError(statement, parameters, Exception("unique request_id"))

    event.listen(engine.sync_engine, "before_cursor_execute", _winner)
    services = _services(gw_config, engine, factory, box)
    app = create_model_app(services)
    respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json={"usage": {"input_tokens": 10, "output_tokens": 5}})
    )
    try:
        with caplog.at_level("WARNING", logger="gateway.model"):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://gw"
            ) as client:
                response = await client.post(
                    "/gw/anthropic/v1/messages",
                    headers={"x-api-key": seeded.key},
                    json={"model": "claude-route"},
                )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _winner)
    assert response.status_code == 200
    # The race branch handled it: no generic metering-failure warning.
    assert "metering failed" not in caplog.text
    rows = await usage_rows(factory)
    assert len(rows) == 1  # the winner's row, not a duplicate or a lost row
    period = await period_row(factory, seeded.project)
    assert period is not None and period.token_used == CHARGED_TOTAL  # charged exactly once
    await services.http.aclose()
    await engine.dispose()


# ---------------------------------------------------------------------------
# Unauthenticated body limits (incremental read, abort on overflow)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["/gw/anthropic/v1/messages", "/gw/anthropic/v1/files"], ids=["messages", "files"]
)
async def test_chunked_overlimit_body_aborted_early(gw: SimpleNamespace, path: str) -> None:
    # No content-length header: the declared-length fast path cannot help.
    # The reader must stop as soon as the running total exceeds 32 MiB,
    # before authentication, without buffering the remaining chunks.
    app = create_model_app(gw.services)
    chunk = b"x" * (1024 * 1024)
    total_chunks = 64
    consumed = 0

    async def receive() -> dict[str, Any]:
        nonlocal consumed
        if consumed < total_chunks:
            consumed += 1
            return {"type": "http.request", "body": chunk, "more_body": True}
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await asyncio.wait_for(
        app(http_scope(path, gw.key, content_type=b"application/octet-stream"), receive, send),
        timeout=15,
    )
    assert sent[0]["status"] == 413
    body = json.loads(
        b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    )
    assert body["error"]["code"] == "request_too_large"
    # 32 chunks fit the limit; the 33rd exceeds it and aborts the read.
    assert consumed == 33
    assert consumed < total_chunks


async def test_chunked_within_limit_body_forwarded(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json={"usage": {"input_tokens": 1, "output_tokens": 1}})
    )
    app = create_model_app(gw.services)
    body = json.dumps({"model": "claude-route"}).encode()
    pieces = [body[:5], body[5:12], body[12:]]
    consumed = 0

    async def receive() -> dict[str, Any]:
        nonlocal consumed
        consumed += 1
        if consumed <= len(pieces):
            return {"type": "http.request", "body": pieces[consumed - 1], "more_body": True}
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await asyncio.wait_for(app(http_scope("/gw/anthropic/v1/messages", gw.key), receive, send), 15)
    assert sent[0]["status"] == 200
    assert consumed == len(pieces) + 1  # every piece plus the final empty read
    assert len(await usage_rows(gw.factory)) == 1


# ---------------------------------------------------------------------------
# Total timeout: normal control flow, prompt row, distinct from disconnect
# ---------------------------------------------------------------------------


def _short_timeout_services(gw: SimpleNamespace, seconds: float) -> GatewayServices:
    config = gw.services.config.model_copy(update={"upstream_total_timeout_seconds": seconds})
    return _services(config, gw.services.engine, gw.factory, gw.box)


async def test_total_timeout_mid_stream_records_error_promptly(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    services = _short_timeout_services(gw, 0.3)
    app = create_model_app(services)
    first = b'data: {"usage":{"input_tokens":3,"output_tokens":2}}\n\n'

    class _SlowTail(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield first
            await asyncio.sleep(2.0)
            yield b"data: late\n\n"

    respx_mock.post(ANTHROPIC_URL).mock(
        side_effect=lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_SlowTail()
        )
    )
    started = time.monotonic()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw"
    ) as client:
        response = await client.post(
            "/gw/anthropic/v1/messages",
            headers={"x-api-key": gw.key},
            json={"model": "claude-route", "stream": True},
        )
    elapsed = time.monotonic() - started
    assert response.status_code == 200
    assert response.content == first
    assert elapsed < 1.5  # cut off at the deadline, not at the upstream's 2s
    # The row must exist immediately after the response ends: no GC dependence.
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].status == "error"  # timeout, NOT client_disconnected
    assert rows[0].usage_complete is True  # usage arrived before the deadline
    assert await period_row(gw.factory, gw.project) is None
    await services.http.aclose()


async def test_total_timeout_slow_client_records_error(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    # Client backpressure: delivery of each chunk takes longer than the
    # total deadline. Chunks read before the deadline may still be delivered
    # (the request-id middleware buffers between relay and client), but the
    # stalled upstream tail must be cut off at the deadline in normal
    # control flow, with the row written promptly as status "error".
    services = _short_timeout_services(gw, 0.3)
    app = create_model_app(services)
    chunks = [
        b'data: {"usage":{"input_tokens":3,"output_tokens":2}}\n\n',
        b"data: second\n\n",
    ]

    class _Tail(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk
            await asyncio.sleep(2.0)
            yield b"data: never\n\n"

    respx_mock.post(ANTHROPIC_URL).mock(
        side_effect=lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_Tail()
        )
    )
    body = json.dumps({"model": "claude-route", "stream": True}).encode()
    request_sent = False
    response_complete = asyncio.Event()
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await response_complete.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("more_body"):
            await asyncio.sleep(0.6)  # backpressure longer than the deadline
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            response_complete.set()

    await asyncio.wait_for(app(http_scope("/gw/anthropic/v1/messages", gw.key), receive, send), 15)
    delivered = [
        m["body"] for m in sent if m["type"] == "http.response.body" and m.get("more_body")
    ]
    assert delivered == chunks  # the post-deadline tail never arrives
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1 and rows[0].status == "error"
    assert rows[0].usage_complete is True
    await services.http.aclose()


async def test_midstream_upstream_failure_records_error(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    first = b'data: {"usage":{"input_tokens":3,"output_tokens":2}}\n\n'

    class _FailingStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield first
            raise httpx.ReadError("connection reset")

        async def aclose(self) -> None:
            self.closed = True

    stream = _FailingStream()
    respx_mock.post(ANTHROPIC_URL).mock(
        side_effect=lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stream
        )
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        json={"model": "claude-route", "stream": True},
    )
    assert response.status_code == 200
    assert response.content == first
    assert stream.closed is True
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1 and rows[0].status == "error"


# ---------------------------------------------------------------------------
# Non-stream upstream response cap
# ---------------------------------------------------------------------------


async def test_non_stream_response_cap_is_502_and_recorded(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    class _CountingStream(httpx.AsyncByteStream):
        def __init__(self, count: int) -> None:
            self.yielded = 0
            self._count = count

        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(self._count):
                self.yielded += 1
                yield b"y" * (1024 * 1024)

    stream = _CountingStream(40)
    respx_mock.post(ANTHROPIC_URL).mock(
        side_effect=lambda request: httpx.Response(200, stream=stream)
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "api_error"
    assert stream.yielded == 33  # aborted at the cap, not fully buffered
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].status == "error" and rows[0].http_status == 502
    assert rows[0].usage_complete is False
    assert await period_row(gw.factory, gw.project) is None


# ---------------------------------------------------------------------------
# Guarded streaming response: cleanup on every exit path
# ---------------------------------------------------------------------------


async def test_guarded_cleanup_runs_when_generator_never_started() -> None:
    cleaned = 0
    started = False

    async def cleanup() -> None:
        nonlocal cleaned
        cleaned += 1

    async def gen() -> AsyncIterator[bytes]:
        nonlocal started
        started = True
        yield b"x"

    response = GuardedStreamResponse(gen(), cleanup=cleanup)
    calls = 0

    async def receive() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}  # immediate: wins before first iteration

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        # A real checkpoint so the pending cancellation lands before the
        # generator's first step (real network sends always suspend).
        await asyncio.sleep(0)
        sent.append(message)

    await asyncio.wait_for(
        response(http_scope("/gw/anthropic/v1/messages", "k"), receive, send), 15
    )
    assert started is False
    assert cleaned == 1


async def test_guarded_cleanup_runs_once_after_normal_completion() -> None:
    cleaned = 0

    async def cleanup() -> None:
        nonlocal cleaned
        cleaned += 1

    async def gen() -> AsyncIterator[bytes]:
        yield b"a"
        yield b"b"

    response = GuardedStreamResponse(gen(), cleanup=cleanup)
    complete = asyncio.Event()
    calls = 0

    async def receive() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await complete.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and not message.get("more_body"):
            complete.set()

    await asyncio.wait_for(
        response(http_scope("/gw/anthropic/v1/messages", "k"), receive, send), 15
    )
    assert cleaned == 1


async def test_guarded_swallows_disconnect_oserror_and_cleans_up() -> None:
    # ASGI spec >= 2.4 raises OSError/ClientDisconnect out of __call__ instead
    # of cancelling internally; cleanup must still run and not propagate.
    cleaned = 0

    async def cleanup() -> None:
        nonlocal cleaned
        cleaned += 1

    async def gen() -> AsyncIterator[bytes]:
        yield b"a"
        yield b"b"

    response = GuardedStreamResponse(gen(), cleanup=cleanup)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            raise OSError("client went away")

    await asyncio.wait_for(
        response(http_scope("/gw/anthropic/v1/messages", "k", spec="2.4"), receive, send), 15
    )
    assert cleaned == 1


# ---------------------------------------------------------------------------
# Admission handle lifecycle (Protocol wiring for the M3b swap)
# ---------------------------------------------------------------------------


async def _immediate(handle: _RecordingHandle) -> _RecordingHandle:
    return handle


class _RecordingHandle:
    def __init__(self) -> None:
        self.releases = 0

    async def release(self) -> None:
        self.releases += 1

    async def heartbeat(self) -> None:
        return None


class _RecordingAdmission:
    def __init__(self) -> None:
        self.handles: list[_RecordingHandle] = []

    async def acquire(
        self,
        context: Any,
        session_id: Any,
        route: Any,
        *,
        streaming: bool,
        request_id: str | None = None,
    ) -> _RecordingHandle | StreamingWait:
        handle = _RecordingHandle()
        self.handles.append(handle)
        if streaming:
            # Mirror SchedulerAdmission: a streaming request gets the wait
            # object and the handler consumes it; production admission always
            # starts the queue task before returning.
            return StreamingWait(asyncio.create_task(_immediate(handle)))
        return handle


async def test_admission_handle_released_non_stream(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    recording = _RecordingAdmission()
    gw.services.admission = recording
    respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json={"usage": {"input_tokens": 1, "output_tokens": 1}})
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 200
    assert len(recording.handles) == 1 and recording.handles[0].releases == 1


async def test_admission_handle_released_after_stream(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    recording = _RecordingAdmission()
    gw.services.admission = recording
    respx_mock.post(ANTHROPIC_URL).mock(
        side_effect=lambda request: sse_response(
            [b'data: {"usage":{"input_tokens":1,"output_tokens":1}}\n\n']
        )
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        json={"model": "claude-route", "stream": True},
    )
    assert response.status_code == 200
    assert len(recording.handles) == 1 and recording.handles[0].releases == 1


class _SlowAdmission:
    """Admission that stays queued longer than one keepalive interval."""

    def __init__(self, delay: float = 0.08) -> None:
        self.delay = delay
        self.handles: list[_RecordingHandle] = []

    async def acquire(
        self,
        context: Any,
        session_id: Any,
        route: Any,
        *,
        streaming: bool,
        request_id: str | None = None,
    ) -> StreamingWait:
        handle = _RecordingHandle()
        self.handles.append(handle)

        async def admit() -> _RecordingHandle:
            await asyncio.sleep(self.delay)
            return handle

        return StreamingWait(asyncio.create_task(admit()), interval=0.01)


async def test_queued_stream_emits_keepalives_before_relaying(
    gw: SimpleNamespace, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A queued turn must not look dead to the client: the response opens with
    # SSE comments while the scheduler holds the request.
    # The config model is frozen; swap in a copy with a fast interval.
    gw.services.config = gw.services.config.model_copy(update={"queue_keepalive_seconds": 0.01})
    slow = _SlowAdmission()
    gw.services.admission = slow
    respx_mock.post(ANTHROPIC_URL).mock(
        side_effect=lambda request: sse_response([b"data: upstream\n\n"])
    )

    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        json={"model": "claude-route", "stream": True},
    )

    assert response.status_code == 200
    body = response.content
    assert b": keepalive\n\n" in body
    # Keepalives come first, the model output after admission.
    assert body.index(b": keepalive") < body.index(b"data: upstream")
    assert len(slow.handles) == 1
    assert slow.handles[0].releases == 1


async def test_queued_stream_reports_queue_timeout_in_band(
    gw: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Once keepalives are flowing the status is 200 and cannot be withdrawn, so
    # the timeout has to travel as a protocol error event.
    gw.services.config = gw.services.config.model_copy(update={"queue_keepalive_seconds": 0.01})

    class _TimeoutAdmission:
        def __init__(self) -> None:
            self.handles: list[_RecordingHandle] = []

        async def acquire(self, *args: Any, **kwargs: Any) -> StreamingWait:
            async def admit() -> _RecordingHandle:
                await asyncio.sleep(0.05)
                # What SchedulerAdmission raises; admission has already
                # recorded the queue_timeout usage row by this point.
                raise ApiError(429, "rate_limit_error", "queue_timeout: no slot")

            return StreamingWait(asyncio.create_task(admit()), interval=0.01)

    gw.services.admission = _TimeoutAdmission()

    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        json={"model": "claude-route", "stream": True},
    )

    assert response.status_code == 200
    body = response.content
    assert b": keepalive\n\n" in body
    # In-band, in the client's protocol: the status is already committed.
    assert b"event: error" in body
    assert b"rate_limit_error" in body
    assert b"queue_timeout" in body


async def test_admission_handle_released_on_connect_failure(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    recording = _RecordingAdmission()
    gw.services.admission = recording
    respx_mock.post(ANTHROPIC_URL).mock(side_effect=httpx.ConnectError("refused"))
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        json={"model": "claude-route", "stream": True},
    )
    assert response.status_code == 502
    assert len(recording.handles) == 1 and recording.handles[0].releases == 1


async def test_admission_handle_released_on_disconnect(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    recording = _RecordingAdmission()
    gw.services.admission = recording

    class _StallingStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"usage":{"input_tokens":1,"output_tokens":1}}\n\n'
            await asyncio.sleep(3600)

    respx_mock.post(ANTHROPIC_URL).mock(
        side_effect=lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_StallingStream()
        )
    )
    app = create_model_app(gw.services)
    body = json.dumps({"model": "claude-route", "stream": True}).encode()
    first_body_sent = asyncio.Event()
    request_sent = False

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await first_body_sent.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("more_body"):
            first_body_sent.set()

    await asyncio.wait_for(app(http_scope("/gw/anthropic/v1/messages", gw.key), receive, send), 15)
    assert len(recording.handles) == 1 and recording.handles[0].releases == 1


# ---------------------------------------------------------------------------
# Error-path details: catch-all header, FK vs race, backoff headers
# ---------------------------------------------------------------------------


async def test_unhandled_error_response_carries_request_id(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(ANTHROPIC_URL).mock(side_effect=RuntimeError("unexpected"))
    app = create_model_app(gw.services)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://gw"
    ) as client:
        response = await client.post(
            "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
        )
    assert response.status_code == 502
    rid = response.headers["x-platform-request-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", rid)
    assert response.json()["request_id"] == rid
    assert response.json()["error"]["code"] == "api_error"


@pytest.mark.parametrize(
    ("message", "constraint"),
    [
        ("UNIQUE constraint failed: usage_records.request_id", "usage_records.request_id"),
        ("FOREIGN KEY constraint failed", "unknown"),
    ],
    ids=["unique-no-winner", "fk-violation"],
)
async def test_integrity_failure_without_winner_logs_constraint(
    gw: SimpleNamespace, respx_mock: respx.MockRouter, caplog: Any, message: str, constraint: str
) -> None:
    respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(200, json={"usage": {"input_tokens": 1, "output_tokens": 1}})
    )

    def _fail(
        conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if statement.startswith("INSERT INTO usage_records"):
            raise IntegrityError(statement, parameters, sqlite3.IntegrityError(message))

    event.listen(gw.services.engine.sync_engine, "before_cursor_execute", _fail)
    try:
        with caplog.at_level("WARNING", logger="gateway.model"):
            response = await gw.client.post(
                "/gw/anthropic/v1/messages",
                headers=auth_headers(gw),
                json={"model": "claude-route"},
            )
    finally:
        event.remove(gw.services.engine.sync_engine, "before_cursor_execute", _fail)
    assert response.status_code == 200  # metering never breaks the response
    assert "metering insert failed" in caplog.text
    assert "db_error=IntegrityError" in caplog.text
    assert f"constraint={constraint}" in caplog.text
    assert await usage_rows(gw.factory) == []


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
async def test_backoff_headers_reflected(
    gw: SimpleNamespace, respx_mock: respx.MockRouter, stream: bool
) -> None:
    respx_mock.post(ANTHROPIC_URL).mock(
        return_value=httpx.Response(
            429,
            headers={
                "retry-after": "30",
                "x-ratelimit-limit-requests": "100",
                "anthropic-ratelimit-requests-remaining": "0",
                "content-type": "application/json",
            },
            json={"error": "slow down"},
        )
    )
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        json={"model": "claude-route", "stream": stream},
    )
    assert response.status_code == 429
    assert response.headers["retry-after"] == "30"
    assert response.headers["x-ratelimit-limit-requests"] == "100"
    assert response.headers["anthropic-ratelimit-requests-remaining"] == "0"


def test_forwarded_headers_not_sent_upstream() -> None:
    request = build_anthropic_request(
        base_url="https://api.example.com",
        upstream_key="sk-upstream",
        body=b"{}",
        incoming_headers={
            "x-forwarded-for": "1.2.3.4",
            "forwarded": "for=1.2.3.4",
            "x-real-ip": "1.2.3.4",
        },
        request_id="rid",
    )
    assert "x-forwarded-for" not in request.headers
    assert "forwarded" not in request.headers
    assert "x-real-ip" not in request.headers


async def test_files_midstream_failure_ends_cleanly(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    first = b"file-part-1"

    class _FailingStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield first
            raise httpx.ReadError("reset")

        async def aclose(self) -> None:
            self.closed = True

    stream = _FailingStream()
    respx_mock.get("https://upstream.test/v1/files/file_123").mock(
        side_effect=lambda request: httpx.Response(200, stream=stream)
    )
    response = await gw.client.get("/gw/anthropic/v1/files/file_123", headers={"x-api-key": gw.key})
    assert response.status_code == 200
    assert response.content == first
    assert stream.closed is True


# ---------------------------------------------------------------------------
# Lifespan shutdown (owns_engine semantics)
# ---------------------------------------------------------------------------


async def test_model_lifespan_closes_owned_resources(
    tmp_path: Any, gw_config: PlatformConfig
) -> None:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/owned.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    services = GatewayServices(
        config=gw_config,
        engine=engine,
        sessionmaker=make_sessionmaker(engine),
        box=SecretBox(gw_config.master_key),
        http=httpx.AsyncClient(),
        admission=ImmediateAdmission(),
        owns_engine=True,
    )
    pool_before = engine.sync_engine.pool
    app = create_model_app(services)
    async with app.router.lifespan_context(app):
        pass
    assert services.http.is_closed
    assert engine.sync_engine.pool is not pool_before  # disposed and recreated
    await engine.dispose()


async def test_model_lifespan_keeps_injected_engine(gw: SimpleNamespace) -> None:
    pool_before = gw.services.engine.sync_engine.pool
    app = create_model_app(gw.services)
    async with app.router.lifespan_context(app):
        pass
    assert gw.services.http.is_closed
    assert gw.services.engine.sync_engine.pool is pool_before  # caller-owned


async def test_internal_lifespan_closes_resources(tmp_path: Any, gw_config: PlatformConfig) -> None:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/internal.db")
    services = GatewayServices(
        config=gw_config,
        engine=engine,
        sessionmaker=make_sessionmaker(engine),
        box=SecretBox(gw_config.master_key),
        http=httpx.AsyncClient(),
        admission=ImmediateAdmission(),
        owns_engine=True,
    )
    pool_before = engine.sync_engine.pool
    app = create_internal_app(services)
    async with app.router.lifespan_context(app):
        pass
    assert services.http.is_closed
    assert engine.sync_engine.pool is not pool_before
    await engine.dispose()


# ---------------------------------------------------------------------------
# Internal app and launcher
# ---------------------------------------------------------------------------


async def test_internal_app_health_only(gw: SimpleNamespace) -> None:
    app = create_internal_app(gw.services)
    assert app.openapi_url is None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://internal"
    ) as client:
        response = await client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        response = await client.get("/docs")
        assert response.status_code == 404
