"""Durable persistence for scheduler turn leases (spec §9.2, §9.4).

A lease reserves one concurrency slot for an agent turn. Its identity is
``(user_id, project_id, session_id)``; the database enforces at most one
active (``queued`` or ``running``) lease per identity through the partial
unique index ``uq_leases_active_session``. Every lookup and the create path
therefore key on exactly that triple, never on ``instance_id``: the index does
not include the instance, so an insert from another caller for the same
identity would pass an instance-scoped pre-check and then fail the unique
insert. ``find_active_for_instance`` remains available for callers that
genuinely need the instance view (for example the instance-facing lease
endpoints).

State machine (spec §9.2 / §9.4)::

    queued ──► running ──► released | expired
      │           │
      │           └──► expired   (heartbeat window elapsed or admin expiry)
      ├──► released             (client disconnect while queued)
      ├──► timed_out            (queue wait exceeded)
      └──► expired              (admin expiry)

Transitions are conditional: a method returns ``None`` when the lease is
missing (except :meth:`LeaseStore.mark_running`, which raises ``LookupError``
for a missing row) or the transition is illegal from the current state.
Terminal states are never overwritten.

Idempotency and concurrency: :meth:`LeaseStore.create_queued` pre-checks the
unique key. If a concurrent caller wins the race, the loser's INSERT raises
``IntegrityError``; the store rolls back only the SAVEPOINT that wraps its own
row, re-reads the winner by the same key, and returns it. Only
``IntegrityError`` takes that path: any other exception is a programming error
and propagates instead of being misread as a duplicate. The SAVEPOINT is
started before the lease is added, so pending work the caller already placed
in the session is neither rolled back nor misdiagnosed as a lease conflict: it
is flushed before the savepoint exists and therefore survives, while the flush
inside the savepoint can only emit this lease's row.

Expiry authority: the in-memory scheduler is the sole owner of concurrency
slots (spec §9.2, §9.5) and expires a running lease when its heartbeat is older
than the grace window *and* no request is in flight. ``last_heartbeat_at`` and
``expires_at`` are persisted observations for restart recovery and admin
visibility, not the expiry authority, so :meth:`LeaseStore.heartbeat` refreshes
them even when the stored ``expires_at`` has already passed (the scheduler
still considers the lease running until the scheduler expires it).

Logging records identifiers, schema identifiers, and the violated constraint
name only, never request values, keys, or tokens. ``session_id`` is an
identifier rather than a request value (the gateway validates it); it is
logged verbatim only when it is short and printable, otherwise as a digest and
length so a value containing control characters cannot forge log lines.

``release`` deliberately takes no ``reason`` argument. Spec §9.4 requires the
release to be idempotent but never requires a reason to be persisted, the
``leases`` table has no such column, and nothing consumes one; adding a column
or audit row would be speculative state. Admin expiry is audited by the
endpoint layer (spec §9.5), not by this store.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from platform_core.models import Instance, Lease
from platform_core.timeutil import utcnow

logger = logging.getLogger("gateway.leases")

#: States that hold a concurrency slot and are covered by the partial unique
#: index ``uq_leases_active_session``.
ACTIVE_STATES: tuple[str, ...] = ("queued", "running")

#: How far ahead a lease expires without a refresh. A heartbeat and every
#: admitted/observed model call push it forward again.
LEASE_TTL = timedelta(minutes=30)

#: Identifiers that may be logged verbatim: short and free of control
#: characters or whitespace.
_LOG_SAFE_SESSION = re.compile(r"[A-Za-z0-9._:@/+-]{1,128}")


def _route_uuid(value: str) -> uuid.UUID | None:
    """Parse a route id, returning ``None`` for a non-UUID route key.

    ``route_id`` arrives from the model request and may be a route key like
    ``"claude-route"`` rather than the route's UUID; only a real UUID can be
    stored in ``model_route_id``.
    """
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _log_session(session_id: str) -> str:
    """Render ``session_id`` safely for a log line.

    The value is an identifier validated by the gateway, so it is logged
    verbatim while it is bounded and printable. Anything else is replaced by a
    digest and length: control characters can then never forge a log record,
    and a long or unusual identifier does not blow up the line.
    """
    if _LOG_SAFE_SESSION.fullmatch(session_id):
        return session_id
    digest = hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()[:16]
    return f"sha256:{digest}:len={len(session_id)}"


def _constraint_name(orig: BaseException | None) -> str:
    """Extract the violated constraint's name for redacted diagnostics.

    Only schema identifiers are surfaced (asyncpg's ``constraint_name`` or the
    SQLite/Postgres message's constraint token), never bound values.
    """
    name = getattr(orig, "constraint_name", None)
    if isinstance(name, str) and name:
        return name
    text = str(orig) if orig is not None else ""
    match = re.search(r'constraint failed: ([\w.]+)|constraint "([^"]+)"', text)
    if match is not None:
        return match.group(1) or match.group(2)
    return "unknown"


class LeaseStore:
    """Session-scoped read/write access to durable lease rows.

    Transaction ownership: the store never commits or rolls back the caller's
    session. It flushes its own changes so later reads in the same transaction
    observe them; the only transaction boundary it touches is the SAVEPOINT
    around its own INSERT in :meth:`create_queued`.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_active(
        self, user_id: uuid.UUID, project_id: uuid.UUID, session_id: str
    ) -> Lease | None:
        """Return the active lease for the database's unique identity key.

        The key is ``(user_id, project_id, session_id)`` — exactly the columns
        of ``uq_leases_active_session`` — so this returns the same row the
        database would collide on.
        """
        return await self._session.scalar(
            select(Lease).where(
                Lease.user_id == user_id,
                Lease.project_id == project_id,
                Lease.session_id == session_id,
                Lease.state.in_(ACTIVE_STATES),
            )
        )

    async def find_active_for_instance(
        self, instance_id: uuid.UUID, session_id: str | None = None
    ) -> Lease | None:
        """Return an active lease for an instance.

        With ``session_id`` this is the active lease for
        ``(instance_id, session_id)``. Without it this returns the *newest*
        active lease for the instance (``enqueued_at`` descending), which is
        what the instance-facing status endpoint needs when a session is not
        named.

        The instance is not part of the unique key, so this is a convenience
        view for the instance-facing endpoints; idempotent creation must use
        :meth:`find_active`.
        """
        statement = select(Lease).where(
            Lease.instance_id == instance_id,
            Lease.state.in_(ACTIVE_STATES),
        )
        if session_id is not None:
            statement = statement.where(Lease.session_id == session_id)
            statement = statement.order_by(Lease.enqueued_at.asc(), Lease.id.asc())
        else:
            statement = statement.order_by(Lease.enqueued_at.desc(), Lease.id.desc())
        return await self._session.scalar(statement.limit(1))

    async def create_queued(
        self,
        instance: Instance,
        session_id: str,
        route_id: str,
        request_id: str,
    ) -> Lease:
        """Create a queued lease, or return the session's active one.

        Idempotent on ``(user_id, project_id, session_id)``. The caller owns
        the commit.

        Contract for callers (in particular admission): the returned lease is
        the caller's active lease for this identity and may already have been
        created by someone else, so the caller **must** branch on its
        ``state`` before enqueuing. A ``running`` lease means another request
        already owns the slot: attach to it (touch it) and do not enqueue. A
        ``queued`` lease — newly created or pre-existing — still has to be
        awaited for admission.

        Only this row is inserted inside a SAVEPOINT. Pending work the caller
        already put in the session is not discarded and cannot be mistaken for
        a lease conflict.
        """
        # Capture the identity before any flush can expire ``instance``.
        user_id = instance.user_id
        project_id = instance.project_id
        group_id = instance.group_id
        instance_id = instance.id

        existing = await self.find_active(user_id, project_id, session_id)
        if existing is not None:
            return existing

        now = utcnow()
        lease = Lease(
            user_id=user_id,
            project_id=project_id,
            group_id=group_id,
            session_id=session_id,
            instance_id=instance_id,
            state="queued",
            request_id=request_id,
            model_route_id=_route_uuid(route_id),
            enqueued_at=now,
            expires_at=now + LEASE_TTL,
        )

        # Start the SAVEPOINT *before* adding this row: begin_nested() flushes
        # the caller's pre-existing pending work before the savepoint exists.
        # Such a flush belongs to the caller, so its IntegrityError must
        # propagate as the caller's error and must never enter the lease
        # reconciliation path below.
        nested = self._session.begin_nested()
        await nested.start()
        try:
            self._session.add(lease)
            # The pre-savepoint flush above drained everything else pending,
            # so this flush can only emit this lease's INSERT. No unrelated
            # pending write can fail here and be misread as a lease conflict.
            await self._session.flush()
        except IntegrityError as exc:
            # Usually a concurrent create for the same identity won the unique
            # index race. Roll back to the savepoint so the caller's session
            # stays usable and only this row is discarded, then re-read the
            # winner. A different violation that leaves no active lease is
            # re-raised instead of being mislabeled as idempotent success.
            await nested.rollback()
            existing = await self.find_active(user_id, project_id, session_id)
            if existing is None:
                logger.warning(
                    "lease insert failed user_id=%s project_id=%s session_id=%s "
                    "db_error=%s constraint=%s",
                    user_id,
                    project_id,
                    _log_session(session_id),
                    type(exc.orig).__name__,
                    _constraint_name(exc.orig),
                )
                raise
            logger.info(
                "lease insert reconciled user_id=%s project_id=%s session_id=%s "
                "lease_id=%s constraint=%s",
                user_id,
                project_id,
                _log_session(session_id),
                existing.id,
                _constraint_name(exc.orig),
            )
            return existing
        else:
            await nested.commit()
            return lease

    async def _transition(
        self,
        lease_id: uuid.UUID,
        allowed: tuple[str, ...],
        mutate: Callable[[Lease, datetime], None],
        *,
        missing_is_error: bool = False,
    ) -> Lease | None:
        """Apply a guarded state transition to one lease.

        The single place that loads, checks, mutates, and flushes a transition;
        it is also the seam for a future conditional ``UPDATE ... WHERE state
        IN (...)``. Returns ``None`` when the lease is missing (unless
        ``missing_is_error``) or its current state is not in ``allowed``.
        """
        lease = await self._session.get(Lease, lease_id)
        if lease is None:
            if missing_is_error:
                raise LookupError("lease not found")
            return None
        if lease.state not in allowed:
            return None
        mutate(lease, utcnow())
        # The sessionmaker disables autoflush; flush so the transition is
        # visible to the next read in this transaction.
        await self._session.flush()
        return lease

    async def mark_running(self, lease_id: uuid.UUID) -> Lease | None:
        """Admit a queued lease (``queued -> running``).

        Raises ``LookupError`` if the row is missing and returns ``None`` if
        the lease is not queued; a running or terminal lease is never
        resurrected.
        """

        def mutate(lease: Lease, now: datetime) -> None:
            lease.state = "running"
            lease.started_at = now
            lease.last_heartbeat_at = now
            lease.expires_at = now + LEASE_TTL

        return await self._transition(lease_id, ("queued",), mutate, missing_is_error=True)

    async def heartbeat(self, lease_id: uuid.UUID) -> Lease | None:
        """Refresh a running lease's heartbeat and expiry.

        Returns ``None`` for a missing or non-running lease; a heartbeat never
        creates or revives a lease (spec §9.2). Expiry is decided by the
        in-memory scheduler (§9.2: stale heartbeat *and* no in-flight request),
        so the stored timestamps are observations: a running row whose stored
        ``expires_at`` has passed is still refreshed rather than refused.
        """

        def mutate(lease: Lease, now: datetime) -> None:
            lease.last_heartbeat_at = now
            lease.expires_at = now + LEASE_TTL

        return await self._transition(lease_id, ("running",), mutate)

    async def release(self, lease_id: uuid.UUID) -> Lease | None:
        """Release an active lease (``queued|running -> released``).

        Idempotent: returns ``None`` for a missing or already-terminal lease
        (spec §9.4).
        """

        def mutate(lease: Lease, now: datetime) -> None:
            lease.state = "released"
            lease.ended_at = now

        return await self._transition(lease_id, ACTIVE_STATES, mutate)

    async def mark_timed_out(self, lease_id: uuid.UUID) -> Lease | None:
        """Mark a queued lease timed out (``queued -> timed_out``).

        Only a still-queued lease can time out; a running lease is ended by
        release/expiry, and terminal states are never overwritten.
        """

        def mutate(lease: Lease, now: datetime) -> None:
            lease.state = "timed_out"
            lease.ended_at = now

        return await self._transition(lease_id, ("queued",), mutate)

    async def mark_expired(self, lease_id: uuid.UUID) -> Lease | None:
        """Expire an active lease (``queued|running -> expired``).

        Covers both the heartbeat-window expiry of a running lease and an
        admin expiry, which may target a queued lease. Terminal states are
        never overwritten.
        """

        def mutate(lease: Lease, now: datetime) -> None:
            lease.state = "expired"
            lease.ended_at = now

        return await self._transition(lease_id, ACTIVE_STATES, mutate)

    async def recover_running(self, *, limit: int | None = None) -> list[Lease]:
        """Return running leases in a deterministic recovery order.

        Ordering is ``(enqueued_at, id)`` so a restart replays leases in a
        stable order. Queued requests are intentionally absent: they are lost
        on gateway restart and clients retry (spec §9.3). The result is
        unbounded by default. ``limit`` bounds one call only; it is not a
        cursor, so the caller must re-query as rows are finalized (for example,
        leases that expire and leave ``running``).
        """
        if limit is not None and limit <= 0:
            raise ValueError("limit must be positive")
        statement = (
            select(Lease)
            .where(Lease.state == "running")
            .order_by(Lease.enqueued_at.asc(), Lease.id.asc())
        )
        if limit is not None:
            statement = statement.limit(limit)
        result = await self._session.execute(statement)
        return list(result.scalars().all())
