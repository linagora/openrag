from __future__ import annotations

import asyncio
import re
import threading
from collections.abc import Callable, MutableMapping
from contextlib import nullcontext
from typing import Any

from core.indexing.image_preprocessor import pil_to_png_bytes
from core.models.document import ImageBlock, ProcessedDocument, TextBlock
from core.prompts.vlm_prompt_builder import wrap_caption
from core.utils.logging import get_logger
from core.utils.progress import gather_with_progress
from core.vlm.vlm import VLM
from services.inference.runtime import get_vlm_semaphore
from services.workers.stages._common import run_with_optional_timeout, scrub_credentials, stage_timeout

logger = get_logger()

_PADDING_RE = re.compile(r"[ \t]{2,}")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INDENTED_CODE_RE = re.compile(r"^(?: {4}| {0,3}\t)")
_TABLE_SEPARATOR_CELL_RE = re.compile(r":?-+:?")
_BLOCK_START_RE = re.compile(r"^ {0,3}(?:>|#{1,6}(?:[ \t]|$)|(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|$))")
_THEMATIC_BREAK_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_HTML_BLOCK_START_RE = re.compile(
    r"^ {0,3}(?:<(?:!--|\?|!\[CDATA\[|![A-Z])"
    r"|</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|dialog|"
    r"dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe|"
    r"legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|pre|script|section|source|"
    r"style|summary|table|tbody|td|textarea|tfoot|th|thead|title|tr|track|ul)(?=[ \t/>]|$)"
    r"|</?[A-Za-z][^<>]*>[ \t]*$)",
    re.IGNORECASE,
)


def _pipe_table_cells(line: str) -> list[str] | None:
    """Return cells for a pipe-containing row, allowing optional outer pipes."""
    stripped = line.strip()
    cells = re.split(r"(?<!\\)\|", stripped)
    if len(cells) == 1:
        return None
    if not cells[0]:
        cells.pop(0)
    if cells and not cells[-1]:
        cells.pop()
    return cells or None


def squeeze_padding(caption: str) -> str:
    """Collapse padding in plain Markdown table captions only.

    Captions of tables come back as markdown tables padded for alignment, and a
    degenerate one can spend its whole token budget repeating padded rows. One
    space-run token can stand for many bytes, so such a caption is far larger
    than its token count suggests. Fenced code, indented lines, and table rows
    containing inline code keep their original spacing.
    """
    lines = caption.splitlines(keepends=True)
    contents = [line.rstrip("\r\n") for line in lines]
    parsed_rows = [_pipe_table_cells(content) for content in contents]
    delimiter_rows = {
        index
        for index, cells in enumerate(parsed_rows)
        if cells is not None and all(_TABLE_SEPARATOR_CELL_RE.fullmatch(cell.strip()) for cell in cells)
    }
    hard_protected_rows: set[int] = set()
    inline_code_rows: set[int] = set()
    fence_char: str | None = None
    fence_length = 0

    for index, content in enumerate(contents):
        fence_match = _FENCE_RE.match(content)
        if fence_char is not None:
            hard_protected_rows.add(index)
            if fence_match:
                marker = fence_match.group(1)
                trailing = content[fence_match.end() :]
                if marker[0] == fence_char and len(marker) >= fence_length and not trailing.strip(" \t"):
                    fence_char = None
            continue
        if fence_match:
            hard_protected_rows.add(index)
            marker = fence_match.group(1)
            fence_char = marker[0]
            fence_length = len(marker)
        elif _INDENTED_CODE_RE.match(content):
            hard_protected_rows.add(index)
        elif index not in delimiter_rows and (
            _BLOCK_START_RE.match(content)
            or _THEMATIC_BREAK_RE.fullmatch(content)
            or _HTML_BLOCK_START_RE.match(content)
        ):
            hard_protected_rows.add(index)
        elif "`" in content:
            inline_code_rows.add(index)

    table_rows: set[int] = set()

    # Only the header must match the delimiter's width. Scan each table body
    # once, allowing missing or extra cells without touching preceding prose.
    index = 1
    while index < len(contents):
        cells = parsed_rows[index]
        header = index - 1
        header_cells = parsed_rows[header]
        if (
            index in hard_protected_rows
            or header in hard_protected_rows
            or cells is None
            or header_cells is None
            or len(header_cells) != len(cells)
            or index not in delimiter_rows
        ):
            index += 1
            continue
        if header not in inline_code_rows:
            table_rows.add(header)
        table_rows.add(index)
        index += 1
        while index < len(contents) and index not in hard_protected_rows and contents[index].strip():
            if index not in inline_code_rows:
                table_rows.add(index)
            index += 1

    # Some VLM table captions omit the delimiter row and repeat a padded row
    # many times. Preserve that optimization only for repeated multi-cell rows;
    # a standalone pipe diagram is left untouched.
    index = 0
    while index < len(contents):
        if index in hard_protected_rows or index in inline_code_rows:
            index += 1
            continue
        cells = parsed_rows[index]
        if cells is None or len(cells) < 2 or all(_TABLE_SEPARATOR_CELL_RE.fullmatch(cell.strip()) for cell in cells):
            index += 1
            continue

        normalized = tuple(_PADDING_RE.sub(" ", cell).strip() for cell in cells)
        end = index + 1
        while end < len(contents):
            if end in hard_protected_rows or end in inline_code_rows:
                break
            next_cells = parsed_rows[end]
            if next_cells is None or len(next_cells) != len(cells):
                break
            if all(_TABLE_SEPARATOR_CELL_RE.fullmatch(cell.strip()) for cell in next_cells):
                break
            next_normalized = tuple(_PADDING_RE.sub(" ", cell).strip() for cell in next_cells)
            if next_normalized != normalized:
                break
            end += 1
        if end - index >= 2:
            table_rows.update(range(index, end))
        index = max(end, index + 1)

    squeezed = [_PADDING_RE.sub(" ", line) if index in table_rows else line for index, line in enumerate(lines)]

    return "".join(squeezed)


