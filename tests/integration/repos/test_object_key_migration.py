"""The migration that records each file's ``object_key``: backfill, index, downgrade."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest
import pytest_asyncio
from alembic import command
from core.utils.object_keys import original_key

from .conftest import _admin_dsn, _connect_admin
from .test_users_managed_by_config_migration import _alembic_config

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

REVISION = "28e0fe341729"
PREVIOUS = "ab304ea03541"
DATA_DIR = Path("/srv/openrag/data")


@pytest_asyncio.fixture(loop_scope="session")
async def previous_db(monkeypatch):
    """An empty database migrated up to the revision before the one under test."""
    # The migration reads DATA_DIR from the configuration.
    monkeypatch.setattr("core.config.load_config", lambda: SimpleNamespace(paths=SimpleNamespace(data_dir=DATA_DIR)))
    admin = await _connect_admin()
    if admin is None:
        pytest.skip("Postgres unreachable; set POSTGRES_TEST_ADMIN_DSN or start the rdb container.")
    name = f"openrag_object_key_{uuid.uuid4().hex[:8]}"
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


async def _insert(conn: asyncpg.Connection, file_id: str, metadata: dict | None) -> None:
    await conn.execute("INSERT INTO partitions (partition, created_at) VALUES ('p', NOW()) ON CONFLICT DO NOTHING")
    await conn.execute(
        "INSERT INTO files (file_id, partition_name, file_metadata) VALUES ($1, 'p', $2::json)",
        file_id,
        json.dumps(metadata) if metadata is not None else None,
    )


async def _metadata(conn: asyncpg.Connection) -> dict[str, dict | None]:
    rows = await conn.fetch("SELECT file_id, file_metadata FROM files")
    return {row["file_id"]: json.loads(row["file_metadata"]) if row["file_metadata"] else None for row in rows}


INDEXES = ("ix_files_object_key", "ix_files_keyless_relative_source")


async def _has_index(conn: asyncpg.Connection) -> bool:
    """Whether both indexes are there; asserts it is never only one of them."""
    present = [bool(await conn.fetchval(f"SELECT to_regclass('public.{name}') IS NOT NULL")) for name in INDEXES]
    assert len(set(present)) == 1, present
    return present[0]


async def test_upgrade_records_the_key_of_each_file_the_store_keeps(previous_db):
    conn, cfg = previous_db
    new_upload = f"originals/cA/ZjE/{'0' * 32}.pdf"
    await _insert(conn, "legacy", {"source": f"{DATA_DIR}/1713700000000_a1b2_report.pdf", "filename": "report.pdf"})
    await _insert(conn, "new", {"source": f"{DATA_DIR}/{new_upload}"})
    await _insert(conn, "outside", {"source": "/tmp/index_url_download.pdf"})
    await _insert(conn, "hidden", {"source": f"{DATA_DIR}/.hidden"})
    await _insert(conn, "no-source", {"filename": "a.pdf"})
    await _insert(conn, "null", None)

    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    rows = await _metadata(conn)
    assert rows["legacy"] == {
        "source": f"{DATA_DIR}/1713700000000_a1b2_report.pdf",
        "filename": "report.pdf",
        "object_key": "legacy/1713700000000_a1b2_report.pdf",
    }
    assert rows["new"]["object_key"] == new_upload
    # What no key names gets none.
    for file_id in ("outside", "hidden", "no-source"):
        assert "object_key" not in rows[file_id]
    assert rows["null"] is None
    assert await _has_index(conn)


async def test_upgrade_records_the_key_of_a_relative_source_from_before_data_dir_was_resolved(
    previous_db, tmp_path, monkeypatch
):
    # Up to v1.1.7 a row recorded DATA_DIR joined to the name, unresolved:
    # "../data/<name>" with the default DATA_DIR, which the API resolved from
    # its working directory. The migration runs in that directory too.
    conn, cfg = previous_db
    (tmp_path / "app" / "openrag").mkdir(parents=True)
    data_dir = tmp_path / "app" / "data"
    data_dir.mkdir()
    monkeypatch.setattr("core.config.load_config", lambda: SimpleNamespace(paths=SimpleNamespace(data_dir=data_dir)))
    monkeypatch.chdir(tmp_path / "app" / "openrag")
    await _insert(conn, "relative", {"source": "../data/1700000000000_ab12_report.pdf"})
    await _insert(conn, "relative-outside", {"source": "../elsewhere/1700000000000_ab12_report.pdf"})

    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    rows = await _metadata(conn)
    assert rows["relative"]["object_key"] == "legacy/1700000000000_ab12_report.pdf"
    assert "object_key" not in rows["relative-outside"]


async def test_upgrade_replaces_or_removes_a_key_a_caller_set_before_it(previous_db):
    # The previous release didn't protect the key: an upload's or a metadata
    # update's caller could name another partition's file with it.
    conn, cfg = previous_db
    other = original_key("b", "f2", "1" * 32, ".pdf")
    await _insert(conn, "keyed", {"source": f"{DATA_DIR}/x.pdf", "object_key": other})
    await _insert(conn, "outside", {"source": "/tmp/index_url_download.pdf", "object_key": other})
    await _insert(conn, "no-source", {"filename": "a.pdf", "object_key": other})
    await _insert(conn, "null-key", {"source": "/tmp/y.pdf", "object_key": None})
    await _insert(conn, "number-key", {"source": f"{DATA_DIR}/z.pdf", "object_key": 7})
    await _insert(conn, "right-key", {"source": f"{DATA_DIR}/{other}", "object_key": other})

    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    rows = await _metadata(conn)
    assert rows["keyed"]["object_key"] == "legacy/x.pdf"
    assert rows["number-key"]["object_key"] == "legacy/z.pdf"
    assert rows["right-key"]["object_key"] == other
    for file_id in ("outside", "no-source", "null-key"):
        assert "object_key" not in rows[file_id]
    assert rows["no-source"] == {"filename": "a.pdf"}


async def test_upgrade_goes_through_every_batch(previous_db):
    conn, cfg = previous_db
    count = 2 * 1000 + 5  # three batches
    await conn.execute("INSERT INTO partitions (partition, created_at) VALUES ('p', NOW())")
    await conn.executemany(
        "INSERT INTO files (file_id, partition_name, file_metadata) VALUES ($1, 'p', $2::json)",
        [
            (f"f{n}", json.dumps({"source": f"{DATA_DIR}/{n}.pdf", "object_key": "legacy/other.pdf"}))
            for n in range(count)
        ],
    )

    await asyncio.to_thread(command.upgrade, cfg, REVISION)

    keys = {file_id: row["object_key"] for file_id, row in (await _metadata(conn)).items()}
    assert keys == {f"f{n}": f"legacy/{n}.pdf" for n in range(count)}


async def test_downgrade_goes_through_every_batch(previous_db):
    conn, cfg = previous_db
    count = 2 * 1000 + 5  # three batches
    await conn.execute("INSERT INTO partitions (partition, created_at) VALUES ('p', NOW())")
    await conn.executemany(
        "INSERT INTO files (file_id, partition_name, file_metadata) VALUES ($1, 'p', $2::json)",
        [(f"f{n}", json.dumps({"source": f"{DATA_DIR}/{n}.pdf"})) for n in range(count)],
    )
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    # A JSON null is removed too.
    await conn.execute(
        "UPDATE files SET file_metadata = (file_metadata::jsonb || '{\"object_key\": null}')::json WHERE file_id = 'f7'"
    )

    await asyncio.to_thread(command.downgrade, cfg, PREVIOUS)

    rows = await _metadata(conn)
    assert len(rows) == count
    assert all("object_key" not in row for row in rows.values())


async def test_downgrade_removes_every_key_and_a_new_upgrade_records_them_again(previous_db):
    conn, cfg = previous_db
    await _insert(conn, "legacy", {"source": f"{DATA_DIR}/1713700000000_a1b2_report.pdf"})
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    # As a metadata update under the previous release could set it.
    await conn.execute(
        'UPDATE files SET file_metadata = (file_metadata::jsonb || \'{"object_key": "legacy/other.pdf"}\')::json'
    )

    # As upgrading.md runs it: relative to this revision, whatever its parent.
    await asyncio.to_thread(command.downgrade, cfg, f"{REVISION}-1")
    assert await conn.fetchval("SELECT version_num FROM alembic_version") == PREVIOUS
    assert "object_key" not in (await _metadata(conn))["legacy"]
    assert not await _has_index(conn)

    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    assert (await _metadata(conn))["legacy"]["object_key"] == "legacy/1713700000000_a1b2_report.pdf"
    assert await _has_index(conn)


async def test_upgrade_leaves_an_index_create_all_already_made(previous_db):
    conn, cfg = previous_db
    await conn.execute("CREATE INDEX ix_files_object_key ON files ((file_metadata ->> 'object_key'))")
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    assert await _has_index(conn)
