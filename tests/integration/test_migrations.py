"""Integration tests for the Alembic baseline migration.

Requires ``DSHP_TEST_DATABASE_URL`` pointing at a dedicated, empty PostgreSQL
database. The module is skipped when the variable is absent so the unit suite
stays green without a database. The Task 0.15 smoke script must export
``DSHP_TEST_DATABASE_URL``.

``migrations/env.py`` is CLI-only (it calls ``asyncio.run`` internally), so
every Alembic command here runs through ``asyncio.to_thread``. Each test starts
from and leaves behind an empty database, making the suite order-independent
and re-runnable.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.support import base_tables

pytestmark = pytest.mark.integration

_raw_database_url = os.environ.get("DSHP_TEST_DATABASE_URL")
if _raw_database_url is None:
    pytest.skip("DSHP_TEST_DATABASE_URL not set", allow_module_level=True)
# ``pytest.skip`` raises at runtime but type checkers do not always narrow
# through it. The declared ``str`` global keeps the module-level narrowing
# available inside function bodies, where mypy re-reads globals as ``str | None``.
assert _raw_database_url is not None
TEST_DATABASE_URL: str = _raw_database_url

# env.py reads DSHP_DATABASE_URL; keep Alembic pointed at the dedicated test DB.
os.environ["DSHP_DATABASE_URL"] = TEST_DATABASE_URL

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
BASELINE_REVISION = "0001"
# Tripwire for this module's literal below: the baseline ships 26 model tables
# (later revisions add tables of their own and do not change this count).
EXPECTED_MODEL_TABLE_COUNT = 26

EXPECTED_TABLES = frozenset(
    {
        "audit_events",
        "conversation_events",
        "conversation_views",
        "conversations",
        "groups",
        "instance_api_keys",
        "instance_events",
        "instances",
        "jobs",
        "leases",
        "login_events",
        "model_routes",
        "plugins",
        "project_groups",
        "project_models",
        "project_plugins",
        "project_quota_periods",
        "project_skills",
        "projects",
        "sessions",
        "settings",
        "skills",
        "usage_records",
        "user_groups",
        "users",
        "virtual_keys",
    }
)

PARTIAL_INDEX_TOKENS: dict[str, tuple[str, ...]] = {
    "uq_leases_active_session": (" where ", "queued", "running"),
    "uq_virtual_keys_active_instance": (" where ", "status", "active"),
}
# Indexes added after the baseline; only present at head, so the baseline test
# must not require them.
HEAD_PARTIAL_INDEX_TOKENS: dict[str, tuple[str, ...]] = {
    "uq_instance_api_keys_active_instance": (" where ", "status", "active"),
}


def _config() -> Config:
    return Config(str(ALEMBIC_INI))


async def _alembic_version() -> str:
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("select version_num from alembic_version"))
            return result.scalar_one()
    finally:
        await engine.dispose()


async def _assert_partial_indexes(extra: dict[str, tuple[str, ...]] | None = None) -> None:
    # command.check does not reliably compare partial-index predicates.
    index_definitions = await _index_definitions()
    expected = dict(PARTIAL_INDEX_TOKENS)
    if extra:
        expected.update(extra)
    for index_name, expected_tokens in expected.items():
        definition = index_definitions[index_name].lower()
        for token in expected_tokens:
            assert token in definition


async def _index_definitions() -> dict[str, str]:
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text("select indexname, indexdef from pg_indexes where schemaname = 'public'")
            )
            definitions: dict[str, str] = {}
            for name, definition in result.all():
                definitions[str(name)] = str(definition)
            return definitions
    finally:
        await engine.dispose()


async def _drop_empty_version_table() -> None:
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("drop table if exists alembic_version"))
    finally:
        await engine.dispose()


async def _reset_public_schema() -> None:
    """Force the public schema back to empty, whatever a test left behind.

    This is the last-resort reset, so it must not depend on Alembic knowing the
    current revision. Ownership is restored explicitly: PostgreSQL 15 gives the
    schema to ``pg_database_owner``, and a plain ``create schema public`` would
    quietly hand it to the connecting role instead.
    """
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("drop schema public cascade"))
            await connection.execute(text("create schema public authorization pg_database_owner"))
    finally:
        await engine.dispose()


async def _cleanup_after_test() -> None:
    """Return the schema to empty after a test, including after a failure.

    A ``downgrade`` that raised used to skip cleanup entirely, so one failing
    test poisoned every later test with the empty-database preflight. The same
    happened when a downgrade returned successfully but left a table behind, so
    emptiness is verified rather than assumed. Every failure path resets the
    schema before surfacing the error, so a broken teardown cannot pass
    unnoticed and cannot leak into the next test.
    """
    try:
        await asyncio.to_thread(command.downgrade, _config(), "base")
        # Alembic leaves an empty version table behind on an unversioned database.
        await _drop_empty_version_table()
        leftovers = await base_tables(TEST_DATABASE_URL)
        if leftovers:
            raise RuntimeError(f"downgrade left tables behind: {', '.join(sorted(leftovers))}")
    except BaseException as exc:
        # Reset on cancellation and interruption too: a half-cleaned schema is
        # exactly what this function exists to prevent.
        await _reset_public_schema()
        if not isinstance(exc, Exception):
            raise
        raise AssertionError(
            f"test teardown failed and the public schema was force-reset: {exc}"
        ) from exc


@pytest_asyncio.fixture(autouse=True)
async def empty_test_database() -> AsyncIterator[None]:
    """Refuse a non-empty database, then clean up after every test."""
    tables = await base_tables(TEST_DATABASE_URL)
    if tables:
        raise RuntimeError(
            "DSHP_TEST_DATABASE_URL must point at a dedicated empty database; "
            f"public schema already contains: {', '.join(sorted(tables))}"
        )
    yield
    await _cleanup_after_test()


async def test_baseline_migration_creates_core_tables() -> None:
    config = _config()
    await asyncio.to_thread(command.upgrade, config, BASELINE_REVISION)

    assert len(EXPECTED_TABLES) == EXPECTED_MODEL_TABLE_COUNT
    tables = await base_tables(TEST_DATABASE_URL)
    assert tables == EXPECTED_TABLES | {"alembic_version"}
    assert await _alembic_version() == BASELINE_REVISION

    # Metadata/schema agreement deliberately lives in the head test so this
    # baseline assertion survives future revisions.
    await _assert_partial_indexes()


async def test_head_matches_metadata() -> None:
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "head")

    head_revision = ScriptDirectory.from_config(config).get_current_head()
    assert head_revision is not None
    assert await _alembic_version() == head_revision
    await asyncio.to_thread(command.check, config)
    await _assert_partial_indexes(HEAD_PARTIAL_INDEX_TOKENS)


async def test_downgrade_and_upgrade_round_trip() -> None:
    """A round trip must return to the same head schema.

    Deliberately revision-agnostic: comparing against a literal table set would
    report a failure as soon as ``0002`` adds a table. ``test_head_matches_metadata``
    proves the head schema is correct, and ``command.check`` below proves the
    round-tripped schema matches the models, so this test only has to prove the
    trip is lossless.
    """
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "head")
    at_head = await base_tables(TEST_DATABASE_URL)
    # Fail closed if the upgrade created nothing but its own version table.
    assert "alembic_version" in at_head
    assert len(at_head) > 1

    await asyncio.to_thread(command.downgrade, config, "base")
    assert await base_tables(TEST_DATABASE_URL) == {"alembic_version"}

    await asyncio.to_thread(command.upgrade, config, "head")
    assert await base_tables(TEST_DATABASE_URL) == at_head
    await asyncio.to_thread(command.check, config)
    # command.check does not reliably compare partial-index predicates.
    await _assert_partial_indexes(HEAD_PARTIAL_INDEX_TOKENS)


async def _column_metadata(table: str, column: str) -> tuple[str, str | None] | None:
    """Return ``(is_nullable, column_default)`` for one column, or ``None``."""
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "select is_nullable, column_default from information_schema.columns "
                    "where table_schema = 'public' and table_name = :table "
                    "and column_name = :column"
                ),
                {"table": table, "column": column},
            )
            row = result.one_or_none()
            if row is None:
                return None
            is_nullable, column_default = row
            return str(is_nullable), None if column_default is None else str(column_default)
    finally:
        await engine.dispose()


async def test_python_requirements_column_is_non_null_with_empty_default() -> None:
    """M6 adds ``projects.python_requirements`` as non-null, defaulting to ``''``."""
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "head")

    metadata = await _column_metadata("projects", "python_requirements")
    assert metadata is not None, "projects.python_requirements is missing at head"
    is_nullable, column_default = metadata
    assert is_nullable == "NO"
    assert column_default is not None
    assert column_default.startswith("''"), column_default


async def test_python_requirements_backfills_existing_rows() -> None:
    """Rows created before ``0006`` must read back as an empty requirements file."""
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "0005")

    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    insert into projects (
                        id, key, name, description, status, quota_timezone,
                        queue_timeout_seconds, approval_policy, tool_policy,
                        redaction_patterns, archive_system_prompts,
                        created_at, updated_at
                    ) values (
                        '00000000-0000-0000-0000-000000000001',
                        'pre-m6-project', 'Pre-M6', '', 'active', 'Asia/Shanghai',
                        600, '{}'::jsonb, '{}'::jsonb, '[]'::jsonb, false,
                        now(), now()
                    )
                    """
                )
            )
    finally:
        await engine.dispose()

    await asyncio.to_thread(command.upgrade, config, "head")

    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text("select python_requirements from projects where key = 'pre-m6-project'")
            )
            assert result.scalar_one() == ""
    finally:
        await engine.dispose()


