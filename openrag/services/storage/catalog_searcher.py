"""Check catalog membership after retrieval, including chunk expansion."""

from __future__ import annotations

from itertools import islice
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

from core.models.chunk import Chunk
from core.models.retrieval_trace import QueryRetrievalTrace, TraceRemovalReason, TraceStage
from core.observability.monitoring import ORPHAN_CHUNKS_DROPPED, STALE_CHUNKS_DROPPED
from core.ports.document_repo import DocumentRepository
from core.retrieval.searcher import RetrievalSearcher
from core.utils.logging import get_logger

logger = get_logger()

if TYPE_CHECKING:
    from core.retrieval.trace import RetrievalTraceBuilder

# Shared across named searchers so creating a new instance cannot bypass the
# warning budget. This stores no document identities or catalog decisions.
_orphan_warning_lock = Lock()
_next_orphan_warning_at = 0.0
_next_stale_warning_at = 0.0


def _warn_stale(keys: set[tuple[str, str]], dropped_chunks: int) -> None:
    global _next_stale_warning_at
    with _orphan_warning_lock:
        now = monotonic()
        if now < _next_stale_warning_at:
            return
        _next_stale_warning_at = now + 60.0
    logger.bind(
        dropped_chunks=dropped_chunks,
        dropped_files=len(keys),
        stale_files_sample=[
            {"partition": partition[:128], "file_id": file_id[:128]} for partition, file_id in islice(keys, 10)
        ],
    ).warning(
        "Dropped chunks of a different version of a file; file keys are sampled and truncated, "
        "warnings limited to once per minute"
    )


def _warn_orphans(keys: set[tuple[str, str]], dropped_chunks: int) -> None:
    global _next_orphan_warning_at
    with _orphan_warning_lock:
        now = monotonic()
        if now < _next_orphan_warning_at:
            return
        _next_orphan_warning_at = now + 60.0
    logger.bind(
        dropped_chunks=dropped_chunks,
        dropped_files=len(keys),
        orphaned_files_sample=[
            {"partition": partition[:128], "file_id": file_id[:128]} for partition, file_id in islice(keys, 10)
        ],
    ).warning(
        "Dropped chunks absent from the catalog; file keys are sampled and truncated, warnings limited to once per minute"
    )


def _mark_stage_removals(stage: TraceStage, reasons: dict[str, TraceRemovalReason]) -> TraceStage:
    candidates = [
        candidate.model_copy(update={"removal_reason": reasons[candidate.id]})
        if candidate.id in reasons and candidate.removal_reason is None
        else candidate
        for candidate in stage.candidates
    ]
    if candidates == stage.candidates:
        return stage
    return stage.model_copy(update={"candidates": candidates})


def _mark_query_trace_removals(
    query_trace: QueryRetrievalTrace, reasons: dict[str, TraceRemovalReason]
) -> QueryRetrievalTrace:
    return query_trace.model_copy(
        update={
            "stages": [_mark_stage_removals(stage, reasons) for stage in query_trace.stages],
            "query_traces": [_mark_query_trace_removals(child, reasons) for child in query_trace.query_traces],
        }
    )


def _mark_trace_removals(trace: RetrievalTraceBuilder, reasons: dict[str, TraceRemovalReason]) -> None:
    for stage_name, stage in trace.stages.items():
        trace.stages[stage_name] = _mark_stage_removals(stage, reasons)
    trace.query_traces = [_mark_query_trace_removals(child, reasons) for child in trace.query_traces]


