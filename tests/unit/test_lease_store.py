"""Lease store: idempotent creation and guarded lifecycle transitions.

The store is the durable half of the scheduler (spec §9.2/§9.4). It must
create at most one active lease per ``(user, project, session)`` even under a
race, and must never move a lease through an illegal state transition or
resurrect a terminal one.

These tests use the repository's in-memory SQLite fixture. SQLite enforces the
partial unique index, but it cannot produce a real concurrent INSERT race on a
single pinned connection; the Postgres concurrency proof lives in
``tests/integration/test_lease_store_concurrency.py``.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.leases import LEASE_TTL, LeaseStore
from platform_core.models import Group, Instance, Lease, ModelRoute, Project, User
from platform_core.timeutil import utcnow


async def _instance(session: AsyncSession, *, suffix: str = "") -> Instance:
    user = User(username=f"u{suffix}", password_hash="x")
    project = Project(key=f"p{suffix}", name="P")
    group = Group(name=f"g{suffix}")
    session.add_all([user, project, group])
    await session.flush()
    instance = Instance(
        public_id=uuid.uuid4(),
        user_id=user.id,
        project_id=project.id,
        group_id=group.id,
        state="running",
    )
    session.add(instance)
    await session.commit()
    return instance


async def _lease_rows(session: AsyncSession) -> list[Lease]:
    return list((await session.execute(select(Lease))).scalars().all())


async def _foreign_lease(session: AsyncSession, instance: Instance, session_id: str) -> Lease:
    """Commit an active lease owned by another writer for the same identity."""
    foreign = Lease(
        user_id=instance.user_id,
        project_id=instance.project_id,
        group_id=instance.group_id,
        session_id=session_id,
        instance_id=instance.id,
        state="queued",
        request_id="foreign",
        enqueued_at=utcnow(),
        expires_at=utcnow() + LEASE_TTL,
    )
    session.add(foreign)
    await session.commit()
    return foreign


def _lose_the_precheck(store: LeaseStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the first ``find_active`` miss, as a concurrent racer would.

    SQLite is pinned to one connection, so it cannot produce a real concurrent
    INSERT race; skipping the pre-check once deterministically drives the
    INSERT into the unique index and exercises the reconciliation path.
    """
    original = store.find_active
    calls = 0

    async def flaky(user_id: uuid.UUID, project_id: uuid.UUID, session_id: str) -> Lease | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return await original(user_id, project_id, session_id)

    monkeypatch.setattr(store, "find_active", flaky)


@pytest.mark.asyncio
async def test_create_is_idempotent_per_session(async_session: AsyncSession):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    first = await store.create_queued(instance, "s1", "r1", "req-1")
    second = await store.create_queued(instance, "s1", "r1", "req-2")
    assert first.id == second.id
    assert second.request_id == "req-1"  # the winner's row, not a rewrite
    rows = await _lease_rows(async_session)
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_create_sets_identity_and_expiry(async_session: AsyncSession):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    lease = await store.create_queued(instance, "s", "not-a-uuid", "req-fields")
    assert lease.state == "queued"
    assert lease.user_id == instance.user_id
    assert lease.project_id == instance.project_id
    assert lease.group_id == instance.group_id
    assert lease.instance_id == instance.id
    assert lease.session_id == "s"
    assert lease.request_id == "req-fields"
    assert lease.model_route_id is None  # route keys are not UUIDs
    assert lease.enqueued_at is not None
    assert lease.expires_at is not None
    assert lease.expires_at - lease.enqueued_at == LEASE_TTL


@pytest.mark.asyncio
async def test_mark_running_and_release(async_session: AsyncSession):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    lease = await store.create_queued(instance, "s2", "r1", "req-3")
    await store.mark_running(lease.id)
    assert lease.state == "running"
    assert lease.started_at is not None
    assert lease.last_heartbeat_at is not None
    await store.release(lease.id)
    assert lease.state == "released"
    assert lease.ended_at is not None
    assert await store.find_active(instance.user_id, instance.project_id, "s2") is None
    assert await store.find_active_for_instance(instance.id, "s2") is None


