"""Shared, database-agnostic helpers for the gateway test suites.

``tests/unit/test_upstream.py`` (SQLite) and
``tests/integration/test_gateway.py`` (Postgres) exercise the same gateway
request path, so the row seeding, the fake-upstream SSE builders, the ASGI
scope, and the small read-back helpers live here instead of being duplicated.
Only helpers with no database-specific behaviour belong here: each module
keeps its own engine and schema lifecycle fixture (in-memory SQLite vs the
real Postgres test database).

Importing from ``tests.support`` (rather than from a sibling test module)
keeps the modules importable under both pytest import modes and lets mypy
resolve them without ``import-not-found`` errors.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from types import SimpleNamespace
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from platform_core.crypto import SecretBox, generate_token, sha256_hex
from platform_core.models import (
    Group,
    Instance,
    ModelRoute,
    Project,
    ProjectModel,
    ProjectQuotaPeriod,
    UsageRecord,
    User,
    VirtualKey,
)
from platform_core.timeutil import period_start

#: Tokens charged for one request reporting 10 input + 5 output. Cache tokens
#: are deliberately excluded from the default charge, so the total stays
#: ``10 + 5`` and assertions read as ``CHARGED_TOTAL`` rather than a bare 15.
CHARGED_TOTAL = 15

USAGE_INPUT_TOKENS = 10
USAGE_OUTPUT_TOKENS = 5


async def base_tables(database_url: str) -> set[str]:
    """Return the table names currently present in PostgreSQL's ``public`` schema.

    Used as the empty-database tripwire before a test creates any schema: a
    leftover table from a killed run must fail loudly instead of being reused
    by ``create_all``. The engine is always disposed.
    """
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "select table_name from information_schema.tables "
                    "where table_schema = 'public' and table_type = 'BASE TABLE'"
                )
            )
            rows: Sequence[Any] = result.scalars().all()
            return {str(table_name) for table_name in rows}
    finally:
        await engine.dispose()


async def seed_gateway(
    factory: async_sessionmaker[AsyncSession],
    box: SecretBox,
    *,
    upstream_key: str,
    username: str = "u",
    project_key: str = "p",
    project_name: str = "P",
    group_name: str = "g",
    token_quota_monthly: int | None = 1000,
    openai_base_url: str = "https://upstream.test",
    with_allowlist_probes: bool = False,
) -> SimpleNamespace:
    """Create one user/project/group/instance/virtual-key with route models.

    ``openai_base_url`` is parameterised because the request builder must add
    exactly one ``/v1``: one suite seeds a base without it and the other one
    with it already present. ``with_allowlist_probes`` additionally creates a
    route that is active but not linked to the project and a route that is
    linked but explicitly disabled, so both allowlist rejection forms can be
    exercised.

    The returned namespace carries the seeded ORM objects (detached after the
    commit) plus ``key``, the plaintext virtual key the client presents.
    """
    async with factory() as db:
        user = User(username=username, password_hash="x")
        project = Project(
            key=project_key, name=project_name, token_quota_monthly=token_quota_monthly
        )
        group = Group(name=group_name)
        anthropic_route = ModelRoute(
            key="claude-route",
            display_name="Claude",
            protocol="anthropic-messages",
            # No trailing /v1: the builder must add exactly one.
            upstream_base_url="https://upstream.test",
            upstream_api_key_encrypted=box.encrypt(upstream_key),
            upstream_model_id="claude-upstream",
            context_window=128000,
            max_output_tokens=8192,
        )
        openai_route = ModelRoute(
            key="gpt-route",
            display_name="GPT",
            protocol="openai-chat",
            upstream_base_url=openai_base_url,
            upstream_api_key_encrypted=box.encrypt(upstream_key),
            upstream_model_id="gpt-upstream",
            context_window=128000,
            max_output_tokens=8192,
        )
        routes = [anthropic_route, openai_route]
        unlisted_route: ModelRoute | None = None
        disabled_route: ModelRoute | None = None
        if with_allowlist_probes:
            # Active but not linked to the project: the allowlist must reject it.
            unlisted_route = ModelRoute(
                key="unlisted-route",
                display_name="Unlisted",
                protocol="anthropic-messages",
                upstream_base_url="https://upstream.test",
                upstream_api_key_encrypted=box.encrypt(upstream_key),
                upstream_model_id="unlisted-upstream",
                context_window=128000,
                max_output_tokens=8192,
            )
            # Linked but explicitly disabled: the enabled flag must be enforced,
            # not just the existence of a project_models row.
            disabled_route = ModelRoute(
                key="disabled-route",
                display_name="Disabled",
                protocol="anthropic-messages",
                upstream_base_url="https://upstream.test",
                upstream_api_key_encrypted=box.encrypt(upstream_key),
                upstream_model_id="disabled-upstream",
                context_window=128000,
                max_output_tokens=8192,
            )
            routes.extend([unlisted_route, disabled_route])

        db.add_all([user, project, group, *routes])
        await db.flush()
        instance = Instance(
            public_id=uuid.uuid4(),
            user_id=user.id,
            project_id=project.id,
            group_id=group.id,
            state="running",
        )
        db.add(instance)
        await db.flush()
        key = f"dshp_abcd1234_{generate_token(32)}"
        db.add(
            VirtualKey(
                instance_id=instance.id,
                key_prefix="dshp_abcd1234_",
                key_hash=sha256_hex(key),
                status="active",
            )
        )
        project_models = [
            ProjectModel(project_id=project.id, model_route_id=anthropic_route.id),
            ProjectModel(project_id=project.id, model_route_id=openai_route.id),
        ]
        if disabled_route is not None:
            project_models.append(
                ProjectModel(project_id=project.id, model_route_id=disabled_route.id, enabled=False)
            )
        db.add_all(project_models)
        await db.commit()
        return SimpleNamespace(
            user=user,
            project=project,
            group=group,
            instance=instance,
            anthropic_route=anthropic_route,
            openai_route=openai_route,
            unlisted_route=unlisted_route,
            disabled_route=disabled_route,
            key=key,
        )


class ChunkStream(httpx.AsyncByteStream):
    """Upstream SSE body delivered in caller-controlled chunks."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def sse_response(chunks: list[bytes], status: int = 200) -> httpx.Response:
    """Build a fake streaming upstream response from explicit chunks."""
    return httpx.Response(
        status, headers={"content-type": "text/event-stream"}, stream=ChunkStream(chunks)
    )


