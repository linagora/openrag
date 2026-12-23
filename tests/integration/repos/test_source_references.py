"""Which uploaded originals the catalog still references, and the index behind it."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio
from alembic import command
from core.models.catalog import DocumentStatus, IndexationJob
from services.persistence.schema import KEYLESS_RELATIVE_SOURCE
from services.storage.postgres_store import PostgresStore

from .conftest import _admin_dsn, _connect_admin
from .test_users_managed_by_config_migration import _alembic_config

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

REVISION = "9ed228e7ea17"
PREVIOUS = "f4a5b6c7d8e9"


async def _add(
    store: PostgresStore, file_id: str, partition: str, source: str | None, object_key: str | None = None
) -> None:
    metadata = {"filename": f"{file_id}.pdf"}
    if source is not None:
        metadata["source"] = source
    if object_key is not None:
        metadata["object_key"] = object_key
    assert await store.document_repo.add_file_to_partition(file_id=file_id, partition=partition, file_metadata=metadata)


async def test_referenced_object_keys_names_the_keys_a_row_names(postgres_store):
    for partition in ("a", "b"):
        await postgres_store.partition_repo.create_partition(partition)
    await _add(postgres_store, "f1", "a", "/data/originals/k1.pdf", "originals/k1.pdf")
    # A copy made before copies got their own object names its source's key.
    await _add(postgres_store, "f1-copy", "b", "/data/originals/k1.pdf", "originals/k1.pdf")
    # A row written before keys were recorded names its file by its source.
    await _add(postgres_store, "f2", "a", "/data/2_notes.md")
    # A row's key wins over its source: this row names k3, not k4.
    await _add(postgres_store, "f3", "a", "/data/originals/k4.pdf", "originals/k3.pdf")
    await _add(postgres_store, "f4", "a", None)

    repo = postgres_store.document_repo
    sources = {
        "originals/k1.pdf": ["/data/originals/k1.pdf"],
        # On S3, the key and the data_dir path the object was copied from.
        "legacy/2_notes.md": ["legacy/2_notes.md", "/data/2_notes.md"],
        "originals/k3.pdf": ["/data/originals/k3.pdf"],
        "originals/k4.pdf": ["/data/originals/k4.pdf"],
        "originals/gone.pdf": ["/data/originals/gone.pdf"],
    }
    found = await repo.referenced_object_keys(sources)
    assert found == {"originals/k1.pdf", "legacy/2_notes.md", "originals/k3.pdf"}
    assert await repo.referenced_object_keys({}) == set()

    await repo.remove_file_from_partition("f1", "a")
    assert await repo.referenced_object_keys({"originals/k1.pdf": ["/x"]}) == {"originals/k1.pdf"}
    await repo.remove_file_from_partition("f1-copy", "b")
    assert await repo.referenced_object_keys({"originals/k1.pdf": ["/x"]}) == set()


async def test_list_partition_originals(postgres_store):
    for partition in ("a", "b"):
        await postgres_store.partition_repo.create_partition(partition)
    await _add(postgres_store, "f1", "a", "/data/originals/k1.pdf", "originals/k1.pdf")
    await _add(postgres_store, "f1-copy", "a", "/data/originals/k1.pdf", "originals/k1.pdf")
    await _add(postgres_store, "f2", "a", "/data/2_notes.md")
    await _add(postgres_store, "f3", "a", None)
    await _add(postgres_store, "g1", "b", "/data/3_other.pdf")

    def ordered(rows):
        return sorted(rows, key=lambda row: str(row["source"]))

    originals = await postgres_store.document_repo.list_partition_originals("a")
    assert ordered(originals) == [
        {"object_key": None, "source": "/data/2_notes.md"},
        {"object_key": "originals/k1.pdf", "source": "/data/originals/k1.pdf"},
    ]
    assert await postgres_store.document_repo.list_partition_originals("missing") == []
    # The same read on the connection a partition delete's lock holds.
    async with postgres_store.partition_repo.partition_operation_lock("a") as operation:
        assert ordered(await operation.list_partition_originals("a")) == ordered(originals)


async def test_list_file_locators_pages_through_every_file(postgres_store):
    for partition in ("a", "b"):
        await postgres_store.partition_repo.create_partition(partition)
    await _add(postgres_store, "f1", "b", "/data/originals/k1.pdf", "originals/k1.pdf")
    await _add(postgres_store, "f1", "a", "/data/originals/k0.pdf", "originals/k0.pdf")
    await _add(postgres_store, "f2", "a", "/data/2_notes.md")
    await _add(postgres_store, "f3", "a", None)
    repo = postgres_store.document_repo

    pages, after = [], None
    while page := await repo.list_file_locators(after=after, limit=2):
        pages.append(page)
        after = (page[-1]["file_id"], page[-1]["partition"])

    assert pages == [
        [
            {"file_id": "f1", "partition": "a", "object_key": "originals/k0.pdf", "source": "/data/originals/k0.pdf"},
            {"file_id": "f1", "partition": "b", "object_key": "originals/k1.pdf", "source": "/data/originals/k1.pdf"},
        ],
        [
            {"file_id": "f2", "partition": "a", "object_key": None, "source": "/data/2_notes.md"},
            {"file_id": "f3", "partition": "a", "object_key": None, "source": None},
        ],
    ]


async def test_count_unsettled_jobs(postgres_store):
    now = datetime.now(UTC)
    jobs = postgres_store.job_repo
    for status, age in [
        (DocumentStatus.QUEUED, 2),
        (DocumentStatus.SERIALIZING, 3),
        (DocumentStatus.COMPLETED, 3),
        (DocumentStatus.FAILED, 3),
        (DocumentStatus.CANCELLED, 3),
        (DocumentStatus.QUEUED, 0),
    ]:
        job = await jobs.upsert_job(IndexationJob(status=status))
        # The row takes the database's clock: age it by hand.
        await jobs.pool.execute("UPDATE jobs SET created_at = $1 WHERE id = $2", now - timedelta(days=age), job.id)
    assert await jobs.count_unsettled_jobs(created_before=now - timedelta(days=1)) == 2
    assert await jobs.count_unsettled_jobs(created_before=now - timedelta(days=5)) == 0


async def test_the_lookup_is_an_index_scan(postgres_store):
    await postgres_store.partition_repo.create_partition("a")
    await _add(postgres_store, "f1", "a", "/data/originals/k1.pdf", "originals/k1.pdf")
    async with postgres_store.document_repo.pool.acquire() as conn:
        async with conn.transaction():
            # The table is tiny, so tell the planner to avoid a sequential scan:
            # the plan then shows whether the query matches the index expressions.
            await conn.execute("SET LOCAL enable_seqscan = off")
            plan = await conn.fetch(
                "EXPLAIN SELECT DISTINCT file_metadata ->> 'object_key' AS object_key, "
                "file_metadata ->> 'source' AS source FROM files "
                "WHERE file_metadata ->> 'object_key' = ANY($1::text[]) "
                "OR (file_metadata ->> 'source' = ANY($2::text[]) AND file_metadata ->> 'object_key' IS NULL)",
                ["originals/k1.pdf"],
                ["/data/originals/k1.pdf"],
            )
    text = "\n".join(row[0] for row in plan)
    # Both sides by index: a row's key, and a row without one (which the
    # planner may find through either index).
    assert "ix_files_object_key" in text and "Seq Scan" not in text


async def test_the_lookup_of_keyless_relative_sources_is_an_index_scan(postgres_store):
    await postgres_store.partition_repo.create_partition("a")
    await _add(postgres_store, "f1", "a", "../data/1713700000000_a1b2_old.pdf")
    async with postgres_store.document_repo.pool.acquire() as conn:
        async with conn.transaction():
            # As above, the plan shows whether the query matches the index. But on a
            # nearly empty table ``ix_files_object_key`` can cost the same, by the
            # statistics other tests left: many keyless rows with an absolute source,
            # which only that index holds, make this one the cheaper.
            await conn.execute("SET LOCAL enable_seqscan = off")
            await conn.execute(
                "INSERT INTO files (file_id, partition_name, file_metadata) "
                "SELECT 'plan-' || n, 'a', json_build_object('source', '/data/' || n || '.pdf') "
                "FROM generate_series(1, 2000) AS n"
            )
            await conn.execute("ANALYZE files")
            plan = await conn.fetch(
                "EXPLAIN SELECT DISTINCT file_metadata ->> 'source' AS source FROM files "
                f"WHERE {KEYLESS_RELATIVE_SOURCE} "
                "AND regexp_replace(file_metadata ->> 'source', '^.*/', '') = ANY($1::text[])",
                ["1713700000000_a1b2_old.pdf"],
            )
    text = "\n".join(row[0] for row in plan)
    assert "ix_files_keyless_relative_source" in text and "Seq Scan" not in text


# --- the migration ------------------------------------------------------------------


@pytest_asyncio.fixture(loop_scope="session")
async def previous_db():
    """An empty database migrated up to the revision before the one under test."""
    admin = await _connect_admin()
    if admin is None:
        pytest.skip("Postgres unreachable; set POSTGRES_TEST_ADMIN_DSN or start the rdb container.")
    name = f"openrag_source_index_{uuid.uuid4().hex[:8]}"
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


async def _has_index(conn: asyncpg.Connection) -> bool:
    return bool(await conn.fetchval("SELECT to_regclass('public.ix_files_source') IS NOT NULL"))


async def test_upgrade_creates_the_index_and_downgrade_drops_it(previous_db):
    conn, cfg = previous_db
    assert not await _has_index(conn)
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    assert await _has_index(conn)
    await asyncio.to_thread(command.downgrade, cfg, PREVIOUS)
    assert not await _has_index(conn)
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    assert await _has_index(conn)


async def test_upgrade_leaves_an_index_create_all_already_made(previous_db):
    conn, cfg = previous_db
    await conn.execute("CREATE INDEX ix_files_source ON files ((file_metadata ->> 'source'))")
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    assert await _has_index(conn)
