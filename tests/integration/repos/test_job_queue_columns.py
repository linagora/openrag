"""Postgres coverage for indexing job storage shared by Ray and the queue."""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio
from alembic import command
from core.models.catalog import QUEUE_LANES, DocumentStatus, IndexationJob
from services.persistence.schema import metadata
from sqlalchemy import CheckConstraint, create_engine

from .conftest import _admin_dsn, _connect_admin
from .test_similarity_threshold_migration import _alembic_config

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

PREVIOUS = "9ed228e7ea17"
REVISION = "a9e3b2c4d5f6"
# 3b-2: the recovery columns and the per-partition claim indexes.
RECOVERY_PREVIOUS = "591ae1b145c9"
RECOVERY_REVISION = "293276cf64bc"
RECOVERY_INDEXES = {
    "ix_jobs_queue_partition_claim",
    "ix_jobs_queue_partition_turn",
    "ix_jobs_queue_running_partition",
    "ix_jobs_queue_callback_token",
    "ix_jobs_queue_vector_removal",
    "ix_jobs_queue_unfinished_partition",
}
RECOVERY_COLUMNS = {"failures", "first_failed_at", "run_alone", "error_code", "claimed_at", "vector_removal_pending"}


@pytest_asyncio.fixture(loop_scope="session")
async def migration_database():
    admin = await _connect_admin()
    assert admin is not None
    name = f"openrag_queue_migration_{uuid.uuid4().hex[:8]}"
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        cfg = _alembic_config(name)
        dsn = _admin_dsn().rsplit("/", 1)[0] + f"/{name}"
        yield cfg, dsn
    finally:
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            await admin.close()


async def _queue_indexes(conn: asyncpg.Connection) -> dict[str, str]:
    rows = await conn.fetch(
        """
        SELECT indexname, indexdef FROM pg_indexes
        WHERE schemaname = 'public' AND tablename = 'jobs' AND indexname LIKE 'ix_jobs_queue_%'
        """
    )
    return {row["indexname"]: row["indexdef"] for row in rows}


async def test_upgrade_downgrade_upgrade_preserves_ray_jobs(migration_database):
    cfg, dsn = migration_database
    await asyncio.to_thread(command.upgrade, cfg, PREVIOUS)
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("INSERT INTO jobs (id, partition, status) VALUES ('old-ray', 'default', 'QUEUED')")
        await conn.execute("INSERT INTO partitions (partition, created_at) VALUES ('queue-test', now())")
        await conn.execute("INSERT INTO files (file_id, partition_name) VALUES ('existing-file', 'queue-test')")
        await asyncio.to_thread(command.upgrade, cfg, REVISION)

        row = await conn.fetchrow(
            "SELECT lane, attempt, max_attempts, cancel_requested, available_at FROM jobs WHERE id = 'old-ray'"
        )
        assert row is not None
        assert (row["lane"], row["attempt"], row["max_attempts"], row["cancel_requested"]) == (None, 0, 3, False)
        assert row["available_at"] is not None
        assert await conn.fetchrow("SELECT indexed_by_job FROM files WHERE file_id = 'existing-file'") == (None,)
        await conn.execute("UPDATE files SET indexed_by_job = 'queue-job' WHERE file_id = 'existing-file'")
        assert await conn.fetchval("SELECT indexed_by_job FROM files WHERE file_id = 'existing-file'") == "queue-job"
        indexes = await _queue_indexes(conn)
        assert "(lane, priority DESC, available_at)" in indexes["ix_jobs_queue_claim"]
        assert "QUEUED" in indexes["ix_jobs_queue_claim"]
        assert "lane IS NOT NULL" in indexes["ix_jobs_queue_claim"]
        assert "lane IS NOT NULL" in indexes["ix_jobs_queue_running_user"]
        assert "(lane, user_id, priority DESC, created_at, id)" in indexes["ix_jobs_queue_user_claim"]
        assert "QUEUED" in indexes["ix_jobs_queue_user_claim"]
        options = await conn.fetchval("SELECT reloptions FROM pg_class WHERE oid = 'jobs'::regclass")
        assert {"fillfactor=80", "autovacuum_vacuum_scale_factor=0.01"} <= set(options)

        await asyncio.to_thread(command.downgrade, cfg, PREVIOUS)
        assert not await _queue_indexes(conn)
        assert await conn.fetchval("SELECT status FROM jobs WHERE id = 'old-ray'") == "QUEUED"
        with pytest.raises(asyncpg.UndefinedColumnError):
            await conn.fetchval("SELECT lane FROM jobs")
        with pytest.raises(asyncpg.UndefinedColumnError):
            await conn.fetchval("SELECT indexed_by_job FROM files")

        await asyncio.to_thread(command.upgrade, cfg, REVISION)
        assert await _queue_indexes(conn) == indexes
        assert await conn.fetchval("SELECT lane FROM jobs WHERE id = 'old-ray'") is None
        assert await conn.fetchrow("SELECT indexed_by_job FROM files WHERE file_id = 'existing-file'") == (None,)
    finally:
        await conn.close()