async def _column_metadata_batch(
    table: str, columns: tuple[str, ...]
) -> dict[str, tuple[str, str | None]]:
    """Return ``{column: (is_nullable, column_default)}`` for ``table`` in one query."""
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "select column_name, is_nullable, column_default "
                    "from information_schema.columns "
                    "where table_schema = 'public' and table_name = :table "
                    "and column_name in :columns"
                ).bindparams(bindparam("columns", expanding=True)),
                {"table": table, "columns": list(columns)},
            )
            return {
                str(name): (
                    str(is_nullable),
                    None if column_default is None else str(column_default),
                )
                for name, is_nullable, column_default in result.all()
            }
    finally:
        await engine.dispose()


async def test_skill_dependency_columns_at_head() -> None:
    """M6-A adds non-null dependency tracking columns with server defaults.

    ``deps_started_at`` stays nullable: it is only set while a resolution
    attempt is running.
    """
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "head")

    expected: dict[str, tuple[str, str | None]] = {
        "requirements": ("NO", "''"),
        "deps_state": ("NO", "'none'"),
        "deps_stage": ("NO", "''"),
        "deps_log": ("NO", "''"),
        "deps_attempts": ("NO", "0"),
        "deps_started_at": ("YES", None),
    }
    metadata = await _column_metadata_batch("skills", tuple(expected))
    assert set(metadata) == set(expected)
    for column, (is_nullable_expected, default_prefix) in expected.items():
        is_nullable, column_default = metadata[column]
        assert is_nullable == is_nullable_expected, column
        if default_prefix is None:
            assert column_default is None, column_default
        else:
            assert column_default is not None, column
            assert column_default.startswith(default_prefix), column_default


