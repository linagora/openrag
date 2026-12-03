"""Dependency-injection access to the vector-store adapter factory."""

from __future__ import annotations

from services.storage.vector_store_factory import create_vector_store

__all__ = ["create_vector_store"]
