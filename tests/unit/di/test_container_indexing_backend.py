"""The container builds the indexing path for ``INDEXING_BACKEND``: Ray actors only with ``ray``.

With ``queue``, nothing it builds for indexing may look up a Ray actor: the
dispatcher enqueues in Postgres, and task state, pending counts and the
"indexing in progress" checks read the ``jobs`` table.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from core.config.infrastructure import RDBConfig, VectorDBConfig
from core.config.root import Settings
from core.utils.exceptions import ConfigError
from di.container import ServiceContainer


def _settings(tmp_path, *, backend: str, file_fences: str = "postgres") -> Settings:
    settings = Settings(rdb=RDBConfig(password="x"), vectordb=VectorDBConfig(collection_name="vdb_test"))
    return settings.model_copy(
        update={
            "paths": settings.paths.model_copy(update={"data_dir": tmp_path / "data"}),
            "loader": settings.loader.model_copy(update={"indexing_backend": backend, "file_fences": file_fences}),
        }
    )


def _container(tmp_path, **kwargs) -> ServiceContainer:
    return ServiceContainer(_settings(tmp_path, **kwargs), vector_store=MagicMock())


@pytest.fixture(autouse=True)
def _no_ray(monkeypatch):
    """Any Ray actor lookup fails the test: the queue backend must build without one."""
    import ray
    import services.workers.bootstrap as bootstrap
    import services.workers.dispatcher as dispatcher

    def refuse(*_args, **_kwargs):
        raise AssertionError("the queue backend looked up a Ray actor")

    monkeypatch.setattr(ray, "get_actor", refuse)
    monkeypatch.setattr(bootstrap, "get_task_state_manager", refuse)
    monkeypatch.setattr(bootstrap, "get_stage_progress_manager", refuse)
    monkeypatch.setattr(dispatcher, "from_ray_namespace", refuse)


def test_queue_builds_the_queue_dispatcher_on_the_catalog(tmp_path):
    from services.workers.queue_dispatcher import QueueDispatcher

    container = _container(tmp_path, backend="queue")
    dispatcher = container.indexing_service._dispatcher

    assert isinstance(dispatcher, QueueDispatcher)
    assert dispatcher._jobs is container.job_repo
    assert dispatcher._fences is container.catalog_store.file_fence_repo
    assert dispatcher._document_repo is container.document_repo
    assert dispatcher._originals_cleaner is container.originals_cleaner
    assert dispatcher._upload_store is container.upload_store


def test_queue_refuses_fences_outside_postgres(tmp_path):
    """The startup check says the same; the container doesn't rely on it having run."""
    container = _container(tmp_path, backend="queue", file_fences="ray")

    with pytest.raises(ConfigError, match="FILE_FENCES=postgres"):
        _ = container.indexing_service


def test_queue_reads_task_state_from_jobs_only(tmp_path):
    container = _container(tmp_path, backend="queue")
    jobs = container.job_service

    assert jobs._tsm is None
    assert jobs._stage_progress_manager is None
    assert jobs._job_repo is container.job_repo


@pytest.mark.asyncio
async def test_queue_counts_a_partitions_unfinished_jobs_from_jobs(tmp_path, monkeypatch):
    """The 409 before an embedder change or swap counts queue jobs, not Ray tasks."""
    container = _container(tmp_path, backend="queue")
    count = AsyncMock(return_value=3)
    monkeypatch.setattr(container.job_repo, "count_unfinished_partition_jobs", count)

    assert await container.partition_service._count_active_indexing_tasks("docs") == 3
    assert await container.embedder_swap_service._count_active_indexing_tasks("docs") == 3
    assert count.await_count == 2
    count.assert_awaited_with("docs")


def test_ray_keeps_the_ray_dispatcher_and_actor_reads(tmp_path, monkeypatch):
    import services.workers.bootstrap as bootstrap
    import services.workers.dispatcher as dispatcher

    ray_dispatcher, task_state, stage_progress = object(), object(), object()
    from_ray_namespace = MagicMock(return_value=ray_dispatcher)
    monkeypatch.setattr(dispatcher, "from_ray_namespace", from_ray_namespace)
    monkeypatch.setattr(bootstrap, "get_task_state_manager", lambda: task_state)
    monkeypatch.setattr(bootstrap, "get_stage_progress_manager", lambda: stage_progress)
    container = _container(tmp_path, backend="ray")

    assert container.indexing_service._dispatcher is ray_dispatcher
    assert from_ray_namespace.call_args.kwargs["job_repo"] is container.job_repo
    assert container.job_service._tsm is task_state
    assert container.job_service._stage_progress_manager is stage_progress
    assert container.partition_service._task_state_manager_factory is bootstrap.get_task_state_manager
    # Its delete drops the kept callbacks of the Ray tasks it cancels (#1535).
    assert container.partition_service._job_repo is container.job_repo
    assert container.embedder_swap_service._task_state_manager_factory is bootstrap.get_task_state_manager
    assert container.partition_service._count_unfinished_jobs is None
    assert container.embedder_swap_service._count_unfinished_jobs is None
