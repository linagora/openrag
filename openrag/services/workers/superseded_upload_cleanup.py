"""Replay storage cleanup after a queued replacement commits."""

import asyncio
from datetime import datetime

from core.ports.job_repo import JobRepository
from core.ports.object_store import ObjectStore
from core.utils.exceptions import InvalidObjectKeyError
from core.utils.logging import get_logger
from core.utils.object_keys import ORIGINALS, UPLOADS, parse_key

logger = get_logger()


async def sweep_superseded_uploads(repository: JobRepository, store: ObjectStore) -> None:
    async def delete_one(job_id: str, object_key: str, lease: datetime) -> None:
        try:
            try:
                key = parse_key(object_key)
            except InvalidObjectKeyError:
                key = None
            if key is not None and key.prefix in {ORIGINALS, UPLOADS} and not key.markdown_sidecar:
                async with asyncio.timeout(30):
                    await store.delete(object_key)
            else:
                # A legacy path can alias an original still served by the catalog.
                logger.warning("Skipped cleanup of a key outside the staged upload namespace", job_id=job_id)
            await repository.complete_superseded_upload(job_id=job_id, lease=lease)
        except Exception as exc:  # noqa: BLE001 - the expired lease permits retry
            logger.warning("Superseded upload cleanup will retry", job_id=job_id, error_type=type(exc).__name__)

    records = await repository.claim_superseded_uploads(limit=10)
    await asyncio.gather(*(delete_one(*record) for record in records))


async def watch_superseded_uploads(repository: JobRepository, store: ObjectStore) -> None:
    while True:
        try:
            await sweep_superseded_uploads(repository, store)
        except Exception as exc:  # noqa: BLE001 - resume once Postgres is available
            logger.warning("Superseded upload sweep will retry", error_type=type(exc).__name__)
        await asyncio.sleep(30)
