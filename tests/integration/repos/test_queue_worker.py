"""The queue worker against Postgres: claim, run, settle, cancel, shutdown, lost leases.

A real job repository, catalog and fences; the pipeline's parser, chunker,
embedder and vector store are fakes, and the heartbeat opens its own pool on
the test database, from its own thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
import pytest_asyncio
from core.config.indexation_pipeline import IndexationPipelineConfig
from core.config.root import Settings
from core.models.catalog import DocumentStatus, IndexationJob
from core.models.chunk import Chunk
from core.models.document import Document, DocumentType, ProcessedDocument, TextBlock
from core.utils.exceptions import UnexpectedVDBError, VDBConnectionError
from cryptography.fernet import Fernet
from services.persistence.connection import ConnectionManager
from services.persistence.job_repo import PgJobRepository
from services.workers.indexer_actor import IndexerWorker
from services.workers.indexing_worker import QueueWorker
from services.workers.parsers.routing import lane_for
from services.workers.pipeline_builder import build_indexing_pipeline
from services.workers.stages.store import INDEXING_ATTEMPT_METADATA_KEY, INDEXING_TASK_ID_METADATA_KEY

from .test_file_quota_reservations import _create_user, _reservations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

PARTITION = "queue-worker"
CALLBACK_URL = "https://client.example/callback"


# --- Fakes -------------------------------------------------------------------------


class _Parser:
    """Parses at once, or blocks until released; ``hold_cpu`` blocks the event loop itself."""

    def __init__(
        self, *, error: Exception | None = None, hold_cpu: float = 0.0, hold_until: threading.Event | None = None
    ) -> None:
        self.error = error
        self.hold_cpu = hold_cpu
        # Once ``hold_cpu`` has passed, the loop stays held until this is set (at most 30 s): a test's other thread
        # then has all the time it needs, instead of a margin that a slow database can miss.
        self.hold_until = hold_until
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.calls = 0
        # Set from the loop's thread right before it is held, read by another thread.
        self.cpu_held = threading.Event()
        self.cpu_released_at: float | None = None

    def blocking(self) -> _Parser:
        self.release = asyncio.Event()
        return self

    async def parse(self, document: Document) -> ProcessedDocument:
        self.calls += 1
        self.started.set()
        if self.hold_cpu:
            self.cpu_held.set()
            time.sleep(self.hold_cpu)  # a CPU-bound stage: the loop is held
            if self.hold_until is not None:
                self.hold_until.wait(30)  # a blocking wait: still holding the loop
            self.cpu_released_at = time.monotonic()
        if self.release is not None:
            await self.release.wait()
        if self.error is not None:
            raise self.error
        return ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="content")])

    def supported_types(self) -> list[str]:
        return [DocumentType.TEXT.value]


class _Chunker:
    def chunk(self, document: ProcessedDocument, partition: str = "default") -> list[Chunk]:
        return [Chunk(id="c1", text="content", partition=partition)]


class _Embedder:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[1.0] for _ in texts]


class _Vectors:
    def __init__(self) -> None:
        self.stored: list[Chunk] = []
        self.deleted_filters: list[dict[str, Any]] = []
        # False: a deployment that never stored a chunk, as Milvus has no collection until the first write.
        self.exists = True

    async def ensure_collection(self, name: str, dimension: int, **kwargs: Any) -> None:
        self.exists = True

    async def upsert(self, chunks: list[Chunk], collection: str = "default", **kwargs: Any) -> int:
        self.stored.extend(chunks)
        return len(chunks)

    async def collection_exists(self, name: str) -> bool:
        return self.exists

    async def delete_by_filter(self, filters: dict[str, Any]) -> int:
        if not self.exists:
            raise UnexpectedVDBError("collection not found")  # as Milvus answers with no collection
        self.deleted_filters.append(dict(filters))
        return 0

    async def delete(self, ids: list[str], collection: str = "default") -> int:
        return len(ids)


class _Runtime:
    """The parts of IndexingRuntime the worker uses, over the real catalog."""

    def __init__(self, store, parser: _Parser, *, dependency_error: Exception | None = None) -> None:
        self.store = store
        self.parser = parser
        self.vectors = _Vectors()
        self.dependency_error = dependency_error
        self.attached: list[dict[str, Any]] = []
        self.settled: list[tuple[str | None, bool]] = []

    async def start(self, lanes) -> None:
        """The cpu lane starts nothing."""

    async def close(self, grace: float) -> None:
        """Nothing was started."""

    def build_worker(self, task_state, *, max_active_tasks: int) -> IndexerWorker:
        pipeline = build_indexing_pipeline(
            parser=self.parser, chunker=_Chunker(), embedder=_Embedder(), vector_store=self.vectors
        )
        return IndexerWorker(
            pipeline=pipeline,
            task_state=task_state,
            document_repo=self.store.document_repo,
            file_fence_repo=self.store.file_fence_repo,
            vector_store=self.vectors,
        )

    async def check_dependencies(self, *, embedder_name: str | None) -> None:
        if self.dependency_error is not None:
            raise self.dependency_error

    async def prepare(self, **_kwargs: Any) -> dict[str, str]:
        return {}

    async def attach_to_workspaces(self, **kwargs: Any) -> None:
        self.attached.append(kwargs)

    async def settle_upload(self, object_key: str | None, path: str, *, succeeded: bool) -> None:
        self.settled.append((object_key, succeeded))

    def indexation_config_active(self, _config: Any) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()

    def lane_for(self, filename: str, mimetype: str | None, indexation_config: dict[str, Any] | None) -> str:
        """The production routing under the default settings, which these suites' enqueues use too."""
        config = IndexationPipelineConfig.model_validate(indexation_config) if indexation_config is not None else None
        return lane_for(filename, mimetype, config, Settings())


