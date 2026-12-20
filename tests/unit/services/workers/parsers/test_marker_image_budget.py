"""MARKER_MAX_IMAGE_MB_PER_DOCUMENT: the image bytes one document keeps (#1533)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from core.indexing import image_preprocessor
from core.models.document import Document, DocumentType
from loguru import logger
from PIL import Image
from services.workers.parsers import marker_runtime, marker_workers
from services.workers.parsers.marker_engine import MarkerBackend
from services.workers.parsers.pdf_engine import LocalPdfEngine
from services.workers.stages.parse import parse_stage

MiB = 1024 * 1024


def _chunk(first_page: int, image_bytes: int) -> tuple[str, dict]:
    """A page range's result: its markdown references its one image, as Marker writes it."""
    key = f"_page_{first_page}_Picture_0.jpeg"
    return f"text{first_page} ![]({key}) {{{first_page + 1}}}[PAGE_SEP]", {key: b"x" * image_bytes}


@pytest.fixture
def warnings():
    messages = []
    sink = logger.add(lambda message: messages.append(message.record), level="WARNING")
    yield messages
    logger.remove(sink)


# ----- the budget -----


def test_images_under_the_budget_are_all_kept(warnings):
    budget = marker_runtime.ImageBudget(2, "doc.pdf")
    chunks = [budget.admit(_chunk(0, MiB)), budget.admit(_chunk(10, MiB))]

    markdown, images, dropped = budget.join(chunks)

    assert len(images) == 2, "2 MiB of images fit a 2 MiB budget exactly"
    assert dropped == 0
    assert warnings == []


def test_a_range_over_the_budget_keeps_its_markdown_and_drops_its_images(warnings):
    budget = marker_runtime.ImageBudget(1, "doc.pdf")
    first, second = _chunk(0, MiB), _chunk(10, 1)

    admitted = budget.admit(first)
    dropped = budget.admit(second)

    assert admitted is first
    assert dropped == ("text10  {11}[PAGE_SEP]", {}), "one byte over the budget drops the range's images and refs"
    assert budget.join([admitted, dropped]) == (f"{first[0]}\n\ntext10  {{11}}[PAGE_SEP]", first[1], 1)
    [warning] = warnings
    assert warning["extra"]["file"] == "doc.pdf"
    assert warning["extra"]["images_dropped"] == 1
    assert warning["extra"]["bytes_kept"] == MiB
    assert warning["extra"]["budget_mb"] == 1


def test_a_later_range_that_still_fits_keeps_its_images():
    budget = marker_runtime.ImageBudget(1, "doc.pdf")

    budget.admit(_chunk(0, MiB - 10))
    assert budget.admit(_chunk(10, 100))[1] == {}
    assert len(budget.admit(_chunk(20, 10))[1]) == 1
    assert budget.kept_bytes == MiB


def test_a_budget_of_zero_keeps_every_image(warnings):
    budget = marker_runtime.ImageBudget(0, "doc.pdf")
    chunks = [budget.admit(_chunk(page, 4 * MiB)) for page in (0, 10, 20)]

    assert len(budget.join(chunks)[1]) == 3
    assert warnings == []


@pytest.mark.parametrize(("mode", "size", "kept"), [("RGB", (512, 512), True), ("F", (1024, 257), False)])
def test_an_image_passed_on_decoded_counts_4_bytes_a_pixel(mode, size, kept):
    """Whatever its mode: an ``F`` image has one band but 4 bytes a pixel."""
    budget = marker_runtime.ImageBudget(1, "doc.pdf")

    admitted = budget.admit(("md", {"_page_0_Picture_0.jpeg": Image.new(mode, size)}))

    assert bool(admitted[1]) is kept
    assert budget.kept_bytes == (size[0] * size[1] * 4 if kept else 0)


def test_an_image_whose_size_cant_be_told_counts_as_over_the_budget():
    budget = marker_runtime.ImageBudget(1, "doc.pdf")

    assert budget.admit(("md", {"_page_0_Picture_0.jpeg": object()}))[1] == {}
    assert budget.dropped_images == 1


def test_an_image_that_fails_to_encode_cant_get_past_a_small_budget(monkeypatch):
    """``_encode_images`` passes it on decoded; the budget still counts its pixels."""

    def fail(image, **kwargs):
        raise ValueError("cannot encode")

    monkeypatch.setattr(image_preprocessor, "pil_to_png_bytes", fail)
    key = "_page_0_Picture_0.jpeg"
    images = marker_runtime._encode_images({key: Image.new("RGB", (1024, 1024))})
    assert isinstance(images[key], Image.Image), "guard: the image must have been passed on decoded"

    budget = marker_runtime.ImageBudget(1, "doc.pdf")

    assert budget.join([budget.admit((f"see ![]({key})", images))]) == ("see ", {}, 1)