async def test_lane_constraint_accepts_known_lanes_and_null_after_migration(migration_database):
    cfg, dsn = migration_database
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    conn = await asyncpg.connect(dsn)
    try:
        insert = "INSERT INTO jobs (id, partition, status, lane) VALUES ($1, 'default', 'QUEUED', $2)"
        for lane in (None, "cpu", "gpu-marker", "gpu-docling", "remote"):
            await conn.execute(insert, f"job-{lane}", lane)
        with pytest.raises(asyncpg.CheckViolationError, match="ck_jobs_lane"):
            await conn.execute(insert, "job-legacy-gpu", "gpu")
        with pytest.raises(asyncpg.CheckViolationError, match="ck_jobs_lane"):
            await conn.execute(insert, "job-whisper", "gpu-whisper")
        with pytest.raises(asyncpg.CheckViolationError, match="ck_jobs_lane"):
            await conn.execute(insert, "job-unknown", "unknown")
        assert await conn.fetchval(
            "SELECT convalidated FROM pg_constraint WHERE conrelid = 'jobs'::regclass AND conname = 'ck_jobs_lane'"
        )
    finally:
        await conn.close()


async def test_upgrade_after_metadata_created_columns_and_indexes(migration_database):
    cfg, dsn = migration_database

    def create_schema() -> None:
        engine = create_engine(cfg.get_main_option("sqlalchemy.url"))
        try:
            metadata.create_all(engine)
        finally:
            engine.dispose()

    await asyncio.to_thread(create_schema)
    # create_all builds today's schema; the newest queue migration must then
    # be a no-op (CLAUDE.md, "Alembic Migration Idempotency").
    await asyncio.to_thread(command.stamp, cfg, RECOVERY_PREVIOUS)
    conn = await asyncpg.connect(dsn)
    try:
        indexes_before = await _queue_indexes(conn)
        assert set(indexes_before) == RECOVERY_INDEXES | {"ix_jobs_queue_claim", "ix_jobs_queue_running_user"}
        await conn.execute(
            "INSERT INTO jobs (id, partition, status, lane) VALUES ('existing', 'default', 'QUEUED', 'cpu')"
        )
        with pytest.raises(asyncpg.CheckViolationError, match="ck_jobs_lane"):
            await conn.execute("UPDATE jobs SET lane = 'unknown' WHERE id = 'existing'")
        await asyncio.to_thread(command.upgrade, cfg, RECOVERY_REVISION)
        assert await _queue_indexes(conn) == indexes_before
        assert await conn.fetchval("SELECT lane FROM jobs WHERE id = 'existing'") == "cpu"
    finally:
        await conn.close()


CLEANUP_REVISION = "ab304ea03541"
CLEANUP_PARENT = "d9e2e59a7a4e"
_OBJECT_KEY_INDEXES = {
    "queue_superseded_uploads": "ix_queue_superseded_uploads_object_key",
    "jobs": "ix_jobs_object_key",
}


async def _object_key_indexes(conn: asyncpg.Connection) -> dict[str, str]:
    rows = await conn.fetch(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = ANY($1::text[])",
        list(_OBJECT_KEY_INDEXES.values()),
    )
    return {row["indexname"]: row["indexdef"] for row in rows}


