"""Persist per-request usage and charge the project quota ledger.

``finalize_usage`` writes one ``usage_records`` row and, only for a completed
request with ``status="ok"``, advances the project's current
``ProjectQuotaPeriod`` through the existing atomic ledger helper. The row
insert and the quota charge share the caller's transaction.

Trust boundary: ``request_id`` is server-generated. The gateway edge must
discard or overwrite any client-supplied ``x-platform-request-id`` before
calling this module, and must length-validate it (the column is
``String(64)``); a client value must never reach the globally unique column.
``session_id`` is client metadata only (``String(128)``) and never affects
attribution, which comes from the authenticated key context.

Idempotency: ``usage_records.request_id`` is globally unique. Finalizing the
same ``request_id`` again returns the existing row without writing or
charging a second time, so a retry after a partial failure cannot
double-charge the quota. :func:`finalize_guarded` is the request-path
wrapper: it owns the session, the cache-token setting, the savepoint that
absorbs a concurrent-finalize race, and the broad failure handling that
keeps metering from ever breaking the client response (spec 8.7).

Incomplete usage (no token counters observed) and non-ok statuses are
recorded with ``usage_complete`` reflecting the counters, but are never
charged; reconciliation excludes incomplete rows. Cache read/creation tokens
are always recorded separately and join ``quota_tokens`` only when the
caller passes ``include_cache_tokens=True`` (from the
``quota.include_cache_tokens`` setting). No key material or request/response
content is logged or persisted here.
"""

from __future__ import annotations

import logging
import re
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from gateway.auth import KeyContext
from gateway.usage import Usage
from platform_api.services.audit import record as audit_record
from platform_api.services.quota import add_tokens_atomic, ensure_period
from platform_core.models import ModelRoute, Project, UsageRecord
from platform_core.settings import SettingsService

logger = logging.getLogger("gateway.metering")

#: Rejection statuses map to explicit audit actions; any other status is a
#: programming error and must fail loudly rather than be mislabeled.
_REJECTION_AUDIT_ACTIONS = {
    "quota_rejected": "quota.rejected",
    "queue_timeout": "queue.timeout",
}


async def finalize_usage(
    db: AsyncSession,
    *,
    request_id: str,
    instance_id: uuid.UUID,
    user_id: uuid.UUID,
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    session_id: str | None,
    model_route: ModelRoute,
    usage: Usage,
    http_status: int,
    status: str,
    include_cache_tokens: bool,
    first_token_ms: float | None,
    latency_ms: float | None,
) -> UsageRecord:
    """Record one request's usage and charge quota exactly once.

    ``request_id`` must be produced server-side by the gateway edge, never
    taken from client input. A repeated call with the same ``request_id``
    returns the already-persisted row without charging again.
    """
    existing = await db.scalar(select(UsageRecord).where(UsageRecord.request_id == request_id))
    if existing is not None:
        return existing

    quota_tokens = usage.total
    if include_cache_tokens:
        quota_tokens += usage.cache_read_tokens + usage.cache_write_tokens
    complete = usage.input_tokens > 0 or usage.output_tokens > 0
    row = UsageRecord(
        request_id=request_id,
        instance_id=instance_id,
        user_id=user_id,
        project_id=project_id,
        group_id=group_id,
        session_id=session_id,
        model_route_id=model_route.id,
        model_id=model_route.key,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        quota_tokens=quota_tokens,
        usage_complete=complete,
        http_status=http_status,
        status=status,
        first_token_ms=first_token_ms,
        latency_ms=latency_ms,
    )
    db.add(row)
    await db.flush()

    if status == "ok" and complete:
        project = await db.get(Project, project_id)
        if project is not None:
            period = await ensure_period(db, project)
            await add_tokens_atomic(db, project_id, period.period_start, quota_tokens)
    return row