class _Sender:
    def __init__(self) -> None:
        self.statuses: list[str] = []
        self.metadata: list[dict[str, Any]] = []

    async def __call__(self, url, partition, file_id, status, **kwargs) -> None:
        self.statuses.append(status)
        self.metadata.append(kwargs["metadata"])


# --- Fixtures and helpers ------------------------------------------------------------


@pytest.fixture(autouse=True)
def callback_key(monkeypatch):
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())


@pytest_asyncio.fixture(loop_scope="session")
async def user_id(postgres_store) -> int:
    await postgres_store.partition_repo.create_partition(PARTITION)
    return await _create_user(postgres_store, file_quota=50)


async def _enqueue(
    store, user_id: int, tmp_path, index: int = 1, *, file_id: str | None = None, replace: bool = False, **payload: Any
) -> IndexationJob:
    source = tmp_path / f"doc-{index}.txt"
    source.write_bytes(b"content")
    job = IndexationJob(
        id=f"job-{index}",
        partition=PARTITION,
        file_id=file_id or f"file-{index}",
        user_id=user_id,
        lane="cpu",
        object_key=f"uploads/file-{index}",
        payload={"callback_url": CALLBACK_URL, "metadata": {"source": str(source)}, **payload},
    )
    return await store.job_repo.enqueue(job, default_quota=50, callback_token="client-secret", replace=replace)


def _heartbeat_opener(rdb) -> Callable:
    async def open_repository():
        connections = ConnectionManager(rdb.model_copy(update={"pool_min_size": 1, "pool_max_size": 1}))
        await connections.initialize()
        return PgJobRepository(lambda: connections.pool), connections.shutdown

    return open_repository


def _worker(store, rdb, runtime: _Runtime, sender: _Sender, **kwargs: Any) -> QueueWorker:
    options = {
        "lease_seconds": 90,
        "heartbeat_seconds": 0.2,
        "shutdown_grace_seconds": 5.0,
        "poll_min_seconds": 0.02,
        "poll_max_seconds": 0.1,
        **kwargs,
    }
    return QueueWorker(
        runtime=runtime,
        job_repo=store.job_repo,
        document_repo=store.document_repo,
        vector_store=runtime.vectors,
        lanes=["cpu"],
        concurrency=2,
        open_heartbeat_repository=_heartbeat_opener(rdb),
        callback_sender=sender,
        **options,
    )