def _assert_object_key_indexes(indexes: dict[str, str]) -> None:
    assert set(indexes) == set(_OBJECT_KEY_INDEXES.values())
    assert "(object_key)" in indexes["ix_queue_superseded_uploads_object_key"]
    assert "(object_key) WHERE (lane IS NOT NULL)" in indexes["ix_jobs_object_key"]


async def test_superseded_upload_cleanup_migration_backfills_pending_uploads(migration_database):
    cfg, dsn = migration_database
    await asyncio.to_thread(command.upgrade, cfg, CLEANUP_PARENT)
    conn = await asyncpg.connect(dsn)
    try:
        # Only a queue job cancelled by a supersession, whose successor staged
        # another key (or is gone), leaves an object nothing will read.
        await conn.execute(
            """
            INSERT INTO jobs (id, partition, status, lane, object_key, superseded_by)
            VALUES ('superseded', 'default', 'CANCELLED', 'cpu', 'uploads/old', 'pending'),
                   ('pending', 'default', 'QUEUED', 'cpu', 'uploads/new', NULL),
                   ('successor-purged', 'default', 'CANCELLED', 'cpu', 'uploads/purged', 'gone'),
                   ('same-key', 'default', 'CANCELLED', 'cpu', 'uploads/shared', 'same-key-successor'),
                   ('same-key-successor', 'default', 'QUEUED', 'cpu', 'uploads/shared', NULL),
                   ('ray', 'default', 'CANCELLED', NULL, 'uploads/ray', 'pending'),
                   ('not-cancelled', 'default', 'QUEUED', 'cpu', 'uploads/queued', 'pending'),
                   ('no-key', 'default', 'CANCELLED', 'cpu', NULL, 'pending'),
                   ('cancelled', 'default', 'CANCELLED', 'cpu', 'uploads/cancelled', NULL)
            """
        )
        for _ in range(2):
            await asyncio.to_thread(command.upgrade, cfg, "head")
            records = await conn.fetch("SELECT job_id, object_key FROM queue_superseded_uploads ORDER BY job_id")
            assert [tuple(record) for record in records] == [
                ("successor-purged", "uploads/purged"),
                ("superseded", "uploads/old"),
            ]
            _assert_object_key_indexes(await _object_key_indexes(conn))
            await asyncio.to_thread(command.downgrade, cfg, CLEANUP_PARENT)
            assert await conn.fetchval("SELECT to_regclass('queue_superseded_uploads')") is None
            assert await _object_key_indexes(conn) == {}
    finally:
        await conn.close()


async def test_object_key_indexes_on_a_database_created_from_the_models(migration_database):
    # create_all builds the current models at startup, then alembic runs over
    # them: the indexes must come out the same, and the upgrade must skip them.
    cfg, dsn = migration_database
    engine = create_engine(cfg.get_main_option("sqlalchemy.url"))
    try:
        await asyncio.to_thread(metadata.create_all, engine)
    finally:
        engine.dispose()
    conn = await asyncpg.connect(dsn)
    try:
        created = await _object_key_indexes(conn)
        _assert_object_key_indexes(created)
        await asyncio.to_thread(command.stamp, cfg, CLEANUP_PARENT)
        await asyncio.to_thread(command.upgrade, cfg, CLEANUP_REVISION)
        assert await conn.fetchval("SELECT version_num FROM alembic_version") == CLEANUP_REVISION
        assert await _object_key_indexes(conn) == created
    finally:
        await conn.close()


async def test_upgrade_rebuilds_an_invalid_queue_index(migration_database):
    cfg, dsn = migration_database
    await asyncio.to_thread(command.upgrade, cfg, PREVIOUS)
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO jobs (id, partition, status) VALUES "
            "('first', 'default', 'QUEUED'), ('second', 'default', 'QUEUED')"
        )
        # A failed concurrent build leaves an invalid catalog entry. Use a
        # uniqueness failure to produce one without timing a cancellation.
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute("CREATE UNIQUE INDEX CONCURRENTLY ix_jobs_queue_claim ON jobs (status)")
        validity_sql = "SELECT indisvalid FROM pg_index WHERE indexrelid = 'ix_jobs_queue_claim'::regclass"
        assert await conn.fetchval(validity_sql) is False

        await asyncio.to_thread(command.upgrade, cfg, REVISION)

        assert await conn.fetchval(validity_sql) is True
        assert "(lane, priority DESC, available_at)" in (await _queue_indexes(conn))["ix_jobs_queue_claim"]
    finally:
        await conn.close()