def test_a_dropped_range_keeps_the_ref_shaped_text_of_its_code():
    """Only the refs Marker wrote for the images dropped go; the same text in code is the document's."""
    key = "_page_0_Picture_0.jpeg"
    markdown = f"inline `![]({key})` here\n```\n![]({key})\n```\n![]({key})\nafter"
    budget = marker_runtime.ImageBudget(1, "doc.pdf")

    admitted = budget.admit((markdown, {key: b"x" * (2 * MiB)}))

    assert admitted == (f"inline `![]({key})` here\n```\n![]({key})\n```\n\nafter", {})


def test_a_fence_line_with_text_after_it_leaves_the_code_open():
    """A fence closes only on a line with nothing after it: a block showing Markdown keeps its code.

    And the block still ends at its real closing line, so the ref Marker wrote after it goes.
    """
    key = "_page_0_Picture_0.jpeg"
    code = ["```", "```python", f"![]({key})", "```"]
    budget = marker_runtime.ImageBudget(1, "doc.pdf")

    admitted = budget.admit(("\n".join([*code, f"![]({key})", "after"]), {key: b"x" * (2 * MiB)}))

    assert admitted == ("\n".join([*code, "", "after"]), {})


def test_a_backtick_line_with_another_backtick_opens_no_fence():
    """A backtick fence's info string can't hold a backtick: such a line is text, and the refs after it go."""
    key = "_page_0_Picture_0.jpeg"
    budget = marker_runtime.ImageBudget(1, "doc.pdf")

    admitted = budget.admit((f"``` and ``` mark a block\n![]({key})\nafter", {key: b"x" * (2 * MiB)}))

    assert admitted == ("``` and ``` mark a block\n\nafter", {})


def test_an_inline_code_span_ends_at_the_next_run_of_as_many_backticks():
    """A run with no later run of its length is plain text; the runs after it can still open a span."""
    line = "a ``` b `` c ` d `` e"

    assert [line[start:end] for start, end in marker_runtime._inline_code_spans(line)] == ["`` c ` d ``"]
    unmatched = "text " + " ".join("`" * length for length in range(1, 801))
    assert marker_runtime._inline_code_spans(unmatched) == []


def test_a_dropped_range_keeps_the_refs_of_images_it_did_not_send_back():
    """A ref to an image the range never returned isn't one the budget dropped."""
    other = "_page_3_Figure_1.jpeg"
    markdown, images = _chunk(0, 2 * MiB)
    budget = marker_runtime.ImageBudget(1, "doc.pdf")

    admitted = budget.admit((f"{markdown} ![]({other})", images))

    assert admitted == (f"text0  {{1}}[PAGE_SEP] ![]({other})", {})


def test_a_ref_ends_where_marker_s_key_grammar_ends():
    """A candidate can't run on into the next ``![](``: a run of unclosed refs is scanned once."""
    key = "_page_0_Picture_1.jpeg"
    unclosed = "![](_page_0_" * 3

    assert [match.group(1) for match in marker_runtime._MARKER_IMAGE_REF_RE.finditer(f"{unclosed}![]({key})")] == [key]
    assert marker_runtime._MARKER_IMAGE_REF_RE.search("![](_page_0_" * 50_000) is None


# ----- the local engine -----


def _marker_config(max_image_mb: int) -> SimpleNamespace:
    loader = SimpleNamespace(
        marker_max_processes=2,
        marker_chunk_size=10,
        marker_child_timeout=30.0,
        marker_timeout=60,
        marker_max_task_retry=0,
        marker_retry_base_delay=0.0,
        marker_parse_memory_limit_mb=0,
        marker_max_tasks_per_child=20,
        marker_pdftext_workers=1,
        marker_max_page_megapixels=0.0,
        marker_max_image_mb_per_document=max_image_mb,
    )
    return SimpleNamespace(loader=loader, verbose=SimpleNamespace(format="text"))


async def test_the_engine_drops_images_as_ranges_complete_and_joins_markdown_in_page_order(monkeypatch):
    engine = LocalPdfEngine(MarkerBackend(_marker_config(1)), page_count=lambda _path: 30)
    # Pages 20-29 complete first, then 10-19, then 0-9: the budget goes first come.
    delays = {0: 0.06, 10: 0.03, 20: 0.0}
    held = []

    async def count_pages(_path):
        return 30

    async def process_chunk(file_path, page_range, label, pages, options, owner):
        await asyncio.sleep(delays[page_range[0]])
        return _chunk(page_range[0], MiB)

    real_admitted_chunk = engine._admitted_chunk

    async def admitted_chunk(joiner, *args):
        result = await real_admitted_chunk(joiner, *args)
        held.append(len(result[1]))
        return result

    monkeypatch.setattr(engine, "_count_pages", count_pages)
    monkeypatch.setattr(engine, "_process_chunk", process_chunk)
    monkeypatch.setattr(engine, "_admitted_chunk", admitted_chunk)

    markdown, images, dropped = await engine._convert("doc.pdf", {})

    assert held == [1, 0, 0], "a range over the budget holds no image while the others convert"
    assert list(images) == ["_page_20_Picture_0.jpeg"]
    assert dropped == 2
    assert markdown.index("text0") < markdown.index("text10") < markdown.index("text20")