@pytest.mark.asyncio
async def test_mark_running_requires_an_existing_queued_lease(
    async_session: AsyncSession,
):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    with pytest.raises(LookupError):
        await store.mark_running(uuid.uuid4())

    lease = await store.create_queued(instance, "s", "r", "req")
    await store.release(lease.id)
    # A terminal lease is never resurrected.
    assert await store.mark_running(lease.id) is None
    assert lease.state == "released"


@pytest.mark.asyncio
async def test_release_is_idempotent_and_never_overwrites_terminal_state(
    async_session: AsyncSession,
):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    lease = await store.create_queued(instance, "s", "r", "req")
    assert await store.release(lease.id) is not None
    ended_at = lease.ended_at
    assert await store.release(lease.id) is None
    assert lease.state == "released"
    assert lease.ended_at == ended_at


@pytest.mark.asyncio
async def test_mark_timed_out_only_from_queued(async_session: AsyncSession):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)

    running = await store.create_queued(instance, "s-running", "r", "req-1")
    await store.mark_running(running.id)
    assert await store.mark_timed_out(running.id) is None
    assert running.state == "running"

    queued = await store.create_queued(instance, "s-queued", "r", "req-2")
    assert await store.mark_timed_out(queued.id) is not None
    assert queued.state == "timed_out"
    assert queued.ended_at is not None
    assert await store.mark_timed_out(queued.id) is None


@pytest.mark.asyncio
async def test_mark_expired_only_from_active_states(async_session: AsyncSession):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)

    # Admin expiry can target a queued lease.
    queued = await store.create_queued(instance, "s-queued", "r", "req-1")
    assert await store.mark_expired(queued.id) is not None
    assert queued.state == "expired"

    running = await store.create_queued(instance, "s-running", "r", "req-2")
    await store.mark_running(running.id)
    assert await store.mark_expired(running.id) is not None
    assert running.state == "expired"

    released = await store.create_queued(instance, "s-released", "r", "req-3")
    await store.release(released.id)
    assert await store.mark_expired(released.id) is None
    assert released.state == "released"

    assert await store.mark_expired(uuid.uuid4()) is None


@pytest.mark.asyncio
async def test_heartbeat_requires_running(async_session: AsyncSession):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)

    lease = await store.create_queued(instance, "s", "r", "req")
    assert await store.heartbeat(lease.id) is None  # queued: advisory only

    await store.mark_running(lease.id)
    stale = utcnow() - timedelta(seconds=5)
    lease.last_heartbeat_at = stale
    lease.expires_at = stale + LEASE_TTL
    refreshed = await store.heartbeat(lease.id)
    assert refreshed is lease
    assert lease.last_heartbeat_at is not None
    assert lease.last_heartbeat_at > stale
    assert lease.expires_at is not None
    assert lease.expires_at > stale + LEASE_TTL

    await store.release(lease.id)
    assert await store.heartbeat(lease.id) is None


@pytest.mark.asyncio
async def test_find_active_keys_on_the_unique_constraint_not_the_instance(
    async_session: AsyncSession,
):
    """A row for the same (user, project, session) from another instance wins.

    The partial unique index does not include ``instance_id``, so an
    instance-scoped lookup would miss this row, attempt an insert, and then
    raise instead of returning the existing lease. This stands in for the case
    the index actually protects: a different writer (another instance, or an
    administrative row) owns the active lease.
    """
    instance = await _instance(async_session)
    other = await _instance(async_session, suffix="2")
    foreign = Lease(
        user_id=instance.user_id,
        project_id=instance.project_id,
        group_id=instance.group_id,
        session_id="shared",
        instance_id=other.id,
        state="queued",
        request_id="foreign",
        enqueued_at=utcnow(),
        expires_at=utcnow() + LEASE_TTL,
    )
    async_session.add(foreign)
    await async_session.commit()

    store = LeaseStore(async_session)
    assert await store.find_active_for_instance(instance.id, "shared") is None
    found = await store.find_active(instance.user_id, instance.project_id, "shared")
    assert found is not None and found.id == foreign.id

    created = await store.create_queued(instance, "shared", "r", "req")
    assert created.id == foreign.id
    assert len(await _lease_rows(async_session)) == 1


