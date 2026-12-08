"""Replay storage cleanup after a queued replacement commits.

Runs in the API process (never in a Ray worker), and only with
``FILE_FENCES=postgres`` (D11 and D15 in ``docs/indexing_refactor_decisions.md``):
that is the setting under which OpenRag deletes uploaded originals at all.
"""

import asyncio
import os
from datetime import datetime
from pathlib import Path

from core.ports.job_repo import JobRepository
from core.ports.object_store import ObjectStore
from core.utils.exceptions import InvalidObjectKeyError
from core.utils.logging import get_logger
from core.utils.object_keys import ORIGINALS, UPLOADS, parse_key

logger = get_logger()

# A delete that hangs keeps its record for the next round instead of the sweep.
DELETE_TIMEOUT_SECONDS = 30.0
SWEEP_INTERVAL_SECONDS = 30.0


async def sweep_superseded_uploads(
    repository: JobRepository, store: ObjectStore, *, data_dir: str | os.PathLike[str]
) -> None:
    """Delete the staged uploads of superseded jobs that nothing references any more.

    ``data_dir`` is the directory the store keeps uploads under: a catalog
    row's ``source`` is the resolved path of its upload there.
    """
    source_prefix = f"{Path(data_dir).resolve()}/"

    async def delete_one(job_id: str, object_key: str, lease: datetime) -> None:
        try:
            try:
                key = parse_key(object_key)
            except InvalidObjectKeyError:
                key = None
            if key is not None and key.prefix in {ORIGINALS, UPLOADS} and not key.markdown_sidecar:
                async with asyncio.timeout(DELETE_TIMEOUT_SECONDS):
                    await store.delete(object_key)
            else:
                # A legacy path can alias an original still served by the catalog.
                logger.warning("Skipped cleanup of a key outside the staged upload namespace", job_id=job_id)
            await repository.complete_superseded_upload(job_id=job_id, lease=lease)
        except Exception as exc:  # noqa: BLE001 - the expired lease permits retry
            logger.warning("Superseded upload cleanup will retry", job_id=job_id, error_type=type(exc).__name__)

    records = await repository.claim_superseded_uploads(limit=10, source_prefix=source_prefix)
    await asyncio.gather(*(delete_one(*record) for record in records))


async def watch_superseded_uploads(
    repository: JobRepository, store: ObjectStore, *, data_dir: str | os.PathLike[str]
) -> None:
    while True:
        try:
            await sweep_superseded_uploads(repository, store, data_dir=data_dir)
        except Exception as exc:  # noqa: BLE001 - resume once Postgres is available
            logger.warning("Superseded upload sweep will retry", error_type=type(exc).__name__)
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
