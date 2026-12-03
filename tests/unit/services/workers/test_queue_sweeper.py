from __future__ import annotations

import asyncio

import pytest
from core.ports.job_repo import QueueCallbackDelivery, QueueSweepResult
from services.workers import queue_sweeper as queue_sweeper_module
from services.workers.queue_sweeper import QueueSweeper


class _JobRepo:
    def __init__(self) -> None:
        self.calls = []

    async def sweep_queue_jobs(self, *, batch_size, retention_seconds):
        self.calls.append((batch_size, retention_seconds))
        return QueueSweepResult(lock_acquired=True, requeued=1)


class _CleanupJobRepo(_JobRepo):
    def __init__(self) -> None:
        super().__init__()
        self.completed = []
        self.retried = []
        self.kinds = []

    async def claim_external_cleanups(self, *, owner, limit, kinds):
        self.kinds = kinds
        return [
            {"id": 1, "kind": "uploaded_object", "target": {"object_key": "/data/upload"}, "collection_name": None},
            {
                "id": 2,
                "kind": "staged_vectors",
                "target": {"partition": "p", "file_id": "f"},
                "collection_name": "default",
            },
        ]

    async def complete_external_cleanup(self, *, cleanup_id, owner):
        self.completed.append(cleanup_id)
        return True

    async def retry_external_cleanup(self, *, cleanup_id, owner):
        self.retried.append(cleanup_id)
        return True


@pytest.mark.asyncio
async def test_sweeper_replays_durable_upload_and_vector_cleanup_handoffs() -> None:
    repo = _CleanupJobRepo()
    removed = []

    class _Cleaner:
        async def delete_unreferenced(self, sources, *, strict, strict_delete):
            removed.extend(sources)

    class _VectorStore:
        async def collection_exists(self, collection):
            return True

        async def delete_by_filter(self, filters):
            removed.append(filters)

    result = await QueueSweeper(
        repo,
        originals_cleaner=_Cleaner(),
        vector_store=_VectorStore(),
    ).run_once()

    assert result.requeued == 1
    assert removed == ["/data/upload", {"partition": "p", "file_id": "f"}]
    assert repo.completed == [1, 2]
    assert repo.retried == []
    assert repo.kinds == ["uploaded_object", "staged_vectors"]


@pytest.mark.asyncio
async def test_failed_external_cleanup_releases_its_lease_for_retry() -> None:
    repo = _CleanupJobRepo()

    async def claim(**_kwargs):
        return [{"id": 9, "kind": "staged_vectors", "target": {"file_id": "f"}, "collection_name": "default"}]

    repo.claim_external_cleanups = claim

    class _VectorStore:
        async def collection_exists(self, collection):
            return True

        async def delete_by_filter(self, filters):
            raise RuntimeError("temporary vector store outage")

    async def _no_uploads(sources, *, strict, strict_delete):
        return 0

    class _Cleaner:
        delete_unreferenced = staticmethod(_no_uploads)

    await QueueSweeper(repo, originals_cleaner=_Cleaner(), vector_store=_VectorStore()).run_once()

    assert repo.retried == [9]
    assert repo.completed == []


@pytest.mark.asyncio
async def test_run_once_calls_the_bounded_repository_sweep() -> None:
    repo = _JobRepo()
    sweeper = QueueSweeper(repo, batch_size=17, retention_seconds=1234)

    result = await sweeper.run_once()

    assert result.requeued == 1
    assert repo.calls == [(17, 1234)]


@pytest.mark.asyncio
async def test_background_sweeper_retries_until_closed() -> None:
    repo = _JobRepo()
    round_finished = asyncio.Event()

    async def pause(_seconds: float) -> None:
        round_finished.set()
        await asyncio.Future()

    sweeper = QueueSweeper(repo, sleep=pause)
    await sweeper.start()
    await asyncio.wait_for(round_finished.wait(), timeout=1)
    await sweeper.close()

    assert repo.calls == [(100, 30 * 24 * 60 * 60)]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"interval_seconds": 0},
        {"batch_size": 0},
        {"retention_seconds": -1},
    ],
)
def test_invalid_sweeper_limits_are_rejected(kwargs) -> None:
    with pytest.raises(ValueError, match="Invalid queue sweeper"):
        QueueSweeper(_JobRepo(), **kwargs)


@pytest.mark.asyncio
async def test_cleanup_only_pass_deletes_journaled_vectors_without_reclaiming_jobs() -> None:
    class DocumentRepo:
        def __init__(self) -> None:
            self.completed = []

        async def get_pending_queue_vector_cleanups_batch(self, *, limit):
            assert limit == 100
            return [{"id": 7, "job_id": "terminal", "collection_name": "docs", "chunk_ids": ["old-1"]}]

        async def complete_queue_vector_cleanup(self, cleanup_id):
            self.completed.append(cleanup_id)
            return True

    class VectorStore:
        def __init__(self) -> None:
            self.deleted = []

        async def collection_exists(self, collection):
            return collection == "docs"

        async def delete(self, chunk_ids, collection):
            self.deleted.append((chunk_ids, collection))
            return len(chunk_ids)

    repository = _JobRepo()
    documents = DocumentRepo()
    vectors = VectorStore()
    result = await QueueSweeper(repository, document_repo=documents, vector_store=vectors).run_once()

    assert result.requeued == 1
    assert repository.calls == [(100, 30 * 24 * 60 * 60)]
    assert vectors.deleted == [(["old-1"], "docs")]
    assert documents.completed == [7]


