"""Revision e6b2f0d47c19 against a real Postgres: blank user emails become NULL, the others stay."""

from __future__ import annotations

import asyncio
import uuid

import asyncpg
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from services.persistence.connection import _ALEMBIC_INI, _MIGRATIONS_DIR
from sqlalchemy import URL

from .conftest import _admin_dsn, _admin_dsn_parts, _connect_admin

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

REVISION = "e6b2f0d47c19"
PREVIOUS = "7a1c3e5b9d20"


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
    name = f"openrag_blank_emails_migration_{uuid.uuid4().hex[:8]}"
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


async def _emails(conn: asyncpg.Connection) -> dict[str, str | None]:
    return {row["display_name"]: row["email"] for row in await conn.fetch("SELECT display_name, email FROM users")}


async def test_upgrade_clears_blank_emails_only(previous_db):
    conn, cfg = previous_db
    blank = {"empty": "", "spaces": "  ", "tab": "\t", "newline": " \r\n", "wide": "\u00a0\u3000"}
    before = {**blank, "none": None, "jeanne": "jeanne@example.org", "padded": "\tada@example.org "}
    for name, email in before.items():
        await conn.execute(
            "INSERT INTO users (display_name, email, is_admin, file_count, created_at) VALUES ($1, $2, false, 0, now())",
            name,
            email,
        )

    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    after = await _emails(conn)
    assert after == {**before, **dict.fromkeys(blank)}

    # The downgrade restores nothing, and upgrading again changes nothing.
    await asyncio.to_thread(command.downgrade, cfg, PREVIOUS)
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    assert await _emails(conn) == after