async def _row(store, job_id: str = "job-1"):
    return await store.pool.fetchrow(
        "SELECT status, attempt, failures, lease_owner, error_code, cancel_requested FROM jobs WHERE id = $1", job_id
    )


async def _until(check: Callable[[], Any], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


async def _status_is(store, status: str, job_id: str = "job-1") -> bool:
    row = await _row(store, job_id)
    return row is not None and row["status"] == status


async def _requeued_after_attempt(store, job_id: str = "job-1") -> bool:
    row = await _row(store, job_id)
    return row["status"] == "QUEUED" and row["attempt"] >= 1 and row["error_code"] is not None


@contextlib.asynccontextmanager
async def _running(worker: QueueWorker):
    task = asyncio.create_task(worker.run())
    try:
        yield task
    finally:
        worker.request_shutdown()
        await asyncio.wait_for(task, timeout=15)


async def _fence_holder(store, file_id: str = "file-1") -> str | None:
    return await store.pool.fetchval(
        "SELECT holder_id FROM file_fences WHERE partition_name = $1 AND file_id = $2", PARTITION, file_id
    )


# --- Tests ---------------------------------------------------------------------------


async def test_a_job_is_indexed_committed_settled_then_called_back(postgres_store, test_rdb_config, user_id, tmp_path):
    await _enqueue(postgres_store, user_id, tmp_path)
    runtime, sender = _Runtime(postgres_store, _Parser()), _Sender()

    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        await _until(lambda: sender.statuses)

    row = await _row(postgres_store)
    assert (row["status"], row["attempt"], row["failures"]) == ("COMPLETED", 1, 0)
    assert await postgres_store.document_repo.get_indexed_by_job("file-1", PARTITION) == "job-1"
    assert sender.statuses == ["success"]
    assert runtime.settled == [("uploads/file-1", True)]
    assert await _fence_holder(postgres_store) is None
    assert await _reservations(postgres_store, user_id) == 0
    [chunk] = runtime.vectors.stored
    assert (chunk.metadata[INDEXING_TASK_ID_METADATA_KEY], chunk.metadata[INDEXING_ATTEMPT_METADATA_KEY]) == (
        "job-1",
        1,
    )


async def test_a_replace_keeps_what_the_caller_gave_the_previous_version(
    postgres_store, test_rdb_config, user_id, tmp_path
):
    """#1425 on the queue: a replace that names no ``created_at`` dropped it."""
    source = {"source": str(tmp_path / "doc-1.txt")}
    given = {"created_at": "2024-03-01T00:00:00+00:00", "title": "Annual report", "team": "finance"}
    await _enqueue(postgres_store, user_id, tmp_path, metadata={**source, **given, "mimetype": "text/x-old"})
    replacing = {"source": str(tmp_path / "doc-2.txt"), "team": "legal"}
    runtime, sender = _Runtime(postgres_store, _Parser()), _Sender()

    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        await _until(lambda: len(sender.statuses) == 1)
        await _enqueue(postgres_store, user_id, tmp_path, 2, file_id="file-1", replace=True, metadata=replacing)
        await _until(lambda: len(sender.statuses) == 2)

    assert sender.statuses == ["success", "success"]
    stored = await postgres_store.document_repo.get_file_metadata("file-1", PARTITION)
    # The request's keys win, and what describes the old upload goes.
    assert (stored["created_at"], stored["title"], stored["team"]) == (given["created_at"], given["title"], "legal")
    assert "mimetype" not in stored
    # The callback echoes the request, not what was kept.
    assert "title" not in sender.metadata[-1] and sender.metadata[-1]["team"] == "legal"


async def test_a_fatal_failure_ends_the_job_and_calls_back_once(postgres_store, test_rdb_config, user_id, tmp_path):
    await _enqueue(postgres_store, user_id, tmp_path)
    runtime, sender = _Runtime(postgres_store, _Parser(error=RuntimeError("corrupt file"))), _Sender()

    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        await _until(lambda: sender.statuses)
        await asyncio.sleep(0.2)

    assert (await _row(postgres_store))["status"] == "FAILED"
    assert sender.statuses == ["error"]
    assert runtime.settled == [("uploads/file-1", False)]
    assert await _fence_holder(postgres_store) is None


async def test_a_service_down_before_parsing_requeues_without_a_parse(
    postgres_store, test_rdb_config, user_id, tmp_path
):
    """The dependency check fails the attempt as a dependency failure, before any parse."""
    await _enqueue(postgres_store, user_id, tmp_path)
    parser = _Parser()
    runtime = _Runtime(postgres_store, parser, dependency_error=VDBConnectionError("milvus down"))
    sender = _Sender()

    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        # QUEUED is also where the job starts: wait for the attempt's recorded failure.
        await _until(lambda: _requeued_after_attempt(postgres_store))

    row = await _row(postgres_store)
    assert (row["status"], row["attempt"], row["failures"], row["error_code"]) == (
        "QUEUED",
        1,
        0,
        "dependency_unavailable",
    )
    assert parser.calls == 0
    assert sender.statuses == [] and runtime.settled == []
    assert await _fence_holder(postgres_store) == "job-1"


async def test_a_cancel_stops_the_job_before_its_next_stage(postgres_store, test_rdb_config, user_id, tmp_path):
    await _enqueue(postgres_store, user_id, tmp_path)
    parser = _Parser().blocking()
    runtime, sender = _Runtime(postgres_store, parser), _Sender()

    worker = _worker(postgres_store, test_rdb_config, runtime, sender)
    async with _running(worker):
        await asyncio.wait_for(parser.started.wait(), 10)
        await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = 'job-1'")
        # The heartbeat delivered the cancel to the run: what follows is the stage boundary, not its speed.
        await _until(lambda: any(run.cancel_requested for run in worker._runs.values()))
        parser.release.set()
        await _until(lambda: _status_is(postgres_store, "CANCELLED"))
        await _until(lambda: runtime.settled)

    assert runtime.vectors.stored == []
    assert not await postgres_store.document_repo.file_exists_in_partition("file-1", PARTITION)
    assert sender.statuses == []
    assert runtime.settled == [("uploads/file-1", False)]
    assert await _fence_holder(postgres_store) is None


async def test_sigterm_gives_the_lease_back_uncharged(postgres_store, test_rdb_config, user_id, tmp_path):
    await _enqueue(postgres_store, user_id, tmp_path)
    parser = _Parser().blocking()
    runtime, sender = _Runtime(postgres_store, parser), _Sender()
    worker = _worker(postgres_store, test_rdb_config, runtime, sender, shutdown_grace_seconds=0.2)

    task = asyncio.create_task(worker.run())
    await asyncio.wait_for(parser.started.wait(), 10)
    worker.request_shutdown()
    await asyncio.wait_for(task, 15)

    row = await _row(postgres_store)
    assert (row["status"], row["attempt"], row["failures"], row["lease_owner"]) == ("QUEUED", 1, 0, None)
    assert await _fence_holder(postgres_store) == "job-1"
    assert runtime.vectors.deleted_filters == [
        {
            "partition": PARTITION,
            "file_id": "file-1",
            INDEXING_TASK_ID_METADATA_KEY: "job-1",
            INDEXING_ATTEMPT_METADATA_KEY: 1,
        }
    ]
    assert sender.statuses == [] and runtime.settled == []


async def test_shutdown_lets_a_job_finish_within_the_grace_period(postgres_store, test_rdb_config, user_id, tmp_path):
    await _enqueue(postgres_store, user_id, tmp_path)
    parser = _Parser().blocking()
    runtime, sender = _Runtime(postgres_store, parser), _Sender()
    worker = _worker(postgres_store, test_rdb_config, runtime, sender, shutdown_grace_seconds=10)

    task = asyncio.create_task(worker.run())
    await asyncio.wait_for(parser.started.wait(), 10)
    worker.request_shutdown()
    await asyncio.sleep(0.2)
    parser.release.set()
    await asyncio.wait_for(task, 15)

    assert (await _row(postgres_store))["status"] == "COMPLETED"
    assert sender.statuses == ["success"]


async def test_a_lost_lease_stops_the_job_and_writes_nothing(postgres_store, test_rdb_config, user_id, tmp_path):
    await _enqueue(postgres_store, user_id, tmp_path)
    parser = _Parser().blocking()
    runtime, sender = _Runtime(postgres_store, parser), _Sender()
    worker = _worker(postgres_store, test_rdb_config, runtime, sender)

    async with _running(worker):
        await asyncio.wait_for(parser.started.wait(), 10)
        # Another worker reclaimed it: the lease and the attempt are no longer this one's.
        await postgres_store.pool.execute(
            "UPDATE jobs SET attempt = attempt + 1, lease_owner = 'other-worker' WHERE id = 'job-1'"
        )
        await _until(lambda: runtime.vectors.deleted_filters)
        await _until(lambda: not worker._runs)

    row = await _row(postgres_store)
    assert (row["status"], row["attempt"], row["lease_owner"]) == ("SERIALIZING", 2, "other-worker")
    assert runtime.vectors.deleted_filters[0][INDEXING_ATTEMPT_METADATA_KEY] == 1
    assert sender.statuses == [] and runtime.settled == []
    parser.release.set()


async def test_an_attempt_after_a_commit_finishes_without_indexing_again(
    postgres_store, test_rdb_config, user_id, tmp_path
):
    await _enqueue(postgres_store, user_id, tmp_path, workspace_ids=["ws-1"])
    [dead] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="dead-worker", lease_seconds=90)
    assert await postgres_store.document_repo.add_file_to_partition(
        "file-1",
        PARTITION,
        file_metadata={"source": "x", "degraded_stages": ["captioning"]},
        user_id=user_id,
        quota_reservation_id="job-1",
        fence_holder_id="job-1",
        queue_attempt=dead.attempt,
        queue_owner="dead-worker",
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = 'job-1'"
    )
    await postgres_store.job_repo.sweep_queue()
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '1 second' WHERE id = 'job-1'"
    )
    parser = _Parser()
    runtime, sender = _Runtime(postgres_store, parser), _Sender()

    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        await _until(lambda: sender.statuses)

    row = await _row(postgres_store)
    assert (row["status"], row["attempt"]) == ("COMPLETED", 2)
    assert (await postgres_store.job_repo.get_job("job-1")).degraded_stages == ["captioning"]
    assert parser.calls == 0
    assert [call["workspace_ids"] for call in runtime.attached] == [["ws-1"]]
    assert sender.statuses == ["success"]
    # The committed attempt's chunks are the file's vectors: nothing is removed.
    assert runtime.vectors.deleted_filters == []