@pytest.mark.asyncio
async def test_cleanup_delete_failure_keeps_the_journal_for_retry() -> None:
    class DocumentRepo:
        def __init__(self) -> None:
            self.completed = []

        async def get_pending_queue_vector_cleanups_batch(self, *, limit):
            return [{"id": 8, "job_id": "terminal", "collection_name": "docs", "chunk_ids": ["old-2"]}]

        async def complete_queue_vector_cleanup(self, cleanup_id):
            self.completed.append(cleanup_id)
            return True

    class VectorStore:
        async def collection_exists(self, _collection):
            return True

        async def delete(self, _chunk_ids, _collection):
            raise RuntimeError("vector store unavailable")

    documents = DocumentRepo()
    await QueueSweeper(_JobRepo(), document_repo=documents, vector_store=VectorStore()).run_once()

    assert documents.completed == []


@pytest.mark.asyncio
async def test_terminal_publication_precedes_superseded_vector_cleanup() -> None:
    class DocumentRepo:
        def __init__(self) -> None:
            self.published = False
            self.completed = []
            self.events = []

        async def get_pending_queue_catalog_publications_batch(self, *, limit):
            assert limit == 100
            return [{"job_id": "terminal", "partition_name": "tenant-a", "file_id": "f1", "attempt": 2}]

        async def run_with_committed_queue_revision(self, *, operation, **_kwargs):
            result = await operation()
            self.published = True
            self.events.append("published")
            return result

        async def get_pending_queue_vector_cleanups_batch(self, *, limit):
            assert self.published
            return [{"id": 9, "collection_name": "docs", "chunk_ids": ["old-1"]}]

        async def complete_queue_vector_cleanup(self, cleanup_id):
            self.completed.append(cleanup_id)
            return True

    class VectorStore:
        def __init__(self) -> None:
            self.events = []

        async def collection_exists(self, collection):
            return collection == "docs"

        async def publish_staged_attempt(self, **kwargs):
            self.events.append(("publish", kwargs))
            return 1

        async def delete(self, chunk_ids, collection):
            self.events.append(("delete", list(chunk_ids), collection))
            return len(chunk_ids)

    documents = DocumentRepo()
    vectors = VectorStore()
    await QueueSweeper(_JobRepo(), document_repo=documents, vector_store=vectors, collection="docs").run_once()

    assert vectors.events[0] == (
        "publish",
        {
            "partition": "tenant-a",
            "file_id": "f1",
            "task_id": "terminal",
            "attempt": 2,
            "collection": "docs",
        },
    )
    assert vectors.events[1] == ("delete", ["old-1"], "docs")
    assert documents.events == ["published"]
    assert documents.completed == [9]


@pytest.mark.asyncio
async def test_failed_terminal_publication_keeps_superseded_vectors_and_journal() -> None:
    class DocumentRepo:
        def __init__(self) -> None:
            self.completed = []
            self.deleted_vectors = False

        async def get_pending_queue_catalog_publications_batch(self, *, limit):
            return [{"job_id": "terminal", "partition_name": "tenant-a", "file_id": "f1", "attempt": 1}]

        async def run_with_committed_queue_revision(self, *, operation, **_kwargs):
            return await operation()

        async def get_pending_queue_vector_cleanups_batch(self, *, limit):
            return [] if not self.deleted_vectors else [{"id": 10, "collection_name": "docs", "chunk_ids": ["old-2"]}]

        async def complete_queue_vector_cleanup(self, cleanup_id):
            self.completed.append(cleanup_id)
            return True

    class VectorStore:
        async def collection_exists(self, _collection):
            return True

        async def publish_staged_attempt(self, **_kwargs):
            raise RuntimeError("vector store unavailable")

        async def delete(self, *_args, **_kwargs):
            raise AssertionError("old vectors must stay visible until publication succeeds")

    documents = DocumentRepo()
    await QueueSweeper(_JobRepo(), document_repo=documents, vector_store=VectorStore(), collection="docs").run_once()

    assert documents.completed == []


@pytest.mark.asyncio
async def test_terminal_callback_delivery_uses_idempotency_and_retries_on_failure(monkeypatch) -> None:
    class CallbackRepo(_JobRepo):
        def __init__(self) -> None:
            super().__init__()
            self.settlements = []

        async def claim_terminal_queue_callbacks(self, *, owner, limit):
            assert owner
            assert limit == 100
            return [
                QueueCallbackDelivery(
                    job_id="failed-job",
                    callback_url="https://callback.example/indexed",
                    partition="tenant-a",
                    file_id="file-1",
                    metadata={"filename": "report.pdf"},
                    callback_token="secret",
                    attempts=1,
                )
            ]

        async def settle_terminal_queue_callback(self, **kwargs):
            self.settlements.append(kwargs)
            return True

    calls = []

    async def send(*args, **kwargs):
        calls.append((args, kwargs))
        return False

    monkeypatch.setattr(queue_sweeper_module, "send_indexing_callback", send)
    repository = CallbackRepo()
    await QueueSweeper(repository).run_once()

    assert calls[0][0][:4] == ("https://callback.example/indexed", "tenant-a", "file-1", "error")
    assert calls[0][1]["callback_token"] == "secret"
    assert calls[0][1]["idempotency_key"] == "queue-job-terminal:failed-job"
    assert repository.settlements[0]["job_id"] == "failed-job"
    assert repository.settlements[0]["delivered"] is False