async def test_ray_upsert_rejects_queue_jobs_and_leaves_existing_queue_rows_alone(postgres_store, monkeypatch):
    repo = postgres_store.job_repo
    with pytest.raises(ValueError, match="enqueue"):
        await repo.upsert_job(IndexationJob(id="queue", lane="gpu-marker"))
    assert await repo.get_job("queue") is None

    await repo.pool.execute(
        """INSERT INTO jobs (id, partition, status, lane, payload)
           VALUES ('queue', 'default', 'QUEUED', 'gpu-marker', '{"private": true}')"""
    )
    with pytest.raises(ValueError, match="enqueue"):
        await repo.upsert_job(IndexationJob(id="queue", status=DocumentStatus.FAILED))
    row_to_job = repo._row_to_job

    def assert_public_projection(row):
        assert "payload" not in row.keys()
        return row_to_job(row)

    monkeypatch.setattr(repo, "_row_to_job", assert_public_projection)
    assert await repo.get_jobs(["queue"])
    assert await repo.list_jobs()
    assert await repo.list_jobs_by_stage_order()
    assert await repo.list_task_page_by_stage_order(
        actor_overlays=[("actor-only", DocumentStatus.QUEUED.value, datetime.now(UTC))]
    )
    fetched = await repo.get_job("queue")
    assert fetched is not None
    assert fetched.lane == "gpu-marker"
    assert fetched.status == DocumentStatus.QUEUED
    assert "payload" not in fetched.model_dump()


async def test_migrated_queue_constraints_match_application(migration_database):
    cfg, dsn = migration_database
    await asyncio.to_thread(command.upgrade, cfg, REVISION)
    conn = await asyncpg.connect(dsn)
    try:
        ddl = await conn.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'jobs'::regclass AND conname = 'ck_jobs_lane'"
        )
        constraint = next(
            c
            for c in metadata.tables["jobs"].constraints
            if isinstance(c, CheckConstraint) and c.name == "ck_jobs_lane"
        )
        assert tuple(re.findall(r"'([^']+)'", ddl)) == QUEUE_LANES
        assert tuple(re.findall(r"'([^']+)'", str(constraint.sqltext))) == QUEUE_LANES
        for column, value, name in (
            ("attempt", -1, "ck_jobs_attempt"),
            ("max_attempts", 0, "ck_jobs_max_attempts"),
        ):
            with pytest.raises(asyncpg.CheckViolationError, match=name):
                await conn.execute(
                    f"INSERT INTO jobs (id, partition, status, {column}) VALUES ('invalid', 'default', 'QUEUED', $1)",
                    value,
                )
    finally:
        await conn.close()


async def test_ray_reconciler_leaves_queued_and_running_queue_jobs_alone(postgres_store):
    repo = postgres_store.job_repo
    jobs = [
        IndexationJob(id="ray-orphan"),
        IndexationJob(id="ray-active"),
        IndexationJob(id="ray-settled", status=DocumentStatus.COMPLETED),
        IndexationJob(id="queue-waiting", lane="cpu"),
        IndexationJob(id="queue-running", lane="gpu-docling", status=DocumentStatus.SERIALIZING),
    ]
    for job in jobs:
        if job.lane is None:
            await repo.upsert_job(job)
        else:
            await repo.pool.execute(
                "INSERT INTO jobs (id, partition, status, lane) VALUES ($1, 'default', $2, $3)",
                job.id,
                job.status.value,
                job.lane,
            )
    cutoff = datetime.now(UTC) - timedelta(minutes=5)
    await postgres_store.job_repo.pool.execute("UPDATE jobs SET updated_at = $1", cutoff - timedelta(seconds=1))
    failed = await repo.fail_orphaned_jobs(active_ids=["ray-active"], error="restart", before=cutoff)

    assert failed == 1
    assert {job.id: job.status for job in await repo.get_jobs([job.id for job in jobs])} == {
        "ray-orphan": DocumentStatus.FAILED,
        "ray-active": DocumentStatus.QUEUED,
        "ray-settled": DocumentStatus.COMPLETED,
        "queue-waiting": DocumentStatus.QUEUED,
        "queue-running": DocumentStatus.SERIALIZING,
    }


