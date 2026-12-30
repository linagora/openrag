"""The orphan sweep's view of a file (``get_sweep_states``) against a real Postgres."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from core.models.catalog import TERMINAL_TASK_STATES, DocumentRecord, DocumentStatus, FileFenceKind, IndexationJob
from core.utils.exceptions import FileFenceLostError
from services.persistence.document_repo import _require_file_fence
from services.storage.orphan_sweep import sweep_partition

from .test_file_fences import _wait_until_blocked_by

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

PARTITION = "swept"
OTHER = "other"
HOUR = 3600.0


@pytest_asyncio.fixture(loop_scope="session")
async def store(postgres_store):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await postgres_store.partition_repo.create_partition(OTHER)
    return postgres_store


async def _states(store, *keys, stale=HOUR, drop=True):
    return await store.document_repo.get_sweep_states(set(keys), stale_fence_seconds=stale, drop_stale_fences=drop)


async def _catalog_row(store, file_id, partition=PARTITION):
    await store.document_repo.create_document(
        DocumentRecord(id=file_id, file_id=file_id, partition=partition, filename=f"{file_id}.txt")
    )


async def _fence(store, file_id, *, expired_seconds_ago=None, kind=FileFenceKind.INDEX, holder_id=None):
    holder_id = holder_id or uuid.uuid4().hex
    await store.file_fence_repo.acquire(
        partition=PARTITION, file_id=file_id, kind=kind, holder_id=holder_id, ttl_seconds=HOUR
    )
    if expired_seconds_ago is not None:
        await store.pool.execute(
            "UPDATE file_fences SET expires_at = now() - make_interval(secs => $3)"
            " WHERE partition_name = $1 AND file_id = $2",
            PARTITION,
            file_id,
            float(expired_seconds_ago),
        )
    return holder_id


async def _queue_job(store, file_id, status, job_id=None):
    job_id = job_id or uuid.uuid4().hex
    await store.pool.execute(
        "INSERT INTO jobs (id, status, partition, file_id, lane) VALUES ($1, $2, $3, $4, 'cpu')",
        job_id,
        status.value,
        PARTITION,
        file_id,
    )
    return job_id


async def _fence_count(store, file_id):
    return await store.pool.fetchval(
        "SELECT count(*) FROM file_fences WHERE partition_name = $1 AND file_id = $2", PARTITION, file_id
    )


async def test_every_requested_file_is_answered_with_its_catalog_time(store):
    await _catalog_row(store, "kept")

    states = await _states(store, (PARTITION, "kept"), (PARTITION, "orphan"), (OTHER, "kept"))

    assert set(states) == {(PARTITION, "kept"), (PARTITION, "orphan"), (OTHER, "kept")}
    assert states[PARTITION, "kept"].indexed_at is not None
    assert states[PARTITION, "orphan"].indexed_at is None
    assert states[OTHER, "kept"].indexed_at is None
    assert not any(state.busy for state in states.values())


async def test_no_keys_and_a_bad_grace(store):
    assert await _states(store) == {}
    for grace in (-1.0, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            await _states(store, (PARTITION, "f"), stale=grace)


@pytest.mark.parametrize("status", [DocumentStatus.QUEUED, DocumentStatus.SERIALIZING], ids=["queued", "running"])
async def test_an_unfinished_queue_job_makes_the_file_busy(store, status):
    await _queue_job(store, "f", status)

    assert (await _states(store, (PARTITION, "f")))[PARTITION, "f"].busy


async def test_an_unfinished_ray_job_makes_the_file_busy(store):
    await store.job_repo.upsert_job(
        IndexationJob(id=uuid.uuid4().hex, status=DocumentStatus.SERIALIZING, partition=PARTITION, file_id="f")
    )

    assert (await _states(store, (PARTITION, "f")))[PARTITION, "f"].busy


@pytest.mark.parametrize("status", sorted(TERMINAL_TASK_STATES), ids=lambda status: status.value)
async def test_a_finished_job_leaves_the_file_idle(store, status):
    await _queue_job(store, "f", status)

    assert not (await _states(store, (PARTITION, "f")))[PARTITION, "f"].busy


async def test_another_files_job_doesnt_count(store):
    await _queue_job(store, "neighbour", DocumentStatus.SERIALIZING)

    assert not (await _states(store, (PARTITION, "f")))[PARTITION, "f"].busy


@pytest.mark.parametrize("drop", [True, False], ids=["removal", "preview"])
@pytest.mark.parametrize("kind", list(FileFenceKind), ids=lambda kind: kind.value)
async def test_a_live_fence_makes_the_file_busy(store, kind, drop):
    await _fence(store, "f", kind=kind)

    assert (await _states(store, (PARTITION, "f"), drop=drop))[PARTITION, "f"].busy
    assert await _fence_count(store, "f") == 1


async def test_a_fence_expired_within_the_grace_still_makes_the_file_busy(store):
    """The commit checks the holder, not the expiry: a late holder can still commit."""
    await _fence(store, "f", expired_seconds_ago=60)

    assert (await _states(store, (PARTITION, "f")))[PARTITION, "f"].busy
    assert await _fence_count(store, "f") == 1


async def test_a_fence_expired_past_the_grace_is_removed_and_its_holder_can_no_longer_commit(store):
    holder = await _fence(store, "f", expired_seconds_ago=2 * HOUR)

    states = await _states(store, (PARTITION, "f"))

    assert not states[PARTITION, "f"].busy
    assert not states[PARTITION, "f"].stale_fence
    assert await _fence_count(store, "f") == 0
    async with store.pool.acquire() as conn, conn.transaction():
        with pytest.raises(FileFenceLostError):
            await _require_file_fence(conn, PARTITION, "f", holder)


@pytest.mark.parametrize("drop", [True, False], ids=["removal", "preview"])
async def test_a_stale_fence_of_a_file_with_an_unfinished_job_stays(store, drop):
    """A queue job waiting for a worker renews nothing, and its fence stays alive."""
    job_id = await _queue_job(store, "f", DocumentStatus.QUEUED)
    await _fence(store, "f", holder_id=job_id)
    await store.pool.execute(
        "UPDATE file_fences SET expires_at = now() - interval '2 hours' WHERE partition_name = $1 AND file_id = 'f'",
        PARTITION,
    )

    state = (await _states(store, (PARTITION, "f"), drop=drop))[PARTITION, "f"]
    assert state.busy
    assert not state.stale_fence
    assert await _fence_count(store, "f") == 1


async def test_a_preview_removes_no_fence_and_its_holder_can_still_commit(store):
    """The preview answers as the removal would, idle, and writes nothing."""
    holder = await _fence(store, "f", expired_seconds_ago=2 * HOUR)

    states = await _states(store, (PARTITION, "f"), drop=False)

    assert not states[PARTITION, "f"].busy
    assert states[PARTITION, "f"].stale_fence
    assert await _fence_count(store, "f") == 1
    async with store.pool.acquire() as conn, conn.transaction():
        await _require_file_fence(conn, PARTITION, "f", holder)


async def test_a_preview_still_counts_a_fence_expired_within_the_grace(store):
    await _fence(store, "f", expired_seconds_ago=60)

    assert (await _states(store, (PARTITION, "f"), drop=False))[PARTITION, "f"].busy
    assert await _fence_count(store, "f") == 1


async def test_only_the_requested_files_lose_their_stale_fence(store):
    await _fence(store, "f", expired_seconds_ago=2 * HOUR)
    await _fence(store, "untouched", expired_seconds_ago=2 * HOUR)

    await _states(store, (PARTITION, "f"))

    assert await _fence_count(store, "f") == 0
    assert await _fence_count(store, "untouched") == 1


async def test_a_commit_in_flight_on_a_stale_fence_is_waited_for_and_seen(store):
    """The removal waits for the commit holding the fence, then the read sees its row."""
    holder = await _fence(store, "f", expired_seconds_ago=2 * HOUR)
    async with store.pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            await _require_file_fence(conn, PARTITION, "f", holder)
            # What the commit writes, on the fence's connection: create_document can't take one.
            await conn.execute("INSERT INTO files (file_id, partition_name) VALUES ('f', $1)", PARTITION)
            sweep = asyncio.create_task(_states(store, (PARTITION, "f")))
            await _wait_until_blocked_by(store, conn)
            assert not sweep.done()
        except BaseException:
            await tx.rollback()
            raise
        await tx.commit()

    state = (await sweep)[PARTITION, "f"]
    assert state.indexed_at is not None


class _Chunks:
    """The vector store side of a sweep: the chunks it reads, and what it deletes."""

    def __init__(self, *rows):
        self.rows = list(rows)
        self.deleted = []

    async def iter_chunk_metadata(self, collection, *, partition, file_ids=None, batch_size=500):
        rows = [r for r in self.rows if r["partition"] == partition and (file_ids is None or r["file_id"] in file_ids)]
        for offset in range(0, len(rows), batch_size):
            yield rows[offset : offset + batch_size]

    async def delete(self, ids, collection):
        self.deleted.extend(ids)
        return len(ids)


async def test_a_preview_during_a_commit_on_a_stale_fence_reports_its_chunks_as_provisional(store):
    """A copy paused mid-commit: the preview can't wait for it, so it can't call its chunks orphans."""
    holder = await _fence(store, "f", expired_seconds_ago=2 * HOUR)
    aged = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    chunks = _Chunks({"_id": 1, "file_id": "f", "partition": PARTITION, "indexed_at": aged})
    async with store.pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            await _require_file_fence(conn, PARTITION, "f", holder)
            await conn.execute("INSERT INTO files (file_id, partition_name) VALUES ('f', $1)", PARTITION)
            events = [
                event
                async for event in sweep_partition(store.document_repo, chunks, "collection", PARTITION, delete=False)
            ]
        finally:
            await tx.rollback()

    summary = events[-1]
    assert [e["type"] for e in events] == ["sweep_provisional_chunks", "sweep_summary"]
    assert (summary["orphan_chunks"], summary["provisional_chunks"]) == (0, 1)
    assert chunks.deleted == []
    assert await _fence_count(store, "f") == 1
