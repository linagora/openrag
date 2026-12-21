"""Marker on the local PDF engine, without Ray.

The models are loaded once in this process and shared with the children, which
run the same initializer and conversion as the Ray pool's (``marker_runtime``).
"""

from __future__ import annotations

from typing import Any

from core.utils.logging import get_logger

from . import marker_runtime
from .pdf_engine import EngineSettings, LocalPdfEngine

logger = get_logger()


class MarkerBackend:
    """``PdfBackend`` for Marker, from the ``MARKER_*`` settings."""

    name = "Marker"
    child_init = staticmethod(marker_runtime.init_child)
    child_convert = staticmethod(marker_runtime.convert_in_child)

    def __init__(self, config: Any) -> None:
        loader = config.loader
        self.settings = EngineSettings(
            slots=loader.marker_max_processes,
            chunk_size=loader.marker_chunk_size,
            child_timeout=loader.marker_child_timeout,
            file_timeout=loader.marker_timeout,
            max_retries=loader.marker_max_task_retry,
            retry_base_delay=loader.marker_retry_base_delay,
            memory_limit_mb=loader.marker_parse_memory_limit_mb,
            max_tasks_per_child=loader.marker_max_tasks_per_child,
        )
        self._pdftext_workers = loader.marker_pdftext_workers
        self._max_page_megapixels = loader.marker_max_page_megapixels
        self._max_image_mb = loader.marker_max_image_mb_per_document
        self._converter_config = marker_runtime.converter_config(config)

    def prepare(self) -> dict[str, Any]:
        return marker_runtime.load_models()

    def chunk_args(self, page_range: list[int] | None, *, extract_images: bool = True) -> tuple[dict[str, Any], float]:
        """The converter settings for *page_range*, and the render cap (#1533).

        ``extract_images`` False: Marker crops, encodes and sends back no image,
        for a file whose images nothing will caption.
        """
        config = dict(self._converter_config)
        if page_range is not None:
            config["page_range"] = page_range
        config["extract_images"] = extract_images
        return config, self._max_page_megapixels

    def joiner(self, file_name: str) -> marker_runtime.ImageBudget:
        return marker_runtime.ImageBudget(self._max_image_mb, file_name)

    def log_start(self) -> None:
        logger.info(
            f"Marker converts in this process, {self.settings.slots} chunks at a time; "
            "MARKER_POOL_SIZE and MARKER_NUM_GPUS apply to the Ray pool only."
        )
        if self._pdftext_workers > 1:
            logger.warning(
                f"MARKER_PDFTEXT_WORKERS={self._pdftext_workers} is ignored: "
                "Marker runs pdftext with one worker. Remove the setting."
            )


def local_marker_engine(config: Any) -> LocalPdfEngine:
    """The ``MarkerConversion`` that converts in this process."""
    return LocalPdfEngine(MarkerBackend(config))


__all__ = ["MarkerBackend", "local_marker_engine"]
