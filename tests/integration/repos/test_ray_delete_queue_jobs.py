"""A Ray delete of a file that a queue worker still indexes (#1683).

Back on ``ray`` after the queue backend, a queue worker may still be running a
job. The tests play that worker by hand, against Postgres.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from core.models.catalog import DocumentStatus, IndexationJob
from core.utils.exceptions import FileFenceLostError, FileFenceUnavailableError
from services.workers.dispatcher import WorkerDispatcher

from .test_file_fences_dispatch import _dispatcher
from .test_file_quota_reservations import _create_user
from .test_job_recovery import PARTITION, _claim, _commit, _enqueue, _expire, _fence_holder, _row, _sweep

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

FILE_ID = "file-1"


@pytest_asyncio.fixture(loop_scope="session")
async def queued(postgres_store) -> IndexationJob:
    await postgres_store.partition_repo.create_partition(PARTITION)
    user_id = await _create_user(postgres_store, file_quota=50)
    submission = IndexationJob(
        id="job-1", partition=PARTITION, file_id=FILE_ID, user_id=user_id, lane="cpu", object_key="uploads/file-1"
    )
    return await _enqueue(postgres_store, submission)


@pytest.fixture(params=[True, False], ids=["postgres-fences", "ray-fences"])
def dispatcher(request, postgres_store) -> WorkerDispatcher:
    ray_dispatcher, _ = _dispatcher(postgres_store, fences=request.param)
    ray_dispatcher._job_repo = postgres_store.job_repo
    return ray_dispatcher


def _guard(store, job: IndexationJob):
    return store.job_repo.vector_write_guard(
        partition=job.partition, file_id=job.file_id, job_id=job.id, attempt=job.attempt, owner=job.lease_owner
    )


@asynccontextmanager
async def _deleting(dispatcher: WorkerDispatcher):
    """A delete under way, cancelled if the test ends before it does."""
    delete = asyncio.create_task(dispatcher.delete_file(FILE_ID, PARTITION))
    try:
        yield delete
    finally:
        delete.cancel()
        await asyncio.gather(delete, return_exceptions=True)


async def _until_cancelled(store, job: IndexationJob) -> None:
    async with asyncio.timeout(5):
        while not (await _row(store, job.id))["cancel_requested"]:
            await asyncio.sleep(0.01)


async def _assert_waiting(dispatcher: WorkerDispatcher, delete: asyncio.Task) -> None:
    """Long enough for several polls, so that a delete that doesn't wait is caught."""
    await asyncio.sleep(0.35)
    assert not delete.done()
    dispatcher._vector_store.delete_by_filter.assert_not_awaited()


async def test_the_chunks_are_deleted_only_once_the_running_attempt_ended(postgres_store, queued, dispatcher):
    [running] = await _claim(postgres_store)

    async with AsyncExitStack() as cleanup:
        # The write starts first: a delete already under way could refuse it.
        async with _guard(postgres_store, running):
            delete = await cleanup.enter_async_context(_deleting(dispatcher))
            await _until_cancelled(postgres_store, running)
            await _assert_waiting(dispatcher, delete)
        # The batch landed; the attempt starts no other write, nor its commit.
        with pytest.raises(FileFenceLostError):
            async with _guard(postgres_store, running):
                pytest.fail("a cancelled attempt started a vector write")
        await _assert_waiting(dispatcher, delete)

        await postgres_store.job_repo.settle_job(
            job_id=running.id, attempt=running.attempt, owner=running.lease_owner, status=DocumentStatus.CANCELLED
        )
        await asyncio.wait_for(delete, 5)

    dispatcher._vector_store.delete_by_filter.assert_awaited()
    assert (await _row(postgres_store, running.id))["status"] == "CANCELLED"


async def test_a_running_attempt_cannot_commit_the_deleted_file(postgres_store, queued, dispatcher):
    [running] = await _claim(postgres_store)

    async with _deleting(dispatcher):
        await _until_cancelled(postgres_store, running)
        with pytest.raises(FileFenceLostError):
            await _commit(postgres_store, running)

    assert not await postgres_store.pool.fetchval("SELECT count(*) FROM files WHERE file_id = $1", FILE_ID)


async def test_a_queued_job_is_cancelled_before_the_chunks_are_deleted(postgres_store, queued, dispatcher):
    status_at_delete = []

    async def _delete_chunks(*args, **kwargs) -> int:
        status_at_delete.append((await _row(postgres_store, queued.id))["status"])
        return 0

    dispatcher._vector_store.delete_by_filter = AsyncMock(side_effect=_delete_chunks)

    await dispatcher.delete_file(FILE_ID, PARTITION)

    assert set(status_at_delete) == {"CANCELLED"}
    assert await _claim(postgres_store) == []
    assert await _fence_holder(postgres_store, FILE_ID) is None


async def test_an_attempt_whose_worker_died_ends_through_the_sweeper(postgres_store, queued, dispatcher):
    [running] = await _claim(postgres_store)

    async with _deleting(dispatcher) as delete:
        await _until_cancelled(postgres_store, running)
        await _expire(postgres_store, running.id)
        await _assert_waiting(dispatcher, delete)

        await _sweep(postgres_store)
        await asyncio.wait_for(delete, 5)

    dispatcher._vector_store.delete_by_filter.assert_awaited()


async def test_a_reclaimed_attempt_still_writing_holds_the_delete(postgres_store, queued, dispatcher):
    """The job no longer runs, but the batch its old attempt sent may still land."""
    [running] = await _claim(postgres_store)

    async with AsyncExitStack() as cleanup:
        async with _guard(postgres_store, running):
            await _expire(postgres_store, running.id)
            await _sweep(postgres_store)
            assert (await _row(postgres_store, running.id))["status"] == "QUEUED"
            delete = await cleanup.enter_async_context(_deleting(dispatcher))
            await _assert_waiting(dispatcher, delete)
            assert (await _row(postgres_store, running.id))["status"] == "CANCELLED"
        await asyncio.wait_for(delete, 5)

    dispatcher._vector_store.delete_by_filter.assert_awaited()


async def test_a_job_that_does_not_stop_in_time_fails_the_delete_with_nothing_deleted(
    postgres_store, queued, dispatcher
):
    [running] = await _claim(postgres_store)
    dispatcher._timeout = 0.3

    with pytest.raises(FileFenceUnavailableError, match="still stopping"):
        await dispatcher.delete_file(FILE_ID, PARTITION)

    dispatcher._vector_store.delete_by_filter.assert_not_awaited()
    assert (await _row(postgres_store, running.id))["cancel_requested"]


async def test_another_files_running_job_does_not_hold_the_delete(postgres_store, queued, dispatcher):
    other = await _enqueue(postgres_store, queued, 2)
    await postgres_store.job_repo.cancel_file_jobs(PARTITION, FILE_ID)
    [running] = await _claim(postgres_store)
    assert running.id == other.id

    await asyncio.wait_for(dispatcher.delete_file(FILE_ID, PARTITION), 5)

    assert not (await _row(postgres_store, other.id))["cancel_requested"]
