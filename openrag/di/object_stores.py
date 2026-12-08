"""Factory for the :class:`ObjectStore` that holds uploaded files.

The choice lives in ``services.storage.upload_store``, which the indexing
workers call too (they can't import ``di``), so the API and the workers
always build the same store from the same settings.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from services.storage.upload_store import upload_store_for

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.ports.object_store import ObjectStore


def create_upload_store(settings: Settings) -> ObjectStore:
    """Build the store of uploaded files from the root settings."""
    return upload_store_for(settings)


__all__ = ["create_upload_store"]
