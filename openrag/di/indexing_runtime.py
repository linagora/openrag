"""The indexing runtime of a process that runs files without Ray, from the API's service container.

A queue worker builds the same :class:`~di.container.ServiceContainer` as the
API, with the same settings, and indexes through the container's stores and
services: the database pool, the vector store, the upload store, the
model-endpoint registry and the prompts. An admin's change to an endpoint or
a prompt then reaches the worker the way it reaches the API.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from services.inference.runtime import use_concurrency_limiter

if TYPE_CHECKING:
    from di.container import ServiceContainer
    from services.workers.indexer_pool import IndexingRuntime


def create_indexing_runtime(container: ServiceContainer) -> IndexingRuntime:
    """An :class:`IndexingRuntime` over ``container``'s settings, stores and services.

    Without Ray:

    - the inference calls take their permits from this process's
      ``ConcurrencyLimiter`` (``use_concurrency_limiter``), with its share of
      each of the container's budgets among ``semaphore.limiter_pods`` pods;
    - PDFs convert on this process's local engine (``pdf_engines="local"``),
      Marker and Docling alike, in child processes it can stop. Audio needs a
      speech-to-text endpoint (``OpenAIAudioLoader``): startup refuses the
      local Whisper loader, which runs on Ray, and the Whisper language
      detector is left out.
    """
    from services.workers.indexer_pool import IndexingRuntime

    use_concurrency_limiter(container.config)
    return IndexingRuntime(
        settings=container.config,
        pdf_engines="local",
        catalog_store=container.catalog_store,
        vector_store=container.vector_store,
        upload_store=container.upload_store,
        model_endpoint_service=container.model_endpoint_service,
        prompt_service=container.prompt_service,
    )


__all__ = ["create_indexing_runtime"]
