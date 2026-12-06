"""Revision dea3780305d6 against a real Postgres: the usage ledger table."""

from __future__ import annotations

import asyncio
import uuid

import asyncpg
import pytest
import pytest_asyncio
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from services.persistence.schema import metadata
from sqlalchemy import create_engine

from .conftest import _admin_dsn, _connect_admin
from .test_similarity_threshold_migration import _alembic_config

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

PREVIOUS = "d9f1c27b5e40"
REVISION = "dea3780305d6"

ROW = (
    "INSERT INTO usage_ledger (user_id, bucket_start, operation, end_user, partition, model, unit, row_id) "
    "VALUES (1, '2026-12-07 08:10:00+00', $1, 'instance:a', 'a', 'm', $2, 'or-1')"
)


@pytest_asyncio.fixture(loop_scope="session")
async def previous_db():
    """An empty database migrated up to the revision before the one under test."""
    admin = await _connect_admin()
    if admin is None:
        pytest.skip("Postgres unreachable; set POSTGRES_TEST_ADMIN_DSN or start the rdb container.")
    name = f"openrag_usage_migration_{uuid.uuid4().hex[:8]}"
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()

    conn = None
    try:
        cfg = _alembic_config(name)
        await asyncio.to_thread(command.upgrade, cfg, PREVIOUS)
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


async def _has_table(conn: asyncpg.Connection) -> bool:
    return bool(await conn.fetchval("SELECT to_regclass('public.usage_ledger') IS NOT NULL"))


async def _indexes(conn: asyncpg.Connection) -> set[str]:
    rows = await conn.fetch(
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'usage_ledger'"
    )
    return {row["indexname"] for row in rows}


async def test_upgrade_creates_the_table_and_downgrade_drops_it(previous_db):
    conn, cfg = previous_db
    assert not await _has_table(conn)

    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    assert await _has_table(conn)
    assert await _indexes(conn) == {
        "usage_ledger_pkey",
        "ix_usage_ledger_user_bucket_row",
        "ix_usage_ledger_bucket_start",
    }
    await asyncio.to_thread(command.downgrade, cfg, PREVIOUS)
    assert not await _has_table(conn)
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    assert await _has_table(conn)


async def test_the_table_refuses_what_a_row_cannot_be(previous_db):
    conn, cfg = previous_db
    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    await conn.execute(ROW, "question", "")
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(ROW, "question", "")
    with pytest.raises(asyncpg.CheckViolationError, match="ck_usage_ledger_operation"):
        await conn.execute(ROW, "chat", "")
    with pytest.raises(asyncpg.CheckViolationError, match="ck_usage_ledger_unit"):
        await conn.execute(ROW, "question", "minute")
    row = await conn.fetchrow("SELECT end_user, input_tokens, units FROM usage_ledger")
    assert (row["input_tokens"], row["units"]) == (0, 0.0)


async def test_the_migration_builds_the_table_the_metadata_describes(previous_db):
    conn, cfg = previous_db
    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    def differences() -> list:
        engine = create_engine(cfg.get_main_option("sqlalchemy.url"))
        try:
            with engine.connect() as connection:
                context = MigrationContext.configure(
                    connection, opts={"compare_type": True, "compare_server_default": True}
                )
                return [diff for diff in compare_metadata(context, metadata) if "usage_ledger" in repr(diff)]
        finally:
            engine.dispose()

    assert await asyncio.to_thread(differences) == []


async def test_upgrade_leaves_a_table_create_all_already_made(previous_db):
    conn, cfg = previous_db

    def create_table() -> None:
        engine = create_engine(cfg.get_main_option("sqlalchemy.url"))
        try:
            metadata.tables["usage_ledger"].create(engine)
        finally:
            engine.dispose()

    await asyncio.to_thread(create_table)
    await conn.execute(ROW, "question", "")

    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    assert await conn.fetchval("SELECT count(*) FROM usage_ledger") == 1
    assert "ix_usage_ledger_user_bucket_row" in await _indexes(conn)