def http_scope(
    path: str, key: str, *, content_type: bytes = b"application/json", spec: str | None = None
) -> dict[str, Any]:
    """Minimal ASGI scope for driving the app directly (bypassing httpx's
    ``ASGITransport``, which collapses the response into a single body part)."""
    asgi: dict[str, str] = {"version": "3.0"}
    if spec is not None:
        asgi["spec_version"] = spec
    return {
        "type": "http",
        "asgi": asgi,
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"x-api-key", key.encode()), (b"content-type", content_type)],
        "scheme": "http",
        "server": ("gw", 80),
        "client": ("127.0.0.1", 123),
        "root_path": "",
    }


def auth_headers(gw: SimpleNamespace, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Client headers presenting the seeded virtual key."""
    headers = {"x-api-key": gw.key, "content-type": "application/json"}
    if extra:
        headers.update(extra)
    return headers


async def usage_rows(factory: async_sessionmaker[AsyncSession]) -> list[UsageRecord]:
    """All persisted usage rows, in insertion order."""
    async with factory() as db:
        return list((await db.execute(select(UsageRecord))).scalars().all())


async def period_row(
    factory: async_sessionmaker[AsyncSession], project: Project
) -> ProjectQuotaPeriod | None:
    """The current quota period row for ``project``, if one was created."""
    async with factory() as db:
        return await db.get(ProjectQuotaPeriod, (project.id, period_start(project.quota_timezone)))