async def test_a_new_attempt_removes_what_earlier_attempts_left(postgres_store, test_rdb_config, user_id, tmp_path):
    await _enqueue(postgres_store, user_id, tmp_path)
    [first] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="gone", lease_seconds=90)
    assert (
        await postgres_store.job_repo.give_back_job(job_id="job-1", attempt=first.attempt, owner="gone")
        == DocumentStatus.QUEUED
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '1 second' WHERE id = 'job-1'"
    )
    runtime, sender = _Runtime(postgres_store, _Parser()), _Sender()

    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        await _until(lambda: sender.statuses)

    assert (await _row(postgres_store))["attempt"] == 2
    assert runtime.vectors.deleted_filters == [
        {
            "partition": PARTITION,
            "file_id": "file-1",
            INDEXING_TASK_ID_METADATA_KEY: "job-1",
            "expr": f"{INDEXING_ATTEMPT_METADATA_KEY} < 2",
        }
    ]


async def test_a_stage_holding_the_cpu_past_the_lease_keeps_the_lease(
    postgres_store, test_rdb_config, user_id, tmp_path
):
    """The heartbeat runs on its own thread and connection: a held event loop doesn't lose the lease."""
    await _enqueue(postgres_store, user_id, tmp_path)
    swept = threading.Event()
    # Held past the 2 s lease, then until the sweep below has run, whatever the database's speed.
    parser = _Parser(hold_cpu=2.8, hold_until=swept)
    runtime, sender = _Runtime(postgres_store, parser), _Sender()
    swept_at: list[float] = []

    def sweep_from_another_process() -> None:
        async def sweep() -> None:
            connections = ConnectionManager(test_rdb_config.model_copy(update={"pool_min_size": 1, "pool_max_size": 1}))
            await connections.initialize()
            try:
                await PgJobRepository(lambda: connections.pool).sweep_queue()
            finally:
                await connections.shutdown()

        # Started before the parse: it waits for the loop to be held, not for the test's loop to let it start.
        assert parser.cpu_held.wait(20)
        time.sleep(2.8)  # past the 2 s lease, while the loop is held
        try:
            asyncio.run(sweep())
            swept_at.append(time.monotonic())
        finally:
            swept.set()

    sweeper = threading.Thread(target=sweep_from_another_process)
    sweeper.start()
    worker = _worker(postgres_store, test_rdb_config, runtime, sender, lease_seconds=2, heartbeat_seconds=0.5)
    async with _running(worker):
        await _until(lambda: sender.statuses, timeout=20)
    sweeper.join(10)

    # The sweep ran while the parser still held the loop: only the heartbeat's thread kept the lease.
    assert swept_at and parser.cpu_released_at is not None and swept_at[0] < parser.cpu_released_at
    row = await _row(postgres_store)
    assert (row["status"], row["attempt"], row["failures"]) == ("COMPLETED", 1, 0)
    assert sender.statuses == ["success"]


