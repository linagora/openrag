"""Revision d9e2e59a7a4e against a real Postgres: which preset fields and presets it removes."""

from __future__ import annotations

import asyncio
import json
import uuid

import asyncpg
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from services.persistence.connection import _ALEMBIC_INI, _MIGRATIONS_DIR
from services.persistence.preset_repo import _UPSERT_PRESET_SQL
from sqlalchemy import URL

from .conftest import _admin_dsn, _admin_dsn_parts, _connect_admin

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

REVISION = "d9e2e59a7a4e"
PREVIOUS = "d9f1c27b5e40"


def _alembic_config(database: str) -> Config:
    parts = _admin_dsn_parts()
    url = URL.create(
        "postgresql",
        username=str(parts["user"]),
        password=str(parts["password"]),
        host=str(parts["host"]),
        port=int(parts["port"]),
        database=database,
    ).render_as_string(hide_password=False)
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


@pytest_asyncio.fixture(loop_scope="session")
async def previous_db():
    """An empty database migrated up to the revision before the one under test."""
    admin = await _connect_admin()
    if admin is None:
        pytest.skip("Postgres unreachable; set POSTGRES_TEST_ADMIN_DSN or start the rdb container.")
    name = f"openrag_retriever_fields_migration_{uuid.uuid4().hex[:8]}"
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()

    cfg = _alembic_config(name)
    await asyncio.to_thread(command.upgrade, cfg, PREVIOUS)
    conn = await asyncpg.connect(_admin_dsn().rsplit("/", 1)[0] + f"/{name}")
    try:
        yield conn, cfg
    finally:
        await conn.close()
        admin = await _connect_admin()
        if admin is not None:
            try:
                await admin.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()",
                    name,
                )
                await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
            finally:
                await admin.close()


# (name, preset_type, config before the upgrade, config expected after it, or None if deleted)
PRESETS = [
    (
        "default",
        "retrieval",
        {"type": "single", "top_k": 50, "similarity_threshold": 0.6},
        {"top_k": 50, "similarity_threshold": 0.6},
    ),
    # No partition uses it: deleted.
    (
        "hyde",
        "retrieval",
        {"type": "hyde", "llm": "rewriter", "hyde_prompt_name": "h", "multi_query_prompt_name": "m", "top_k": 50},
        None,
    ),
    # A partition uses it: kept, without the removed fields.
    ("multiquery", "retrieval", {"type": "multiQuery", "top_k": 50}, {"top_k": 50}),
    ("clean", "retrieval", {"top_k": 20, "top_n": 5}, {"top_k": 20, "top_n": 5}),
    # An indexation preset is left alone, even with a removed field or a removed preset's name.
    (
        "default",
        "indexation",
        {"chunking": {"name": "recursive_splitter"}, "llm": "x"},
        {"chunking": {"name": "recursive_splitter"}, "llm": "x"},
    ),
    ("hyde", "indexation", {"chunking": {"name": "recursive_splitter"}}, {"chunking": {"name": "recursive_splitter"}}),
]


async def _presets(conn: asyncpg.Connection) -> dict[tuple[str, str], dict]:
    rows = await conn.fetch("SELECT name, preset_type, config FROM pipeline_presets")
    return {(r["name"], r["preset_type"]): json.loads(r["config"]) for r in rows}


async def test_upgrade_drops_the_removed_fields_and_unused_presets(previous_db):
    conn, cfg = previous_db
    for name, preset_type, config, _ in PRESETS:
        await conn.execute(
            "INSERT INTO pipeline_presets (name, preset_type, config) VALUES ($1, $2, $3::jsonb)",
            name,
            preset_type,
            json.dumps(config),
        )
    await conn.execute(
        "INSERT INTO partitions (partition, created_at, indexation_preset, retrieval_preset)"
        " VALUES ('on-multiquery', now(), 'hyde', 'multiquery')"
    )

    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    after = await _presets(conn)
    assert after == {
        (name, preset_type): expected for name, preset_type, _, expected in PRESETS if expected is not None
    }

    # The downgrade restores nothing, and upgrading again changes nothing.
    await asyncio.to_thread(command.downgrade, cfg, PREVIOUS)
    assert await _presets(conn) == after
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    assert await _presets(conn) == after


async def _wait_for_lock_waiters(conn: asyncpg.Connection, count: int) -> None:
    for _ in range(200):
        waiting = await conn.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        if waiting >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"expected {count} sessions waiting on a lock")


async def test_a_preset_edit_during_the_upgrade_does_not_deadlock_it(previous_db):
    """An edit of a preset the upgrade deletes locks its row, then the configuration
    revision; the upgrade takes the revision, then the rows. The upgrade must wait for
    the edit instead."""
    conn, cfg = previous_db
    await conn.execute(
        "INSERT INTO pipeline_presets (name, preset_type, config) VALUES ('hyde', 'retrieval', $1::jsonb)",
        json.dumps({"top_k": 50}),
    )
    # Holds the edit once it has locked its row, before the revision trigger runs.
    await conn.execute(
        """
        CREATE FUNCTION hold_preset_edit() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(1463);
            RETURN NULL;
        END;
        $$
        """
    )
    await conn.execute(
        "CREATE TRIGGER hold_preset_edit AFTER UPDATE ON pipeline_presets"
        " FOR EACH ROW WHEN (NEW.name = 'hyde') EXECUTE FUNCTION hold_preset_edit()"
    )
    await conn.execute("SELECT pg_advisory_lock(1463)")

    database = await conn.fetchval("SELECT current_database()")
    editor = await asyncpg.connect(_admin_dsn().rsplit("/", 1)[0] + f"/{database}")
    try:
        edit = asyncio.create_task(editor.execute(_UPSERT_PRESET_SQL, "hyde", "retrieval", json.dumps({"top_k": 40})))
        await _wait_for_lock_waiters(conn, 1)
        upgrade = asyncio.create_task(asyncio.to_thread(command.upgrade, cfg, REVISION))
        await _wait_for_lock_waiters(conn, 2)
        await conn.execute("SELECT pg_advisory_unlock(1463)")

        await asyncio.wait_for(edit, 30)
        await asyncio.wait_for(upgrade, 30)
    finally:
        await editor.close()

    # The edit committed first; the upgrade then deleted the preset, which no partition uses.
    assert await _presets(conn) == {}
