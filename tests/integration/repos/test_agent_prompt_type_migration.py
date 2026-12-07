"""Revision 4ca1afe3fb5f against a real Postgres: the ``agent`` prompt type."""

from __future__ import annotations

import asyncio
import uuid

import asyncpg
import pytest
import pytest_asyncio
from alembic import command
from services.persistence.schema import _PROMPT_TYPE_IN

from .conftest import _admin_dsn, _connect_admin
from .test_users_managed_by_config_migration import _alembic_config

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

REVISION = "4ca1afe3fb5f"
PREVIOUS = "d9e2e59a7a4e"

_INSERT_AGENT = "INSERT INTO prompts (id, prompt_type, name, content) VALUES ($1, 'agent', $1, 'Search first.')"


@pytest_asyncio.fixture(loop_scope="session")
async def previous_db():
    """An empty database migrated up to the revision before the one under test."""
    admin = await _connect_admin()
    if admin is None:
        pytest.skip("Postgres unreachable; set POSTGRES_TEST_ADMIN_DSN or start the rdb container.")
    name = f"openrag_agent_prompt_migration_{uuid.uuid4().hex[:8]}"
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
        # Also when the migration or the connection failed: the database exists.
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


async def test_upgrade_allows_agent_prompts_and_downgrade_removes_them(previous_db):
    conn, cfg = previous_db
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(_INSERT_AGENT, "before")

    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    await conn.execute(_INSERT_AGENT, "after")
    await conn.execute("INSERT INTO prompts (id, prompt_type, name, content) VALUES ('sys', 'sys_prompt', 's', 'x')")

    await asyncio.to_thread(command.downgrade, cfg, PREVIOUS)
    assert await conn.fetch("SELECT prompt_type FROM prompts ORDER BY id") == [("sys_prompt",)]
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(_INSERT_AGENT, "downgraded")

    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    await conn.execute(_INSERT_AGENT, "again")


async def test_upgrade_keeps_a_constraint_create_all_already_made(previous_db):
    conn, cfg = previous_db
    await conn.execute("ALTER TABLE prompts DROP CONSTRAINT ck_prompt_type")
    await conn.execute(f"ALTER TABLE prompts ADD CONSTRAINT ck_prompt_type CHECK ({_PROMPT_TYPE_IN})")
    await conn.execute(_INSERT_AGENT, "seeded")

    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    assert await conn.fetchval("SELECT count(*) FROM prompts WHERE prompt_type = 'agent'") == 1
