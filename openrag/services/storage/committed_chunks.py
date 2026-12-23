"""Keep a direct read of a file's chunks to the version of the file the catalog holds.

Search does this in ``CatalogSearcher``. The readers that go to the vector store without it (a
file's chunk listing, its MCP chunk reads, one chunk by id, the embedder swap) use this: while a
replacement's older chunks are still in the store, they must not show beside the new ones.

A row is dropped only when it positively carries a different stamp than the catalog's, as in
search: a row the indexing task didn't mark, or whose stamp can't be read, is kept, and so is a row
of a file the catalog doesn't list (those aren't stale versions, and what to do with them isn't
decided here). What is dropped is counted and logged as search does it, so a file whose chunks
all go leaves a trace.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from core.models.catalog import INDEXING_TASK_ID_METADATA_KEY
from core.models.chunk import chunk_generation
from core.ports.document_repo import DocumentRepository
from services.storage.catalog_searcher import record_stale_chunks

#: What a read that lists its own ``output_fields`` must also ask for, to tell a row's version.
STAMP_FIELDS: tuple[str, ...] = ("indexed_at", INDEXING_TASK_ID_METADATA_KEY)


async def drop_stale_rows(
    document_repo: DocumentRepository,
    rows: Sequence[Mapping[str, Any]],
    *,
    partition: str | None,
    file_id: str | None = None,
    reread: Callable[[list[str]], Awaitable[Sequence[Mapping[str, Any]]]] | None = None,
) -> list[Mapping[str, Any]]:
    """The rows of ``rows`` that belong to their file's committed version.

    ``partition`` and ``file_id`` name the file of a row that doesn't carry its own (a read that
    asked for a few fields only). The catalog is asked once for every file a marked row belongs to,
    and not at all when no row is marked. A catalog failure propagates: a read must not show what
    the catalog can't confirm.

    ``reread`` is for a listing of several files: a file replaced between the store read and the
    catalog's answer has only its old chunks in ``rows``, all stale by then, and would vanish from
    the listing. It is given the ids of the files left without a row, once, and its rows are
    checked the same way.
    """
    keyed = [((row.get("partition", partition), row.get("file_id", file_id)), row) for row in rows]
    marked = {key for key, row in keyed if key[0] is not None and key[1] is not None and chunk_generation(row)}
    if not marked:
        return list(rows)
    committed = await document_repo.get_indexed_documents(marked)
    kept, stale_keys = [], []
    for key, row in keyed:
        generation = chunk_generation(row)
        stamp = committed.get(key)
        if generation is not None and stamp is not None and generation != stamp:
            stale_keys.append(key)
        else:
            kept.append((key, row))
    emptied = set(stale_keys) - {key for key, _ in kept}
    if emptied and reread is not None:
        # Recorded by the second check if it finds them stale again, so not here as well.
        stale_keys = [key for key in stale_keys if key not in emptied]
        rows_again = await reread(sorted(file for _, file in emptied))
        again = await drop_stale_rows(document_repo, rows_again, partition=partition, file_id=file_id)
    else:
        again = []
    if stale_keys:
        record_stale_chunks(set(stale_keys), len(stale_keys))
    return [row for _, row in kept] + again
