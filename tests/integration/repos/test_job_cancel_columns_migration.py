"""The queue job columns (`cancel_reason`, `partition_id`, `workspace_attachment`) against Postgres: down and up again, and the same schema
whether Alembic or `create_all` builds it."""

from __future__ import annotations

import asyncio
import uuid

import asyncpg
import pytest
import pytest_asyncio
from alembic import command

from .conftest import _admin_dsn, _connect_admin
from .test_users_managed_by_config_migration import _alembic_config

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

BEFORE = "e4e31f11a82d"
# The head: the jobs table compared with ``schema.py`` must have every column the later migrations add.
AFTER = "7c3e9a1b5d20"

_COLUMNS_SQL = """
SELECT column_name, data_type, is_nullable, column_default
  FROM information_schema.columns
 WHERE table_schema = 'public' AND table_name = $1
 ORDER BY column_name
"""


@pytest_asyncio.fixture(loop_scope="session")
async def migrated_db():
    admin = await _connect_admin()
    if admin is None:
        pytest.skip("Postgres unreachable")
    name = f"openrag_cancel_cols_{uuid.uuid4().hex[:8]}"
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    conn = None
    try:
        cfg = _alembic_config(name)
        await asyncio.to_thread(command.upgrade, cfg, BEFORE)
        conn = await asyncpg.connect(_admin_dsn().rsplit("/", 1)[0] + f"/{name}")
        yield conn, cfg
    finally:
        if conn is not None:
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


async def _job_columns(conn) -> set[str]:
    return {row["column_name"] for row in await conn.fetch(_COLUMNS_SQL, "jobs")}


async def test_the_cancel_columns_go_up_down_and_up_again(migrated_db):
    """Both migrations are guarded by an existence check, in upgrade and downgrade alike."""
    conn, cfg = migrated_db
    assert {"cancel_reason", "partition_id", "workspace_attachment"}.isdisjoint(await _job_columns(conn))

    await asyncio.to_thread(command.upgrade, cfg, AFTER)
    assert {"cancel_reason", "partition_id", "workspace_attachment"} <= await _job_columns(conn)

    await asyncio.to_thread(command.downgrade, cfg, BEFORE)
    assert {"cancel_reason", "partition_id", "workspace_attachment"}.isdisjoint(await _job_columns(conn))

    await asyncio.to_thread(command.upgrade, cfg, AFTER)
    assert {"cancel_reason", "partition_id", "workspace_attachment"} <= await _job_columns(conn)


async def _create_all_columns(table: str) -> list[tuple]:
    """The table as ``schema.py`` defines it, built by ``metadata.create_all`` in a fresh database."""
    from services.persistence.schema import metadata
    from sqlalchemy import create_engine

    admin = await _connect_admin()
    name = f"openrag_cancel_cols_model_{uuid.uuid4().hex[:8]}"
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    try:
        engine = create_engine(_alembic_config(name).get_main_option("sqlalchemy.url"))
        try:
            await asyncio.to_thread(metadata.create_all, engine)
        finally:
            engine.dispose()
        conn = await asyncpg.connect(_admin_dsn().rsplit("/", 1)[0] + f"/{name}")
        try:
            return [tuple(row) for row in await conn.fetch(_COLUMNS_SQL, table)]
        finally:
            await conn.close()
    finally:
        admin = await _connect_admin()
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await admin.close()


@pytest.mark.parametrize("table", ["jobs", "partitions"])
async def test_the_migrations_build_the_tables_schema_py_defines(migrated_db, table):
    """The migrations and ``schema.py`` must agree on the columns these migrations add (names, types, nullability,
    defaults): the repositories are written against the second, a deployment runs the first."""
    conn, cfg = migrated_db
    await asyncio.to_thread(command.upgrade, cfg, AFTER)
    migrated = [tuple(row) for row in await conn.fetch(_COLUMNS_SQL, table)]
    assert migrated == await _create_all_columns(table)


async def test_user_queue_limit_upgrade_and_rollback(migrated_db):
    conn, cfg = migrated_db
    await asyncio.to_thread(command.upgrade, cfg, "a48c6a902df3")
    uid = await conn.fetchval(
        "INSERT INTO users (display_name, is_admin, file_count, created_at) VALUES ('old', false, 0, now()) RETURNING id"
    )
    for _ in range(2):
        await asyncio.to_thread(command.upgrade, cfg, "b86d90f731ac")
        assert await conn.fetchval("SELECT unfinished_jobs_limit IS NULL FROM users WHERE id=$1", uid)
        await asyncio.to_thread(command.downgrade, cfg, "a48c6a902df3")
        assert "unfinished_jobs_limit" not in {r["column_name"] for r in await conn.fetch(_COLUMNS_SQL, "users")}


async def _has_index(conn, name: str) -> bool:
    return await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = $1)", name)


async def test_the_ray_callback_index_goes_up_down_and_up_again(migrated_db):
    """Guarded both ways, like every migration: create_all may have built it first (#1535)."""
    conn, cfg = migrated_db
    await asyncio.to_thread(command.upgrade, cfg, "335031c96fd2")
    assert not await _has_index(conn, "ix_jobs_ray_callback")

    for _ in range(2):
        await asyncio.to_thread(command.upgrade, cfg, "7c3e9a1b5d20")
        assert await _has_index(conn, "ix_jobs_ray_callback")
        await asyncio.to_thread(command.downgrade, cfg, "335031c96fd2")
        assert not await _has_index(conn, "ix_jobs_ray_callback")

    # Already there, as create_all leaves it: the upgrade keeps it.
    await conn.execute(
        "CREATE INDEX ix_jobs_ray_callback ON jobs (completed_at, id) WHERE lane IS NULL AND payload ? 'callback_url'"
    )
    await asyncio.to_thread(command.upgrade, cfg, "7c3e9a1b5d20")
    assert await _has_index(conn, "ix_jobs_ray_callback")
