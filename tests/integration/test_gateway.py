"""Gateway end-to-end proof on real Postgres with a respx-faked upstream.

The unit suite (``tests/unit/test_upstream.py``) already drives the real model
app against respx on SQLite. This module proves the same request path on the
production database, where the guarantees SQLite cannot show are real:

- a valid virtual key resolves and forwards; the upstream key is decrypted and
  substituted, and the client's virtual key never leaves the gateway;
- the allowlist rejects a route that is not enabled for the project;
- quota exhaustion rejects with 429 and the period's reset time, recording a
  zero-usage ``quota_rejected`` row without charging;
- streamed usage is parsed and persisted exactly once with the correct
  ``quota_tokens`` (cache tokens excluded by default), and the quota ledger
  advances atomically under concurrent requests;
- a client-supplied ``x-platform-request-id`` never becomes the persisted id
  (Postgres enforces the ``String(64)`` column the unit database does not);
- the concurrent-finalize race is absorbed by the savepoint/re-read branch:
  on Postgres the loser's INSERT really blocks until the winner commits and
  then raises, which SQLite could only simulate with an injected exception.

Deviation from the M3a.5 plan: the plan seeds through a running platform API
and a containerized fake upstream (Compose overlay). The full stack is not
part of this task's environment, so the app runs in-process against the dev
Postgres (``DSHP_TEST_DATABASE_URL``), the upstream is faked with respx (no
network), and rows are seeded directly through the ORM. Like
``test_login_counter.py``, each test builds and drops the schema around itself
so the migration tests still find an empty ``public`` schema.

Database-agnostic helpers (seeding, SSE fakes, ASGI scope, read-backs) live in
``tests/support.py`` and are shared with the unit gateway suite.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import Message

from gateway.auth import KeyContext
from gateway.metering import finalize_guarded
from gateway.model_app import create_model_app
from gateway.services import GatewayServices, build_gateway_services
from gateway.usage import Usage
from platform_api.services.quota import add_tokens
from platform_core.config import PlatformConfig
from platform_core.db import Base, make_engine
from platform_core.models import AuditEvent, Instance, Project
from platform_core.timeutil import period_reset_at, period_start
from tests.support import (
    CHARGED_TOTAL,
    auth_headers,
    base_tables,
    http_scope,
    period_row,
    seed_gateway,
    sse_response,
    usage_rows,
)

pytestmark = pytest.mark.integration

TEST_DATABASE_URL = os.environ.get("DSHP_TEST_DATABASE_URL")
if TEST_DATABASE_URL is None:
    pytest.skip("DSHP_TEST_DATABASE_URL not set", allow_module_level=True)

TEST_MASTER_KEY = base64.b64encode(b"k" * 32).decode()
UPSTREAM_KEY = "sk-upstream-integration"
ANTHROPIC_URL = "https://upstream.test/v1/messages"
OPENAI_URL = "https://upstream.test/v1/chat/completions"


@pytest_asyncio.fixture
async def gw(respx_mock: respx.MockRouter) -> AsyncIterator[SimpleNamespace]:
    url = TEST_DATABASE_URL
    assert url is not None
    # Reuse the migration suite's "refuse a non-empty schema" guard through the
    # shared helper instead of duplicating its query: a schema left behind by a
    # killed run must fail loudly, never be silently reused by ``create_all``.
    # This runs before the engine is created, so a refusal leaks nothing.
    leftovers = await base_tables(url)
    if leftovers:
        raise RuntimeError(
            "DSHP_TEST_DATABASE_URL must point at a dedicated empty database; "
            f"public schema already contains: {', '.join(sorted(leftovers))}"
        )
    # Everything from engine creation onward lives in the ``try``: a setup
    # failure (create_all, seeding, service construction) must still drop any
    # partial schema, or the empty-database guard poisons every later test.
    engine: AsyncEngine | None = None
    services: GatewayServices | None = None
    try:
        engine = make_engine(url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        config = PlatformConfig(
            public_authority="https://dsh.example.com",
            master_key=TEST_MASTER_KEY,
            database_url=url,
            _env_file=None,
        )
        services = build_gateway_services(config, engine)
        seeded = await seed_gateway(
            services.sessionmaker,
            services.box,
            upstream_key=UPSTREAM_KEY,
            username="gw-user",
            project_key="gw-project",
            project_name="Gateway",
            group_name="gw-group",
            openai_base_url="https://upstream.test/v1",
            with_allowlist_probes=True,
        )
        app = create_model_app(services)
        # ASGITransport does not run lifespan, so the fixture closes the
        # upstream client itself; the injected engine stays caller-owned.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gw"
        ) as client:
            yield SimpleNamespace(
                client=client,
                services=services,
                factory=services.sessionmaker,
                box=services.box,
                **vars(seeded),
            )
    finally:
        # A close failure must never skip the schema drop: a leaked schema
        # would fail every later test through the empty-database guard.
        if services is not None:
            with contextlib.suppress(Exception):
                await services.http.aclose()
        try:
            if engine is not None:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.drop_all)
        finally:
            if engine is not None:
                await engine.dispose()


# ---------------------------------------------------------------------------
# Forwarding and exactly-once metering
# ---------------------------------------------------------------------------


async def test_anthropic_stream_is_metered_exactly_once(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    # The message_start event is split mid-line across chunks so the parser
    # must reassemble it; cache counters ride along but stay out of the charge.
    chunks = [
        b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
        b'{"input_tokens":10,',
        b'"cache_read_input_tokens":100,"cache_creation_input_tokens":7}}}\n\n',
        b'event: content_block_delta\ndata: {"type":"content_block_delta",'
        b'"delta":{"text":"hi"}}\n\n',
        b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":5}}\n\n',
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]
    route = respx_mock.post(ANTHROPIC_URL).mock(side_effect=lambda request: sse_response(chunks))
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(
            gw,
            {
                "anthropic-version": "2023-06-01",
                "x-platform-request-id": "client-supplied-rid",
                "x-deepseek-harness-session-id": "integration-session",
            },
        ),
        json={
            "model": "claude-route",
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert response.status_code == 200
    assert response.content == b"".join(chunks)  # byte-exact passthrough
    assert "message_delta" in response.text
    assert response.headers["content-type"] == "text/event-stream"
    # No key material may reach the client.
    assert UPSTREAM_KEY not in response.text and gw.key not in response.text

    # The persisted id is server-generated, never the client's value.
    rid = response.headers["x-platform-request-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", rid)

    sent = route.calls[0].request
    assert str(sent.url) == ANTHROPIC_URL
    assert sent.headers["x-api-key"] == UPSTREAM_KEY  # decrypted, substituted
    assert sent.headers["anthropic-version"] == "2023-06-01"
    assert sent.headers["x-platform-request-id"] == rid
    assert "authorization" not in sent.headers
    assert all(gw.key not in value for value in sent.headers.values())

    rows = await usage_rows(gw.factory)
    assert len(rows) == 1  # persisted exactly once
    row = rows[0]
    assert row.request_id == rid
    assert row.session_id == "integration-session"
    assert row.model_id == "claude-route"
    assert row.model_route_id == gw.anthropic_route.id
    assert row.instance_id == gw.instance.id
    assert row.user_id == gw.user.id
    assert row.project_id == gw.project.id
    assert row.group_id == gw.group.id
    assert (row.input_tokens, row.output_tokens) == (10, 5)
    assert (row.cache_read_tokens, row.cache_write_tokens) == (100, 7)
    assert row.quota_tokens == CHARGED_TOTAL  # cache excluded by default
    assert row.usage_complete is True
    assert row.status == "ok" and row.http_status == 200
    assert row.first_token_ms is not None
    assert row.latency_ms is not None
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == CHARGED_TOTAL  # charged once


async def test_stream_body_is_delivered_before_upstream_finishes(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    """Prove streaming at the ASGI transport, not just in the final bytes.

    ``httpx.ASGITransport`` collapses the body into one part, so the
    byte-exact assertions above would still pass if the relay buffered the
    whole upstream before yielding. Driving the app directly (the same
    receive/send seam the unit disconnect test uses) and gating the second
    upstream chunk on an event shows the first ``http.response.body`` message
    with ``more_body=True`` reaches the client while the upstream is still
    blocked.
    """
    first_chunk = (
        b'event: message_start\ndata: {"type":"message_start",'
        b'"message":{"usage":{"input_tokens":10}}}\n\n'
    )
    second_chunk = (
        b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":5}}\n\n'
    )
    release_second = asyncio.Event()

    class _GatedStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield first_chunk
            await release_second.wait()  # hold the tail until the client saw chunk one
            yield second_chunk

    respx_mock.post(ANTHROPIC_URL).mock(
        side_effect=lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_GatedStream()
        )
    )
    app = create_model_app(gw.services)
    body = json.dumps({"model": "claude-route", "stream": True}).encode()
    request_sent = False
    response_complete = asyncio.Event()
    first_body = asyncio.Event()
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await response_complete.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.body" and message.get("body"):
            first_body.set()
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            response_complete.set()

    task = asyncio.create_task(app(http_scope("/gw/anthropic/v1/messages", gw.key), receive, send))
    try:
        # The guard turns a buffering regression into a fast failure instead of
        # a hung CI job: without streaming, the first body never arrives while
        # the second chunk is gated.
        await asyncio.wait_for(first_body.wait(), 10)
        assert not release_second.is_set()
        bodies = [message for message in sent if message["type"] == "http.response.body"]
        assert bodies and bodies[0].get("more_body") is True
        assert bodies[0]["body"] == first_chunk
        release_second.set()
        await asyncio.wait_for(task, 10)
    finally:
        release_second.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    delivered = b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )
    assert delivered == first_chunk + second_chunk
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1 and rows[0].quota_tokens == CHARGED_TOTAL


async def test_openai_stream_resolves_upstream_id_and_meters(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    chunks = [
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
        b'data: {"usage":{"prompt_tokens":10,"completion_tokens":5}}\n\n',
        b"data: [DONE]\n\n",
    ]
    route = respx_mock.post(OPENAI_URL).mock(side_effect=lambda request: sse_response(chunks))
    # Requested by upstream_model_id, not the route key: resolution must still
    # land on the enabled route, and the seeded base already ends in /v1.
    response = await gw.client.post(
        "/gw/openai/v1/chat/completions",
        headers=auth_headers(gw),
        json={"model": "gpt-upstream", "stream": True, "messages": []},
    )
    assert response.status_code == 200
    assert response.content == b"".join(chunks)
    sent = route.calls[0].request
    assert str(sent.url) == OPENAI_URL  # no doubled /v1
    assert sent.headers["authorization"] == f"Bearer {UPSTREAM_KEY}"
    assert json.loads(sent.content)["stream_options"]["include_usage"] is True

    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].model_id == "gpt-route"
    assert rows[0].quota_tokens == CHARGED_TOTAL and rows[0].usage_complete is True
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == CHARGED_TOTAL


async def test_anthropic_non_stream_passthrough_and_charge(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    upstream_body = {
        "id": "msg_1",
        "content": [{"type": "text", "text": "hello"}],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    respx_mock.post(ANTHROPIC_URL).mock(return_value=httpx.Response(200, json=upstream_body))
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 200
    assert response.json() == upstream_body
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1 and rows[0].quota_tokens == CHARGED_TOTAL
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == CHARGED_TOTAL


async def test_anthropic_non_stream_without_usage_is_recorded_unmetered(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    """Missing usage block: the row is incomplete and the ledger never moves.

    SQLite-only unit proof exists; on Postgres this also shows that no
    ``project_quota_periods`` row is created by an uncharged request.
    """
    upstream_body = {
        "id": "msg_no_usage",
        "content": [{"type": "text", "text": "hello"}],
    }
    respx_mock.post(ANTHROPIC_URL).mock(return_value=httpx.Response(200, json=upstream_body))
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 200
    assert response.json() == upstream_body

    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.usage_complete is False
    assert row.quota_tokens == 0
    assert (row.input_tokens, row.output_tokens) == (0, 0)
    assert row.status == "ok" and row.http_status == 200
    # No charging side effect: the period was not even created and no
    # rejection audit was recorded (incomplete is not a rejection).
    assert await period_row(gw.factory, gw.project) is None
    async with gw.factory() as db:
        audit = await db.scalar(select(AuditEvent).where(AuditEvent.action == "quota.rejected"))
    assert audit is None


async def test_anthropic_stream_without_usage_is_recorded_unmetered(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    """A stream whose message_delta carries no usage also stays uncharged."""
    chunks = [
        b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1"}}\n\n',
        b'event: content_block_delta\ndata: {"type":"content_block_delta",'
        b'"delta":{"text":"hi"}}\n\n',
        b'event: message_delta\ndata: {"type":"message_delta",'
        b'"delta":{"stop_reason":"end_turn"}}\n\n',
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]
    respx_mock.post(ANTHROPIC_URL).mock(side_effect=lambda request: sse_response(chunks))
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers=auth_headers(gw),
        json={"model": "claude-route", "stream": True},
    )
    assert response.status_code == 200
    assert response.content == b"".join(chunks)  # byte-exact passthrough

    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.usage_complete is False
    assert row.quota_tokens == 0
    assert (row.input_tokens, row.output_tokens) == (0, 0)
    assert row.status == "ok" and row.http_status == 200
    assert await period_row(gw.factory, gw.project) is None
    async with gw.factory() as db:
        audit = await db.scalar(select(AuditEvent).where(AuditEvent.action == "quota.rejected"))
    assert audit is None


# ---------------------------------------------------------------------------
# Rejections: allowlist, quota, authentication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    ["unlisted-route", "disabled-route", "disabled-upstream"],
    ids=["unlinked", "disabled-by-key", "disabled-by-upstream-id"],
)
async def test_disallowed_model_is_rejected_without_forwarding(
    gw: SimpleNamespace, respx_mock: respx.MockRouter, model: str
) -> None:
    route = respx_mock.post(ANTHROPIC_URL)
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": model}
    )
    assert response.status_code == 403
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "permission_error"
    assert body["error"]["code"] == "model_not_allowed"
    assert route.calls.call_count == 0
    assert await usage_rows(gw.factory) == []
    assert await period_row(gw.factory, gw.project) is None


async def test_quota_exhaustion_rejects_with_reset_time(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    async with gw.factory() as db:
        project = await db.get(Project, gw.project.id)
        assert project is not None
        await add_tokens(db, project, 1000)
        await db.commit()
    reset_at = period_reset_at(gw.project.quota_timezone, period_start(gw.project.quota_timezone))
    route = respx_mock.post(ANTHROPIC_URL)
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 429
    body = response.json()
    assert body["error"]["type"] == "rate_limit_error"
    assert body["error"]["code"] == "insufficient_quota"
    assert reset_at.isoformat() in body["error"]["message"]
    assert route.calls.call_count == 0

    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].status == "quota_rejected" and rows[0].http_status == 429
    assert rows[0].quota_tokens == 0 and rows[0].usage_complete is False
    async with gw.factory() as db:
        audit = await db.scalar(select(AuditEvent).where(AuditEvent.action == "quota.rejected"))
    assert audit is not None and audit.actor_type == "system"
    assert audit.detail["reason"] == "quota_exhausted"
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == 1000  # rejection never charges


async def test_invalid_virtual_key_is_rejected(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.post(ANTHROPIC_URL)
    response = await gw.client.post(
        "/gw/anthropic/v1/messages",
        headers={"x-api-key": "dshp_abcd1234_wrong-secret", "content-type": "application/json"},
        json={"model": "claude-route"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_error"
    assert route.calls.call_count == 0
    assert await usage_rows(gw.factory) == []


@pytest.mark.parametrize(
    ("blocker", "message"),
    [
        ("stopped-instance", "instance is not serving"),
        ("inactive-project", "project is not active"),
    ],
    ids=["stopped-instance", "inactive-project"],
)
async def test_unservable_identity_is_rejected_without_forwarding(
    gw: SimpleNamespace, respx_mock: respx.MockRouter, blocker: str, message: str
) -> None:
    """A stopped instance or inactive project answers 403 before any upstream
    call and leaves no usage row (exit criterion, previously unit-only)."""
    async with gw.factory() as db:
        if blocker == "stopped-instance":
            instance = await db.get(Instance, gw.instance.id)
            assert instance is not None
            instance.state = "stopped"
        else:
            project = await db.get(Project, gw.project.id)
            assert project is not None
            project.status = "archived"
        await db.commit()
    route = respx_mock.post(ANTHROPIC_URL)
    response = await gw.client.post(
        "/gw/anthropic/v1/messages", headers=auth_headers(gw), json={"model": "claude-route"}
    )
    assert response.status_code == 403
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "permission_error"
    assert body["error"]["code"] == "permission_error"
    assert body["error"]["message"] == message
    assert route.calls.call_count == 0
    assert await usage_rows(gw.factory) == []
    assert await period_row(gw.factory, gw.project) is None


# ---------------------------------------------------------------------------
# Postgres-only guarantees: atomic ledger and the real finalize race
# ---------------------------------------------------------------------------


async def test_concurrent_streams_charge_quota_exactly(
    gw: SimpleNamespace, respx_mock: respx.MockRouter
) -> None:
    chunks = [b'data: {"usage":{"input_tokens":10,"output_tokens":5}}\n\n']
    respx_mock.post(ANTHROPIC_URL).mock(side_effect=lambda request: sse_response(chunks))
    # A TaskGroup cancels the sibling requests if one fails, so the fixture's
    # schema drop never races a still-running request after the first error.
    async with asyncio.TaskGroup() as tg:
        pending = [
            tg.create_task(
                gw.client.post(
                    "/gw/anthropic/v1/messages",
                    headers=auth_headers(gw),
                    json={"model": "claude-route", "stream": True},
                )
            )
            for _ in range(8)
        ]
    responses = [task.result() for task in pending]
    assert all(response.status_code == 200 for response in responses)
    rows = await usage_rows(gw.factory)
    assert len(rows) == 8  # one row per request, none lost or duplicated
    assert len({row.request_id for row in rows}) == 8
    assert all(row.quota_tokens == CHARGED_TOTAL for row in rows)
    period = await period_row(gw.factory, gw.project)
    # A read-modify-write ledger would lose charges here; the atomic UPDATE
    # must account for every request.
    assert period is not None and period.token_used == 8 * CHARGED_TOTAL


async def test_concurrent_finalize_same_request_id_charges_once(
    gw: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """The savepoint/re-read race branch against real Postgres semantics.

    Concurrent finalizers for one ``request_id`` all pass the pre-insert
    SELECT; on Postgres the loser's INSERT blocks until the winner commits and
    then raises a unique violation. The guarded wrapper must absorb it, re-read
    the winner's row, and never charge a second time.
    """
    context = KeyContext(
        instance_id=gw.instance.id,
        user_id=gw.user.id,
        project_id=gw.project.id,
        group_id=gw.group.id,
        project_key=gw.project.key,
        project_name=gw.project.name,
        instance_public_id=str(gw.instance.public_id),
    )
    usage = Usage(input_tokens=10, output_tokens=5, cache_read_tokens=100, cache_write_tokens=7)
    request_id = uuid.uuid4().hex

    async def finalize() -> None:
        await finalize_guarded(
            gw.factory,
            context,
            gw.anthropic_route,
            usage,
            request_id=request_id,
            session_id=None,
            status="ok",
            http_status=200,
            first_token_ms=1.0,
            latency_ms=2.0,
        )

    with caplog.at_level("INFO", logger="gateway.metering"):
        async with asyncio.TaskGroup() as tg:
            for _ in range(4):
                tg.create_task(finalize())
    rows = await usage_rows(gw.factory)
    assert len(rows) == 1
    assert rows[0].request_id == request_id
    assert rows[0].quota_tokens == CHARGED_TOTAL
    period = await period_row(gw.factory, gw.project)
    assert period is not None and period.token_used == CHARGED_TOTAL
    # Positive signal that the duplicate-request_id branch actually ran and
    # reconciled against the winner's row, not merely that nothing warned.
    assert f"metering duplicate request_id reconciled request_id={request_id}" in caplog.text
    # Any other integrity failure would take the warning path instead.
    assert "metering failed" not in caplog.text
    assert "metering insert failed" not in caplog.text