async def _job_columns(conn: asyncpg.Connection) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'jobs' AND column_name = ANY($1)",
        list(RECOVERY_COLUMNS),
    )
    return {row["column_name"] for row in rows}


async def test_recovery_migration_upgrades_downgrades_and_upgrades_again(migration_database):
    cfg, dsn = migration_database
    await asyncio.to_thread(command.upgrade, cfg, RECOVERY_PREVIOUS)
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO jobs (id, partition, status, lane, attempt) VALUES ('kept', 'default', 'QUEUED', 'cpu', 2)"
        )
        assert "ix_jobs_queue_user_claim" in await _queue_indexes(conn)
        for _ in range(2):
            await asyncio.to_thread(command.upgrade, cfg, RECOVERY_REVISION)
            assert await _job_columns(conn) == RECOVERY_COLUMNS
            indexes = set(await _queue_indexes(conn))
            assert RECOVERY_INDEXES <= indexes
            # The claim walks partitions now (P7): the per-user index goes.
            assert "ix_jobs_queue_user_claim" not in indexes
            row = await conn.fetchrow("SELECT attempt, failures, run_alone, error_code FROM jobs WHERE id = 'kept'")
            assert tuple(row) == (2, 0, False, None)
            assert not await conn.fetchval("SELECT vector_removal_pending FROM jobs WHERE id = 'kept'")

            await asyncio.to_thread(command.downgrade, cfg, RECOVERY_PREVIOUS)
            assert await _job_columns(conn) == set()
            indexes = set(await _queue_indexes(conn))
            assert not RECOVERY_INDEXES & indexes
            assert "ix_jobs_queue_user_claim" in indexes
            assert await conn.fetchval("SELECT attempt FROM jobs WHERE id = 'kept'") == 2
    finally:
        await conn.close()


VECTOR_WRITES_REVISION = "c4e8a1f7d352"
VECTOR_WRITES_PARENT = "335031c96fd2"


async def _vector_writes_table(conn: asyncpg.Connection) -> tuple[list[tuple], dict[str, str]]:
    columns = await conn.fetch(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_name = 'queue_vector_writes' ORDER BY ordinal_position"
    )
    indexes = await conn.fetch(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'queue_vector_writes'"
    )
    return [tuple(column) for column in columns], {row["indexname"]: row["indexdef"] for row in indexes}


async def test_the_vector_writes_migration_builds_what_the_models_do(migration_database):
    """Up, down and up again, then over a database create_all already built: one same table."""
    cfg, dsn = migration_database
    await asyncio.to_thread(command.upgrade, cfg, VECTOR_WRITES_PARENT)
    conn = await asyncpg.connect(dsn)
    engine = create_engine(cfg.get_main_option("sqlalchemy.url"))
    try:
        for _ in range(2):
            await asyncio.to_thread(command.upgrade, cfg, VECTOR_WRITES_REVISION)
            migrated = await _vector_writes_table(conn)
            assert len(migrated[0]) == 5 and len(migrated[1]) == 3
            await asyncio.to_thread(command.downgrade, cfg, VECTOR_WRITES_PARENT)
            assert await _vector_writes_table(conn) == ([], {})

        await asyncio.to_thread(metadata.create_all, engine)
        assert await _vector_writes_table(conn) == migrated
        await asyncio.to_thread(command.upgrade, cfg, VECTOR_WRITES_REVISION)
        assert await _vector_writes_table(conn) == migrated
    finally:
        engine.dispose()
        await conn.close()
