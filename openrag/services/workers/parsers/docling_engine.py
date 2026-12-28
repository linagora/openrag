"""Docling on the local PDF engine, without Ray.

Each child builds its own converter, the same one as the Ray pool's
(``docling_runtime.build_converter``), and sends back the document of each
chunk it converts. Docling then runs like Marker: in child processes that a
timeout, a cancel or the memory ceiling can kill, never in a thread nothing
can stop.
"""

from __future__ import annotations

from typing import Any

from core.utils.logging import get_logger

from . import docling_runtime
from .docling_runtime import DoclingPages
from .pdf_engine import EngineSettings, LocalPdfEngine

logger = get_logger()


class DoclingBackend:
    """``PdfBackend`` for Docling, from the ``DOCLING_*`` settings."""

    name = "Docling"
    child_init = staticmethod(docling_runtime.init_child)
    child_convert = staticmethod(docling_runtime.convert_in_child)

    def __init__(self, config: Any) -> None:
        loader = config.loader
        self.settings = EngineSettings(
            slots=loader.docling_max_tasks_per_worker,
            chunk_size=loader.docling_chunk_size,
            child_timeout=loader.docling_child_timeout,
            file_timeout=loader.docling_timeout,
            max_retries=loader.docling_max_task_retry,
            retry_base_delay=loader.docling_retry_base_delay,
            memory_limit_mb=loader.docling_parse_memory_limit_mb,
            max_tasks_per_child=loader.docling_max_tasks_per_child,
        )
        self._document_timeout = loader.docling_document_timeout

    def prepare(self) -> float:
        """The document bound each child's converter stops at; each child loads its own converter."""
        return self._document_timeout

    def chunk_args(self, page_range: list[int] | None) -> tuple[list[int] | None]:
        return (page_range,)

    def joiner(self, file_name: str) -> DoclingBackend:
        return self

    @staticmethod
    def admit(chunk: DoclingPages) -> DoclingPages:
        return chunk

    def join(self, chunks: list[DoclingPages]) -> list[DoclingPages]:
        return chunks

    def log_start(self) -> None:
        logger.info(
            f"Docling converts in this process, {self.settings.slots} chunks at a time; "
            "DOCLING_POOL_SIZE and DOCLING_NUM_GPUS apply to the Ray pool only."
        )


def local_docling_engine(config: Any) -> LocalPdfEngine:
    """The ``DoclingConversion`` that converts in this process."""
    return LocalPdfEngine(DoclingBackend(config))


__all__ = ["DoclingBackend", "local_docling_engine"]
