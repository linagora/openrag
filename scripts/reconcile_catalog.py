#!/usr/bin/env python3
"""Report catalog/vector drift as NDJSON; optionally repair aged orphan chunks.

With ``--sweep`` it lists instead what the orphan sweep would remove while
writers run: aged orphan chunks and chunks a replace left behind, for one
partition or, with ``--all-partitions``, for every live partition and every
deleted one that job rows still name. It writes nothing, fences included. A
partition that fails is reported as an error line and the others are still
swept; the exit code is then 2.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from contextlib import aclosing

from _bootstrap import ensure_openrag_source_path

ensure_openrag_source_path()

_RAY_FENCES_WARNING = (
    "warning: FILE_FENCES=ray: the sweep can't see the fences Ray holds, so a copy in progress "
    "can be listed as orphaned or replaced chunks. Run it with FILE_FENCES=postgres."
)


async def scan(args):
    from core.config import load_config
    from services.persistence.connection import ConnectionManager
    from services.persistence.document_repo import PgDocumentRepository
    from services.persistence.job_repo import PgJobRepository
    from services.persistence.partition_repo import PgPartitionRepository
    from services.storage.milvus_store import MilvusVectorStore
    from services.storage.orphan_sweep import partitions_to_sweep, sweep_partition
    from services.storage.reconciliation import reconcile_partition

    settings = load_config()
    if args.sweep and settings.loader.file_fences == "ray":
        # On stderr, so the report stays NDJSON.
        print(_RAY_FENCES_WARNING, file=sys.stderr, flush=True)
    # Diagnostics must not create databases, run migrations, seed defaults or
    # materialize a Milvus collection as a side effect of opening connections.
    rdb = settings.rdb.model_copy(
        update={
            "database": settings.rdb.database or f"partitions_for_collection_{settings.vectordb.collection_name}",
            "auto_create_database": False,
        }
    )
    connection = ConnectionManager(rdb)
    await connection.initialize()
    try:
        vectors = MilvusVectorStore(settings.vectordb)
        catalog = PgDocumentRepository(lambda: connection.pool)
        collection = settings.vectordb.collection_name
        try:
            if not args.sweep:
                events = reconcile_partition(
                    catalog,
                    vectors,
                    collection,
                    args.partition,
                    repair=args.repair,
                    grace_seconds=args.grace_seconds,
                    page_size=args.page_size,
                )
                async with aclosing(events):
                    async for event in events:
                        yield event
                return
            if args.all_partitions:
                partitions = PgPartitionRepository(lambda: connection.pool)
                names = [
                    name async for name in partitions_to_sweep(partitions, PgJobRepository(lambda: connection.pool))
                ]
            else:
                names = [args.partition]
            for name in names:
                events = sweep_partition(
                    catalog,
                    vectors,
                    collection,
                    name,
                    delete=False,
                    grace_seconds=args.grace_seconds,
                    page_size=args.page_size,
                )
                try:
                    async with aclosing(events):
                        async for event in events:
                            yield event
                except Exception as exc:  # noqa: BLE001 - the next partitions are still swept
                    yield {"type": "error", "partition": name, "message": str(exc)}
        finally:
            await vectors.aclose()
    finally:
        await connection.shutdown()


#: The summary counts that make the exit code 1, by summary type.
_FINDING_KEYS = {
    "summary": ("orphan_chunks", "missing_documents", "timestamp_mismatches", "unaged_chunks"),
    "sweep_summary": ("orphan_chunks", "replaced_chunks", "provisional_chunks"),
}


async def _run(args) -> int:
    code = 0
    try:
        async with aclosing(scan(args)) as events:
            async for event in events:
                print(json.dumps(event), flush=True)
                if event["type"] == "error":
                    code = 2
                elif code == 0 and any(event.get(key, 0) for key in _FINDING_KEYS.get(event["type"], ())):
                    code = 1
    except Exception as exc:
        print(json.dumps({"type": "error", "partition": args.partition, "message": str(exc)}), flush=True)
        return 2
    return code


def main(argv=None) -> int:
    from services.storage.reconciliation import scan_cutoff, validate_scan_options

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--partition", help="One logical partition to inspect")
    parser.add_argument("--page-size", type=int, default=500, help="Rows per page (1..1000)")
    parser.add_argument("--grace-seconds", type=float, default=3600, help="Ignore indexing times younger than this age")
    parser.add_argument(
        "--repair",
        action="store_true",
        help="Delete aged orphan chunk IDs. Pause and drain all writers before using this flag.",
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help=(
            "List what the orphan sweep would remove while writers run. Writes nothing. "
            "Needs FILE_FENCES=postgres: it can't see the fences Ray holds."
        ),
    )
    parser.add_argument(
        "--all-partitions",
        action="store_true",
        help="With --sweep: every live partition, then every deleted one that job rows still name",
    )
    args = parser.parse_args(argv)
    if args.sweep and args.repair:
        parser.error("--sweep only reports; it can't be combined with --repair")
    if args.all_partitions and not args.sweep:
        parser.error("--all-partitions needs --sweep")
    if args.all_partitions == (args.partition is not None):
        parser.error("give either --partition or, with --sweep, --all-partitions")
    try:
        if args.partition is None:
            # Each partition is checked when its sweep starts.
            scan_cutoff(args.page_size, args.grace_seconds)
        else:
            validate_scan_options(args.partition, args.page_size, args.grace_seconds)
    except ValueError as exc:
        parser.error(str(exc))
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