async def test_a_job_its_own_failure_poisons_is_called_back_and_its_upload_settled(
    postgres_store, test_rdb_config, user_id, tmp_path, monkeypatch
):
    """``fail_job`` poisons a retryable failure at the attempt limit: the worker's own report, so its error
    callback is the worker's to send. The sweeper sends only those of the jobs it poisons itself."""
    import services.workers.indexer_actor as indexer_actor
    from core.utils.failure_kind import Failure

    # The classifier gives no `retryable` failure before the adapter audit (#1574): the kind is forced here.
    monkeypatch.setattr(
        indexer_actor, "classify_failure", lambda _exc: Failure("retryable", "transient", retryable=True)
    )
    await _enqueue(postgres_store, user_id, tmp_path)
    await postgres_store.pool.execute("UPDATE jobs SET failures = max_attempts - 1 WHERE id = 'job-1'")
    runtime, sender = _Runtime(postgres_store, _Parser(error=RuntimeError("flaky"))), _Sender()

    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        await _until(lambda: sender.statuses and runtime.settled)

    row = await _row(postgres_store)
    assert (row["status"], row["error_code"]) == ("FAILED", "poison")
    assert sender.statuses == ["error"]
    assert runtime.settled == [("uploads/file-1", False)]


async def test_a_run_whose_job_the_sweeper_ended_is_stopped_and_settles_nothing(
    postgres_store, test_rdb_config, user_id, tmp_path
):
    """The sweeper ends a row with the attempt's token still on it: that alone doesn't make it this run's."""
    await _enqueue(postgres_store, user_id, tmp_path)
    parser = _Parser().blocking()
    runtime, sender = _Runtime(postgres_store, parser), _Sender()
    worker = _worker(postgres_store, test_rdb_config, runtime, sender)

    async with _running(worker):
        await asyncio.wait_for(parser.started.wait(), 10)
        # As the sweeper's reclaim ends a cancelled job, or one of a deleted partition.
        await postgres_store.pool.execute(
            "UPDATE jobs SET status = 'CANCELLED', error_code = 'deleted' WHERE id = 'job-1'"
        )
        await _until(lambda: not worker._runs)
        assert not parser.release.is_set()  # stopped in its stage, not at its end

    assert sender.statuses == [] and runtime.settled == []
    assert runtime.vectors.deleted_filters[0][INDEXING_ATTEMPT_METADATA_KEY] == 1
    parser.release.set()