class CatalogSearcher(RetrievalSearcher):
    def __init__(self, searcher: RetrievalSearcher, document_repo: DocumentRepository) -> None:
        self._searcher = searcher
        self._document_repo = document_repo

    async def _filter(self, chunks: list[Chunk], *, trace: RetrievalTraceBuilder | None = None) -> list[Chunk]:
        if not chunks:
            return []
        keys = {(chunk.partition, chunk.document_id) for chunk in chunks}
        # No fallback or cache: a catalog outage must never expose deleted files.
        existing = await self._document_repo.get_indexed_documents(keys)
        result, orphaned_chunks, stale_chunks = [], [], []
        for chunk in chunks:
            key = (chunk.partition, chunk.document_id)
            if key not in existing:
                orphaned_chunks.append(chunk)
            elif chunk._generation is not None and chunk._generation != existing[key]:
                stale_chunks.append(chunk)
            else:
                result.append(chunk)
        if orphaned_chunks:
            ORPHAN_CHUNKS_DROPPED.inc(len(orphaned_chunks))
            _warn_orphans({(chunk.partition, chunk.document_id) for chunk in orphaned_chunks}, len(orphaned_chunks))
        if stale_chunks:
            STALE_CHUNKS_DROPPED.inc(len(stale_chunks))
            _warn_stale({(chunk.partition, chunk.document_id) for chunk in stale_chunks}, len(stale_chunks))
        if trace is not None and (orphaned_chunks or stale_chunks):
            orphan = TraceRemovalReason(
                code="catalog_filter",
                explanation="Candidate was removed because its file is absent from the document catalog.",
            )
            stale = TraceRemovalReason(
                code="stale_generation",
                explanation="The chunk belongs to a different version of the file than the one in the catalog.",
            )
            reasons = {chunk.id: orphan for chunk in orphaned_chunks}
            reasons.update({chunk.id: stale for chunk in stale_chunks})
            _mark_trace_removals(trace, reasons)
        return result

    async def search(
        self,
        query: str,
        partition: list[str],
        top_k: int,
        filter: str | None = None,
        filter_params: dict | None = None,
        similarity_threshold: float = 0.0,
        with_surrounding_chunks: bool = True,
        trace: RetrievalTraceBuilder | None = None,
    ) -> list[Chunk]:
        kwargs = {}
        if trace is not None:
            kwargs["trace"] = trace
        return await self._filter(
            await self._searcher.search(
                query=query,
                partition=partition,
                top_k=top_k,
                filter=filter,
                filter_params=filter_params,
                similarity_threshold=similarity_threshold,
                with_surrounding_chunks=with_surrounding_chunks,
                **kwargs,
            ),
            trace=trace,
        )

    async def get_surrounding_chunks(
        self,
        chunks: list[Chunk],
        allowed_file_ids: list[str] | None = None,
    ) -> list[Chunk]:
        return await self._filter(
            await self._searcher.get_surrounding_chunks(chunks=chunks, allowed_file_ids=allowed_file_ids)
        )

    async def get_csv_row_chunks(
        self,
        partition: str,
        file_id: str,
        row_number: int,
        limit: int = 10,
        allowed_file_ids: list[str] | None = None,
        table_id: str | None = None,
        filter: str | None = None,
    ) -> list[Chunk]:
        return await self._filter(
            await self._searcher.get_csv_row_chunks(
                partition=partition,
                file_id=file_id,
                row_number=row_number,
                limit=limit,
                allowed_file_ids=allowed_file_ids,
                table_id=table_id,
                filter=filter,
            )
        )

    async def get_related_chunks(
        self,
        partition: str,
        relationship_id: str,
        limit: int,
        allowed_file_ids: list[str] | None = None,
        filter: str | None = None,
    ) -> list[Chunk]:
        return await self._filter(
            await self._searcher.get_related_chunks(
                partition=partition,
                relationship_id=relationship_id,
                limit=limit,
                allowed_file_ids=allowed_file_ids,
                filter=filter,
            )
        )

    async def get_ancestor_chunks(
        self,
        partition: str,
        file_id: str,
        limit: int,
        max_ancestor_depth: int | None = None,
        allowed_file_ids: list[str] | None = None,
        filter: str | None = None,
    ) -> list[Chunk]:
        return await self._filter(
            await self._searcher.get_ancestor_chunks(
                partition=partition,
                file_id=file_id,
                limit=limit,
                max_ancestor_depth=max_ancestor_depth,
                allowed_file_ids=allowed_file_ids,
                filter=filter,
            )
        )


__all__ = ["CatalogSearcher"]