async def record_rejection(
    db: AsyncSession,
    *,
    request_id: str,
    instance_id: uuid.UUID,
    user_id: uuid.UUID,
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    session_id: str | None,
    model_route: ModelRoute,
    status: str,
    http_status: int,
    reason: str,
) -> UsageRecord:
    """Record a rejected request (zero usage, never charged) and audit it.

    ``request_id`` carries the same server-generated trust boundary as
    :func:`finalize_usage`. Only ``quota_rejected`` and ``queue_timeout``
    are rejection statuses; anything else raises ``ValueError`` before any
    row is written.
    """
    action = _REJECTION_AUDIT_ACTIONS.get(status)
    if action is None:
        raise ValueError(f"unsupported rejection status: {status}")
    row = await finalize_usage(
        db,
        request_id=request_id,
        instance_id=instance_id,
        user_id=user_id,
        project_id=project_id,
        group_id=group_id,
        session_id=session_id,
        model_route=model_route,
        usage=Usage(),
        http_status=http_status,
        status=status,
        include_cache_tokens=False,
        first_token_ms=None,
        latency_ms=None,
    )
    await audit_record(
        db,
        action=action,
        actor_type="system",
        target_type="project",
        target_id=str(project_id),
        detail={
            "request_id": request_id,
            "user_id": str(user_id),
            "model": model_route.key,
            "reason": reason,
        },
    )
    return row


def _constraint_name(orig: BaseException | None) -> str:
    """Extract the violated constraint's name for redacted diagnostics.

    Only schema identifiers are surfaced (asyncpg's ``constraint_name`` or
    the SQLite/Postgres message's constraint token), never bound values.
    """
    name = getattr(orig, "constraint_name", None)
    if isinstance(name, str) and name:
        return name
    text = str(orig) if orig is not None else ""
    match = re.search(r'constraint failed: ([\w.]+)|constraint "([^"]+)"', text)
    if match is not None:
        return match.group(1) or match.group(2)
    return "unknown"


async def finalize_guarded(
    sessionmaker: async_sessionmaker[AsyncSession],
    context: KeyContext,
    route: ModelRoute,
    usage: Usage,
    *,
    request_id: str,
    session_id: str | None,
    status: str,
    http_status: int,
    first_token_ms: float | None,
    latency_ms: float | None,
) -> None:
    """Request-path wrapper: persist usage without ever breaking the response.

    Owns its own session and the ``quota.include_cache_tokens`` setting, runs
    the insert inside a savepoint, and absorbs the concurrent-finalize race
    (re-read the winner's row in a fresh snapshot) as well as any storage
    failure, logging redacted. Spec 8.7: the client response is unaffected.
    """
    try:
        async with sessionmaker() as db:
            include_cache = bool(await SettingsService(db).get("quota.include_cache_tokens", False))
            try:
                # Savepoint so a lost insert race rolls back only this
                # attempt, keeping the outer transaction usable.
                async with db.begin_nested():
                    await finalize_usage(
                        db,
                        request_id=request_id,
                        instance_id=context.instance_id,
                        user_id=context.user_id,
                        project_id=context.project_id,
                        group_id=context.group_id,
                        session_id=session_id,
                        model_route=route,
                        usage=usage,
                        http_status=http_status,
                        status=status,
                        include_cache_tokens=include_cache,
                        first_token_ms=first_token_ms,
                        latency_ms=latency_ms,
                    )
                await db.commit()
            except IntegrityError as exc:
                # Usually a concurrent finalizer won the unique request_id
                # race (on Postgres the loser's INSERT blocks until the
                # winner commits, then raises). End the outer transaction so
                # the re-read takes a fresh snapshot. If no row exists, this
                # was a different violation (e.g. an FK to a route or
                # instance deleted mid-stream): log the constraint so the two
                # cases are distinguishable instead of mislabeling.
                await db.rollback()
                existing = await db.scalar(
                    select(UsageRecord).where(UsageRecord.request_id == request_id)
                )
                await db.rollback()
                if existing is None:
                    logger.warning(
                        "metering insert failed request_id=%s db_error=%s constraint=%s",
                        request_id,
                        type(exc.orig).__name__,
                        _constraint_name(exc.orig),
                    )
                else:
                    # Positive evidence that the duplicate-request_id race was
                    # reconciled rather than silently misclassified.
                    logger.info(
                        "metering duplicate request_id reconciled request_id=%s",
                        request_id,
                    )
    except Exception as exc:
        logger.warning(
            "metering failed; response unaffected request_id=%s error=%s",
            request_id,
            type(exc).__name__,
        )