# ----- the Ray pool -----


def _bare_marker_pool(max_image_mb: int):
    pool_class = marker_workers.MarkerPool.__ray_metadata__.modified_class
    pool = pool_class.__new__(pool_class)
    pool.logger = logger
    pool.config = SimpleNamespace(
        loader=SimpleNamespace(marker_chunk_size=10, marker_max_image_mb_per_document=max_image_mb)
    )
    return pool


async def test_the_pool_drops_images_as_ranges_complete_and_joins_markdown_in_page_order(monkeypatch, warnings):
    pool = _bare_marker_pool(1)
    delays = {0: 0.06, 10: 0.03, 20: 0.0}
    monkeypatch.setattr(pool, "_get_page_count", lambda _path: 30)

    async def process_chunk(file_path, page_range, label, *, extract_images=True, owner=None):
        await asyncio.sleep(delays[page_range[0]])
        return _chunk(page_range[0], MiB)

    monkeypatch.setattr(pool, "_process_chunk", process_chunk)

    markdown, images, dropped = await pool.convert_pdf("doc.pdf")

    assert list(images) == ["_page_20_Picture_0.jpeg"]
    assert dropped == 2
    assert markdown.index("text0") < markdown.index("text10") < markdown.index("text20")
    assert [warning["extra"]["images_dropped"] for warning in warnings] == [2]


async def test_the_pool_budgets_a_pdf_of_one_range(monkeypatch):
    pool = _bare_marker_pool(1)
    monkeypatch.setattr(pool, "_get_page_count", lambda _path: 5)

    async def process_chunk(file_path, page_range, label, *, extract_images=True, owner=None):
        return _chunk(0, 2 * MiB)

    monkeypatch.setattr(pool, "_process_chunk", process_chunk)

    assert await pool.convert_pdf("doc.pdf") == ("text0  {1}[PAGE_SEP]", {}, 1)


# ----- the loader -----


def _loader(converted: tuple[str, dict, int], max_image_mb: int = 1):
    loader = marker_workers.MarkerLoader.__new__(marker_workers.MarkerLoader)
    loader.config = SimpleNamespace(loader=SimpleNamespace(marker_max_image_mb_per_document=max_image_mb))

    async def dispatch(path, *, extract_images=True):
        return converted

    loader._dispatch = dispatch
    return loader


def _document() -> Document:
    return Document(id="d", filename="f.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF")


async def test_the_loader_marks_caption_degraded_with_the_images_the_conversion_dropped():
    key = "_page_0_Picture_0.jpeg"
    markdown = f"[PAGE_SEP]one ![]({key}){{1}}[PAGE_SEP]two  end{{2}}[PAGE_SEP]"

    parsed = await _loader((markdown, {key: b"png"}, 1)).parse(_document())

    assert [block.text for block in parsed.text_blocks] == [f"one ![]({key})", "two  end"]
    assert [image.metadata["marker_key"] for image in parsed.images] == [key]
    assert parsed.degraded_stages == {
        "caption": "1 image(s) not captioned: over MARKER_MAX_IMAGE_MB_PER_DOCUMENT=1 MiB"
    }


async def test_the_loader_keeps_ref_shaped_text_and_marks_nothing_when_nothing_was_dropped():
    """A ref with no image is the document's own text unless the conversion says it dropped one."""
    text = "see ![](_page_0_Picture_0.jpeg) in the text"

    parsed = await _loader((f"[PAGE_SEP]{text}{{1}}[PAGE_SEP]", {}, 0)).parse(_document())

    assert parsed.text_blocks[0].text == text
    assert parsed.degraded_stages == {}


async def test_parse_records_the_parsers_caption_degradation_on_the_row():
    markdown = "[PAGE_SEP]two {2}[PAGE_SEP]"
    row = {"document": _document()}

    await parse_stage(row, _loader((markdown, {}, 1)))

    assert row["degraded_stages"] == {
        "caption": "1 image(s) not captioned: over MARKER_MAX_IMAGE_MB_PER_DOCUMENT=1 MiB"
    }
