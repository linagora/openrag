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

from core.secret_policy import is_valid_fernet_key
from core.utils.exceptions import ConfigError

if TYPE_CHECKING:
    from .root import Settings

#: Whether the API can run with ``queue``. False until the API runs without
#: Ray. Indexing, task state, readiness and the admin actor routes already
#: follow the backend (#1682, #1600), and local Whisper is refused below. What
#: is left takes at least: the ConcurrencyLimiter port in place of the
#: semaphore actors, which chat's map-reduce summarizer and ``extractText``'s
#: image captions use (#1588); and ``extractText`` on a PDF with Marker or
#: Docling, which converts on their Ray pools. The no-Ray acceptance test
#: (#1602) passing is what removes this flag and its refusal. Lifted earlier, a
#: request that reaches a Ray actor would start a default Ray, without the
#: startup's loopback and dashboard settings.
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
    So must ``INDEXING_SECRETS_KEY``, for the callback tokens: without it an
    upload with one would fail when it is enqueued, and the API's sweeper
    couldn't send the callback of a job it fails. The MCP server uses no key,
    but is refused alike: every process of a deployment gets one configuration.
    The local Whisper loader transcribes in a Ray actor, which no queue worker
    has: audio goes to a speech-to-text endpoint (``OpenAIAudioLoader``) instead.
    """
    if uses_ray(settings):
        return
    if not QUEUE_DISPATCHER_AVAILABLE:
        raise ConfigError(
            "INDEXING_BACKEND=queue (or loader.indexing_backend in the config file) is not available yet: "
            "the API still reaches Ray outside its startup (#1602). Use INDEXING_BACKEND=ray.",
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
    try:
        indexing_secrets_keys(environ)
    except ConfigError as exc:
        # Raised again with this switch's code and way out: the worker and the
        # cipher, which read the keys too, have no backend to go back to.
        raise ConfigError(f"{exc.message} Or set INDEXING_BACKEND=ray.", code="INDEXING_BACKEND_CONFLICT") from exc
    if local_whisper := local_whisper_formats(settings):
        raise ConfigError(
            f"LocalWhisperLoader is the loader of {', '.join(local_whisper)} (AUDIOLOADER, or "
            "loader.file_loaders in the config file) with INDEXING_BACKEND=queue: it transcribes on Ray. "
            "Set AUDIOLOADER=OpenAIAudioLoader with a speech-to-text endpoint, or set INDEXING_BACKEND=ray.",
            code="INDEXING_BACKEND_CONFLICT",
        )


def local_whisper_formats(settings: Settings) -> list[str]:
    """The formats loaded by the local Whisper loader, which transcribes in a Ray actor."""
    loaders = settings.loader.file_loaders.model_dump()
    return sorted(ext for ext, loader in loaders.items() if loader == "LocalWhisperLoader")


def indexing_secrets_keys(environ: Mapping[str, str] = os.environ) -> list[str]:
    """The Fernet keys of ``INDEXING_SECRETS_KEY``, the current one first; refused when missing or malformed.

    They encrypt the uploads' callback tokens in ``jobs``: the API encrypts, and
    the sweeper of an API process or of a queue worker may decrypt.
    """
    keys = [key.strip() for key in environ.get("INDEXING_SECRETS_KEY", "").split(",") if key.strip()]
    if not keys:
        raise ConfigError(
            "INDEXING_SECRETS_KEY is required by the Postgres indexing queue, which encrypts callback tokens with it. "
            "Set the same Fernet key on the API, the MCP server and the queue workers."
        )
    if not all(is_valid_fernet_key(key) for key in keys):
        raise ConfigError("INDEXING_SECRETS_KEY must contain valid Fernet keys.")
    return keys


__all__ = [
    "QUEUE_DISPATCHER_AVAILABLE",
    "check_indexing_backend",
    "indexing_secrets_keys",
    "local_whisper_formats",
    "uses_ray",
]
