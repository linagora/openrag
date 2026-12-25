"""An upload through the container with ``INDEXING_BACKEND=queue``, indexed by a queue worker (#1682).

The container is the one the API builds, on the test database: its indexing
service enqueues through ``QueueDispatcher``, a ``QueueWorker`` claims and runs
the job, and the container's ``JobService`` reports it from ``jobs``. The
parser, chunker, embedder and vector store are the worker suite's fakes; any
Ray actor lookup fails the test.
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from core.config.infrastructure import VectorDBConfig
from core.config.root import Settings
from core.utils import object_keys
from di.container import ServiceContainer
from services.workers.stages.store import INDEXING_TASK_ID_METADATA_KEY

from .test_file_quota_reservations import _create_user
from .test_queue_worker import _Parser, _running, _Runtime, _Sender, _until, _worker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

PARTITION = "queue-end-to-end"


@pytest.fixture(autouse=True)
def _no_ray(monkeypatch):
    import ray
    import services.workers.bootstrap as bootstrap
    import services.workers.dispatcher as dispatcher

    def refuse(*_args, **_kwargs):
        raise AssertionError("the queue backend looked up a Ray actor")

    monkeypatch.setattr(ray, "get_actor", refuse)
    monkeypatch.setattr(bootstrap, "get_task_state_manager", refuse)
    monkeypatch.setattr(bootstrap, "get_stage_progress_manager", refuse)
    monkeypatch.setattr(dispatcher, "from_ray_namespace", refuse)


@pytest_asyncio.fixture(loop_scope="session")
async def runtime(postgres_store) -> _Runtime:
    return _Runtime(postgres_store, _Parser())


@pytest_asyncio.fixture(loop_scope="session")
async def container(postgres_store, test_rdb_config, runtime, tmp_path):
    # Other suites leave presets behind, and seeding skips a type that has any:
    # start from none, so the container seeds the defaults a new deployment gets.
    await postgres_store.pool.execute("DELETE FROM pipeline_presets")
    settings = Settings(
        rdb=test_rdb_config.model_copy(update={"run_migrations": False}),
        vectordb=VectorDBConfig(collection_name="vdb_queue_e2e"),
    )
    settings = settings.model_copy(
        update={
            "paths": settings.paths.model_copy(update={"data_dir": tmp_path / "data"}),
            "loader": settings.loader.model_copy(update={"indexing_backend": "queue", "file_fences": "postgres"}),
        }
    )
    container = ServiceContainer(settings, vector_store=runtime.vectors)
    await container.initialize()
    try:
        yield container
    finally:
        await container.shutdown()


async def test_an_upload_is_queued_indexed_by_a_worker_reported_then_deleted(
    postgres_store, test_rdb_config, container, runtime, tmp_path
):
    user_id = await _create_user(postgres_store, file_quota=10)
    user = {"id": user_id, "is_admin": False}
    await container.partition_service.create_partition(PARTITION, user_id=user_id)
    # As the upload route stores it (``store_upload``).
    key = object_keys.upload_key(object_keys.new_upload_id(), ".txt")
    stored = await container.upload_store.put_bytes(key, b"content")

    task_id = await container.indexing_service.add_file(
        file_path=container.upload_store.source_for(key),
        file_id="note",
        partition=PARTITION,
        metadata={},
        sanitized_filename="note.txt",
        original_filename="note.txt",
        user=user,
        file_size=stored.size,
        content_sha256=stored.sha256,
        object_key=key,
    )

    job = await container.job_repo.get_job(task_id)
    assert (job.status.value, job.lane, job.file_id, job.object_key) == ("QUEUED", "cpu", "note", key)
    assert await _reported_states(container, task_id) == ("QUEUED", "QUEUED")
    assert await container.job_service.get_user_pending_task_count(user_id) == 1
    assert await container.partition_service._count_active_indexing_tasks(PARTITION) == 1

    sender = _Sender()
    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        await _until(lambda: _completed(container, task_id))

    assert await _reported_states(container, task_id) == ("COMPLETED", "COMPLETED")
    assert await container.job_service.get_user_pending_task_count(user_id) == 0
    assert await container.partition_service._count_active_indexing_tasks(PARTITION) == 0
    assert await container.document_repo.get_indexed_by_job("note", PARTITION) == task_id
    assert [chunk.metadata[INDEXING_TASK_ID_METADATA_KEY] for chunk in runtime.vectors.stored] == [task_id]

    await container.indexing_service.delete_file("note", PARTITION)

    assert await container.document_repo.get_file_metadata("note", PARTITION) is None
    assert {"partition": PARTITION, "file_id": "note"}.items() <= runtime.vectors.deleted_filters[-1].items()


async def test_a_replace_sent_while_another_runs_does_not_put_its_values_back(
    postgres_store, test_rdb_config, container, runtime
):
    """Andy on #1748: the kept metadata is read when the second replace runs, never when it is sent."""
    user_id = await _create_user(postgres_store, file_quota=10)
    await container.partition_service.create_partition(PARTITION, user_id=user_id)

    async def send(content: bytes, *, replace: bool, **metadata: str) -> str:
        key = object_keys.upload_key(object_keys.new_upload_id(), ".txt")
        stored = await container.upload_store.put_bytes(key, content)
        return await container.indexing_service.add_file(
            file_path=container.upload_store.source_for(key),
            file_id="note",
            partition=PARTITION,
            metadata=metadata,
            sanitized_filename="note.txt",
            original_filename="note.txt",
            user={"id": user_id, "is_admin": False},
            file_size=stored.size,
            content_sha256=stored.sha256,
            object_key=key,
            replace=replace,
        )

    async with _running(_worker(postgres_store, test_rdb_config, runtime, _Sender())):
        original = await send(b"v1", replace=False, title="Draft", team="finance")
        await _until(lambda: _completed(container, original))

        release = runtime.parser.blocking().release
        runtime.parser.started.clear()
        first = await send(b"v2", replace=True, title="Final")
        await asyncio.wait_for(runtime.parser.started.wait(), 10)  # it runs, holding the file
        second = await send(b"v3", replace=True, note="third")
        release.set()
        await _until(lambda: _completed(container, second))

    assert await _completed(container, first)
    stored = await container.document_repo.get_file_metadata("note", PARTITION)
    assert (stored["title"], stored["team"], stored["note"]) == ("Final", "finance", "third")


async def _reported_states(container: ServiceContainer, task_id: str) -> tuple[str, str]:
    """What the task-status route reads: the job service's details, and the dispatcher's state."""
    details = await container.job_service.get_task_details(task_id)
    return details.state, await container.indexing_service.get_task_state(task_id)


async def _completed(container: ServiceContainer, task_id: str) -> bool:
    job = await container.job_repo.get_job(task_id)
    return job is not None and job.status.value == "COMPLETED"
