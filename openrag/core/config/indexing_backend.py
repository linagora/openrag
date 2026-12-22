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

#: Whether the API can run with ``queue``. False until the API runs without
#: Ray. The container already builds the queue dispatcher and reads task state
#: from ``jobs`` with ``queue`` (#1682); what is left takes at least: the
#: readiness check and admin actor routes choosing by backend (#1600); the
#: ConcurrencyLimiter port in place of the semaphore actor that chat's
#: map-reduce summarizer uses (#1588); and ``extractText`` on an audio file,
#: which still builds a Ray Whisper pool. The no-Ray acceptance test (#1602)
#: passing is what removes this flag and its refusal. Lifted earlier, a request
#: that reaches a Ray actor (the metrics routes, an admin actor restart, any
#: MCP tool call) would start a default Ray, without the startup's loopback
#: and dashboard settings.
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
    The local Whisper loader transcribes in a Ray actor, which no queue worker
    has: audio goes to a speech-to-text endpoint (``OpenAIAudioLoader``) instead.
    """
    if uses_ray(settings):
        return
    if not QUEUE_DISPATCHER_AVAILABLE:
        raise ConfigError(
            "INDEXING_BACKEND=queue (or loader.indexing_backend in the config file) is not available yet: "
            "the API cannot enqueue uploads, and still reaches Ray outside its startup (#1602). "
            "Use INDEXING_BACKEND=ray.",
            code="INDEXING_BACKEND_UNAVAILABLE",
        )
    if settings.ray.serve.enable:
        raise ConfigError(
            "Ray Serve is on (ENABLE_RAY_SERVE, or ray.serve.enable in the config file) with "
            "INDEXING_BACKEND=queue: it belongs to the Ray backend. Turn it off to run the queue backend.",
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
            f"FILE_FENCES={settings.loader.file_fences} (or loader.file_fences in the config file) with "
            "INDEXING_BACKEND=queue: a queue job holds its file's fence in Postgres. "
            "Set FILE_FENCES=postgres, or set INDEXING_BACKEND=ray.",
            code="INDEXING_BACKEND_CONFLICT",
        )
    check_audio_without_ray(settings)


def check_audio_without_ray(settings: Settings) -> None:
    """Refuse the local Whisper loader, which transcribes in a Ray actor, for any format."""
    local_whisper = sorted(
        ext for ext, loader in settings.loader.file_loaders.model_dump().items() if loader == "LocalWhisperLoader"
    )
    if local_whisper:
        raise ConfigError(
            f"LocalWhisperLoader is the loader of {', '.join(local_whisper)} (AUDIOLOADER, or "
            "loader.file_loaders in the config file) with INDEXING_BACKEND=queue: it transcribes on Ray. "
            "Set AUDIOLOADER=OpenAIAudioLoader with a speech-to-text endpoint, or set INDEXING_BACKEND=ray.",
            code="INDEXING_BACKEND_CONFLICT",
        )


__all__ = ["QUEUE_DISPATCHER_AVAILABLE", "check_audio_without_ray", "check_indexing_backend", "uses_ray"]
