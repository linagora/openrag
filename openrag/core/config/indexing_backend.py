"""The indexing backend switch (#1599): whether a process starts Ray.

``INDEXING_BACKEND`` (``loader.indexing_backend``) is read once, into the
settings. Every process that would start or join Ray asks :func:`uses_ray`, so
no caller spells the condition itself, and runs :func:`check_indexing_backend`
first, so a deployment that mixes the two backends stops at startup with the
setting to fix instead of failing at the first request.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TYPE_CHECKING

from core.utils.exceptions import ConfigError

if TYPE_CHECKING:
    from .root import Settings

#: Whether the API can enqueue uploads with ``queue``. False until the queue
#: dispatcher lands (#1582), which removes this flag and its refusal.
QUEUE_DISPATCHER_AVAILABLE = False


def uses_ray(settings: Settings) -> bool:
    """Whether this process starts or joins Ray: only with ``INDEXING_BACKEND=ray``."""
    return settings.loader.indexing_backend == "ray"


def check_indexing_backend(settings: Settings, environ: Mapping[str, str] = os.environ) -> None:
    """Refuse a configuration that mixes the two backends, with the settings to fix.

    With ``queue``: Ray Serve runs the API on Ray, and ``RAY_ADDRESS`` joins a
    cluster, so either one set shows a deployment half-migrated, which ignoring
    it would hide. A queue job holds its file's fence in Postgres, so the fences
    must be there too (``FILE_FENCES=postgres``), as the queue worker requires.
    """
    if uses_ray(settings):
        return
    if not QUEUE_DISPATCHER_AVAILABLE:
        raise ConfigError(
            "INDEXING_BACKEND=queue is not available yet: the API cannot enqueue uploads before the "
            "queue dispatcher lands. Use INDEXING_BACKEND=ray.",
            code="INDEXING_BACKEND_UNAVAILABLE",
        )
    if settings.ray.serve.enable:
        raise ConfigError(
            "ENABLE_RAY_SERVE=true needs INDEXING_BACKEND=ray: Ray Serve runs the API on Ray. "
            "Set ENABLE_RAY_SERVE=false to run the queue backend.",
            code="INDEXING_BACKEND_CONFLICT",
        )
    if environ.get("RAY_ADDRESS", "").strip():
        raise ConfigError(
            "RAY_ADDRESS is set with INDEXING_BACKEND=queue, which joins no Ray cluster. "
            "Unset RAY_ADDRESS, or set INDEXING_BACKEND=ray.",
            code="INDEXING_BACKEND_CONFLICT",
        )
    if settings.loader.file_fences != "postgres":
        raise ConfigError(
            f"FILE_FENCES={settings.loader.file_fences} with INDEXING_BACKEND=queue: a queue job holds "
            "its file's fence in Postgres. Set FILE_FENCES=postgres, or set INDEXING_BACKEND=ray.",
            code="INDEXING_BACKEND_CONFLICT",
        )


__all__ = ["QUEUE_DISPATCHER_AVAILABLE", "check_indexing_backend", "uses_ray"]