async def test_skill_deps_state_constraint_is_enforced_at_head() -> None:
    """The migrated schema, not just the ORM literal, enforces the state domain."""
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "head")

    insert_skill = text(
        "insert into skills (id, name, description, version, source_type, "
        "source_ref, storage_path, checksum, status, deps_state, created_at) "
        "values (gen_random_uuid(), :name, '', '1.0.0', 'upload', '', "
        "'/data/skills/deps', '', 'active', :state, now())"
    )
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            definition = await connection.scalar(
                text(
                    "select pg_get_constraintdef(oid) from pg_constraint "
                    "where conname = 'ck_skills_deps_state_valid'"
                )
            )
            assert definition is not None
            for state in ("none", "pending", "ready", "error"):
                assert f"'{state}'" in definition

        for state in ("pending", "ready", "error"):
            async with engine.begin() as connection:
                await connection.execute(insert_skill, {"name": f"deps-{state}", "state": state})

        with pytest.raises(IntegrityError):
            async with engine.begin() as connection:
                await connection.execute(insert_skill, {"name": "deps-bad", "state": "resolving"})
    finally:
        await engine.dispose()


async def test_skill_dependency_backfills_existing_rows() -> None:
    """Skills created before ``0007`` read back as having no requirements."""
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "0006")

    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    insert into skills (
                        id, name, description, version, source_type, source_ref,
                        storage_path, checksum, status, created_at
                    ) values (
                        '00000000-0000-0000-0000-000000000002',
                        'pre-m6a-skill', '', '1.0.0', 'upload', '',
                        '/data/skills/legacy', '', 'active', now()
                    )
                    """
                )
            )
    finally:
        await engine.dispose()

    await asyncio.to_thread(command.upgrade, config, "head")

    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "select requirements, deps_state, deps_stage, deps_log, "
                    "deps_attempts, deps_started_at from skills where name = 'pre-m6a-skill'"
                )
            )
            assert tuple(result.one()) == ("", "none", "", "", 0, None)
    finally:
        await engine.dispose()


async def test_plugin_acquisition_columns_at_head() -> None:
    """M6-B adds non-null acquisition columns with server defaults.

    ``registry_url``, ``acquisition_started_at``, ``pending_version`` and
    ``staging_path`` stay nullable: they are only set by the fetch and
    upgrade-staging paths (catalog spec §5.1).
    """
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "head")

    expected: dict[str, tuple[str, str | None]] = {
        "source_type": ("NO", "'builtin'"),
        "registry_url": ("YES", None),
        "registry_token_encrypted": ("NO", "''"),
        "storage_path": ("NO", "''"),
        "bundle_entry": ("NO", "''"),
        "checksum": ("NO", "''"),
        "acquisition_state": ("NO", "'pending'"),
        "acquisition_stage": ("NO", "''"),
        "acquisition_log": ("NO", "''"),
        "error_detail": ("NO", "''"),
        "acquisition_attempts": ("NO", "0"),
        "acquisition_started_at": ("YES", None),
        "pending_version": ("YES", None),
        "staging_path": ("YES", None),
    }
    metadata = await _column_metadata_batch("plugins", tuple(expected))
    assert set(metadata) == set(expected)
    for column, (is_nullable_expected, default_prefix) in expected.items():
        is_nullable, column_default = metadata[column]
        assert is_nullable == is_nullable_expected, column
        if default_prefix is None:
            assert column_default is None, column_default
        else:
            assert column_default is not None, column
            assert column_default.startswith(default_prefix), column_default


async def test_plugin_acquisition_constraints_are_enforced_at_head() -> None:
    """The migrated schema, not just the ORM literal, enforces both state domains."""
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "head")

    insert_plugin = text(
        "insert into plugins (id, package_name, display_name, version, description, "
        "bundle_patch, row_ids, status, source_type, acquisition_state, created_at) "
        "values (gen_random_uuid(), :name, 'P', '1.0.0', '', '{}'::jsonb, '[]'::jsonb, "
        "'active', :source, :state, now())"
    )
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            for constraint, states in (
                ("ck_plugins_source_type_valid", ("registry", "upload", "builtin")),
                ("ck_plugins_acquisition_state_valid", ("pending", "ready", "error")),
            ):
                definition = await connection.scalar(
                    text(
                        "select pg_get_constraintdef(oid) from pg_constraint where conname = :name"
                    ),
                    {"name": constraint},
                )
                assert definition is not None, constraint
                for state in states:
                    assert f"'{state}'" in definition

        for source, state in (
            ("registry", "pending"),
            ("upload", "ready"),
            ("builtin", "ready"),
        ):
            async with engine.begin() as connection:
                await connection.execute(
                    insert_plugin,
                    {"name": f"acq-{source}-{state}", "source": source, "state": state},
                )

        with pytest.raises(IntegrityError):
            async with engine.begin() as connection:
                await connection.execute(
                    insert_plugin,
                    {"name": "acq-bad-source", "source": "ftp", "state": "ready"},
                )
        with pytest.raises(IntegrityError):
            async with engine.begin() as connection:
                await connection.execute(
                    insert_plugin,
                    {"name": "acq-bad-state", "source": "builtin", "state": "fetching"},
                )
    finally:
        await engine.dispose()


async def test_plugin_acquisition_backfills_existing_rows() -> None:
    """Plugins created before ``0008`` stay enableable: builtin and ready.

    The backfill is mandatory (catalog spec §5.1): without it the new
    ``pending`` default would make every existing grant un-enableable once
    the ready-only gate lands.
    """
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "0007")

    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    insert into plugins (
                        id, package_name, display_name, version, description,
                        bundle_patch, row_ids, status, created_at
                    ) values (
                        '00000000-0000-0000-0000-000000000003',
                        '@acme/pre-m6b', 'Legacy', '1.0.0', '',
                        '{}'::jsonb, '["row-legacy"]'::jsonb, 'active', now()
                    )
                    """
                )
            )
    finally:
        await engine.dispose()

    await asyncio.to_thread(command.upgrade, config, "head")

    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "select source_type, acquisition_state, registry_url, "
                    "registry_token_encrypted, storage_path, bundle_entry, checksum, "
                    "acquisition_stage, acquisition_log, error_detail, "
                    "acquisition_attempts, acquisition_started_at, pending_version, "
                    "staging_path from plugins where package_name = '@acme/pre-m6b'"
                )
            )
            assert tuple(result.one()) == (
                "builtin",
                "ready",
                None,
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                0,
                None,
                None,
                None,
            )
    finally:
        await engine.dispose()


async def test_teardown_recovers_from_a_failed_downgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing downgrade must still leave an empty schema for the next test."""
    config = _config()
    await asyncio.to_thread(command.upgrade, config, "head")
    assert len(await base_tables(TEST_DATABASE_URL)) > 1

    def explode(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated downgrade failure")

    monkeypatch.setattr(command, "downgrade", explode)
    with pytest.raises(AssertionError, match="force-reset"):
        await _cleanup_after_test()
    monkeypatch.undo()

    # The next test's preflight must see an empty schema.
    assert await base_tables(TEST_DATABASE_URL) == set()