@pytest.mark.asyncio
async def test_unexpected_integrity_error_is_reraised_not_absorbed(
    async_session: AsyncSession,
):
    """A violated FK is not the idempotency race: re-read finds nothing, so it
    must surface instead of being treated as a duplicate."""
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    missing_route = str(uuid.uuid4())
    with pytest.raises(IntegrityError):
        await store.create_queued(instance, "s", missing_route, "req")
    assert await _lease_rows(async_session) == []


@pytest.mark.asyncio
async def test_non_integrity_flush_error_propagates(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """Programming errors must not be swallowed into the idempotency path."""
    instance = await _instance(async_session)
    store = LeaseStore(async_session)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise ValueError("programming error")

    monkeypatch.setattr(async_session, "flush", boom)
    with pytest.raises(ValueError, match="programming error"):
        await store.create_queued(instance, "s", "r", "req")


@pytest.mark.asyncio
async def test_recover_running_is_deterministic_and_bounded(
    async_session: AsyncSession,
):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    base = utcnow()
    expected: list[str] = []
    for index, session_id in enumerate(["s-a", "s-b", "s-c"]):
        lease = await store.create_queued(instance, session_id, "r", f"req-{index}")
        await store.mark_running(lease.id)
        lease.enqueued_at = base + timedelta(seconds=index)
        expected.append(session_id)
    # Non-running states are never recovered: queued requests are lost on
    # restart and clients retry (spec §9.3).
    await store.create_queued(instance, "s-queued", "r", "req-queued")
    released = await store.create_queued(instance, "s-released", "r", "req-released")
    await store.release(released.id)
    await async_session.flush()

    recovered = await store.recover_running()
    assert [lease.session_id for lease in recovered] == expected
    again = await store.recover_running()
    assert [lease.id for lease in again] == [lease.id for lease in recovered]

    limited = await store.recover_running(limit=2)
    assert [lease.session_id for lease in limited] == expected[:2]


@pytest.mark.asyncio
async def test_recover_running_rejects_non_positive_limit(async_session: AsyncSession):
    store = LeaseStore(async_session)
    with pytest.raises(ValueError):
        await store.recover_running(limit=0)
    with pytest.raises(ValueError):
        await store.recover_running(limit=-1)


@pytest.mark.asyncio
async def test_route_uuid_is_stored_as_model_route_id(async_session: AsyncSession):
    instance = await _instance(async_session)
    route = ModelRoute(
        key="route-key",
        display_name="Route",
        protocol="openai-chat",
        upstream_base_url="http://upstream.invalid",
        upstream_model_id="model-id",
        context_window=4096,
        max_output_tokens=1024,
    )
    async_session.add(route)
    await async_session.commit()

    store = LeaseStore(async_session)
    lease = await store.create_queued(instance, "s", str(route.id), "req")
    assert lease.model_route_id == route.id


@pytest.mark.asyncio
async def test_create_returns_existing_running_lease_without_inserting(
    async_session: AsyncSession,
):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    lease = await store.create_queued(instance, "s", "r", "req-1")
    await store.mark_running(lease.id)

    again = await store.create_queued(instance, "s", "r", "req-2")
    assert again.id == lease.id
    assert again.state == "running"
    assert again.request_id == "req-1"
    assert len(await _lease_rows(async_session)) == 1


@pytest.mark.asyncio
async def test_find_active_returns_a_running_lease(async_session: AsyncSession):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    lease = await store.create_queued(instance, "s", "r", "req")
    await store.mark_running(lease.id)

    found = await store.find_active(instance.user_id, instance.project_id, "s")
    assert found is not None
    assert found.id == lease.id
    assert found.state == "running"


@pytest.mark.asyncio
async def test_release_and_heartbeat_on_a_missing_id(async_session: AsyncSession):
    store = LeaseStore(async_session)
    missing = uuid.uuid4()
    assert await store.release(missing) is None
    assert await store.heartbeat(missing) is None


@pytest.mark.asyncio
async def test_heartbeat_refreshes_a_running_lease_past_stored_expiry(
    async_session: AsyncSession,
):
    """DB timestamps are observations, not the expiry authority (spec §9.2).

    Expiry is decided by the in-memory scheduler (stale heartbeat *and* no
    in-flight request), so a running row whose stored ``expires_at`` has
    already passed is still refreshed rather than refused.
    """
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    lease = await store.create_queued(instance, "s", "r", "req")
    await store.mark_running(lease.id)

    past = utcnow() - timedelta(minutes=5)
    lease.expires_at = past
    lease.last_heartbeat_at = past
    before = utcnow()
    refreshed = await store.heartbeat(lease.id)
    assert refreshed is lease
    assert lease.last_heartbeat_at is not None
    assert lease.last_heartbeat_at >= before
    assert lease.expires_at is not None
    assert lease.expires_at > past
    assert lease.state == "running"


@pytest.mark.asyncio
async def test_find_active_for_instance_without_session_returns_newest(
    async_session: AsyncSession,
):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    old = await store.create_queued(instance, "s-old", "r", "req-old")
    await store.mark_running(old.id)
    new = await store.create_queued(instance, "s-new", "r", "req-new")
    await store.mark_running(new.id)
    old.enqueued_at = utcnow() - timedelta(minutes=2)
    new.enqueued_at = utcnow()
    await async_session.flush()

    newest = await store.find_active_for_instance(instance.id)
    assert newest is not None and newest.id == new.id

    one = await store.find_active_for_instance(instance.id, "s-old")
    assert one is not None and one.id == old.id

    # Once the newest stops being active, the older active lease is returned.
    await store.release(new.id)
    fallback = await store.find_active_for_instance(instance.id)
    assert fallback is not None and fallback.id == old.id


@pytest.mark.asyncio
async def test_conflict_path_preserves_loaded_objects_and_pending_writes(
    async_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """A lost create race must not expire or discard the caller's session.

    M3b.3 reads ``instance.user_id`` (and project/route fields) after
    ``create_queued``; a rollback there expired every ORM object and raised
    ``MissingGreenlet`` on the race path.
    """
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    foreign = await _foreign_lease(async_session, instance, "race")

    loaded = await async_session.get(User, instance.user_id)
    assert loaded is not None
    survivor = User(username="survivor", password_hash="x")
    async_session.add(survivor)

    _lose_the_precheck(store, monkeypatch)
    reconciled = await store.create_queued(instance, "race", "r", "req-loser")
    assert reconciled.id == foreign.id

    # Pre-loaded objects stay readable (an expired attribute would need I/O
    # and raise MissingGreenlet under asyncio).
    assert loaded.username == "u"
    assert instance.user_id == foreign.user_id
    # The caller's unrelated pending write survived the SAVEPOINT rollback.
    await async_session.commit()
    assert await async_session.scalar(select(User).where(User.username == "survivor"))


@pytest.mark.asyncio
async def test_unrelated_integrity_error_is_not_reconciled_as_a_lease_conflict(
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """A different constraint must surface, even when an active lease exists.

    The old whole-session flush attributed any pending write's violation to the
    lease race and could swallow it as idempotent success once the re-read found
    the concurrent winner. The SAVEPOINT is started before this row is added, so
    the caller's own pre-existing flush error propagates untouched.
    """
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    await _foreign_lease(async_session, instance, "race")
    # Violates users.username's unique constraint; ``_instance`` seeded "u".
    async_session.add(User(username="u", password_hash="other"))

    _lose_the_precheck(store, monkeypatch)
    with caplog.at_level("INFO", logger="gateway.leases"):
        with pytest.raises(IntegrityError):
            await store.create_queued(instance, "race", "r", "req-loser")
    assert "lease insert reconciled" not in caplog.text


@pytest.mark.asyncio
async def test_reconciled_log_does_not_echo_control_characters(
    async_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    instance = await _instance(async_session)
    store = LeaseStore(async_session)
    hostile = "bad\nFORGED-LEASE-LOG"
    foreign = await _foreign_lease(async_session, instance, hostile)

    _lose_the_precheck(store, monkeypatch)
    with caplog.at_level("INFO", logger="gateway.leases"):
        lease = await store.create_queued(instance, hostile, "r", "req-loser")
    assert lease.id == foreign.id
    assert "lease insert reconciled" in caplog.text
    assert "FORGED-LEASE-LOG" not in caplog.text
    assert all("\n" not in record.getMessage() for record in caplog.records)
