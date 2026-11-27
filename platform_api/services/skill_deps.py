"""Background dependency resolution for skill packages (catalog §4.1/§4.2/§5.6/§6.1).

The upload endpoint stores the skill tree and leaves ``deps_state=pending``;
this module drives the resolve -> download -> ready/error task through the
shared :class:`TaskRegistry` (key ``skill-deps:<skill_id>``, deduplicated like
instance starts). The raw ``requirements.txt`` is re-read from the stored tree
on every attempt — the pinned-only ``Skill.requirements`` column never holds
range text.

Error reporting: the model has no ``deps_error`` column, so a failure reason
is stored as the last ``deps_log`` line prefixed ``error:`` (stage tag
``error``); :func:`deps_error` derives the GET endpoint's ``error`` field from
that line, and only while ``deps_state == "error"`` (a later successful retry
must not resurrect a stale reason).

Durability (§5.6): :func:`skill_deps_sweep` runs at startup and re-spawns
stranded ``pending`` rows with no live task, bounded by ``deps_attempts``
against :data:`MAX_ATTEMPTS`; :func:`skill_deps_watchdog` is a periodic loop
that marks a ``pending`` row whose ``deps_started_at`` is older than
:data:`DEPS_TIMEOUT_SECONDS` as ``error`` (``deps_timeout``, retryable). A
respawn resets ``deps_started_at`` so it is not instantly timed out again.
The decision logic is pure (:func:`should_respawn`, :func:`is_timed_out`).
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.services.audit import redact
from platform_api.services.python_packages import ResolveError, resolve_and_fetch
from platform_api.services.python_requirements import validate_requirements
from platform_api.services.skill_packages import REQUIREMENTS_FILE
from platform_api.services.tasks import TaskRegistry
from platform_core.config import PlatformConfig
from platform_core.models import Skill
from platform_core.timeutil import utcnow

logger = logging.getLogger(__name__)

#: Startup-sweep bound: a stranded pending row is re-spawned at most this many
#: times before it is marked error (manual retry resets the counter).
MAX_ATTEMPTS = 3
#: A pending attempt older than this is marked deps_timeout by the watchdog.
#: Matches the pip fetch subprocess timeout in ``python_packages``.
DEPS_TIMEOUT_SECONDS = 600.0
#: Log cap (§6.1): last 200 lines / 64 KB, whichever binds first.
LOG_MAX_LINES = 200
LOG_MAX_BYTES = 64 * 1024
#: Per-line cap: one pathological line (a pip progress dump without newlines)
#: must not wipe the whole tail window when the byte cap trims it.
LINE_MAX_BYTES = 4096

_STAGE_PERCENT = {"resolve": 30, "download": 70, "ready": 100, "error": 100}
_URL_USERINFO = re.compile(r"://[^/@\s]+@")
_ERROR_MARKER = "] error: "
#: Ready-summary wheel counts, parsed back by :func:`deps_wheel_count`. The
#: writer (:func:`ready_summary`) and these patterns must stay in lockstep.
_WHEELS_FETCHED_RE = re.compile(r"fetched (\d+) wheels \(full closure\)")
_WHEELS_STAGED_RE = re.compile(r"(\d+) of \d+ have a staged wheel")


def deps_percent(state: str, stage: str) -> int:
    """Best-effort stage-based progress (§6.1); terminal states read 100."""
    if stage in _STAGE_PERCENT:
        return _STAGE_PERCENT[stage]
    return 100 if state in {"none", "ready", "error"} else 0


def redact_line(line: str) -> str:
    """Audit redaction plus index-URL userinfo stripping (no credentials)."""
    return _URL_USERINFO.sub("://", str(redact(line)))


def append_log(
    existing: str,
    messages: Sequence[str],
    *,
    stage: str,
    now: datetime | None = None,
) -> str:
    """Append timestamped, stage-tagged, redacted lines; keep the bounded tail.

    Each message may itself be multi-line (pip output); every physical line
    gets its own timestamp + stage tag and is truncated to
    :data:`LINE_MAX_BYTES` so a single oversized line cannot wipe the window.
    The result keeps at most :data:`LOG_MAX_LINES` lines AND
    :data:`LOG_MAX_BYTES` UTF-8 bytes, dropping the oldest lines first
    (append-only tail window, §6.1).
    """
    moment = (now or utcnow()).isoformat(timespec="seconds")
    lines = existing.splitlines()
    for message in messages:
        for raw in str(message).splitlines() or [""]:
            encoded = raw.encode("utf-8")
            if len(encoded) > LINE_MAX_BYTES:
                raw = encoded[:LINE_MAX_BYTES].decode("utf-8", errors="ignore") + "...[truncated]"
            lines.append(f"{moment} [{stage}] {redact_line(raw)}")
    lines = lines[-LOG_MAX_LINES:]
    text = "\n".join(lines)
    while lines and len(text.encode("utf-8")) > LOG_MAX_BYTES:
        lines.pop(0)
        text = "\n".join(lines)
    return text


def deps_error(state: str, log: str) -> str | None:
    """The failure reason for the GET endpoint, derived from the log.

    Only an ``error`` state exposes a reason; it is the message of the LAST
    ``error:``-prefixed log line (see the module docstring for why there is no
    dedicated column).
    """
    if state != "error":
        return None
    for line in reversed(log.splitlines()):
        index = line.find(_ERROR_MARKER)
        if index != -1:
            return line[index + len(_ERROR_MARKER) :]
    return "dependency resolution failed"


def ready_summary(pin_count: int, wheel_count: int, *, online: bool) -> str:
    """The terminal ``[ready]`` log line (single source of its format).

    Online ``wheel_count`` is the full fetched closure; offline it is the
    number of direct pins with a staged tag-compatible wheel (the shared
    wheelhouse total is irrelevant to one skill). :func:`deps_wheel_count`
    parses this line back for the progress API, so the wording lives here once.
    """
    if online:
        return f"stored {pin_count} direct pins; fetched {wheel_count} wheels (full closure)"
    return f"stored {pin_count} direct pins; {wheel_count} of {pin_count} have a staged wheel"


def deps_wheel_count(state: str, log: str) -> int | None:
    """Wheel count for the GET endpoint, read from the ready summary line.

    Only a ``ready`` row exposes a count (``None`` otherwise, including while
    pending/error). The LAST ``[ready]`` summary wins, so a retry that
    re-fetches reports the fresh count rather than the previous attempt's.
    ``None`` also when a ready row carries no parseable summary (defensive:
    the field is additive and must never break the progress contract).
    """
    if state != "ready":
        return None
    for line in reversed(log.splitlines()):
        if "[ready]" not in line:
            continue
        match = _WHEELS_FETCHED_RE.search(line) or _WHEELS_STAGED_RE.search(line)
        if match is not None:
            return int(match.group(1))
    return None


def should_respawn(*, state: str, attempts: int, has_live_task: bool) -> bool:
    """Startup-sweep decision: stranded pending rows below the attempt bound."""
    return state == "pending" and attempts < MAX_ATTEMPTS and not has_live_task


def is_timed_out(
    *,
    state: str,
    started_at: datetime | None,
    now: datetime,
    seconds: float = DEPS_TIMEOUT_SECONDS,
) -> bool:
    """Watchdog decision: a pending attempt that exceeded the horizon.

    ``started_at is None`` means the attempt never actually began (e.g. the
    process died between upload and task start); the sweep owns that case.
    """
    return (
        state == "pending"
        and started_at is not None
        and now - started_at > timedelta(seconds=seconds)
    )


def task_key(skill_id: uuid.UUID) -> str:
    return f"skill-deps:{skill_id}"


def spawn_skill_deps(
    tasks: TaskRegistry,
    sessionmaker: async_sessionmaker[AsyncSession],
    config: PlatformConfig,
    skill_id: uuid.UUID,
) -> None:
    """Spawn (or dedupe against) the background deps task for a skill."""
    tasks.spawn(
        task_key(skill_id),
        run_skill_deps(skill_id, sessionmaker=sessionmaker, config=config),
    )


def _read_requirements(path: Path) -> str | None:
    """Raw requirements text; ``None`` when the file is absent.

    A decode failure propagates (the caller marks it an error, not ``none``);
    other filesystem errors propagate to the task's outer error handler.
    """
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


async def _mark_error(
    skill_id: uuid.UUID,
    sessionmaker: async_sessionmaker[AsyncSession],
    detail: str,
    *,
    code: str = "",
) -> None:
    async with sessionmaker() as db:
        skill = await db.get(Skill, skill_id)
        if skill is None:
            return
        skill.deps_state = "error"
        skill.deps_stage = "error"
        reason = f"{code}: {detail}" if code else detail
        skill.deps_log = append_log(skill.deps_log, [f"error: {reason}"], stage="error")
        await db.commit()


async def run_skill_deps(
    skill_id: uuid.UUID,
    *,
    sessionmaker: async_sessionmaker[AsyncSession],
    config: PlatformConfig,
) -> None:
    """Resolve one skill's requirements: resolve -> download -> ready/error.

    Runs inside the TaskRegistry; every phase commits its own progress so a
    crash leaves a recoverable ``pending`` row for the startup sweep.
    """
    try:
        await _run(skill_id, sessionmaker=sessionmaker, config=config)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        try:
            await _mark_error(skill_id, sessionmaker, redact_line(str(exc)))
        except Exception as mark_exc:
            # Suppress the chained context so a possibly secret-bearing
            # exception is never printed alongside the inner failure.
            mark_exc.__suppress_context__ = True
            logger.error("skill %s: failed to record deps error", skill_id, exc_info=mark_exc)


async def _run(
    skill_id: uuid.UUID,
    *,
    sessionmaker: async_sessionmaker[AsyncSession],
    config: PlatformConfig,
) -> None:
    async with sessionmaker() as db:
        skill = await db.get(Skill, skill_id)
        if skill is None:
            return
        version = skill.version
    # Host path (the storage_path column is container-visible); the raw file
    # is re-read on every attempt so a retry never trusts stale state.
    requirements_path = config.data_root / "skills" / str(skill_id) / version / REQUIREMENTS_FILE
    try:
        raw = await asyncio.to_thread(_read_requirements, requirements_path)
    except UnicodeDecodeError as exc:
        await _mark_error(skill_id, sessionmaker, f"requirements.txt is not valid UTF-8: {exc}")
        return
    online = bool(config.pip_index_url)

    try:
        text = validate_requirements(raw or "", allow_ranges=online)
    except ValueError as exc:
        await _mark_error(skill_id, sessionmaker, str(exc))
        return

    async with sessionmaker() as db:
        skill = await db.get(Skill, skill_id)
        if skill is None:
            return
        if not text:
            # No file or comment-only: nothing to resolve. Clear any stale
            # pins so they cannot leak into the effective set later (A5).
            skill.deps_state = "none"
            skill.deps_stage = ""
            skill.requirements = ""
            skill.deps_log = append_log(
                skill.deps_log, ["no requirements to resolve"], stage="resolve"
            )
            await db.commit()
            return
        skill.deps_state = "pending"
        skill.deps_stage = "resolve"
        skill.deps_attempts += 1
        skill.deps_started_at = utcnow()
        mode = "online" if online else "offline"
        skill.deps_log = append_log(
            skill.deps_log,
            [f"attempt {skill.deps_attempts}: validating requirements ({mode})"],
            stage="resolve",
        )
        await db.commit()

    async with sessionmaker() as db:
        skill = await db.get(Skill, skill_id)
        if skill is None:
            return
        skill.deps_stage = "download"
        skill.deps_log = append_log(
            skill.deps_log,
            ["fetching wheels from the index" if online else "checking staged wheels"],
            stage="download",
        )
        await db.commit()

    try:
        # Awaited directly (not to_thread): the fetch is async and kills its
        # pip child on cancellation, so shutdown does not wait out the fetch.
        result = await resolve_and_fetch(
            text,
            wheelhouse_dir=config.wheelhouse_dir,
            index_url=config.pip_index_url,
        )
        # Defence in depth: the stored rewrite must pass strict validation.
        pinned = validate_requirements(result.pinned_text)
    except ValueError as exc:
        if isinstance(exc, ResolveError) and exc.log_lines:
            # Keep pip's failure output in the deps log (redacted, capped),
            # not just the one-line error message.
            async with sessionmaker() as db:
                skill = await db.get(Skill, skill_id)
                if skill is not None:
                    skill.deps_log = append_log(skill.deps_log, exc.log_lines, stage="download")
                    await db.commit()
        await _mark_error(skill_id, sessionmaker, str(exc))
        return

    async with sessionmaker() as db:
        skill = await db.get(Skill, skill_id)
        if skill is None:
            return
        skill.deps_log = append_log(skill.deps_log, result.log_lines, stage="download")
        skill.requirements = pinned
        skill.deps_state = "ready"
        skill.deps_stage = "ready"
        pin_count = len(pinned.splitlines())
        # Offline log_lines are exactly the missing-wheel warnings, one per
        # uncovered pin, so the staged count is the complement.
        wheel_count = len(result.wheels) if online else pin_count - len(result.log_lines)
        skill.deps_log = append_log(
            skill.deps_log, [ready_summary(pin_count, wheel_count, online=online)], stage="ready"
        )
        await db.commit()


async def skill_deps_sweep(
    sessionmaker: async_sessionmaker[AsyncSession],
    tasks: TaskRegistry,
    config: PlatformConfig,
) -> None:
    """Startup recovery (§5.6): re-spawn stranded pending rows, bounded.

    A row at the attempt bound with no live task is marked error
    (``deps_attempts_exhausted``); the admin retry endpoint resets the
    counter, so it stays retryable.
    """
    async with sessionmaker() as db:
        rows = (
            (await db.execute(select(Skill).where(Skill.deps_state == "pending"))).scalars().all()
        )
        stranded = [(row.id, row.deps_attempts) for row in rows]
    for skill_id, attempts in stranded:
        live = tasks.has(task_key(skill_id))
        if should_respawn(state="pending", attempts=attempts, has_live_task=live):
            # Reset the watchdog horizon BEFORE spawning (§5.6): the task
            # sets its own started_at when it runs, but the watchdog's first
            # iteration must not see the stale timestamp in between. The
            # attempt counter is left to _run so respawns are not double-counted.
            async with sessionmaker() as db:
                row = await db.get(Skill, skill_id)
                if row is None or row.deps_state != "pending":
                    continue
                row.deps_started_at = utcnow()
                await db.commit()
            logger.info("skill %s: re-spawning stranded deps task", skill_id)
            spawn_skill_deps(tasks, sessionmaker, config, skill_id)
        elif not live:
            await _mark_error(
                skill_id,
                sessionmaker,
                f"no live task after {attempts} attempts",
                code="deps_attempts_exhausted",
            )


async def _timeout_if_stale(
    sessionmaker: async_sessionmaker[AsyncSession],
    skill_id: uuid.UUID,
    observed_started_at: datetime | None,
) -> bool:
    """Mark ``deps_timeout`` only if the row is STILL the observed attempt.

    Atomic compare-and-set: a conditional UPDATE guarded on
    ``(id, deps_state='pending', deps_started_at=observed)``. Between the
    watchdog scan and this write a retry may have reset the row
    (started_at=None) or the task may have finished (ready/error); the WHERE
    clause matches neither and rowcount 0 means skipped. The bounded/redacted
    log tail is computed from a fresh read first, but the guard — not the
    read — decides the write. Returns whether the timeout was written.
    """
    async with sessionmaker() as db:
        row = await db.get(Skill, skill_id)
        if row is None:
            return False
        new_log = append_log(
            row.deps_log,
            [f"error: deps_timeout: resolution did not finish within {DEPS_TIMEOUT_SECONDS:g}s"],
            stage="error",
        )
        # DML returns a CursorResult at runtime; the generic Result typing
        # does not expose rowcount, hence the cast.
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(Skill)
                .where(
                    Skill.id == skill_id,
                    Skill.deps_state == "pending",
                    Skill.deps_started_at == observed_started_at,
                )
                .values(deps_state="error", deps_stage="error", deps_log=new_log)
            ),
        )
        await db.commit()
        return bool(result.rowcount)


async def skill_deps_watchdog_once(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> None:
    """Mark pending attempts older than the horizon as ``deps_timeout``.

    A live task may still finish afterwards and overwrite the state with its
    real outcome; that is acceptable (the pip subprocess carries the same
    timeout, so a genuinely wedged fetch fails on its own).
    """
    moment = now or utcnow()
    async with sessionmaker() as db:
        rows = (
            (await db.execute(select(Skill).where(Skill.deps_state == "pending"))).scalars().all()
        )
        timed_out = [
            (row.id, row.deps_started_at)
            for row in rows
            if is_timed_out(state=row.deps_state, started_at=row.deps_started_at, now=moment)
        ]
    for skill_id, observed in timed_out:
        await _timeout_if_stale(sessionmaker, skill_id, observed)


async def skill_deps_watchdog(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    interval_seconds: float = 30.0,
) -> None:
    """Periodic watchdog loop, started in the public app lifespan."""
    while True:
        try:
            await skill_deps_watchdog_once(sessionmaker)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("skill deps watchdog iteration failed")
        await asyncio.sleep(interval_seconds)
