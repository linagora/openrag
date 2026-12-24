from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from core.models.catalog import INDEXING_TASK_ID_METADATA_KEY as INDEXING_TASK_ID_METADATA_KEY
from core.models.chunk import Chunk
from core.vector_stores.vector_store import VectorStore
from services.workers.stages._common import run_with_optional_timeout, scrub_credentials, stage_timeout

# A queue job's attempt, next to its task id (IDX_03B_SPEC section 4): every
# run of a job shares the task id, so cleanup filters on the attempt too. Only
# queue attempts set it; a Ray task's chunks keep the task id alone.
INDEXING_ATTEMPT_METADATA_KEY = "_openrag_indexing_attempt"


def attempt_vector_filter(*, partition: str, file_id: str, job_id: str, attempt: int) -> dict[str, Any]:
    """The chunks one queue attempt wrote: what a failed, cancelled or stale attempt removes."""
    if attempt < 1:
        raise ValueError("A queue attempt is numbered from 1.")
    return {
        "partition": partition,
        "file_id": file_id,
        INDEXING_TASK_ID_METADATA_KEY: str(job_id),
        INDEXING_ATTEMPT_METADATA_KEY: int(attempt),
    }


def earlier_attempts_vector_filter(*, partition: str, file_id: str, job_id: str, attempt: int) -> dict[str, Any]:
    """The chunks every earlier attempt of a job left: what a new attempt removes first.

    Safe only because ``attempt`` never goes down: a run that died, was cut off
    or could not clean up left its chunks under a number no later run uses.
    """
    if attempt < 1:
        raise ValueError("A queue attempt is numbered from 1.")
    return {
        "partition": partition,
        "file_id": file_id,
        INDEXING_TASK_ID_METADATA_KEY: str(job_id),
        "expr": f"{INDEXING_ATTEMPT_METADATA_KEY} < {int(attempt)}",
    }


def job_vector_filter(*, partition: str, file_id: str, job_id: str) -> dict[str, Any]:
    """Every chunk any attempt of a job wrote: what a job that ended with no later run leaves."""
    return {"partition": partition, "file_id": file_id, INDEXING_TASK_ID_METADATA_KEY: str(job_id)}


async def _delete_stored(vector_store: VectorStore, filters: dict[str, Any], collection: str) -> int:
    """Delete the chunks ``filters`` names, if the store has a collection to hold any.

    A deployment that hasn't stored a chunk yet has no collection, and a delete
    against it raises: a retry's cleanup would fail the job for good, and the
    sweeper's removal would fail every round. With no collection, no attempt
    stored anything, so there is nothing to remove. ``collection`` is the
    store's own (``"default"`` names it, as elsewhere in the port).
    """
    if not await vector_store.collection_exists(collection):
        return 0
    return await vector_store.delete_by_filter(filters)


async def remove_attempt_vectors(
    vector_store: VectorStore,
    *,
    partition: str,
    file_id: str,
    job_id: str,
    attempt: int,
    collection: str = "default",
) -> int:
    """Remove one queue attempt's chunks, never another attempt's (I3)."""
    return await _delete_stored(
        vector_store,
        attempt_vector_filter(partition=partition, file_id=file_id, job_id=job_id, attempt=attempt),
        collection,
    )


async def remove_job_vectors(
    vector_store: VectorStore, *, partition: str, file_id: str, job_id: str, collection: str = "default"
) -> int:
    """Remove every chunk of a job that ended with no later run (the sweeper's recorded removal)."""
    return await _delete_stored(
        vector_store, job_vector_filter(partition=partition, file_id=file_id, job_id=job_id), collection
    )


async def remove_earlier_attempt_vectors(
    vector_store: VectorStore,
    *,
    partition: str,
    file_id: str,
    job_id: str,
    attempt: int,
    indexed_by_job: str | None,
    collection: str = "default",
) -> int:
    """Remove what earlier attempts of a job left, before this attempt writes (section 4).

    ``indexed_by_job`` is the file's catalog row's (``get_indexed_by_job``).
    When it names this job, an earlier attempt committed: its chunks are the
    file's vectors, and this attempt only finishes what follows the commit
    (R8, P10). Removing them would leave the file in the catalog with nothing
    for search to find, so nothing is removed.
    """
    if indexed_by_job == str(job_id):
        return 0
    return await _delete_stored(
        vector_store,
        earlier_attempts_vector_filter(partition=partition, file_id=file_id, job_id=job_id, attempt=attempt),
        collection,
    )


async def store_stage(
    row: MutableMapping[str, Any],
    vector_store: VectorStore,
    *,
    timeout: float | None = None,
    per_chunk_timeout: float = 0.0,
    vector_field: str | None = None,
    indexed_at: datetime | None = None,
) -> MutableMapping[str, Any]:
    """Upsert ``row["chunks"]`` into the configured vector collection.

    Tenant routing stays on each chunk's ``partition`` field. The vector
    store collection argument remains the configured backend collection.

    ``vector_field`` is the dense field of the partition's embedder, created
    here on first use.
    """

    try:
        chunks = row.get("chunks")
        if not _is_chunk_list(chunks):
            raise ValueError("store_stage row must contain a list[Chunk] under 'chunks'")
        if chunks:
            embedding = chunks[0].embedding
            if embedding is None:
                raise ValueError("store_stage received chunks without embeddings")
            await vector_store.ensure_collection("default", len(embedding), vector_field=vector_field)
            if vector_field is not None:
                await vector_store.ensure_vector_field(vector_field, len(embedding))
            task_id = row.get("task_id")
            attempt = row.get("attempt")
            if task_id:
                for chunk in chunks:
                    chunk.metadata[INDEXING_TASK_ID_METADATA_KEY] = str(task_id)
                    if attempt is not None:
                        chunk.metadata[INDEXING_ATTEMPT_METADATA_KEY] = int(attempt)

        effective_timeout = stage_timeout(timeout, len(chunks), per_item_timeout=per_chunk_timeout)
        # One indexation timestamp shared by the Milvus chunks (via the upsert
        # arg below) and the Postgres catalog row (read back from the row in the
        # orchestrator). Keep it a ``datetime``: the catalog write binds it to a
        # ``timestamptz`` column and asyncpg rejects a pre-stringified value.
        indexed_at = indexed_at if indexed_at is not None else datetime.now(UTC)
        row["indexed_at"] = indexed_at

        document = row.get("document")
        protected_metadata = getattr(document, "metadata", None)
        if not isinstance(protected_metadata, Mapping) or not protected_metadata:
            protected_metadata = None
        upsert_kwargs = {"indexed_at": indexed_at, "vector_field": vector_field}
        if protected_metadata is not None:
            upsert_kwargs["protected_metadata"] = protected_metadata

        guard = row.get("vector_write_guard")
        async with guard() if guard is not None and chunks else nullcontext():
            row["stored_count"] = await run_with_optional_timeout(
                lambda: vector_store.upsert(chunks, **upsert_kwargs),
                effective_timeout,
            )
        row["stage"] = "stored"
        row.pop("error", None)
        return row
    except Exception as exc:
        row["stage"] = "store_failed"
        row["error"] = str(exc)
        raise
    finally:
        scrub_credentials(row)


def _is_chunk_list(value: Any) -> bool:
    """Return whether ``value`` is a concrete list of domain chunks."""
    return isinstance(value, list) and all(isinstance(chunk, Chunk) for chunk in value)
