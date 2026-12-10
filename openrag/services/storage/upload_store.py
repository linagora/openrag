"""The store that holds uploaded files, picked from the settings.

One place picks it, for the API (through ``di.object_stores``) and for every
indexing worker, so they all read and write the same objects. The filesystem
store under ``paths.data_dir``, where uploads already live. Construction does
no I/O: the directory is created on the first write.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from services.storage.fs_object_store import FsObjectStore

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.ports.object_store import ObjectStore


def upload_store_for(settings: Settings) -> ObjectStore:
    """Build the store of uploaded files from the root settings."""
    return FsObjectStore(settings.paths.data_dir)


__all__ = ["upload_store_for"]
