"""EmbedderSwapService — move a partition to another embedder in place.

Every embedder writes into its own dense field and a partition searches only
its embedder's field, so changing a partition's embedder without re-embedding
makes its files vanish from search. A swap re-embeds them first:

1. **Start.** Under the partition fence uploads are admitted under, refuse
   while indexing tasks are active, then record the swap. From then on, writes
   to the partition are refused until it ends.
2. **Re-embed, file by file.** Each file's stored chunk ``text`` — what the old
   embedder was given, contextualization included, so nothing is re-parsed,
   re-chunked or re-contextualized — goes through the target endpoint's
   :class:`Embedder`, and the vectors are written into the target field with a
   partial update. The partition keeps searching its current field throughout.
3. **Record.** The file's embedder record names the target model and field.
   That is also what makes a swap resumable: a file whose record already
   matches both is skipped, so a restart re-embeds nothing twice.
4. **Complete.** Under the fence, point the partition at the target embedder
   and mark the swap completed, in one transaction; uploads resume.

The old field's vectors for this partition are left where they are. Nothing
reads them once the partition has switched, a swap back re-embeds those files
again, and deleting the old embedder drops its whole field. Clearing them
after the partition unlocks would race a swap straight back to that embedder,
whose fresh vectors land in the same field.

A swap onto the embedder a partition already uses re-embeds only the files
recorded with another model or field — the repair for the drift warning reports
after an endpoint was repointed.

The job runs as a task in the API process. Its state lives in Postgres, so a
restart resumes it, and an advisory lock keeps one runner per swap across
processes. A swap whose runner stopped in another process — the old pod of a
rolling deploy — is claimed by the next process that checks (:meth:`watch`).
Each start gives the swap a new ``run_id``, and a runner writes only to its
own run: one still finishing a cancelled swap in another process cannot
advance, or complete, the swap started after it. The target endpoint is read
from the database before embedding, since the process that runs the swap need
not be the one it was started on, nor the one that last edited the endpoint.

A chunk longer than the target's window is cut before it is embedded, as at
indexing; the swap counts them (``chunks_over_window``) rather than re-chunk.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from core.config.model_endpoints import DEFAULT_ENDPOINT_ALIAS, embedder_fingerprint
from core.models.embedder_swap import EmbedderSwapStatus
from core.utils.exceptions import ConflictError, PartitionNotFoundError, ValidationError, VDBError
from core.utils.logging import get_logger
from services.storage.committed_chunks import STAMP_FIELDS, drop_stale_rows
from services.workers.embedder_provenance import embedder_provenance
from services.workers.task_cancellation import count_active_indexing_tasks

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.embeddings.embedder import Embedder
    from core.ports.document_repo import DocumentRepository
    from core.ports.model_endpoint_repo import ModelEndpointRepository
    from core.ports.partition_repo import PartitionRepository
    from core.vector_stores import VectorStore
    from services.orchestrators.partition_service import PartitionService

logger = get_logger()


class _SwapStopped(Exception):
    """The swap stopped running under the job: cancelled, or its partition deleted."""


class EmbedderSwapService:
    """Start, observe, cancel and run partition embedder swaps."""

    def __init__(
        self,
        *,
        partition_repo: PartitionRepository,
        document_repo: DocumentRepository,
        vector_store: VectorStore,
        partition_service: PartitionService,
        config: Settings,
        embedder_factory: Callable[[str], Embedder],
        collection: str,
        model_endpoint_repo: ModelEndpointRepository | None = None,
        refresh_endpoints: Callable[[], Awaitable[None]] | None = None,
        task_state_manager_factory: Callable[[], Any] | None = None,
        count_unfinished_jobs: Callable[[str], Awaitable[int]] | None = None,
        task_lookup_timeout: float = 60.0,
        resume_interval: float = 60.0,
    ) -> None:
        self._partition_repo = partition_repo
        self._document_repo = document_repo
        self._vector_store = vector_store
        self._partition_service = partition_service
        self._config = config
        self._embedder_factory = embedder_factory
        self._collection = collection
        self._model_endpoint_repo = model_endpoint_repo
        self._refresh_endpoints = refresh_endpoints
        self._task_state_manager_factory = task_state_manager_factory
        # With the queue backend: a partition's unfinished queue jobs, in place of the Ray tasks.
        self._count_unfinished_jobs = count_unfinished_jobs
        self._task_lookup_timeout = task_lookup_timeout
        self._resume_interval = resume_interval
        # Jobs running in this process, by partition.
        self._jobs: dict[str, asyncio.Task[None]] = {}
        self._watcher: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------

    async def start(self, partition: str, target_embedder: str) -> dict:
        """Start re-embedding *partition* with *target_embedder*; return the swap."""
        if not await self._partition_service.partition_exists(partition):
            raise PartitionNotFoundError(f"Partition '{partition}' does not exist.")
        embedder, field = await self._resolve_target(target_embedder)

        async with self._partition_service.operation_lock(partition):
            active = await self._count_active_indexing_tasks(partition)
            if active:
                raise ConflictError(
                    f"Partition '{partition}' has {active} indexing task(s) in progress. "
                    "Start the embedder swap once they finish, so their files are re-embedded too.",
                    code="INDEXING_IN_PROGRESS",
                )
            # A copy runs outside the fence, holding the copy lock until its file row exists.
            copy_in_progress = getattr(self._partition_repo, "copy_in_progress", None)
            if copy_in_progress is not None and await copy_in_progress(partition):
                raise ConflictError(
                    f"A file is being copied into partition '{partition}'. "
                    "Start the embedder swap once the copy finishes, so it is re-embedded too.",
                    code="INDEXING_IN_PROGRESS",
                )
            row = await self._partition_repo.get_partition_row(partition)
            if row is None:
                raise PartitionNotFoundError(f"Partition '{partition}' does not exist.")
            files = await self._files_to_reembed(partition, embedder, field)
            swap = await self._partition_repo.start_embedder_swap(
                partition,
                source_embedder=row.get("embedder") or DEFAULT_ENDPOINT_ALIAS,
                target_embedder=target_embedder,
                files_total=len(files),
            )
        if swap is None:
            raise ConflictError(
                f"An embedder swap is already running on partition '{partition}'.",
                code="EMBEDDER_SWAP_IN_PROGRESS",
            )

        logger.bind(partition=partition, target_embedder=target_embedder, files=len(files)).info(
            "Started embedder swap"
        )
        self._launch(partition)
        return _serialize(swap)

    async def get(self, partition: str) -> dict | None:
        """The running swap of *partition*, how its last one ended, or ``None``.

        ``None`` when the partition never swapped. That is the usual answer, not
        an error: the admin UI asks on every documents and partition page.

        Also restarts the job of a running swap no process is running — its
        runner died — so a swap is never stranded until the next restart.
        """
        swap = await self._partition_repo.get_embedder_swap(partition)
        if swap is None:
            return None
        if swap["status"] == EmbedderSwapStatus.RUNNING:
            self._launch(partition)
        return _serialize(swap)

    async def cancel(self, partition: str) -> dict:
        """Stop a running swap. The partition stays on its current embedder."""
        swap = await self._partition_repo.update_embedder_swap(
            partition,
            status=EmbedderSwapStatus.CANCELLED.value,
            finished_at=datetime.now(UTC),
        )
        if swap is None:
            raise ConflictError(
                f"No embedder swap is running on partition '{partition}'.",
                code="EMBEDDER_SWAP_NOT_RUNNING",
            )
        job = self._jobs.get(partition)
        if job is not None:
            job.cancel()
        logger.bind(partition=partition).info("Cancelled embedder swap")
        return _serialize(swap)

    async def resume_running(self) -> int:
        """Restart the job of every running swap no process runs."""
        swaps = await self._partition_repo.list_embedder_swaps(EmbedderSwapStatus.RUNNING.value)
        for swap in swaps:
            self._launch(swap["partition"])
        return len(swaps)

    async def watch(self) -> int:
        """Resume the running swaps, then keep claiming the ones left without a runner.

        Called at startup. Once is not enough: a swap another process runs
        cannot be claimed until that process lets go. In a rolling deploy the
        old pod holds it while the new one starts, then stops the job as it
        shuts down, and the swap would stay running with nothing re-embedding —
        refusing the partition's uploads — until someone read it. So every
        ``resume_interval`` seconds the claim is tried again; a process already
        running the swap, here or elsewhere, keeps it.
        """
        resumed = await self.resume_running()
        if self._watcher is None or self._watcher.done():
            self._watcher = asyncio.create_task(self._keep_resuming(), name="embedder-swap-watch")
        return resumed

    async def _keep_resuming(self) -> None:
        while True:
            await asyncio.sleep(self._resume_interval)
            try:
                await self.resume_running()
            except Exception as exc:  # noqa: BLE001 - a database blip: the next round tries again
                logger.warning(f"Could not check for embedder swaps left without a runner: {exc}")

    async def shutdown(self) -> None:
        """Stop this process's jobs without changing their status, so they resume."""
        if self._watcher is not None:
            # First, or it could start a job again while the others stop.
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
            self._watcher = None
        jobs = [job for job in self._jobs.values() if not job.done()]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    # ------------------------------------------------------------------
    # Job
    # ------------------------------------------------------------------

    def _launch(self, partition: str) -> None:
        job = self._jobs.get(partition)
        if job is not None and not job.done():
            return
        self._jobs[partition] = asyncio.create_task(self._run(partition), name=f"embedder-swap:{partition}")

    async def _run(self, partition: str) -> None:
        async with self._partition_repo.embedder_swap_runner_lock(partition) as claimed:
            if not claimed:
                return  # another process runs it
            swap = await self._partition_repo.get_embedder_swap(partition)
            if swap is None or swap["status"] != EmbedderSwapStatus.RUNNING:
                return
            run_id = swap["run_id"]
            log = logger.bind(partition=partition, target_embedder=swap["target_embedder"])
            try:
                await self._reembed_partition(swap)
                if await self._complete(swap):
                    log.info("Completed embedder swap")
            except _SwapStopped:
                # Cancelled through the API, or the partition deleted.
                log.info("Embedder swap stopped")
            except asyncio.CancelledError:
                # Cancelled through the API in this process, or the process is
                # shutting down — then the swap stays running and resumes.
                log.info("Embedder swap job stopped")
                raise
            except Exception as exc:
                log.exception("Embedder swap failed")
                await self._partition_repo.update_embedder_swap(
                    partition,
                    run_id=run_id,
                    status=EmbedderSwapStatus.FAILED.value,
                    error=str(exc) or type(exc).__name__,
                    finished_at=datetime.now(UTC),
                )

    async def _reembed_partition(self, swap: dict) -> None:
        partition, run_id = swap["partition"], swap["run_id"]
        target = swap["target_embedder"]
        # Resolved again here, not carried from the start: this is the process
        # that embeds, and it may not be the one the swap was started on.
        embedder, field = await self._resolve_target(target)
        window = await self._target_window(target, embedder)

        # Listed again rather than trusted from the start: files deleted since
        # need no work. On a resume, the files an earlier run re-embedded are
        # recorded with the target already: they drop out here and stay
        # counted in files_done.
        files = await self._files_to_reembed(partition, embedder, field)
        done = swap.get("files_done") or 0
        over_window = swap.get("chunks_over_window") or 0
        await self._progress(partition, run_id, files_total=done + len(files), files_done=done)
        for file in files:
            file_over_window = await self._reembed_file(partition, file["file_id"], target, embedder, field, window)
            if file_over_window is not None:
                over_window += file_over_window
                done += 1
            # Doubles as the cancellation check: the update only applies to a
            # swap that is still running, and still this run.
            await self._progress(partition, run_id, files_done=done, chunks_over_window=over_window)
        # Searches switch to the field on completion, and Milvus refuses them on
        # a newly added field until its data is flushed.
        await self._vector_store.make_searchable(field)

    async def _files_to_reembed(self, partition: str, embedder: Embedder, field: str) -> list[dict]:
        """The files of *partition* not yet recorded with *embedder*'s model in *field*."""
        model_name = getattr(embedder, "model_name", None)
        return [
            file
            for file in await self._document_repo.list_file_embedders(partition)
            if model_name is None
            or file.get("embedder_model_name") != model_name
            or file.get("embedder_vector_field") != field
        ]

    async def _reembed_file(
        self, partition: str, file_id: str, target: str, embedder: Embedder, field: str, window: int | None
    ) -> int | None:
        """Re-embed one file's chunks into *field*; return how many exceed *window*.

        ``None`` for a file left as it was: it has chunks, none of the version the catalog holds.
        """
        stored = await self._vector_store.query_chunks_by_filter(
            self._collection,
            {"partition": partition, "file_id": file_id},
            output_fields=["_id", "text", "token_count", *STAMP_FIELDS],
        )
        # An older version's chunks, left by a replacement whose cleanup hasn't run, are hidden from
        # search whatever their vectors: embedding them would only cost the endpoint.
        rows = await drop_stale_rows(self._document_repo, stored, partition=partition, file_id=file_id)
        if stored and not rows:
            # The catalog and the store disagree on this file, and search already hides it. Recorded as
            # moved, it would have no vector in the new field and no later run would look at it again.
            # Failing the swap instead would block the partition on one file nothing can embed.
            logger.bind(partition=partition, file_id=file_id, target_embedder=target).warning(
                "Not re-embedding a file: none of its chunks belong to the version in the catalog. It stays "
                "recorded with its previous embedder; index it again"
            )
            return None
        over_window = _count_over_window(rows, window)
        if over_window:
            logger.bind(partition=partition, file_id=file_id, target_embedder=target, embedder_window=window).warning(
                f"{over_window} chunk(s) exceed {target}'s {window - 1}-token limit and will be truncated "
                "before embedding — their tail will not be retrievable"
            )
        if rows:
            vectors = await embedder.embed([row.get("text") or "" for row in rows])
            if len(vectors) != len(rows):
                raise ValueError(
                    f"Embedder '{target}' returned {len(vectors)} vectors for {len(rows)} chunks of '{file_id}'."
                )
            await self._vector_store.ensure_vector_field(field, len(vectors[0]))
            by_id = {str(row["_id"]): vector for row, vector in zip(rows, vectors, strict=True)}
            # Deleting a file stays allowed during a swap, and a write naming a
            # chunk deleted since is refused whole. Drop what is gone and write
            # the rest — repeatedly, because the next delete can land between
            # this query and the retry. The loop ends: each pass writes, or
            # strictly shrinks a finite set. A failure with nothing deleted is
            # a real one and propagates.
            while by_id:
                try:
                    await self._vector_store.write_vectors(field, by_id)
                    break
                except VDBError:
                    remaining = await self._vector_store.query_chunks_by_filter(
                        self._collection,
                        {"partition": partition, "file_id": file_id},
                        output_fields=["_id"],
                    )
                    still_there = {str(row["_id"]) for row in remaining}
                    if still_there >= by_id.keys():
                        raise
                    by_id = {chunk_id: vector for chunk_id, vector in by_id.items() if chunk_id in still_there}
        # Recorded even for a file with no chunks, so a resume skips it.
        await self._document_repo.record_file_embedder(file_id, partition, embedder_provenance(embedder, target, field))
        return over_window

    async def _complete(self, swap: dict) -> bool:
        partition = swap["partition"]
        # Under the fence uploads are admitted under, so no file is admitted
        # against the old embedder between the switch and the cache reload —
        # in this process. The others reload on the revision the completion
        # bumps, which they check under the same fence.
        async with self._partition_service.operation_lock(partition):
            completed = await self._partition_repo.complete_embedder_swap(partition, run_id=swap["run_id"])
            if completed is None:
                return False
            await self._partition_service.load_partitions()
        return True

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _resolve_target(self, target_embedder: str) -> tuple[Embedder, str]:
        """The target's embedder and field, built from the endpoint as the database has it."""
        await self._refresh_if_edited(target_embedder)
        field = self._target_vector_field(target_embedder)
        return self._embedder_factory(target_embedder), field

    async def _refresh_if_edited(self, target_embedder: str) -> None:
        """Reload this process's endpoint registry if the target was edited elsewhere.

        The registry is a cache, loaded at startup and on this process's own
        endpoint writes. With several API processes, an edit committed by
        another one leaves it stale, and a swap embedding with the endpoint as
        it was fills the target field with vectors no query can match, under
        provenance naming the old model — invisible, since the field is the one
        the partition is about to read. The stored fingerprint decides, the
        same one the indexer checks before it records a file. Edits to a
        running swap's target are refused, so what this reads holds until the
        swap ends.
        """
        repo, refresh = self._model_endpoint_repo, self._refresh_endpoints
        if repo is None or refresh is None or target_embedder == DEFAULT_ENDPOINT_ALIAS:
            return
        row = await repo.get(target_embedder, "embedder")
        if row is None:
            return  # deleted, or never there: _target_vector_field answers for it
        stored = embedder_fingerprint(row.endpoint, row.model_name, row.extra)
        loaded = self._config.models.embedder.get(target_embedder)
        if loaded is not None and stored == embedder_fingerprint(loaded.endpoint, loaded.model_name, loaded.extra):
            return
        logger.bind(embedder=target_embedder).info("Reloading model endpoints: the swap target was edited elsewhere")
        await refresh()

    async def _target_window(self, target_embedder: str, embedder: Embedder) -> int | None:
        """The window *embedder* embeds, in tokens, as indexing bounds it.

        The endpoint's ``max_model_len``, else the deployment's; lowered to
        what the server serves when that is smaller. ``None`` when unknown.
        """
        endpoint = self._config.models.embedder.get(target_embedder)
        configured = (endpoint.extra or {}).get("max_model_len") if endpoint is not None else None
        configured = configured or getattr(getattr(self._config, "embedder", None), "max_model_len", None)
        if not configured:
            return None
        served_window = getattr(embedder, "served_window", None)
        served = await served_window() if served_window is not None else None
        if isinstance(served, int) and 0 < served < int(configured):
            return served
        return int(configured)

    def _target_vector_field(self, target_embedder: str) -> str:
        if target_embedder == DEFAULT_ENDPOINT_ALIAS:
            raise ValidationError(
                f"Name the embedder to swap to; '{DEFAULT_ENDPOINT_ALIAS}' follows whichever one is default.",
                code="EMBEDDER_ALIAS_NOT_ALLOWED",
            )
        endpoint = self._config.models.embedder.get(target_embedder)
        if endpoint is None:
            raise ValidationError(
                f"Embedder endpoint '{target_embedder}' not found.",
                code="MODEL_ENDPOINT_NOT_FOUND",
            )
        field = getattr(endpoint, "vector_field", None)
        if not field:
            raise ConflictError(
                f"Embedder '{target_embedder}' has no vector field; run the database migrations first.",
                code="EMBEDDER_VECTOR_FIELD_MISSING",
            )
        return field

    async def _progress(self, partition: str, run_id: str, **fields: int) -> None:
        if await self._partition_repo.update_embedder_swap(partition, run_id=run_id, **fields) is None:
            raise _SwapStopped

    async def _count_active_indexing_tasks(self, partition: str) -> int:
        if self._count_unfinished_jobs is not None:
            return await self._count_unfinished_jobs(partition)
        if self._task_state_manager_factory is None:
            return 0
        return await count_active_indexing_tasks(
            self._task_state_manager_factory(),
            partition=partition,
            timeout=self._task_lookup_timeout,
        )


def _count_over_window(rows: list[dict], window: int | None) -> int:
    """How many *rows* are longer than what *window* embeds.

    An estimate, from each chunk's stored ``token_count``: contextualization
    adds to the text after it is counted, and the target's tokenizer may count
    differently. A chunk without a count is not counted.
    """
    if not window or window <= 0:
        return 0
    limit = window - 1  # truncate_prompt_tokens, see VLLMEmbedder
    return sum(1 for row in rows if isinstance(row.get("token_count"), int) and row["token_count"] > limit)


def _serialize(swap: dict) -> dict:
    """JSON-ready swap row. ``run_id`` stays internal: it is the runner's, not the API's."""
    return {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in swap.items()
        if key != "run_id"
    }


__all__ = ["EmbedderSwapService"]
