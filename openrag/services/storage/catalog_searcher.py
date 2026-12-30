"""Check catalog membership after retrieval, including chunk expansion."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from itertools import islice
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

import grpc
from core.models.chunk import Chunk
from core.models.retrieval_trace import QueryRetrievalTrace, TraceRemovalReason, TraceStage
from core.observability.monitoring import ORPHAN_CHUNKS_DROPPED, STALE_CHUNKS_DROPPED
from core.ports.document_repo import DocumentRepository
from core.retrieval.searcher import RetrievalSearcher
from core.utils.exceptions import VDBError
from core.utils.logging import get_logger
from pymilvus.exceptions import MilvusException
from services.storage.milvus_store import MilvusVectorStore

logger = get_logger()

if TYPE_CHECKING:
    from core.retrieval.trace import RetrievalTraceBuilder

# Shared across named searchers so creating a new instance cannot bypass the
# warning budget. This stores no document identities or catalog decisions.
_orphan_warning_lock = Lock()
_next_orphan_warning_at = 0.0
_next_stale_warning_at = 0.0
_next_short_fill_warning_at = 0.0

# Widening a read that came back short of its limit: each pass doubles the window, to at most
# eight times the limit. Milvus refuses a query whose offset plus limit passes 16384.
_FILL_GROWTH = 2
_FILL_MAX_FACTOR = 8
_FILL_MAX_WINDOW = 16_000
_FILL_MAX_READS = 4
# How many older versions a repeated read leaves out in the store: each one lengthens its filter.
_FILL_MAX_LEFT_OUT = 50

# What a failed read of the vector store raises. The searcher also asks the catalog, for the files to
# read: a catalog failure is none of these.
_STORE_READ_ERRORS = (VDBError, MilvusException, grpc.RpcError)


def _fill_window_cap(limit: int) -> int:
    return max(limit, min(limit * _FILL_MAX_FACTOR, _FILL_MAX_WINDOW))


def _leaving_out(filter: str | None, versions: Iterable[tuple[str, str]]) -> str | None:
    """``filter``, leaving out versions the catalog refused, each a file id and the raw ``indexed_at`` of its chunks.

    A chunk without ``indexed_at`` is kept, as the catalog check keeps it: ``!=`` alone would drop it.
    """
    literal = MilvusVectorStore._format_value
    refused = [
        f"(file_id != {literal(file_id)} or indexed_at is null or indexed_at != {literal(stamp)})"
        for file_id, stamp in versions
    ]
    if not refused:
        return filter
    return " and ".join([f"({filter})", *refused] if filter else refused)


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


def record_stale_chunks(keys: set[tuple[str, str]], dropped_chunks: int) -> None:
    """Count and log chunks dropped for their version, by search or by a direct read (``committed_chunks``)."""
    STALE_CHUNKS_DROPPED.inc(dropped_chunks)
    _warn_stale(keys, dropped_chunks)


def _warn_short_fill(*, limit: int, window: int, kept_chunks: int) -> None:
    global _next_short_fill_warning_at
    with _orphan_warning_lock:
        now = monotonic()
        if now < _next_short_fill_warning_at:
            return
        _next_short_fill_warning_at = now + 60.0
    logger.bind(limit=limit, window=window, kept_chunks=kept_chunks).warning(
        "A chunk read returned fewer chunks than asked for: leftover chunks fill its widest window; "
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

    async def _classify(
        self, chunks: list[Chunk], also: Iterable[tuple[str, str]] = ()
    ) -> tuple[list[Chunk], list[Chunk], list[Chunk], dict[tuple[str, str], datetime]]:
        """Split chunks into the ones to keep, the orphaned and the stale, without recording anything.

        Also returns the catalog's answer, for the chunks' files and those in ``also``.
        """
        keys = {(chunk.partition, chunk.document_id) for chunk in chunks} | set(also)
        if not keys:
            return [], [], [], {}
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
        return result, orphaned_chunks, stale_chunks, existing

    @staticmethod
    def _record(
        orphaned_chunks: list[Chunk], stale_chunks: list[Chunk], trace: RetrievalTraceBuilder | None = None
    ) -> None:
        """Count, log and trace the chunks dropped, once per read."""
        if orphaned_chunks:
            ORPHAN_CHUNKS_DROPPED.inc(len(orphaned_chunks))
            _warn_orphans({(chunk.partition, chunk.document_id) for chunk in orphaned_chunks}, len(orphaned_chunks))
        if stale_chunks:
            record_stale_chunks({(chunk.partition, chunk.document_id) for chunk in stale_chunks}, len(stale_chunks))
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

    async def _filter(self, chunks: list[Chunk], *, trace: RetrievalTraceBuilder | None = None) -> list[Chunk]:
        result, orphaned_chunks, stale_chunks, _ = await self._classify(chunks)
        self._record(orphaned_chunks, stale_chunks, trace)
        return result

    async def _fill(
        self, fetch: Callable[[int, str | None], Awaitable[list[Chunk]]], limit: int, filter: str | None
    ) -> list[Chunk]:
        """Return up to ``limit`` chunks the catalog accepts, reading again past the ones it drops.

        A limit applied by the store counts orphaned and older-version chunks that are dropped
        afterwards, so a file with a leftover older version could return fewer than it holds. When a
        read comes back short while the store still has more, it is repeated with a wider window, up
        to ``_fill_window_cap``, and with the older versions it met left out in the store: however
        many chunks such a version left, they take no place in the next read. The common case,
        nothing dropped, stays one read. Each chunk dropped is recorded once, whichever read it was in.

        A version is refused against the catalog of that moment. A replacement writes its chunks
        before its catalog row, so a version left out may be committed by the next read: it is let
        back in, and the read is repeated.

        When leftovers still fill the last read, the result is short, even empty, and a warning says
        so. When the store fails on a repeated read, the chunks an earlier one kept are returned:
        the catalog confirmed them, and the caller would otherwise lose them all. A catalog failure
        propagates, as everywhere here.
        """
        if limit <= 0:
            return await self._filter(await fetch(limit, filter))
        cap = _fill_window_cap(limit)
        window = limit
        kept: list[Chunk] = []
        orphaned: dict[str, Chunk] = {}
        stale: dict[str, Chunk] = {}
        # (partition, file id, raw stamp) of each version left out, and the instant it stands for.
        left_out: dict[tuple[str, str, str], datetime] = {}
        for reads in range(1, _FILL_MAX_READS + 1):
            versions = ((file_id, stamp) for _, file_id, stamp in left_out)
            try:
                chunks = await fetch(window, _leaving_out(filter, versions))
            except _STORE_READ_ERRORS as exc:
                if not kept:
                    raise
                logger.bind(limit=limit, window=window, kept_chunks=len(kept)).warning(
                    f"Widening a chunk read failed, returning what the narrower one kept: {exc}"
                )
                break
            files_left_out = {(partition, file_id) for partition, file_id, _ in left_out}
            kept, orphaned_now, stale_now, existing = await self._classify(chunks, also=files_left_out)
            orphaned.update((chunk.id, chunk) for chunk in orphaned_now)
            stale.update((chunk.id, chunk) for chunk in stale_now)
            if len(kept) >= limit:
                break
            committed = [version for version, instant in left_out.items() if existing.get(version[:2]) == instant]
            for version in committed:
                del left_out[version]
            if len(chunks) < window and not committed:
                break
            refused = self._versions(stale_now, _FILL_MAX_LEFT_OUT - len(left_out))
            left_out.update(refused)
            if reads == _FILL_MAX_READS or (window >= cap and not refused and not committed):
                _warn_short_fill(limit=limit, window=window, kept_chunks=len(kept))
                break
            window = min(window * _FILL_GROWTH, cap)
        for chunk in kept:
            orphaned.pop(chunk.id, None)
            stale.pop(chunk.id, None)
        self._record(list(orphaned.values()), list(stale.values()))
        return kept[:limit]

    @staticmethod
    def _versions(stale_chunks: list[Chunk], room: int) -> dict[tuple[str, str, str], datetime]:
        """The versions ``stale_chunks`` belong to, at most ``room`` of them."""
        versions: dict[tuple[str, str, str], datetime] = {}
        for chunk in stale_chunks:
            if len(versions) >= room:
                break
            stamp = chunk.metadata.get("indexed_at")
            if isinstance(stamp, str) and chunk._generation is not None:
                versions[(chunk.partition, chunk.document_id, stamp)] = chunk._generation
        return versions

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
        return await self._fill(
            lambda window, narrowed: self._searcher.get_csv_row_chunks(
                partition=partition,
                file_id=file_id,
                row_number=row_number,
                limit=window,
                allowed_file_ids=allowed_file_ids,
                table_id=table_id,
                filter=narrowed,
            ),
            limit,
            filter,
        )

    async def get_related_chunks(
        self,
        partition: str,
        relationship_id: str,
        limit: int,
        allowed_file_ids: list[str] | None = None,
        filter: str | None = None,
    ) -> list[Chunk]:
        return await self._fill(
            lambda window, narrowed: self._searcher.get_related_chunks(
                partition=partition,
                relationship_id=relationship_id,
                limit=window,
                allowed_file_ids=allowed_file_ids,
                filter=narrowed,
            ),
            limit,
            filter,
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
        return await self._fill(
            lambda window, narrowed: self._searcher.get_ancestor_chunks(
                partition=partition,
                file_id=file_id,
                limit=window,
                max_ancestor_depth=max_ancestor_depth,
                allowed_file_ids=allowed_file_ids,
                filter=narrowed,
            ),
            limit,
            filter,
        )


__all__ = ["CatalogSearcher", "record_stale_chunks"]
