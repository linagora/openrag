from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from typing import Any

from core.models.chunk import Chunk
from core.utils.consts import INDEXING_VISIBLE_METADATA_KEY
from core.vector_stores.vector_store import VectorStore
from services.workers.stages._common import run_with_optional_timeout, scrub_credentials, stage_timeout

INDEXING_TASK_ID_METADATA_KEY = "_openrag_indexing_task_id"
INDEXING_ATTEMPT_METADATA_KEY = "_openrag_indexing_attempt"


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
            if task_id:
                for chunk in chunks:
                    chunk.metadata[INDEXING_TASK_ID_METADATA_KEY] = str(task_id)
                    if row.get("attempt") is not None:
                        chunk.metadata[INDEXING_ATTEMPT_METADATA_KEY] = int(row["attempt"])
                        chunk.metadata[INDEXING_VISIBLE_METADATA_KEY] = False
                    else:
                        chunk.metadata[INDEXING_VISIBLE_METADATA_KEY] = True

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
