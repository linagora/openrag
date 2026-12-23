"""The orphan sweep: chunks no file will ever claim again, removed while writers run.

It removes two kinds of chunk, once older than the grace:

- an **orphan**: a chunk whose file has no catalog row, such as what a worker
  that lost its fence and crashed before its cleanup left;
- a **replaced** chunk: one older than its file's catalog ``indexed_at``, when
  that time is older than the grace too and the file has chunks at that time,
  such as what a replace left when its worker died between its commit and its
  cleanup.

It never removes a chunk whose age is unknown, a chunk newer than its file's
catalog row (a replace may be about to commit it), or the chunks of a file with
no chunk at its catalog time (``indexed_at`` backfilled by a migration, copies
made by older releases): the last two are only reported, with their files.

Unlike ``reconcile_partition``'s repair, it needs no pause. For each page of
chunks it asks the catalog, in one statement, which files something may still
write (``DocumentRepository.get_sweep_states``): an unfinished job or any fence
row. A file that nothing holds there can't have the chunks read before that
statement committed by whoever wrote them, and the sweep deletes by the chunk
ids it read: Milvus gives every insert a new id, so a later upload of the same
file is never touched. A metadata update is the exception: it writes back
every chunk it read, so one that read the file's chunks before the deletion
brings a removed chunk back, once, until the next round removes it again.

A sweep that only reports removes no fence. It counts a stale fence as gone,
as the removal would, but that fence's holder may be committing, which the
removal would wait for: the chunks it judges that way are reported apart, as
provisional.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import AsyncIterator, Hashable
from contextlib import aclosing
from datetime import datetime
from typing import Any

from core.observability.monitoring import record_orphan_sweep_deleted_chunks
from core.ports.document_repo import DocumentRepository
from core.ports.job_repo import JobRepository
from core.ports.partition_repo import PartitionRepository
from core.utils.logging import get_logger
from core.vector_stores import VectorStore
from services.storage.reconciliation import _files_with_current_generation, _timestamp, validate_scan_options

logger = get_logger()

#: Seconds before a chunk can be swept, and before a dead holder's fence stops
#: protecting its file. Longer than any fence renewal interval.
DEFAULT_SWEEP_GRACE_SECONDS = 3600.0

#: Files a sweep remembers: whether each has chunks at its catalog time, and
#: which it already reported. Milvus pages by id and gives the chunks of one
#: write consecutive ids, so a file's chunks from one write come together and a
#: file forgotten after this many others is rarely seen again; if it is, it is
#: checked again and may be reported twice. The three sets it bounds (verdicts,
#: files reported unverified, files reported newer) take about 4 MiB together,
#: whatever the partition.
REMEMBERED_FILES = 10_000


class _Recent(OrderedDict):
    """The last ``REMEMBERED_FILES`` keys set, the oldest forgotten first."""

    def remember(self, key: Hashable, value: Any = True) -> None:
        self[key] = value
        self.move_to_end(key)
        while len(self) > REMEMBERED_FILES:
            self.popitem(last=False)


async def partitions_to_sweep(
    partitions: PartitionRepository, jobs: JobRepository, *, page_size: int = 1000
) -> AsyncIterator[str]:
    """Every partition the sweep visits: the live ones, then the deleted ones job rows still name."""
    for row in await partitions.list_partitions():
        yield row["partition"]
    after: str | None = None
    while True:
        names = await jobs.list_deleted_partitions(after=after, limit=page_size)
        for name in names:
            yield name
        if len(names) < page_size:
            return
        after = names[-1]


def _chunk_refs(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [{"chunk_id": str(r["_id"]), "file_id": r["file_id"]} for r in rows]


async def sweep_partition(
    catalog: DocumentRepository,
    vectors: VectorStore,
    collection: str,
    partition: str,
    *,
    delete: bool = False,
    grace_seconds: float = DEFAULT_SWEEP_GRACE_SECONDS,
    page_size: int = 500,
    now: datetime | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Sweep one partition, live or deleted; yield NDJSON-ready findings, then a summary.

    With ``delete`` false it only reports what it would remove, and writes
    nothing: a stale fence is counted as removed, not removed, and the chunks
    judged that way are provisional, since its holder may commit first. A
    failure stops the sweep before that page's deletion and propagates: the
    summary is only yielded once the whole partition was read.
    """
    cutoff = validate_scan_options(partition, page_size, grace_seconds, now=now)
    summary: dict[str, Any] = {
        "type": "sweep_summary",
        "partition": partition,
        "delete": delete,
        "cutoff": cutoff.isoformat(),
        "scanned_chunks": 0,
        "unaged_chunks": 0,
        "recent_chunks_skipped": 0,
        "busy_chunks_skipped": 0,
        "orphan_chunks": 0,
        "replaced_chunks": 0,
        "provisional_chunks": 0,
        "newer_chunks": 0,
        "unverified_files": 0,
        "deleted_chunks": 0,
    }
    # Whether a file has chunks at a given catalog time, so a file whose
    # chunks span several pages is checked once per catalog time.
    verdicts = _Recent()
    reported_unverified = _Recent()
    reported_newer = _Recent()
    pages = vectors.iter_chunk_metadata(collection, partition=partition, batch_size=page_size)
    async with aclosing(pages):
        async for page in pages:
            summary["scanned_chunks"] += len(page)
            aged: list[tuple[dict[str, Any], datetime]] = []
            for row in page:
                timestamp = _timestamp(row.get("indexed_at"))
                if timestamp is None:
                    summary["unaged_chunks"] += 1
                elif timestamp >= cutoff:
                    summary["recent_chunks_skipped"] += 1
                else:
                    aged.append((row, timestamp))
            if not aged:
                continue

            states = await catalog.get_sweep_states(
                {(partition, row["file_id"]) for row, _ in aged},
                stale_fence_seconds=grace_seconds,
                drop_stale_fences=delete,
            )
            orphans: list[dict[str, Any]] = []
            newer: set[str] = set()
            stale_fenced: set[str] = set()
            candidates: dict[tuple[str, datetime], list[dict[str, Any]]] = {}
            for row, timestamp in aged:
                state = states.get((partition, row["file_id"]))
                # A file the catalog didn't answer for is left alone.
                if state is None or state.busy:
                    summary["busy_chunks_skipped"] += 1
                    continue
                if state.stale_fence:
                    stale_fenced.add(row["file_id"])
                if state.indexed_at is None:
                    orphans.append(row)
                elif timestamp < state.indexed_at:
                    if state.indexed_at < cutoff:
                        candidates.setdefault((row["file_id"], state.indexed_at), []).append(row)
                    else:
                        # Replaced within the grace: the replace may still be removing them.
                        summary["recent_chunks_skipped"] += 1
                elif timestamp > state.indexed_at:
                    summary["newer_chunks"] += 1
                    newer.add(row["file_id"])

            known = {key: verdicts[key] for key in candidates if key in verdicts}
            unchecked = {
                file_id: indexed_at for file_id, indexed_at in candidates if (file_id, indexed_at) not in known
            }
            if unchecked:
                current = await _files_with_current_generation(vectors, collection, partition, unchecked, page_size)
                known.update({(f, t): f in current for f, t in unchecked.items()})
            for key, verdict in known.items():
                verdicts.remember(key, verdict)
            replaced = [row for key, rows in candidates.items() if known[key] for row in rows]
            provisional = [row for row in orphans + replaced if row["file_id"] in stale_fenced]
            if provisional:
                orphans = [row for row in orphans if row["file_id"] not in stale_fenced]
                replaced = [row for row in replaced if row["file_id"] not in stale_fenced]
            unverified = sorted(
                {file_id for (file_id, t) in candidates if not known[file_id, t]} - reported_unverified.keys()
            )
            for file_id in unverified:
                reported_unverified.remember(file_id)
            newer_files = sorted(newer - reported_newer.keys())
            for file_id in newer_files:
                reported_newer.remember(file_id)

            deleted = 0
            if delete and (orphans or replaced):
                deleted = await vectors.delete([str(r["_id"]) for r in orphans + replaced], collection)
                summary["deleted_chunks"] += deleted
            if orphans:
                summary["orphan_chunks"] += len(orphans)
                yield {"type": "sweep_orphan_chunks", "partition": partition, "chunks": _chunk_refs(orphans)}
            if replaced:
                summary["replaced_chunks"] += len(replaced)
                yield {"type": "sweep_replaced_chunks", "partition": partition, "chunks": _chunk_refs(replaced)}
            if provisional:
                summary["provisional_chunks"] += len(provisional)
                yield {"type": "sweep_provisional_chunks", "partition": partition, "chunks": _chunk_refs(provisional)}
            if unverified:
                summary["unverified_files"] += len(unverified)
                yield {"type": "sweep_unverified_files", "partition": partition, "file_ids": unverified}
            if newer_files:
                yield {"type": "sweep_newer_files", "partition": partition, "file_ids": newer_files}
            if deleted:
                yield {"type": "sweep_deleted_chunks", "partition": partition, "deleted_chunks": deleted}
    yield summary


