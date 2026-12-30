"""The store that holds uploaded files, picked from the settings.

One place picks it, for the API (through ``di.object_stores``) and for every
indexing worker, so they all read and write the same objects:

* ``UPLOAD_STORE=fs`` (the default): the filesystem store under
  ``paths.data_dir``, where uploads already live. Its directory is created on
  the first write.
* ``UPLOAD_STORE=s3``: a bucket of any S3-compatible store. The paths rows
  recorded under ``data_dir`` before still name their files, under the keys
  they were copied to (decision D14 in ``docs/indexing_refactor_decisions.md``).

Either way the store is wrapped so its calls are measured
(``openrag_object_store_*``). Construction does no network I/O. Each process
builds one: its S3 client holds the connection pool.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from services.storage.fs_object_store import FsObjectStore
from services.storage.instrumented_object_store import InstrumentedObjectStore
from services.storage.s3_object_store import S3ObjectStore, S3StoreSettings

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.ports.object_store import ObjectStore


def upload_store_for(settings: Settings) -> ObjectStore:
    """Build the store of uploaded files from the root settings."""
    config = settings.upload_store
    if config.type == "s3":
        s3 = config.s3
        store: ObjectStore = S3ObjectStore(
            S3StoreSettings(
                bucket=s3.bucket,
                endpoint_url=s3.endpoint_url,
                region=s3.region,
                addressing_style=s3.addressing_style,
                max_pool_connections=s3.max_pool_connections,
                connect_timeout=s3.connect_timeout,
                read_timeout=s3.read_timeout,
                max_attempts=s3.max_attempts,
                part_size=s3.part_size_mb * 1024 * 1024,
                temp_dir=s3.temp_dir,
                presign_endpoint_url=s3.presign_endpoint_url,
            ),
            legacy_root=settings.paths.data_dir,
        )
    else:
        store = FsObjectStore(settings.paths.data_dir)
    return InstrumentedObjectStore(store, config.type)


__all__ = ["upload_store_for"]
