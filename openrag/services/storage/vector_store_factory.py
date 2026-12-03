"""Build vector-store adapters for service consumers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from services.storage.milvus_store import MilvusVectorStore

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.vector_stores import VectorStore


def create_vector_store(settings: Settings) -> VectorStore:
    """Build a Milvus vector store from the application settings."""
    return MilvusVectorStore(settings.vectordb)


__all__ = ["create_vector_store"]
