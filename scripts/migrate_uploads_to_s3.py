#!/usr/bin/env python3
"""Copy the uploaded files under DATA_DIR into the S3 bucket, each under the key the S3 store reads; NDJSON out.

Run it where the API runs, with the API's DATA_DIR and database settings and the
bucket's S3_* settings and credentials, before setting UPLOAD_STORE=s3 (it reads
the bucket settings whatever UPLOAD_STORE says). It can run again: what is
already in the bucket is skipped. Exit status: 0 when every row's object is in
the bucket (with --dry-run, would be), but for uploads deleted once indexed
(not_kept in the summary), 1 when it finished but listed rows with
no object there (no_object, missing, differs), 2 when an object failed or the
run stopped.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import aclosing

from _bootstrap import ensure_openrag_source_path

ensure_openrag_source_path()

# Rows the bucket won't have an object for, listed in the events.
REPORTED = ("no_object", "missing", "differs")


async def migrate(args):
    from core.config import load_config
    from services.persistence.connection import ConnectionManager
    from services.persistence.document_repo import PgDocumentRepository
    from services.storage.fs_object_store import FsObjectStore
    from services.storage.postgres_store import catalog_rdb_config
    from services.storage.upload_migration import copy_uploads
    from services.storage.upload_store import upload_store_for

    settings = load_config()
    if not settings.upload_store.s3.bucket.strip():
        raise ValueError("S3_BUCKET is not set: give the bucket's S3_* settings and credentials.")
    data_dir = settings.paths.data_dir
    if not await asyncio.to_thread(os.path.isdir, data_dir):
        raise FileNotFoundError(f"{data_dir} is not a directory: run this with the API's DATA_DIR.")
    # The store UPLOAD_STORE=s3 builds, with this DATA_DIR as the root of the paths older rows record.
    s3_settings = settings.model_copy(update={"upload_store": settings.upload_store.model_copy(update={"type": "s3"})})
    # Without its metrics: a script's are scraped by no one.
    target = upload_store_for(s3_settings).inner
    try:
        # A maintenance run must not create a database or run migrations.
        rdb = catalog_rdb_config(settings).model_copy(update={"auto_create_database": False})
        connection = ConnectionManager(rdb)
        await connection.initialize()
        try:
            repo = PgDocumentRepository(lambda: connection.pool)

            async def list_page(after, limit):
                return await repo.list_file_locators(after=after, limit=limit)

            events = copy_uploads(
                list_page,
                FsObjectStore(data_dir),
                target,
                uploads_kept=settings.loader.save_uploaded_files,
                dry_run=args.dry_run,
            )
            async with aclosing(events):
                async for event in events:
                    yield event
        finally:
            await connection.shutdown()
    finally:
        target.close()


async def _run(args) -> int:
    code = 0
    try:
        async with aclosing(migrate(args)) as events:
            async for event in events:
                print(json.dumps(event), flush=True)
                if event["type"] == "summary":
                    if event["errors"]:
                        code = 2
                    elif any(event[kind] for kind in REPORTED):
                        code = 1
    except Exception as exc:
        print(json.dumps({"type": "error", "message": str(exc)}), flush=True)
        return 2
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read the catalog, DATA_DIR and the bucket, and list what would be copied; write nothing.",
    )
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        print(json.dumps({"type": "error", "message": "Interrupted. Run it again to copy the rest."}), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
