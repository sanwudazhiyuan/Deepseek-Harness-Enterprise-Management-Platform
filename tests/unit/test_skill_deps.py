"""Background skill deps task: progress contract, log hygiene, durability.

The resolve/fetch step is faked here (its own subprocess tests live in
test_python_packages); the offline branch runs for real — it never spawns a
subprocess. The live mirror fetch is recorded in the M6 catalog acceptance
note (Task A3).
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from platform_api.services import skill_deps
from platform_api.services.python_packages import PinnedResult, ResolveError
from platform_api.services.tasks import TaskRegistry
from platform_core.config import PlatformConfig
from platform_core.models import Skill
from platform_core.timeutil import utcnow


def _config(tmp_path: Path, *, index_url: str = "https://mirror.example/simple") -> PlatformConfig:
    return PlatformConfig(
        public_authority="https://dsh.example.com",
        master_key=base64.b64encode(b"k" * 32).decode(),
        database_url="sqlite+aiosqlite:///:memory:",
        data_root=tmp_path / "data",
        traefik_dynamic_dir=tmp_path / "traefik",
        row_map_path=tmp_path / "row-map.json",
        admin_password="",
        pip_index_url=index_url,
        wheelhouse_dir=tmp_path / "wheelhouse",
    )


async def _make_skill(
    session_factory: async_sessionmaker[AsyncSession],
    config: PlatformConfig,
    *,
    requirements_text: str | None = "six>=1.16\n",
    deps_state: str = "pending",
    attempts: int = 0,
    name: str = "deps-skill",
) -> Skill:
    async with session_factory() as db:
        skill = Skill(
            name=name,
            description="d",
            version="1.0.0",
            source_type="upload",
            storage_path="",
            deps_state=deps_state,
            deps_attempts=attempts,
        )
        db.add(skill)
        await db.commit()
        await db.refresh(skill)
    if requirements_text is not None:
        path = config.data_root / "skills" / str(skill.id) / "1.0.0" / "requirements.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(requirements_text, encoding="utf-8")
    return skill


async def _reload(session_factory: async_sessionmaker[AsyncSession], skill_id: uuid.UUID) -> Skill:
    async with session_factory() as db:
        skill = await db.get(Skill, skill_id)
        assert skill is not None
        return skill


# ---------------------------------------------------------------------------
# Progress contract (§6.1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "stage", "percent"),
    [
        ("pending", "", 0),
        ("pending", "resolve", 30),
        ("pending", "download", 70),
        ("ready", "ready", 100),
        ("error", "error", 100),
        ("none", "", 100),
        ("ready", "", 100),
        ("error", "", 100),
    ],
)
def test_deps_percent(state: str, stage: str, percent: int) -> None:
    assert skill_deps.deps_percent(state, stage) == percent


def test_append_log_tags_timestamps_and_stage() -> None:
    now = utcnow()
    text = skill_deps.append_log("", ["first", "second"], stage="resolve", now=now)
    lines = text.splitlines()
    assert len(lines) == 2
    stamp = now.isoformat(timespec="seconds")
    assert lines[0] == f"{stamp} [resolve] first"
    assert lines[1] == f"{stamp} [resolve] second"


def test_append_log_splits_multiline_messages() -> None:
    text = skill_deps.append_log("", ["a\nb\nc"], stage="download")
    assert len(text.splitlines()) == 3
    assert all("[download]" in line for line in text.splitlines())


def test_append_log_keeps_last_200_lines() -> None:
    messages = [f"line {i}" for i in range(250)]
    text = skill_deps.append_log("", messages, stage="download")
    lines = text.splitlines()
    assert len(lines) == skill_deps.LOG_MAX_LINES
    assert lines[-1].endswith("line 249")
    assert lines[0].endswith("line 50")


def test_append_log_byte_cap_drops_oldest() -> None:
    messages = ["x" * 1000 for _ in range(100)]
    text = skill_deps.append_log("", messages, stage="download")
    assert len(text.encode("utf-8")) <= skill_deps.LOG_MAX_BYTES
    assert text.splitlines()[-1].endswith("x" * 1000)


def test_append_log_is_append_only() -> None:
    first = skill_deps.append_log("", ["kept"], stage="resolve")
    second = skill_deps.append_log(first, ["new"], stage="download")
    assert second.startswith(first)
    assert second.splitlines()[-1].endswith("new")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "Looking in indexes: https://user:pass@mirror.example/simple",
            "Looking in indexes: https://mirror.example/simple",
        ),
        ("Authorization: Bearer abc123", "***"),
        ("fetch https://host/pkg?token=secret123", "fetch https://host/pkg?token=***"),
    ],
)
def test_redact_line(raw: str, expected: str) -> None:
    assert skill_deps.redact_line(raw) == expected


def test_deps_error_only_in_error_state_and_from_last_error_line() -> None:
    log = skill_deps.append_log("", ["error: first failure"], stage="error")
    log = skill_deps.append_log(log, ["error: deps_timeout: too slow"], stage="error")
    assert skill_deps.deps_error("ready", log) is None
    assert skill_deps.deps_error("pending", log) is None
    assert skill_deps.deps_error("error", log) == "deps_timeout: too slow"
    assert skill_deps.deps_error("error", "") == "dependency resolution failed"


@pytest.mark.parametrize("state", ["none", "pending", "error"])
def test_deps_wheel_count_is_none_unless_ready(state: str) -> None:
    log = skill_deps.append_log("", [skill_deps.ready_summary(1, 3, online=True)], stage="ready")
    assert skill_deps.deps_wheel_count(state, log) is None


def test_deps_wheel_count_parses_online_summary() -> None:
    log = skill_deps.append_log("", [skill_deps.ready_summary(2, 5, online=True)], stage="ready")
    assert "fetched 5 wheels (full closure)" in log
    assert skill_deps.deps_wheel_count("ready", log) == 5


def test_deps_wheel_count_parses_offline_summary() -> None:
    log = skill_deps.append_log("", [skill_deps.ready_summary(2, 1, online=False)], stage="ready")
    assert "1 of 2 have a staged wheel" in log
    assert skill_deps.deps_wheel_count("ready", log) == 1


def test_deps_wheel_count_last_ready_summary_wins_after_retry() -> None:
    log = skill_deps.append_log("", [skill_deps.ready_summary(1, 2, online=True)], stage="ready")
    log = skill_deps.append_log(log, ["retry requested by admin"], stage="resolve")
    log = skill_deps.append_log(log, [skill_deps.ready_summary(1, 4, online=True)], stage="ready")
    assert skill_deps.deps_wheel_count("ready", log) == 4


def test_deps_wheel_count_none_without_a_summary_line() -> None:
    log = skill_deps.append_log("", ["checking staged wheels"], stage="download")
    assert skill_deps.deps_wheel_count("ready", log) is None
    assert skill_deps.deps_wheel_count("ready", "") is None


# ---------------------------------------------------------------------------
# Durability decision logic (§5.6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "attempts", "live", "expected"),
    [
        ("pending", 0, False, True),
        ("pending", 2, False, True),
        ("pending", 3, False, False),
        ("pending", 1, True, False),
        ("ready", 0, False, False),
        ("error", 0, False, False),
        ("none", 0, False, False),
    ],
)
def test_should_respawn(state: str, attempts: int, live: bool, expected: bool) -> None:
    assert skill_deps.should_respawn(state=state, attempts=attempts, has_live_task=live) is expected


def test_is_timed_out() -> None:
    now = utcnow()
    old = now - timedelta(seconds=skill_deps.DEPS_TIMEOUT_SECONDS + 1)
    fresh = now - timedelta(seconds=5)
    assert skill_deps.is_timed_out(state="pending", started_at=old, now=now) is True
    assert skill_deps.is_timed_out(state="pending", started_at=fresh, now=now) is False
    assert skill_deps.is_timed_out(state="pending", started_at=None, now=now) is False
    assert skill_deps.is_timed_out(state="ready", started_at=old, now=now) is False


# ---------------------------------------------------------------------------
# Background task: resolve -> download -> ready/error
# ---------------------------------------------------------------------------


async def test_run_skill_deps_success_stores_pins(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config)

    async def fake_fetch(text: str, *, wheelhouse_dir: Path, index_url: str) -> PinnedResult:
        assert text == "six>=1.16"
        assert index_url == config.pip_index_url
        return PinnedResult("six==1.17.0", ("six-1.17.0-py2.py3-none-any.whl",), ("fetched",))

    monkeypatch.setattr(skill_deps, "resolve_and_fetch", fake_fetch)
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "ready"
    assert row.deps_stage == "ready"
    assert row.requirements == "six==1.17.0"
    assert row.deps_attempts == 1
    assert row.deps_started_at is not None
    assert "stored 1 direct pins" in row.deps_log
    assert skill_deps.deps_error(row.deps_state, row.deps_log) is None


async def test_run_skill_deps_failure_names_package_and_keeps_requirements_empty(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config)

    async def fake_fetch(text: str, *, wheelhouse_dir: Path, index_url: str) -> PinnedResult:
        raise ResolveError("no compatible wheel for sdist-only")

    monkeypatch.setattr(skill_deps, "resolve_and_fetch", fake_fetch)
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "error"
    assert row.deps_stage == "error"
    assert row.requirements == ""
    assert skill_deps.deps_error(row.deps_state, row.deps_log) == (
        "no compatible wheel for sdist-only"
    )


async def test_run_skill_deps_failure_keeps_pip_output_in_log(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Q1: pip's failure output must reach deps_log (redacted, capped), and
    # the error field must still name the failure.
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config)

    async def fake_fetch(text: str, *, wheelhouse_dir: Path, index_url: str) -> PinnedResult:
        raise ResolveError(
            "pip download failed; see the deps log for details",
            log_lines=(
                "ERROR: Could not fetch https://user:pass@mirror.example/simple/six/",
                "ERROR: connection refused",
            ),
        )

    monkeypatch.setattr(skill_deps, "resolve_and_fetch", fake_fetch)
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "error"
    assert "connection refused" in row.deps_log
    # The output is redacted like every other log line (no URL userinfo).
    assert "user:pass" not in row.deps_log
    assert "mirror.example/simple/six/" in row.deps_log
    assert skill_deps.deps_error(row.deps_state, row.deps_log) == (
        "pip download failed; see the deps log for details"
    )


async def test_run_skill_deps_missing_file_clears_stale_requirements(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Q8: the none transition must clear stale pins (A5 effective-set leak).
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config, requirements_text=None)
    async with async_session_factory() as db:
        row = await db.get(Skill, skill.id)
        assert row is not None
        row.requirements = "six==1.16.0"
        await db.commit()
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "none"
    assert row.requirements == ""


async def test_run_skill_deps_invalid_utf8_is_an_error(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Q8: a decode failure is an error, not none (absent file stays none).
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config, requirements_text=None)
    path = config.data_root / "skills" / str(skill.id) / "1.0.0" / "requirements.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"six==1.17.0\n\xff\xfe")
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "error"
    assert "UTF-8" in skill_deps.deps_error(row.deps_state, row.deps_log)


async def test_run_skill_deps_missing_file_is_none(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config, requirements_text=None)
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "none"
    assert row.requirements == ""


async def test_run_skill_deps_comment_only_is_none(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config, requirements_text="# nothing\n")
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "none"


async def test_run_skill_deps_offline_rejects_ranges(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    config = _config(tmp_path, index_url="")
    skill = await _make_skill(async_session_factory, config, requirements_text="six>=1.16\n")
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "error"
    assert "invalid requirement line" in skill_deps.deps_error(row.deps_state, row.deps_log)


async def test_run_skill_deps_offline_pinned_reaches_ready(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    config = _config(tmp_path, index_url="")
    skill = await _make_skill(async_session_factory, config, requirements_text="six==1.17.0\n")
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "ready"
    assert row.requirements == "six==1.17.0"
    assert "no compatible wheel staged" in row.deps_log


async def test_offline_ready_summary_counts_staged_pins(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # M4: mixed staged/missing — the summary must report the relevant count
    # (pins with a staged wheel), not the shared-wheelhouse total.
    config = _config(tmp_path, index_url="")
    config.wheelhouse_dir.mkdir(parents=True, exist_ok=True)
    (config.wheelhouse_dir / "six-1.17.0-py2.py3-none-any.whl").write_bytes(b"fake")
    skill = await _make_skill(
        async_session_factory, config, requirements_text="six==1.17.0\nfoo-bar==2.0\n"
    )
    await skill_deps.run_skill_deps(skill.id, sessionmaker=async_session_factory, config=config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "ready"
    assert "stored 2 direct pins; 1 of 2 have a staged wheel" in row.deps_log


async def test_run_skill_deps_unknown_skill_is_a_noop(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    config = _config(tmp_path)
    await skill_deps.run_skill_deps(uuid.uuid4(), sessionmaker=async_session_factory, config=config)


# ---------------------------------------------------------------------------
# Startup sweep and watchdog
# ---------------------------------------------------------------------------


async def test_sweep_respawns_stranded_pending(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config, attempts=1)
    spawned: list[uuid.UUID] = []
    monkeypatch.setattr(
        skill_deps, "spawn_skill_deps", lambda tasks, sm, cfg, sid: spawned.append(sid)
    )
    tasks = TaskRegistry()
    await skill_deps.skill_deps_sweep(async_session_factory, tasks, config)
    assert spawned == [skill.id]


async def test_sweep_resets_started_at_before_respawn(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # §5.6: the respawn must reset deps_started_at BEFORE the task runs, so
    # the watchdog's first iteration cannot time the stranded row out.
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config, attempts=1)
    stale = utcnow() - timedelta(seconds=skill_deps.DEPS_TIMEOUT_SECONDS + 60)
    async with async_session_factory() as db:
        row = await db.get(Skill, skill.id)
        assert row is not None
        row.deps_started_at = stale
        await db.commit()
    spawned: list[uuid.UUID] = []
    monkeypatch.setattr(
        skill_deps, "spawn_skill_deps", lambda tasks, sm, cfg, sid: spawned.append(sid)
    )
    await skill_deps.skill_deps_sweep(async_session_factory, TaskRegistry(), config)
    assert spawned == [skill.id]
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_started_at is not None and row.deps_started_at > stale
    # The sweep must not count the attempt itself; _run owns the increment.
    assert row.deps_attempts == 1
    # And the watchdog no longer considers the row timed out.
    assert (
        skill_deps.is_timed_out(state=row.deps_state, started_at=row.deps_started_at, now=utcnow())
        is False
    )


async def test_sweep_marks_exhausted_attempts_error(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config, attempts=skill_deps.MAX_ATTEMPTS)
    await skill_deps.skill_deps_sweep(async_session_factory, TaskRegistry(), config)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "error"
    assert "deps_attempts_exhausted" in skill_deps.deps_error(row.deps_state, row.deps_log)


async def test_sweep_skips_rows_with_a_live_task(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config, attempts=1)
    spawned: list[uuid.UUID] = []
    monkeypatch.setattr(
        skill_deps, "spawn_skill_deps", lambda tasks, sm, cfg, sid: spawned.append(sid)
    )
    tasks = TaskRegistry()
    blocker = tasks.spawn(skill_deps.task_key(skill.id), asyncio.sleep(30))
    try:
        await skill_deps.skill_deps_sweep(async_session_factory, tasks, config)
        assert spawned == []
        row = await _reload(async_session_factory, skill.id)
        assert row.deps_state == "pending"
    finally:
        blocker.cancel()
        await asyncio.gather(blocker, return_exceptions=True)


async def test_watchdog_marks_stale_pending_as_timeout(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config)
    async with async_session_factory() as db:
        row = await db.get(Skill, skill.id)
        assert row is not None
        row.deps_started_at = utcnow() - timedelta(seconds=skill_deps.DEPS_TIMEOUT_SECONDS + 60)
        await db.commit()
    await skill_deps.skill_deps_watchdog_once(async_session_factory)
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "error"
    assert "deps_timeout" in skill_deps.deps_error(row.deps_state, row.deps_log)


async def test_watchdog_leaves_fresh_and_unstarted_pending_alone(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    config = _config(tmp_path)
    fresh = await _make_skill(async_session_factory, config)
    async with async_session_factory() as db:
        row = await db.get(Skill, fresh.id)
        assert row is not None
        row.deps_started_at = utcnow()
        await db.commit()
    # A second pending row that never started (started_at NULL) is the
    # sweep's responsibility, not the watchdog's.
    unstarted = await _make_skill(async_session_factory, config, name="unstarted-skill")
    await skill_deps.skill_deps_watchdog_once(async_session_factory)
    for skill_id in (fresh.id, unstarted.id):
        row = await _reload(async_session_factory, skill_id)
        assert row.deps_state == "pending"


async def test_timeout_cas_skips_a_row_retried_between_scan_and_write(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Q4: the watchdog observed an old attempt, but a retry reset the row
    # (pending, started_at=None) before the write — it must not be stomped.
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config)
    stale = utcnow() - timedelta(seconds=skill_deps.DEPS_TIMEOUT_SECONDS + 60)
    async with async_session_factory() as db:
        row = await db.get(Skill, skill.id)
        assert row is not None
        row.deps_started_at = stale
        await db.commit()
    # Simulate the retry landing between scan and write.
    async with async_session_factory() as db:
        row = await db.get(Skill, skill.id)
        assert row is not None
        row.deps_started_at = None
        await db.commit()
    written = await skill_deps._timeout_if_stale(async_session_factory, skill.id, stale)
    assert written is False
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "pending"


async def test_timeout_cas_skips_a_finished_row_and_writes_a_stale_one(
    tmp_path: Path,
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    config = _config(tmp_path)
    skill = await _make_skill(async_session_factory, config)
    stale = utcnow() - timedelta(seconds=skill_deps.DEPS_TIMEOUT_SECONDS + 60)
    async with async_session_factory() as db:
        row = await db.get(Skill, skill.id)
        assert row is not None
        row.deps_started_at = stale
        row.deps_state = "ready"
        await db.commit()
    assert await skill_deps._timeout_if_stale(async_session_factory, skill.id, stale) is False
    # Still the observed stale attempt: the timeout IS written.
    async with async_session_factory() as db:
        row = await db.get(Skill, skill.id)
        assert row is not None
        row.deps_state = "pending"
        await db.commit()
    assert await skill_deps._timeout_if_stale(async_session_factory, skill.id, stale) is True
    row = await _reload(async_session_factory, skill.id)
    assert row.deps_state == "error"
    assert "deps_timeout" in skill_deps.deps_error(row.deps_state, row.deps_log)


def test_append_log_oversized_single_line_does_not_wipe_the_log() -> None:
    # Q3: a 70 KB single line is truncated per line, so the byte cap keeps a
    # non-empty tail and a later error line still derives the error field.
    huge = "x" * (70 * 1024)
    text = skill_deps.append_log("earlier line", [huge], stage="download")
    assert text != ""
    assert len(text.encode("utf-8")) <= skill_deps.LOG_MAX_BYTES
    assert "...[truncated]" in text
    text = skill_deps.append_log(text, ["error: deps_timeout: too slow"], stage="error")
    assert skill_deps.deps_error("error", text) == "deps_timeout: too slow"