async def test_a_run_whose_lease_expired_is_stopped_before_the_sweeper_reclaims_it(
    postgres_store, test_rdb_config, user_id, tmp_path
):
    """Still SERIALIZING, with this attempt's token: only the database's clock says the lease is gone."""
    await _enqueue(postgres_store, user_id, tmp_path)
    parser = _Parser().blocking()
    runtime, sender = _Runtime(postgres_store, parser), _Sender()
    worker = _worker(postgres_store, test_rdb_config, runtime, sender)

    async with _running(worker):
        await asyncio.wait_for(parser.started.wait(), 10)
        await postgres_store.pool.execute(
            "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = 'job-1'"
        )
        await _until(lambda: not worker._runs)

    row = await _row(postgres_store)
    assert (row["status"], row["attempt"]) == ("SERIALIZING", 1)  # no sweep ran: the worker stopped first
    assert sender.statuses == [] and runtime.settled == []
    assert runtime.vectors.deleted_filters[0][INDEXING_ATTEMPT_METADATA_KEY] == 1
    parser.release.set()


@pytest.mark.parametrize("replace", [False, True])
async def test_an_expired_attempt_not_yet_reclaimed_still_commits(postgres_store, user_id, tmp_path, replace):
    """The token decides, not the lease's clock: before the sweeper reclaims the job, no other attempt can
    exist. Refusing the commit would fail the file for good instead of retrying it (Ahmath's review)."""
    await _enqueue(postgres_store, user_id, tmp_path)
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="old", lease_seconds=90)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", job.id
    )
    repo = postgres_store.document_repo
    if replace:
        await postgres_store.pool.execute(
            "INSERT INTO files (file_id, partition_name, file_metadata) VALUES ($1, $2, '{}'::json)",
            job.file_id,
            PARTITION,
        )
    write = repo.update_file_in_partition if replace else repo.add_file_to_partition

    assert await write(
        job.file_id,
        PARTITION,
        file_metadata={"source": "old"},
        fence_holder_id=job.id,
        queue_attempt=job.attempt,
        queue_owner="old",
    )
    assert await repo.get_indexed_by_job(job.file_id, PARTITION) == job.id