class OrphanSweeper:
    """One round of the orphan sweep over every partition, live or deleted.

    With ``delete`` false, a round only counts and logs what it would remove.
    ``services/workers/orphan_sweep_schedule.py`` calls it, on an interval and
    under a lock of its own: ``QueueSweeper`` runs every few seconds, too often
    for a scan of every partition, and its lock covers only its own transaction.
    """

    def __init__(
        self,
        catalog: DocumentRepository,
        partitions: PartitionRepository,
        jobs: JobRepository,
        vectors: VectorStore,
        collection: str,
        *,
        delete: bool = False,
        grace_seconds: float = DEFAULT_SWEEP_GRACE_SECONDS,
        page_size: int = 500,
    ) -> None:
        self.deletes = delete
        self._catalog = catalog
        self._partitions = partitions
        self._jobs = jobs
        self._vectors = vectors
        self._collection = collection
        self._grace_seconds = grace_seconds
        self._page_size = page_size

    async def run_once(self) -> dict[str, int]:
        """Sweep every partition in turn; a partition that fails is logged and the round goes on.

        A failed partition's findings are left out of the counts, but not the
        chunks removed before it failed: ``deleted_chunks`` counts removals.
        """
        found = ("orphan_chunks", "replaced_chunks", "provisional_chunks", "newer_chunks", "unverified_files")
        totals = {"partitions": 0, "failed_partitions": 0, **dict.fromkeys(found, 0), "deleted_chunks": 0}
        if not await self._vectors.collection_exists(self._collection):
            # Nothing was ever indexed: not a failure of every partition.
            return totals
        names = partitions_to_sweep(self._partitions, self._jobs)
        async with aclosing(names):
            async for name in names:
                totals["partitions"] += 1
                try:
                    events = sweep_partition(
                        self._catalog,
                        self._vectors,
                        self._collection,
                        name,
                        delete=self.deletes,
                        grace_seconds=self._grace_seconds,
                        page_size=self._page_size,
                    )
                    async with aclosing(events):
                        async for event in events:
                            if event["type"] == "sweep_deleted_chunks":
                                totals["deleted_chunks"] += event["deleted_chunks"]
                                record_orphan_sweep_deleted_chunks(event["deleted_chunks"])
                            elif event["type"] == "sweep_summary":
                                for key in found:
                                    totals[key] += event[key]
                except Exception as exc:  # noqa: BLE001 - the next partitions are still swept
                    totals["failed_partitions"] += 1
                    logger.warning("Orphan sweep of a partition failed", partition=name, error_type=type(exc).__name__)
        if self.deletes:
            logger.info("Orphan sweep round done", **totals)
        else:
            logger.info("Orphan sweep round done; it only reports, and removed nothing", **totals)
        return totals
