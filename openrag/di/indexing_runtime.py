"""The indexing runtime of a process that runs files without Ray, from the API's service container.

A queue worker builds the same :class:`~di.container.ServiceContainer` as the
API, with the same settings, and indexes through the container's stores and
services: the database pool, the vector store, the upload store, the
model-endpoint registry and the prompts. An admin's change to an endpoint or
a prompt then reaches the worker the way it reaches the API.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from services.inference.runtime import use_process_local_semaphores

if TYPE_CHECKING:
    from di.container import ServiceContainer
    from services.workers.indexer_pool import IndexingRuntime


def create_indexing_runtime(container: ServiceContainer) -> IndexingRuntime:
    """An :class:`IndexingRuntime` over ``container``'s settings, stores and services.

    Without Ray:

    - the inference calls are bounded per process
      (``use_process_local_semaphores``), not across the cluster, with the
      container's limits;
    - PDFs convert in this process (``pdf_engines="local"``): Marker on the
      local engine. Docling has no local engine yet (#1516), so a Docling PDF
      fails with that error rather than calling Ray. Audio needs a speech-to-
      text endpoint (``OpenAIAudioLoader``): the local Whisper loader and its
      language detection still run on Ray, until they are moved off it.
    """
    from services.workers.indexer_pool import IndexingRuntime

    use_process_local_semaphores(container.config)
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
