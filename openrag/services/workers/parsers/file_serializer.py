"""In-process ``FileSerializer`` over the new parser stack.

``ConversionService`` (the ``extractText`` tool + ``/extract`` route) needs
file → text. This implements the :class:`~core.indexing.serializer.FileSerializer`
port by running :class:`ParserDispatcher` directly: parse the file into a
``ProcessedDocument``, caption images when a VLM is configured, and join the
text blocks.

No Ray-actor hop — the GPU backends (marker/docling/whisper) still dispatch to
their pool actors from inside the dispatcher, so only the lightweight dispatch
and CPU parsers run in-process. Without Ray (``INDEXING_BACKEND=queue``) there
is no such pool, and an API process doesn't load the models itself: a PDF read
by Marker or Docling, alone or attached to an email, is refused with
``PdfLoaderNeedsRayError``, and startup refuses local Whisper. Replaces the former ``DocSerializer`` Ray actor
+ ``DocSerializerAdapter`` (the Phase-9 shim that indexing no longer shares).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from core.config.model_endpoints import ModelEndpointConfig
from core.indexing.serializer import FileSerializer


class ParserFileSerializer(FileSerializer):
    """Implements ``FileSerializer`` by running the parser dispatcher in-process."""

    def __init__(
        self,
        *,
        transcription_prompt_resolver: Callable[[], Awaitable[str | None]] | None = None,
        transcription_endpoint_resolver: (
            Callable[[], ModelEndpointConfig | None | Awaitable[ModelEndpointConfig | None]] | None
        ) = None,
    ) -> None:
        from core.config import load_config
        from core.config.indexing_backend import uses_ray
        from services.workers.parsers.parser_dispatcher import (
            build_caption_vlm,
            build_parser_dispatcher,
            load_caption_prompt,
        )

        config = load_config()
        self._dispatcher = build_parser_dispatcher(
            config,
            transcription_prompt_resolver=transcription_prompt_resolver,
            transcription_endpoint_resolver=transcription_endpoint_resolver,
            pdf_engines="ray" if uses_ray(config) else "none",
        )
        self._vlm = build_caption_vlm(config)
        self._caption_prompt = load_caption_prompt(config) if self._vlm is not None else None
        # Global gate for captioning images embedded in other documents.
        # Standalone image files are always captioned (see ``serialize``).
        self._image_captioning = bool(config.loader.image_captioning)
        # Same per-document fan-out bound as IndexerWorkerActor: don't let one
        # document queue more of its own images on the shared VLM gate than
        # the gate will ever admit at once.
        self._caption_concurrency = config.semaphore.vlm_semaphore

    async def serialize(self, path: str, metadata: dict, *, object_key: str | None = None) -> str:
        from core.models.document import Document, DocumentType
        from services.workers.stages.caption import _caption_document, drop_uncaptioned_image_refs

        metadata = dict(metadata or {})
        p = Path(path)
        name_for_type = metadata.get("filename") or p.name
        raw_bytes = await asyncio.to_thread(p.read_bytes)

        content_type = Document.detect_content_type(name_for_type, metadata.get("mimetype"))
        # The images are read only if they will be captioned, as in the pipeline.
        captions_images = self._vlm is not None and (content_type is DocumentType.IMAGE or self._image_captioning)
        document = Document(
            filename=name_for_type,
            raw_bytes=raw_bytes,
            # See ``_load_document``: the store's local copy, and the object a
            # parser pool on another node reads in its place.
            source_path=str(p),
            content_type=content_type,
            object_key=object_key,
            metadata=metadata,
            extract_images=captions_images,
        )

        processed = await self._dispatcher.parse(document)
        should_caption = captions_images and processed.images
        if should_caption:
            processed = await _caption_document(processed, self._vlm, self._caption_prompt, self._caption_concurrency)
        processed = drop_uncaptioned_image_refs(processed)

        return "\n\n".join(block.text for block in processed.text_blocks if block.text)


def build_file_serializer(
    *,
    transcription_prompt_resolver: Callable[[], Awaitable[str | None]] | None = None,
    transcription_endpoint_resolver: (
        Callable[[], ModelEndpointConfig | None | Awaitable[ModelEndpointConfig | None]] | None
    ) = None,
) -> ParserFileSerializer:
    """Build the in-process file serializer. Convenience for the composition root."""
    return ParserFileSerializer(
        transcription_prompt_resolver=transcription_prompt_resolver,
        transcription_endpoint_resolver=transcription_endpoint_resolver,
    )


__all__ = ["ParserFileSerializer", "build_file_serializer"]