async def test_a_reclaimed_attempt_cannot_commit(postgres_store, user_id, tmp_path):
    from core.utils.exceptions import FileFenceLostError

    await _enqueue(postgres_store, user_id, tmp_path)
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="old", lease_seconds=90)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", job.id
    )
    await postgres_store.job_repo.sweep_queue()

    with pytest.raises(FileFenceLostError):
        await postgres_store.document_repo.add_file_to_partition(
            job.file_id,
            PARTITION,
            file_metadata={"source": "old"},
            fence_holder_id=job.id,
            queue_attempt=job.attempt,
            queue_owner="old",
        )
    assert await postgres_store.document_repo.get_indexed_by_job(job.file_id, PARTITION) is None


async def test_claimed_file_identity_overrides_stale_upload_metadata(
    postgres_store, test_rdb_config, user_id, tmp_path
):
    await _enqueue(postgres_store, user_id, tmp_path)
    await postgres_store.pool.execute(
        """UPDATE jobs SET payload = jsonb_set(payload, '{metadata,file_id}', '"other-file"') WHERE id = 'job-1'"""
    )
    runtime, sender = _Runtime(postgres_store, _Parser()), _Sender()
    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        await _until(lambda: sender.statuses)
    assert sender.statuses == ["success"]
    assert await postgres_store.document_repo.get_indexed_by_job("file-1", PARTITION) == "job-1"
    assert not await postgres_store.document_repo.file_exists_in_partition("other-file", PARTITION)


async def test_a_retry_before_any_collection_exists_completes(postgres_store, test_rdb_config, user_id, tmp_path):
    """Ahmath's case: a new deployment, attempt 1 given back before storing anything. The retry's cleanup has
    nothing to remove and must not fail the job for good."""
    await _enqueue(postgres_store, user_id, tmp_path)
    [first] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="gone", lease_seconds=90)
    assert (
        await postgres_store.job_repo.give_back_job(job_id="job-1", attempt=first.attempt, owner="gone")
        == DocumentStatus.QUEUED
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '1 second' WHERE id = 'job-1'"
    )
    runtime, sender = _Runtime(postgres_store, _Parser()), _Sender()
    runtime.vectors.exists = False

    async with _running(_worker(postgres_store, test_rdb_config, runtime, sender)):
        await _until(lambda: sender.statuses)

    row = await _row(postgres_store)
    assert (row["status"], row["attempt"]) == ("COMPLETED", 2)
    assert sender.statuses == ["success"]
    assert runtime.vectors.deleted_filters == []