async def caption_stage(
    row: MutableMapping[str, Any],
    vlm: VLM,
    *,
    timeout: float | None = None,
    per_image_timeout: float = 0.0,
    max_concurrency: int | None = None,
) -> MutableMapping[str, Any]:
    """Caption images in ``row["processed_document"]`` and mutate the row."""

    try:
        processed_document = row.get("processed_document")
        if not isinstance(processed_document, ProcessedDocument):
            raise ValueError("caption_stage row must contain a ProcessedDocument under 'processed_document'")

        prompt = row.get("caption_prompt")
        if prompt is not None:
            prompt = str(prompt)

        image_count = len(processed_document.images)
        effective_timeout = stage_timeout(timeout, image_count, per_item_timeout=per_image_timeout)
        failures: list[Exception] = []
        row["processed_document"] = await run_with_optional_timeout(
            lambda: _caption_document(processed_document, vlm, prompt, max_concurrency, on_failure=failures.append),
            effective_timeout,
        )
        if failures:
            reason = (
                f"{len(failures)}/{_captionable_count(processed_document.images)} image(s) failed captioning: "
                f"{failures[0]}"
            )
            degraded = row.setdefault("degraded_stages", {})
            # The parser may have degraded captioning already (images it dropped):
            # keep its reason beside this one.
            if "caption" in degraded:
                reason = f"{degraded['caption']}; {reason}"
            degraded["caption"] = reason
        row["stage"] = "captioned"
        row.pop("error", None)
        return row
    except Exception as exc:
        row["stage"] = "caption_failed"
        row["error"] = str(exc)
        raise
    finally:
        scrub_credentials(row)


def _captionable_count(images: list[ImageBlock]) -> int:
    """Count the images actually sent to the VLM: remote ones without bytes are skipped."""
    return sum(1 for image in images if image.image_bytes)


async def _encode_deferred_images(images: list[ImageBlock]) -> set[int]:
    """PNG-encode the images a parser handed over decoded, off the event loop.

    A figure-heavy PDF takes seconds to minutes of CPU to encode. It is paid
    here, not at parse, so a document that is never captioned never pays it.
    A cancel cannot interrupt the thread; the event tells it to stop.
    Returns the indexes of images whose encoding failed.
    """
    if all(image.pil_image is None for image in images):
        return set()

    cancelled = threading.Event()
    try:
        return await asyncio.to_thread(_encode_in_place, images, cancelled)
    except asyncio.CancelledError:
        cancelled.set()
        raise


def _encode_in_place(images: list[ImageBlock], cancelled: threading.Event) -> set[int]:
    failed_images: set[int] = set()

    for index, image in enumerate(images):
        if cancelled.is_set():
            return failed_images
        # Dropped as it is encoded, so the decoded figures and their PNGs are
        # never all held at once.
        pil_image, image.pil_image = image.pil_image, None

        if pil_image is None or image.image_bytes:
            continue
        try:
            image.image_bytes = pil_to_png_bytes(pil_image)
        except Exception as exc:  # noqa: BLE001
            failed_images.add(index)

            ref = image.metadata.get("markdown_ref") or "without a ref"
            logger.warning(f"Failed to encode image {ref}: {exc}")

    return failed_images


async def _caption_document(
    processed_document: ProcessedDocument,
    vlm: VLM,
    prompt: str | None,
    max_concurrency: int | None,
    *,
    on_failure: Callable[[Exception], None] | None = None,
) -> ProcessedDocument:
    """Return a copy of ``processed_document`` with captions materialized.

    Each image degrades on its own: a failed image is left uncaptioned and
    reported to ``on_failure`` while the others keep their captions. Only when
    every image sent to the VLM fails does this raise (the first failure), so
    the caller's stage-level fallback still applies.

    ``max_concurrency`` has no default on purpose. It defaulted to ``None`` when
    the cap was introduced, and the second caller — the file-serializer path
    behind the extractText tool and ``/extract`` — silently kept fanning out
    unbounded because omitting the argument was legal. Requiring it makes a new
    call site fail loudly instead of quietly uncapped; ``None`` is still how a
    caller asks for no bound, it just has to ask.
    """
    images = processed_document.images
    if not images:
        return processed_document
    failed_encoding = await _encode_deferred_images(images)

    # Per-document fan-out bound. One task per image is created either way, but
    # only this many contend for the shared VLM gate at a time. Without it a
    # single image-heavy document queues hundreds of its own callers on that
    # gate, and the gate's wait bound stops meaning anything for that document:
    # its last images would time out waiting behind their own siblings on a
    # perfectly healthy endpoint.
    limiter = (
        asyncio.Semaphore(max_concurrency) if max_concurrency is not None and max_concurrency > 0 else nullcontext()
    )
    label = processed_document.metadata.get("filename") or processed_document.document_id

    async def caption_one(index: int, image: ImageBlock) -> str | None:
        if not image.image_bytes:
            # Remote markdown images are never fetched.
            if image.source_url:
                return None
            # Encoding failures have already been logged.
            if index not in failed_encoding:
                ref = image.metadata.get("markdown_ref") or "without a ref"
                logger.warning(f"Document {label}: image {ref} has no bytes; skipping captioning")
            return None
        # A permit of the VLM budget every indexing process shares: the Ray
        # ``vlmSemaphore``, or the limiter's ``vlm`` (its pod's share).
        async with limiter, get_vlm_semaphore():
            return await vlm.caption_image(image.image_bytes, prompt=prompt)

    # gather cancels and awaits every child if it is itself cancelled (stage
    # timeout), so nothing keeps holding a VLM permit afterwards.
    results = await gather_with_progress(
        *(caption_one(index, image) for index, image in enumerate(images)),
        desc=f"Captioning images of *{label}*",
        return_exceptions=True,
    )
    failures: list[Exception] = []
    for result in results:
        if isinstance(result, Exception):
            failures.append(result)
        elif isinstance(result, BaseException):
            raise result
    captionable = _captionable_count(images)
    if failures and len(failures) == captionable:
        raise failures[0]
    if failures:
        logger.bind(filename=label, stage="caption").warning(
            f"{len(failures)}/{captionable} image(s) failed captioning; keeping the other captions: {failures[0]}"
        )
    if on_failure is not None:
        for failure in failures:
            on_failure(failure)

    # Caption fetching fans out concurrently above; the text-block mutation
    # below stays sequential and in image order so the markdown-ref replacement
    # and append ordering are deterministic.
    text_blocks = list(processed_document.text_blocks)
    captioned_images: list[ImageBlock] = []
    for image, result in zip(images, results, strict=True):
        if result is None or isinstance(result, Exception):
            captioned_images.append(image)
            continue
        caption = squeeze_padding(result)
        wrapped = wrap_caption(caption)
        captioned_images.append(image.model_copy(update={"caption": caption}))
        if not _replace_markdown_ref(text_blocks, image, wrapped):
            text_blocks.append(TextBlock(text=wrapped, page_number=image.page_number))

    return processed_document.model_copy(
        update={
            "text_blocks": text_blocks,
            "images": captioned_images,
        }
    )


def _replace_markdown_ref(text_blocks: list[TextBlock], image: ImageBlock, wrapped_caption: str) -> bool:
    """Replace an image markdown placeholder in text blocks when one exists."""
    markdown_ref = image.metadata.get("markdown_ref")
    if not markdown_ref:
        return False

    replaced = False
    for index, block in enumerate(text_blocks):
        if markdown_ref not in block.text:
            continue
        text_blocks[index] = block.model_copy(update={"text": block.text.replace(markdown_ref, wrapped_caption)})
        replaced = True
    return replaced


def drop_uncaptioned_image_refs(processed_document: ProcessedDocument) -> ProcessedDocument:
    """Take the refs of the images left uncaptioned out of the text.

    A parser marks where each image was with a ref in the text, such as
    ``![](docling_img_3)``, for the caption stage to swap for the caption. An
    image left uncaptioned, because captioning is off or failed on it, still has
    its ref there: it would be chunked, embedded and returned by extractText as
    if it were content, while it points at bytes nothing can read any more. Its
    alt text, when it has one, takes its place. A remote image keeps its link,
    which still resolves (#1294).
    """
    replacements = {
        ref: (image.metadata.get("alt") or "").strip()
        for image in processed_document.images
        if (ref := image.metadata.get("markdown_ref")) and not image.caption and not image.source_url
    }
    if not replacements:
        return processed_document
    text_blocks: list[TextBlock] = []
    for block in processed_document.text_blocks:
        text = block.text
        for ref, alt in replacements.items():
            text = text.replace(ref, alt)
        text_blocks.append(block if text == block.text else block.model_copy(update={"text": text}))
    return processed_document.model_copy(update={"text_blocks": text_blocks})
