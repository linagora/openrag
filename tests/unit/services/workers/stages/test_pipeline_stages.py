import asyncio
import base64
import re
from contextlib import asynccontextmanager
from unittest import mock

import pytest
from core.chunking.chunking_strategy import ChunkingStrategy
from core.embeddings.embedder import Embedder
from core.indexing.contextualize import ChunkContextualizer
from core.indexing.parsers.markdown_parser import MarkdownParser
from core.models.chunk import Chunk, ChunkType
from core.models.document import Document, DocumentType, ImageBlock, ProcessedDocument, TextBlock
from core.prompts.vlm_prompt_builder import wrap_caption
from core.vector_stores.vector_store import VectorStore
from core.vlm.vlm import VLM
from services.inference import runtime as runtime_module
from services.workers.stages import _common as common_module
from services.workers.stages import caption as caption_module
from services.workers.stages._common import resolve_language
from services.workers.stages.caption import caption_stage
from services.workers.stages.chunk import chunk_stage
from services.workers.stages.contextualize import contextualize_stage
from services.workers.stages.embed import embed_stage
from services.workers.stages.store import remove_attempt_vectors, remove_earlier_attempt_vectors, store_stage


@pytest.fixture(autouse=True)
async def _noop_vlm_semaphore(monkeypatch):
    """Stub worker-wide resources so stage tests don't boot Ray or leak executors."""

    async def _inline_to_thread(function, /, *args, **kwargs):
        """Most stage tests don't exercise executor scheduling."""
        return function(*args, **kwargs)

    async def _detect_inline(text, *, min_confidence=0.0):
        """Most language tests check sampling, not the detector's executor."""
        return runtime_module.detect_language(text, min_confidence=min_confidence)

    @asynccontextmanager
    async def _noop():
        yield

    monkeypatch.setattr(caption_module, "get_vlm_semaphore", _noop)
    monkeypatch.setattr(asyncio, "to_thread", _inline_to_thread)
    monkeypatch.setattr(common_module, "detect_language_off_loop", _detect_inline)


class FakeChunker(ChunkingStrategy):
    def __init__(self, chunks: list[Chunk], error: Exception | None = None) -> None:
        self.chunks = chunks
        self.error = error
        self.calls: list[tuple[ProcessedDocument, str]] = []

    def chunk(self, document: ProcessedDocument, partition: str = "default") -> list[Chunk]:
        self.calls.append((document, partition))
        if self.error is not None:
            raise self.error
        return self.chunks


class FakeContextualizer(ChunkContextualizer):
    def __init__(self, chunks: list[Chunk], error: Exception | None = None) -> None:
        self.chunks = chunks
        self.error = error
        self.calls: list[tuple[list[Chunk], str, str]] = []
        self.system_prompts: list[str | None] = []

    async def contextualize(
        self,
        chunks,
        *,
        filename: str = "",
        lang: str = "en",
        system_prompt: str | None = None,
        on_failure=None,
    ) -> list[Chunk]:
        self.calls.append((list(chunks), filename, lang))
        self.system_prompts.append(system_prompt)
        if self.error is not None:
            raise self.error
        return self.chunks


class FakeEmbedder(Embedder):
    def __init__(self, vectors: list[list[float]], error: Exception | None = None) -> None:
        self.vectors = vectors
        self.error = error
        self.text_batches: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.text_batches.append(texts)
        if self.error is not None:
            raise self.error
        return self.vectors

    async def embed_single(self, text: str) -> list[float]:
        return (await self.embed([text]))[0]

    @property
    def dimension(self) -> int:
        return 2


class FakeVLM(VLM):
    def __init__(self, captions: list[str], error: Exception | None = None) -> None:
        self.captions = captions
        self.error = error
        self.calls: list[tuple[bytes, str | None]] = []

    async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
        self.calls.append((image_bytes, prompt))
        if self.error is not None:
            raise self.error
        return self.captions[len(self.calls) - 1]

    async def caption_images_batch(self, images: list[bytes], prompt: str | None = None) -> list[str]:
        return [await self.caption_image(image, prompt=prompt) for image in images]


class FakeVectorStore(VectorStore):
    def iter_chunk_metadata(self, collection, *, partition, file_ids=None, batch_size=500):
        raise NotImplementedError("This write-only test double does not support reconciliation")

    def __init__(self, count: int, error: Exception | None = None) -> None:
        self.count = count
        self.error = error
        self.calls: list[tuple[list[Chunk], str]] = []
        self.ensure_calls: list[tuple[str, int]] = []
        self.vector_field_calls: list[tuple[str, int]] = []
        self.upsert_vector_fields: list[str | None] = []
        self.protected_metadata: dict | None = None

    async def upsert(
        self,
        chunks: list[Chunk],
        collection: str = "default",
        *,
        indexed_at=None,
        vector_field=None,
        protected_metadata=None,
    ) -> int:
        self.calls.append((chunks, collection))
        self.upsert_vector_fields.append(vector_field)
        self.protected_metadata = protected_metadata
        if self.error is not None:
            raise self.error
        return self.count

    async def search(
        self,
        embedding,
        query_text=None,
        top_k=10,
        collection="default",
        filters=None,
        similarity_threshold=None,
        vector_field=None,
    ):
        return []

    async def delete(self, ids: list[str], collection: str = "default") -> int:
        return 0

    async def delete_by_filter(self, filters: dict) -> int:
        return 0

    async def ensure_collection(self, name: str, dimension: int, **kwargs) -> None:
        self.ensure_calls.append((name, dimension))
        return None

    async def ensure_vector_field(self, field: str, dimension: int) -> bool:
        self.vector_field_calls.append((field, dimension))
        return True

    async def drop_vector_field(self, field: str) -> bool:
        return False

    async def write_vectors(self, field: str, vectors: dict[str, list[float] | None]) -> int:
        return 0

    async def drop_collection(self, name: str) -> None:
        return None

    async def collection_exists(self, name: str) -> bool:
        return True

    async def vector_dimension(self, vector_field: str | None = None) -> int | None:
        return 1024 if vector_field else None

    async def query_ids_by_filter(self, collection: str, filters: dict) -> list[str]:
        return []

    async def query_chunks_by_filter(
        self,
        collection: str,
        filters: dict,
        output_fields: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        return []


@pytest.mark.asyncio
async def test_fake_vector_store_accepts_filter_query_limit():
    store = FakeVectorStore(count=0)

    assert await store.query_chunks_by_filter("collection", {}, limit=1) == []


@pytest.mark.asyncio
async def test_caption_stage_replaces_markdown_refs_and_scrubs_credentials():
    markdown_ref = "![](image-1)"
    processed = ProcessedDocument(
        document_id="doc-1",
        text_blocks=[TextBlock(text=f"before {markdown_ref} after", page_number=2)],
        images=[ImageBlock(image_bytes=b"img", page_number=2, metadata={"markdown_ref": markdown_ref})],
    )
    row = {"processed_document": processed, "caption_prompt": "Describe", "token": "secret"}

    await caption_stage(row, FakeVLM(["a chart"]))

    assert row["processed_document"].images[0].caption == "a chart"
    assert row["processed_document"].text_blocks[0].text == f"before {wrap_caption('a chart')} after"
    assert row["stage"] == "captioned"
    assert "token" not in row


@pytest.mark.asyncio
async def test_caption_stage_appends_standalone_image_captions():
    processed = ProcessedDocument(
        document_id="doc-1",
        text_blocks=[TextBlock(text="body", page_number=1)],
        images=[ImageBlock(image_bytes=b"img", page_number=3)],
    )
    row = {"processed_document": processed}

    await caption_stage(row, FakeVLM(["a diagram"]))

    assert row["processed_document"].text_blocks[-1] == TextBlock(text=wrap_caption("a diagram"), page_number=3)
    assert row["stage"] == "captioned"


@pytest.mark.asyncio
async def test_caption_stage_squeezes_table_padding():
    # A degenerate table caption repeats padded rows up to its token budget;
    # the padding is dropped before the caption reaches chunking and storage.
    padded = "| Plouray         |             |\n" * 3
    processed = ProcessedDocument(document_id="doc-1", images=[ImageBlock(image_bytes=b"img", page_number=1)])
    row = {"processed_document": processed}

    await caption_stage(row, FakeVLM([padded]))

    squeezed = "| Plouray | |\n" * 3
    assert row["processed_document"].images[0].caption == squeezed
    assert row["processed_document"].text_blocks[-1].text == wrap_caption(squeezed)


def test_squeeze_padding_only_changes_markdown_table_rows():
    caption = (
        "This  prose remains  as written.\n"
        "| Header        | Value          |\n"
        "| ------------- | -------------- |\n"
        "| padded   name | padded     row |\n"
    )

    assert caption_module.squeeze_padding(caption) == (
        "This  prose remains  as written.\n"
        "| Header | Value |\n"
        "| ------------- | -------------- |\n"
        "| padded name | padded row |\n"
    )


@pytest.mark.parametrize(
    ("caption", "expected"),
    [
        pytest.param(
            "| Name     | Value     |\n| --- | --- |\n| short     |\n| extra     | cells     | here     |\n| next     | row     |\n",
            "| Name | Value |\n| --- | --- |\n| short |\n| extra | cells | here |\n| next | row |\n",
            id="varying-body-widths",
        ),
        pytest.param(
            "Name     | Value\n--- | ---\nfirst     | second\n",
            "Name | Value\n--- | ---\nfirst | second\n",
            id="without-outer-pipes",
        ),
        pytest.param(
            "Name     | Value\r\n| --- | --- |\r\n| first     | second\r\nnext     | row |\r\n",
            "Name | Value\r\n| --- | --- |\r\n| first | second\r\nnext | row |\r\n",
            id="mixed-outer-pipes-and-crlf",
        ),
        pytest.param(
            "| Name     |\n| --- |\n| padded     value |\n",
            "| Name |\n| --- |\n| padded value |\n",
            id="single-column",
        ),
        pytest.param(
            "Name     | Value\n--- | ---\nfirst  \\| second | third     value\n",
            "Name | Value\n--- | ---\nfirst \\| second | third value\n",
            id="escaped-pipe",
        ),
        pytest.param(
            "`a    b` | Value\n--- | ---\nfirst     | second\n",
            "`a    b` | Value\n--- | ---\nfirst | second\n",
            id="inline-code-header",
        ),
        pytest.param(
            "Pipe     diagram | keep     spacing\n| Name     | Value |\n| --- | --- |\n| first     | second |\n",
            "Pipe     diagram | keep     spacing\n| Name | Value |\n| --- | --- |\n| first | second |\n",
            id="preserve-preceding-pipe-prose",
        ),
        pytest.param(
            "| Name | Value |\n| --- | --- |\n١. first     | second\n| next     | row     |\n",
            "| Name | Value |\n| --- | --- |\n١. first | second\n| next | row |\n",
            id="unicode-digit-is-not-a-list-marker",
        ),
    ],
)
def test_squeeze_padding_supports_markdown_table_layouts(caption, expected):
    assert caption_module.squeeze_padding(caption) == expected


@pytest.mark.parametrize("delimiter", ["| - | - |", "|:--|--:|", "- | -"])
def test_squeeze_padding_supports_short_delimiters(delimiter):
    caption = f"| Name     | Value     |\n{delimiter}\n| first     | second     |\n"

    assert caption_module.squeeze_padding(caption) == f"| Name | Value |\n{delimiter}\n| first | second |\n"


@pytest.mark.parametrize(
    ("body", "expected_body"),
    [("short", "short"), ("short     row", "short row"), ("`a    b`", "`a    b`")],
)
def test_squeeze_padding_continues_after_body_rows_without_pipes(body, expected_body):
    caption = f"| Name     | Value     |\n| --- | --- |\n{body}\n| next     | row     |\n"

    assert caption_module.squeeze_padding(caption) == (
        f"| Name | Value |\n| --- | --- |\n{expected_body}\n| next | row |\n"
    )


@pytest.mark.parametrize(
    "block",
    [
        ">     foo    |    bar\n" * 2,
        "   >     foo    |    bar\n" * 2,
        "# Heading    |    text\n",
        "- List    |    item\n" * 2,
        "1. List    |    item\n" * 2,
        "\nProse    |    text\n",
        "---\nProse    |    text\n",
        "<pre>\n    foo    |    bar\n</pre>\n",
        ' \tprint("foo    bar")\n',
        '  \tprint("foo    bar")\n',
        '   \tprint("foo    bar")\n',
    ],
)
def test_squeeze_padding_stops_at_other_markdown_blocks(block):
    table = "| Name     | Value     |\n| --- | --- |\n| first     | second     |\n"

    assert caption_module.squeeze_padding(table + block) == (
        "| Name | Value |\n| --- | --- |\n| first | second |\n" + block
    )


@pytest.mark.parametrize(
    "caption",
    [
        "|     A     |\n" * 3,
        "| Name     | Value     |\n| --- |\n| untouched     |\n",
        "Name     | Value\n--- | --- | ---\nfirst     | second\n",
    ],
)
def test_squeeze_padding_preserves_rows_without_a_valid_table_header(caption):
    assert caption_module.squeeze_padding(caption) == caption


def test_squeeze_padding_preserves_pipe_diagrams():
    caption = "|     A     |\n|     A     |     B     |\n"

    assert caption_module.squeeze_padding(caption) == caption


def test_squeeze_padding_preserves_preformatted_markdown():
    caption = (
        "The column `Total` lists sums.\n"
        "- Regions\n"
        "    - Bretagne\n"
        "    \n"
        "| name             | notes        |\n"
        "|---|---|\n"
        "| value      | `a    b`  |\n"
        "```\n"
        "| code    | data      |\n"
        "```\n"
        "~~~text\n"
        "| tilde    | data      |\n"
        "~~~\n"
        "    | x    | y    |\n"
        "This  prose remains  as written.\n"
    )

    expected = (
        "The column `Total` lists sums.\n"
        "- Regions\n"
        "    - Bretagne\n"
        "    \n"
        "| name | notes |\n"
        "|---|---|\n"
        "| value      | `a    b`  |\n"
        "```\n"
        "| code    | data      |\n"
        "```\n"
        "~~~text\n"
        "| tilde    | data      |\n"
        "~~~\n"
        "    | x    | y    |\n"
        "This  prose remains  as written.\n"
    )

    assert caption_module.squeeze_padding(caption) == expected


@pytest.mark.asyncio
async def test_caption_stage_captions_images_concurrently_and_in_order():
    """Images fan out concurrently (bounded only by the VLM semaphore, stubbed
    here), and each caption lands on its own image even though later images
    finish their VLM call first."""

    class TrackingVLM(VLM):
        def __init__(self) -> None:
            self.in_flight = 0
            self.max_in_flight = 0

        async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                # Earlier images sleep longer, so completion order is the
                # reverse of submission order — a sequential loop would caption
                # in submission order and never overlap.
                idx = int(image_bytes.decode().rsplit("-", 1)[1])
                await asyncio.sleep((3 - idx) * 0.01)
                return f"caption:{image_bytes.decode()}"
            finally:
                self.in_flight -= 1

        async def caption_images_batch(self, images: list[bytes], prompt: str | None = None) -> list[str]:
            return [await self.caption_image(image, prompt=prompt) for image in images]

    processed = ProcessedDocument(
        document_id="doc-1",
        text_blocks=[TextBlock(text="body", page_number=1)],
        images=[ImageBlock(image_bytes=f"img-{i}".encode(), page_number=1) for i in range(3)],
    )
    row = {"processed_document": processed}
    vlm = TrackingVLM()

    await caption_stage(row, vlm)

    out = row["processed_document"]
    assert [img.caption for img in out.images] == ["caption:img-0", "caption:img-1", "caption:img-2"]
    # All three VLM calls were in flight simultaneously: the fan-out is real.
    assert vlm.max_in_flight == 3
    assert row["stage"] == "captioned"


@pytest.mark.asyncio
async def test_caption_stage_keeps_other_captions_when_one_image_fails():
    """One failed image must not drop the captions of the others (#1293)."""

    class OneFailingVLM(VLM):
        async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
            if image_bytes == b"fail":
                raise RuntimeError("caption failed")
            await asyncio.sleep(0.01)
            return f"caption:{image_bytes.decode()}"

        async def caption_images_batch(self, images: list[bytes], prompt: str | None = None) -> list[str]:
            return [await self.caption_image(image, prompt=prompt) for image in images]

    processed = ProcessedDocument(
        document_id="doc-1",
        text_blocks=[TextBlock(text="a ![](ref-ok) b ![](ref-fail)", page_number=1)],
        images=[
            ImageBlock(image_bytes=b"ok", page_number=1, metadata={"markdown_ref": "![](ref-ok)"}),
            ImageBlock(image_bytes=b"fail", page_number=1, metadata={"markdown_ref": "![](ref-fail)"}),
            ImageBlock(image_bytes=b"standalone", page_number=2),
        ],
    )
    row = {"processed_document": processed}

    await caption_stage(row, OneFailingVLM())

    out = row["processed_document"]
    assert [img.caption for img in out.images] == ["caption:ok", None, "caption:standalone"]
    assert "caption:ok" in out.text_blocks[0].text
    assert "![](ref-fail)" in out.text_blocks[0].text
    assert "caption:standalone" in out.text_blocks[1].text
    assert row["stage"] == "captioned"
    assert row["degraded_stages"]["caption"].startswith("1/3 image(s) failed")
    assert "caption failed" in row["degraded_stages"]["caption"]


@pytest.mark.asyncio
async def test_caption_stage_keeps_the_parsers_caption_degradation_beside_its_own():
    """Images the parser dropped (#1533) stay in the reason when captioning fails too."""

    class OneFailingVLM(VLM):
        async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
            if image_bytes == b"fail":
                raise RuntimeError("caption failed")
            return "caption"

        async def caption_images_batch(self, images: list[bytes], prompt: str | None = None) -> list[str]:
            return [await self.caption_image(image, prompt=prompt) for image in images]

    images = [ImageBlock(image_bytes=b"ok", page_number=1), ImageBlock(image_bytes=b"fail", page_number=1)]
    row = {
        "processed_document": ProcessedDocument(document_id="doc-1", images=images),
        "degraded_stages": {"caption": "2 image(s) not captioned"},
    }

    await caption_stage(row, OneFailingVLM())

    assert row["degraded_stages"]["caption"].startswith("2 image(s) not captioned; 1/2 image(s) failed captioning")


@pytest.mark.asyncio
async def test_caption_stage_encodes_deferred_images_off_the_event_loop(monkeypatch):
    """Encoding a figure-heavy PDF must not starve other coroutines (worker
    lease renewals) running on the same loop."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from functools import partial

    ticks = 0
    # Ticks seen when the encoding starts and ends: only that span counts.
    window: list[int] = []

    def _slow_encode(image):
        window.append(ticks)
        time.sleep(0.5)
        window.append(ticks)
        return b"png:" + image.encode()

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-image-encode")

    async def _to_thread(function, /, *args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(executor, partial(function, *args, **kwargs))

    monkeypatch.setattr(asyncio, "to_thread", _to_thread)
    monkeypatch.setattr(caption_module, "pil_to_png_bytes", _slow_encode)
    processed = ProcessedDocument(
        document_id="doc-1",
        text_blocks=[TextBlock(text="a ![](ref)", page_number=1)],
        images=[ImageBlock(pil_image="figure", page_number=1, metadata={"markdown_ref": "![](ref)"})],
    )
    vlm = FakeVLM(["a chart"])

    async def _ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(_ticker())
    try:
        await caption_stage({"processed_document": processed}, vlm)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        executor.shutdown(wait=True)

    during_encode = window[1] - window[0]
    assert during_encode >= 20, f"event loop was blocked while encoding the images (ticks={during_encode})"
    assert vlm.calls == [(b"png:figure", None)]


@pytest.mark.asyncio
async def test_caption_stage_leaves_a_figure_it_cannot_encode_uncaptioned(monkeypatch):
    """Like a remote image, it is skipped: the others keep their captions and the
    stage is not reported degraded, as when the parser used to drop it."""

    def _encode(image):
        if image == "broken":
            raise OSError("truncated image")
        return image.encode()

    monkeypatch.setattr(caption_module, "pil_to_png_bytes", _encode)
    processed = ProcessedDocument(
        document_id="doc-1",
        text_blocks=[TextBlock(text="a ![](ref-ok) b ![](ref-broken)", page_number=1)],
        images=[
            ImageBlock(pil_image="ok", page_number=1, metadata={"markdown_ref": "![](ref-ok)"}),
            ImageBlock(pil_image="broken", page_number=1, metadata={"markdown_ref": "![](ref-broken)"}),
        ],
    )
    row = {"processed_document": processed}
    vlm = FakeVLM(["caption:ok"])

    with mock.patch.object(caption_module, "logger") as mock_logger:
        await caption_stage(row, vlm)

    assert mock_logger.warning.call_count == 1
    out = row["processed_document"]
    assert vlm.calls == [(b"ok", None)]
    assert [image.caption for image in out.images] == ["caption:ok", None]
    assert "![](ref-broken)" in out.text_blocks[0].text
    assert row["stage"] == "captioned"
    assert "degraded_stages" not in row


@pytest.mark.asyncio
async def test_caption_stage_raises_when_every_image_fails():
    """All images failed: the stage fails as a whole so the #702 fallback applies."""
    processed = ProcessedDocument(
        document_id="doc-1",
        images=[ImageBlock(image_bytes=b"a", page_number=1), ImageBlock(image_bytes=b"b", page_number=1)],
    )
    row = {"processed_document": processed}

    with pytest.raises(RuntimeError, match="caption failed"):
        await caption_stage(row, FakeVLM([], error=RuntimeError("caption failed")))

    assert row["stage"] == "caption_failed"
    assert "degraded_stages" not in row
    assert row["processed_document"] is processed


@pytest.mark.asyncio
async def test_caption_stage_cancels_in_flight_captions_on_timeout():
    """Do not leave background VLM calls running after the stage times out."""

    class HangingVLM(VLM):
        def __init__(self) -> None:
            self.cancelled: set[bytes] = set()

        async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.add(image_bytes)
                raise
            return ""

        async def caption_images_batch(self, images: list[bytes], prompt: str | None = None) -> list[str]:
            return [await self.caption_image(image, prompt=prompt) for image in images]

    processed = ProcessedDocument(
        document_id="doc-1",
        images=[ImageBlock(image_bytes=b"a", page_number=1), ImageBlock(image_bytes=b"b", page_number=1)],
    )
    row = {"processed_document": processed}
    vlm = HangingVLM()

    with pytest.raises(TimeoutError):
        await caption_stage(row, vlm, timeout=0.05)

    assert vlm.cancelled == {b"a", b"b"}
    assert row["stage"] == "caption_failed"


@pytest.mark.asyncio
async def test_chunk_stage_mutates_row_and_scrubs_credentials():
    processed = ProcessedDocument(document_id="doc-1", text_blocks=[TextBlock(text="hello")])
    chunks = [Chunk(id="c1", text="hello", partition="p1")]
    row = {"processed_document": processed, "partition": "p1", "api_key": "secret"}

    result = await chunk_stage(row, FakeChunker(chunks))

    assert result is row
    assert row["chunks"] == chunks
    assert row["stage"] == "chunked"
    assert "api_key" not in row


@pytest.mark.asyncio
async def test_contextualize_stage_uses_filename_and_language():
    chunks = [Chunk(id="c1", text="hello")]
    contextualized = [Chunk(id="c1", text="ctx hello", context="ctx")]
    contextualizer = FakeContextualizer(contextualized)
    row = {"chunks": chunks, "filename": "note.md", "language": "fr", "token": "secret"}

    await contextualize_stage(row, contextualizer)

    assert contextualizer.calls == [(chunks, "note.md", "fr")]
    assert row["chunks"] == contextualized
    assert row["stage"] == "contextualized"
    assert "token" not in row


@pytest.mark.asyncio
async def test_contextualize_stage_detects_the_language_when_the_upload_names_none(monkeypatch):
    # Without upload metadata the stage used to pass "en", which overrode the
    # prompt's "write in the chunk's language" and wrote English contexts for
    # French corpora.
    seen: dict = {}

    def fake_detect(text, *, min_confidence=0.0):
        seen["text"] = text
        return "fr"

    monkeypatch.setattr(runtime_module, "detect_language", fake_detect)
    chunks = [Chunk(id="c1", text="La préfecture de région répartit les crédits.")]
    contextualizer = FakeContextualizer([Chunk(id="c1", text="ctx", context="ctx")])
    row = {"chunks": chunks, "filename": "note.pdf", "language": None}

    await contextualize_stage(row, contextualizer)

    assert contextualizer.calls == [(chunks, "note.pdf", "fr")]
    assert row["language"] == "fr"
    assert "préfecture" in seen["text"]


async def test_resolve_language_prefers_the_upload_metadata(monkeypatch):
    monkeypatch.setattr(runtime_module, "detect_language", lambda *a, **k: pytest.fail("must not detect"))
    assert await resolve_language({"language": "de", "chunks": []}) == "de"


async def test_resolve_language_detects_off_the_event_loop(monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    release = threading.Event()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-lang-detect-call")

    def blocking_detect(text, *, min_confidence=0.0):
        release.wait(2)
        return "fr"

    monkeypatch.setattr(runtime_module, "detect_language", blocking_detect)
    monkeypatch.setattr(runtime_module, "_lang_detect_executor", executor)
    # The autouse fixture replaces this helper for ordinary stage tests.
    # Restore the production helper here so the test covers its executor use.
    monkeypatch.setattr(common_module, "detect_language_off_loop", runtime_module.detect_language_off_loop)
    try:
        task = asyncio.create_task(resolve_language({"chunks": [Chunk(id="c1", text="Les dossiers sont instruits.")]}))
        ticks = 0
        deadline = time.monotonic() + 1
        while ticks < 5 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
            ticks += 1
        release.set()

        assert ticks == 5
        done, _ = await asyncio.wait({task}, timeout=2)
        assert task in done
        assert task.result() == "fr"
    finally:
        release.set()
        executor.shutdown(wait=True)


async def test_resolve_language_falls_back_to_english_when_detection_is_unsure(monkeypatch):
    monkeypatch.setattr(runtime_module, "detect_language", lambda *a, **k: None)
    row = {"chunks": [Chunk(id="c1", text="12 34 56")]}
    assert await resolve_language(row) == "en"
    assert row["language"] == "en"


@pytest.mark.asyncio
async def test_embed_stage_attaches_vectors_by_chunk_order():
    chunks = [Chunk(id="c1", text="alpha"), Chunk(id="c2", text="beta")]
    embedder = FakeEmbedder([[1.0, 0.0], [0.0, 1.0]])
    row = {"chunks": chunks, "secret": "value"}

    await embed_stage(row, embedder)

    assert embedder.text_batches == [["alpha", "beta"]]
    assert [chunk.embedding for chunk in row["chunks"]] == [[1.0, 0.0], [0.0, 1.0]]
    assert row["stage"] == "embedded"
    assert "secret" not in row


@pytest.mark.asyncio
async def test_store_stage_upserts_to_default_collection_with_chunk_partitions():
    chunks = [Chunk(id="c1", text="alpha", embedding=[1.0])]
    store = FakeVectorStore(count=1)
    row = {"chunks": chunks, "partition": "tenant-a", "credentials": {"token": "secret"}}

    await store_stage(row, store)

    assert store.ensure_calls == [("default", 1)]
    assert store.calls == [(chunks, "default")]
    assert row["stored_count"] == 1
    assert row["stage"] == "stored"
    assert "credentials" not in row


@pytest.mark.asyncio
async def test_store_stage_passes_catalog_metadata_for_upload_fitting():
    chunks = [Chunk(id="c1", text="alpha", embedding=[1.0])]
    store = FakeVectorStore(count=1)
    document = Document(id="file-1", filename="a.pdf", metadata={"description": "catalog value"})

    await store_stage({"document": document, "chunks": chunks}, store)

    assert store.protected_metadata == document.metadata


@pytest.mark.asyncio
async def test_store_stage_stamps_task_id_on_chunks_for_precise_cleanup():
    chunks = [Chunk(id="c1", text="alpha", embedding=[1.0])]
    store = FakeVectorStore(count=1)
    row = {"task_id": "task-1", "chunks": chunks}

    await store_stage(row, store)

    assert chunks[0].metadata["_openrag_indexing_task_id"] == "task-1"
    # A Ray task carries no attempt: its chunks keep the task id alone.
    assert "_openrag_indexing_attempt" not in chunks[0].metadata


@pytest.mark.asyncio
async def test_store_stage_stamps_a_queue_attempt_next_to_the_task_id():
    chunks = [Chunk(id="c1", text="alpha", embedding=[1.0])]
    row = {"task_id": "job-1", "attempt": 3, "chunks": chunks}

    await store_stage(row, FakeVectorStore(count=1))

    assert chunks[0].metadata["_openrag_indexing_task_id"] == "job-1"
    assert chunks[0].metadata["_openrag_indexing_attempt"] == 3


class _EventStore(FakeVectorStore):
    """Records the order of the guard's entry and exit around the store's upsert."""

    def __init__(self, events: list[str]) -> None:
        super().__init__(count=1)
        self.events = events

    async def upsert(self, chunks, collection="default", **kwargs) -> int:
        self.events.append("upsert")
        return await super().upsert(chunks, collection, **kwargs)


def _guard_recording(events: list[str], *, refuse: Exception | None = None):
    @asynccontextmanager
    async def guard():
        events.append("enter")
        if refuse is not None:
            raise refuse
        try:
            yield
        finally:
            events.append("exit")

    return guard


@pytest.mark.asyncio
async def test_store_stage_upserts_only_while_it_holds_the_vector_write_guard():
    events: list[str] = []
    row = {"chunks": [Chunk(id="c1", text="alpha", embedding=[1.0])], "vector_write_guard": _guard_recording(events)}

    await store_stage(row, _EventStore(events))

    assert events == ["enter", "upsert", "exit"]
    assert row["stage"] == "stored"


@pytest.mark.asyncio
async def test_store_stage_does_not_upsert_when_the_guard_refuses_the_attempt():
    events: list[str] = []
    refusal = RuntimeError("attempt no longer live")
    row = {
        "chunks": [Chunk(id="c1", text="alpha", embedding=[1.0])],
        "vector_write_guard": _guard_recording(events, refuse=refusal),
    }

    with pytest.raises(RuntimeError, match="no longer live"):
        await store_stage(row, _EventStore(events))

    assert events == ["enter"]


@pytest.mark.asyncio
async def test_store_stage_takes_no_guard_for_a_write_of_no_chunks():
    events: list[str] = []
    row = {"chunks": [], "vector_write_guard": _guard_recording(events)}

    await store_stage(row, _EventStore(events))

    assert "enter" not in events


@pytest.mark.asyncio
async def test_attempt_cleanup_removes_only_its_own_or_earlier_attempts():
    store = FakeVectorStore(count=2)
    filters: list[dict] = []

    async def record(found: dict) -> int:
        filters.append(found)
        return 2

    store.delete_by_filter = record
    common = {"partition": "p", "file_id": "f", "job_id": "job-1", "attempt": 3}

    assert await remove_attempt_vectors(store, **common) == 2
    assert await remove_earlier_attempt_vectors(store, **common, indexed_by_job=None) == 2

    owner = {"partition": "p", "file_id": "f", "_openrag_indexing_task_id": "job-1"}
    assert filters == [
        {**owner, "_openrag_indexing_attempt": 3},
        {**owner, "expr": "_openrag_indexing_attempt < 3"},
    ]
    with pytest.raises(ValueError):
        await remove_attempt_vectors(store, **{**common, "attempt": 0})


@pytest.mark.asyncio
async def test_a_retry_of_a_committed_job_keeps_the_committed_vectors():
    """R8, P10: an earlier attempt committed, so its chunks are the file's vectors."""
    store = FakeVectorStore(count=2)
    filters: list[dict] = []

    async def record(found: dict) -> int:
        filters.append(found)
        return 2

    store.delete_by_filter = record
    common = {"partition": "p", "file_id": "f", "job_id": "job-1", "attempt": 2}

    assert await remove_earlier_attempt_vectors(store, **common, indexed_by_job="job-1") == 0
    assert filters == []
    # Another job's commit (a replace) leaves this job's earlier chunks to remove.
    assert await remove_earlier_attempt_vectors(store, **common, indexed_by_job="job-0") == 2
    assert filters == [
        {
            "partition": "p",
            "file_id": "f",
            "_openrag_indexing_task_id": "job-1",
            "expr": "_openrag_indexing_attempt < 2",
        }
    ]


@pytest.mark.asyncio
async def test_store_stage_rejects_chunks_without_embeddings():
    chunks = [Chunk(id="c1", text="alpha")]
    store = FakeVectorStore(count=0)
    row = {"chunks": chunks}

    with pytest.raises(ValueError, match="without embeddings"):
        await store_stage(row, store)

    assert store.calls == []
    assert row["stage"] == "store_failed"


@pytest.mark.asyncio
async def test_stage_marks_error_and_scrubs_credentials_on_failure():
    row = {"chunks": [Chunk(id="c1", text="alpha")], "password": "secret"}

    with pytest.raises(RuntimeError, match="embed failed"):
        await embed_stage(row, FakeEmbedder([], error=RuntimeError("embed failed")))

    assert row["stage"] == "embed_failed"
    assert row["error"] == "embed failed"
    assert "password" not in row


@pytest.mark.asyncio
async def test_caption_stage_marks_error_and_scrubs_credentials_on_failure():
    processed = ProcessedDocument(
        document_id="doc-1",
        images=[ImageBlock(image_bytes=b"img", page_number=1)],
    )
    row = {"processed_document": processed, "api_key": "secret"}

    with pytest.raises(RuntimeError, match="caption failed"):
        await caption_stage(row, FakeVLM([], error=RuntimeError("caption failed")))

    assert row["stage"] == "caption_failed"
    assert row["error"] == "caption failed"
    assert "api_key" not in row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage_fn", "dependency", "expected_stage", "expected_error"),
    [
        (
            caption_stage,
            FakeVLM(["unused"]),
            "caption_failed",
            "caption_stage row must contain a ProcessedDocument under 'processed_document'",
        ),
        (
            chunk_stage,
            FakeChunker([]),
            "chunk_failed",
            "chunk_stage row must contain a ProcessedDocument under 'processed_document'",
        ),
        (
            contextualize_stage,
            FakeContextualizer([]),
            "contextualize_failed",
            "contextualize_stage row must contain a list[Chunk] under 'chunks'",
        ),
        (
            embed_stage,
            FakeEmbedder([]),
            "embed_failed",
            "embed_stage row must contain a list[Chunk] under 'chunks'",
        ),
        (
            store_stage,
            FakeVectorStore(count=0),
            "store_failed",
            "store_stage row must contain a list[Chunk] under 'chunks'",
        ),
    ],
)
async def test_stages_mark_error_and_scrub_credentials_on_invalid_input(
    stage_fn,
    dependency,
    expected_stage: str,
    expected_error: str,
):
    row = {"token": "secret"}

    with pytest.raises(ValueError, match=re.escape(expected_error)):
        await stage_fn(row, dependency)

    assert row["stage"] == expected_stage
    assert row["error"] == expected_error
    assert "token" not in row


class _ConcurrencyTrackingVLM(VLM):
    """Records the peak number of caption calls running at once."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.peak = 0

    async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(0.01)
        finally:
            self.in_flight -= 1
        return "caption"

    async def caption_images_batch(self, images: list[bytes], prompt: str | None = None) -> list[str]:
        return [await self.caption_image(image, prompt=prompt) for image in images]


def _document_with_images(count: int) -> ProcessedDocument:
    return ProcessedDocument(
        document_id="doc-many-images",
        text_blocks=[TextBlock(text="body", page_number=1)],
        images=[ImageBlock(image_bytes=b"img", page_number=1) for _ in range(count)],
    )


@pytest.mark.asyncio
async def test_caption_stage_bounds_per_document_fan_out():
    vlm = _ConcurrencyTrackingVLM()
    row = {"processed_document": _document_with_images(20)}

    await caption_stage(row, vlm, max_concurrency=3)

    assert vlm.peak <= 3
    assert len(row["processed_document"].images) == 20
    assert all(image.caption == "caption" for image in row["processed_document"].images)


@pytest.mark.asyncio
async def test_caption_stage_fan_out_is_unbounded_without_a_limit():
    # Guards the test above against passing for the wrong reason (e.g. the stage
    # having become serial), and preserves the previous default.
    vlm = _ConcurrencyTrackingVLM()
    row = {"processed_document": _document_with_images(20)}

    await caption_stage(row, vlm)

    assert vlm.peak > 3


@pytest.mark.asyncio
async def test_store_stage_provisions_the_partitions_field_then_writes_to_it():
    # Sized from the embedding actually produced.
    chunks = [Chunk(id="c1", text="alpha", embedding=[1.0, 0.0, 1.0])]
    store = FakeVectorStore(count=1)
    calls: list[str] = []
    ensure, upsert = store.ensure_vector_field, store.upsert

    async def recording_ensure(*args, **kwargs):
        calls.append("ensure")
        return await ensure(*args, **kwargs)

    async def recording_upsert(*args, **kwargs):
        calls.append("upsert")
        return await upsert(*args, **kwargs)

    store.ensure_vector_field, store.upsert = recording_ensure, recording_upsert  # type: ignore[method-assign]

    await store_stage({"chunks": chunks}, store, vector_field="vector_bge_m3")

    assert calls == ["ensure", "upsert"]
    assert store.vector_field_calls == [("vector_bge_m3", 3)]
    assert store.upsert_vector_fields == ["vector_bge_m3"]


async def test_resolve_language_ignores_digits_and_table_markup(monkeypatch):
    seen: dict = {}

    def fake_detect(text, *, min_confidence=0.0):
        seen["text"] = text
        return "fr"

    monkeypatch.setattr(runtime_module, "detect_language", fake_detect)
    await resolve_language(
        {"chunks": [Chunk(id="c1", text="| Montant | 58.3M |\n|---|---|\n| Dossiers acceptés | 22 |")]}
    )
    assert seen["text"] == "Montant . M Dossiers acceptés"


async def _detected_sample(monkeypatch, *chunks: Chunk | str) -> str:
    seen: dict = {}

    def fake_detect(sample, *, min_confidence=0.0):
        seen["text"] = sample
        return "fr"

    monkeypatch.setattr(runtime_module, "detect_language", fake_detect)
    await resolve_language(
        {
            "chunks": [
                chunk if isinstance(chunk, Chunk) else Chunk(id=f"c{i}", text=chunk) for i, chunk in enumerate(chunks)
            ]
        }
    )
    return seen["text"]


async def test_resolve_language_leaves_image_captions_and_placeholders_out(monkeypatch):
    text = (
        "La préfecture répartit les crédits.\n\n"
        "<image_description>\n\nA bar chart of the yearly budget.\n\n</image_description>\n\n"
        "<image_description>\n\n[Image Placeholder]\n\n</image_description>\n\n"
        "Les dossiers sont instruits en mars."
    )
    assert (
        await _detected_sample(monkeypatch, text)
        == "La préfecture répartit les crédits. Les dossiers sont instruits en mars."
    )


async def test_resolve_language_leaves_out_a_caption_cut_by_a_chunk_boundary(monkeypatch):
    first = "Les dossiers sont instruits.\n\n<image_description>\n\nA bar chart"
    second = "of the yearly budget.\n\n</image_description>\n\nIls sont payés en mai."
    assert await _detected_sample(monkeypatch, first, second) == "Les dossiers sont instruits. Ils sont payés en mai."


async def test_resolve_language_leaves_out_the_middle_of_a_caption_split_across_chunks(monkeypatch):
    pieces = [
        "<image_description>\n\nA bar chart of the yearly budget,",
        "broken down by department and by programme,",
        "with the totals in the last column.\n\n</image_description>",
    ]
    captions = [Chunk(id=f"c{i}", text=text, chunk_type=ChunkType.IMAGE_CAPTION) for i, text in enumerate(pieces)]
    assert (
        await _detected_sample(monkeypatch, *captions, "Les dossiers sont instruits.") == "Les dossiers sont instruits."
    )


async def test_resolve_language_keeps_the_text_after_a_caption_in_a_caption_chunk(monkeypatch):
    chunk = Chunk(
        id="c1",
        text="<image_description>\n\nA bar chart.\n\n</image_description>\n\nSource : les services de la préfecture.",
        chunk_type=ChunkType.IMAGE_CAPTION,
    )
    assert await _detected_sample(monkeypatch, chunk) == "Source : les services de la préfecture."


async def test_resolve_language_decodes_html_entities(monkeypatch):
    assert await _detected_sample(monkeypatch, "| Dupont &amp; fils &#124; Montant |") == "Dupont & fils Montant"


async def test_resolve_language_ignores_html_tags(monkeypatch):
    text = '<table class="data"><tr><td>Dossiers acceptés</td><td>vingt</td></tr></table><br/>'
    assert await _detected_sample(monkeypatch, text) == "Dossiers acceptés vingt"


async def test_resolve_language_ignores_page_markers_and_uncaptioned_image_references(monkeypatch):
    text = "Les dossiers [PAGE_3] sont instruits ![](docling_img_3) en mars ![logo](_page_0_Picture_1.jpeg)."
    assert await _detected_sample(monkeypatch, text) == "Les dossiers sont instruits en mars ."


async def test_resolve_language_ignores_the_chunk_header(monkeypatch):
    chunk = Chunk(
        id="c1",
        text="[Source: Annual_Report.pdf | Page: 1 | Section: Synthèse]\n\nLes dossiers sont instruits.",
        header="[Source: Annual_Report.pdf | Page: 1 | Section: Synthèse]",
        content="Les dossiers sont instruits.",
    )
    assert await _detected_sample(monkeypatch, chunk) == "Les dossiers sont instruits."


async def test_resolve_language_samples_the_text_after_the_opening_figures(monkeypatch):
    figures = [f"<image_description>\n\nFigure {i} of the report.\n\n</image_description>" for i in range(8)]
    assert (
        await _detected_sample(monkeypatch, *figures, "Les dossiers sont instruits.") == "Les dossiers sont instruits."
    )


async def test_resolve_language_samples_the_captions_when_the_text_is_only_images(monkeypatch):
    text = "<image_description>\n\nUn schéma du circuit de validation.\n\n</image_description>"
    assert await _detected_sample(monkeypatch, text) == "Un schéma du circuit de validation."


async def test_resolve_language_samples_the_captions_when_the_text_is_unclassified(monkeypatch):
    samples: list[str] = []

    def fake_detect(sample, *, min_confidence=0.0):
        samples.append(sample)
        return "fr" if "schéma" in sample else None

    monkeypatch.setattr(runtime_module, "detect_language", fake_detect)
    text = "<image_description>\n\nUn schéma du circuit.\n\n</image_description>\n\nAnnexe technique jointe."
    assert await resolve_language({"chunks": [Chunk(id="c1", text=text)]}) == "fr"
    assert samples == ["Annexe technique jointe.", "Un schéma du circuit. Annexe technique jointe."]


async def test_resolve_language_sample_is_capped(monkeypatch):
    assert len(await _detected_sample(monkeypatch, *["Les dossiers sont instruits en mars."] * 100)) == 1000


async def test_resolve_language_samples_chunks_spread_through_the_file(monkeypatch):
    # The opening alone (here a long English abstract) is not the file's language.
    chunks = ["Abstract " * 120] + [f"Chapitre {i} : les dossiers sont instruits. " * 10 for i in range(19)]
    sample = await _detected_sample(monkeypatch, *chunks)
    assert sample.count("Abstract") < 30
    assert "Chapitre" in sample


async def test_resolve_language_keeps_the_spread_when_a_spread_chunk_is_short(monkeypatch):
    # The short title leaves room in the budget; filling it with the whole
    # abstract that follows used to push every later spread slice out.
    body = ["Les dossiers sont instruits en mars. " * 10] * 13
    ending = ["Conclusion : les dossiers sont clos. " * 10] * 5
    sample = await _detected_sample(monkeypatch, "Rapport", "Abstract " * 120, *body, *ending)
    assert sample.count("Abstract") < 30
    assert "Conclusion" in sample


async def test_resolve_language_spreads_the_sample_over_the_chunks_that_have_text(monkeypatch):
    # Chunks that clean to nothing (captions, a table of figures) used to take
    # spread slots, and the abstract after the title filled what they left.
    caption = "<image_description>\n\nA bar chart of the yearly budget.\n\n</image_description>"
    figures = "| 2024 | 2025 |\n|---|---|\n| 12 | 34 |"
    body = "Les dossiers sont instruits en mars. " * 10
    ending = "Conclusion : les dossiers sont clos. " * 10
    chunks = ["Rapport", "Abstract " * 120, caption, body, caption, body, caption, body, ending, figures]
    sample = await _detected_sample(monkeypatch, *chunks)
    assert sample.count("Abstract") < 30
    assert "Conclusion" in sample


@pytest.mark.parametrize("count", [5, 7, 9, 12, 20])
async def test_resolve_language_samples_the_first_and_last_chunks(monkeypatch, count):
    body = ["Les dossiers sont instruits en mars. " * 10] * (count - 2)
    chunks = ["Ouverture du rapport.", *body, "Conclusion."]
    sample = await _detected_sample(monkeypatch, *chunks)
    assert sample.startswith("Ouverture")
    assert sample.endswith("Conclusion.")


@pytest.mark.parametrize("count", [1, 2, 3])
async def test_resolve_language_sample_uses_the_budget_on_a_file_of_few_chunks(monkeypatch, count):
    assert len(await _detected_sample(monkeypatch, *["Les dossiers sont instruits en mars. " * 50] * count)) == 1000


async def test_resolve_language_sample_reads_on_where_a_short_chunk_leaves_room(monkeypatch):
    long = "Les dossiers sont instruits en mars. " * 20 + "Conclusion du rapport. " * 10
    assert "Conclusion" in await _detected_sample(monkeypatch, "Rapport", long)


@pytest.fixture
def bundled_lang_detector(monkeypatch):
    from fast_langdetect import LangDetectConfig, LangDetector
    from services.inference import runtime

    # The bundled model, so the tests need no download.
    monkeypatch.setattr(runtime, "_lang_detector", LangDetector(LangDetectConfig(model="lite", max_input_length=1024)))


def _structured_chunks(*pages: str, filename: str = "Annual_Report.pdf") -> list[Chunk]:
    from core.chunking.structured_section import StructuredSectionChunker

    document = ProcessedDocument(
        document_id="d1",
        text_blocks=[TextBlock(text=text, page_number=page) for page, text in enumerate(pages, start=1)],
        metadata={"filename": filename},
    )
    return StructuredSectionChunker(chunk_size=256, length_function=lambda text: len(text.split())).chunk(document)


async def test_resolve_language_detects_a_short_document_despite_the_chunk_header(bundled_lang_detector):
    chunks = _structured_chunks("Réduire les délais d'instruction.", filename="Meeting_Notes_Final.docx")
    assert chunks[0].text.startswith("[Source: Meeting_Notes_Final.docx")
    assert await resolve_language({"chunks": chunks}) == "fr"


async def test_resolve_language_detects_french_after_opening_figures(bundled_lang_detector):
    caption = wrap_caption(
        "The chart shows the yearly budget allocated to each department, broken down by programme. " * 12
    )
    chunks = _structured_chunks(
        *[caption] * 5,
        "La préfecture de région répartit les crédits entre les départements selon les besoins exprimés.",
    )
    assert [chunk.chunk_type.value for chunk in chunks[:5]] == ["image_caption"] * 5
    assert await resolve_language({"chunks": chunks}) == "fr"


@pytest.mark.parametrize("opening", [[], ["Rapport d'activité 2025"]], ids=["abstract-first", "title-first"])
async def test_resolve_language_detects_french_after_an_english_abstract(bundled_lang_detector, opening):
    abstract = (
        "This report reviews how regional budgets were allocated in 2025 and what the audit found. "
        "It summarises the main findings and the recommendations made to each department. "
    ) * 6
    body = "La préfecture de région répartit les crédits entre les départements selon les besoins exprimés. " * 6
    texts = [*opening, abstract] + [body] * 9
    chunks = [Chunk(id=f"c{i}", text=text) for i, text in enumerate(texts)]
    assert await resolve_language({"chunks": chunks}) == "fr"


@pytest.mark.parametrize("label", ["1 / {}", "— {} —", "Figure {}", "Fig. {}"])
async def test_resolve_language_samples_the_captions_when_the_text_is_only_labels(bundled_lang_detector, label):
    caption = wrap_caption(
        "Le graphique montre l'évolution des ventes annuelles dans les différentes régions, "
        "avec une forte hausse en Bretagne."
    )
    chunks = [Chunk(id=f"c{page}", text=f"{caption}\n\n{label.format(page)}") for page in range(1, 7)]
    assert await resolve_language({"chunks": chunks}) == "fr"


@pytest.mark.parametrize(
    ("text", "language"),
    [("政府将在三月审查所有申请文件。", "zh"), ("申請書類はすべて三月に審査されます。", "ja")],
)
async def test_resolve_language_counts_the_words_of_scripts_written_without_spaces(
    bundled_lang_detector, text, language
):
    caption = wrap_caption(
        "A bar chart showing the yearly budget allocated to each department, broken down by programme, "
        "with the totals in the last column."
    )
    assert await resolve_language({"chunks": [Chunk(id="c1", text=f"{caption}\n\n{text}")]}) == language


_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


class _StrictBytesVLM(FakeVLM):
    """Rejects empty bytes like the real VLM endpoint does (#1294)."""

    async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
        if not image_bytes:
            raise RuntimeError("VLM error (400): Failed to load image: cannot identify image file")
        return await super().caption_image(image_bytes, prompt=prompt)


@pytest.mark.asyncio
async def test_caption_stage_skips_remote_markdown_image_without_bytes():
    remote_ref = "![logo](https://example.com/logo.png)"
    encoded = base64.b64encode(_TINY_PNG).decode()
    source = f"Intro ![chart](data:image/png;base64,{encoded}) middle {remote_ref} end"
    processed = await MarkdownParser().parse(
        Document(filename="readme.md", content_type=DocumentType.MARKDOWN, text=source)
    )
    row = {"processed_document": processed}
    vlm = _StrictBytesVLM(["a chart"])

    await caption_stage(row, vlm)

    assert [image_bytes for image_bytes, _ in vlm.calls] == [_TINY_PNG]
    assert row["stage"] == "captioned"
    text = row["processed_document"].text_blocks[0].text
    assert wrap_caption("a chart") in text
    assert remote_ref in text
    remote = next(image for image in row["processed_document"].images if image.source_url)
    assert remote.caption is None


@pytest.mark.asyncio
async def test_caption_stage_captions_remote_image_when_bytes_are_available():
    image = ImageBlock(
        source_url="https://example.com/chart.png",
        image_bytes=b"already-downloaded-image",
    )
    processed = ProcessedDocument(
        document_id="doc-1",
        images=[image],
    )
    row = {"processed_document": processed}
    vlm = FakeVLM(["caption:ok"])

    await caption_stage(row, vlm)

    assert vlm.calls == [(b"already-downloaded-image", None)]

    captioned = row["processed_document"].images[0]
    assert captioned.caption == "caption:ok"

    text = "\n".join(block.text for block in row["processed_document"].text_blocks)
    assert wrap_caption("caption:ok") in text


@pytest.mark.asyncio
async def test_caption_stage_counts_byte_backed_remote_image_as_captionable():
    processed = ProcessedDocument(
        document_id="doc-1",
        images=[
            ImageBlock(image_bytes=b"local-image"),
            ImageBlock(
                source_url="https://example.com/chart.png",
                image_bytes=b"downloaded-image",
            ),
        ],
    )
    row = {"processed_document": processed}

    with pytest.raises(RuntimeError, match="caption failed"):
        await caption_stage(
            row,
            FakeVLM([], error=RuntimeError("caption failed")),
        )

    assert row["stage"] == "caption_failed"
    assert "degraded_stages" not in row
    assert row["processed_document"] is processed


@pytest.mark.asyncio
async def test_caption_stage_warns_when_non_remote_image_has_no_bytes():
    processed = ProcessedDocument(
        document_id="doc-1",
        metadata={"filename": "important-report.pdf"},
        images=[ImageBlock()],
    )
    row = {"processed_document": processed}
    vlm = FakeVLM([])

    with mock.patch.object(caption_module, "logger") as mock_logger:
        await caption_stage(row, vlm)

    mock_logger.warning.assert_called_once()

    warning_message = mock_logger.warning.call_args.args[0]
    assert "without a ref" in warning_message
    assert "important-report.pdf" in warning_message
    assert "bytes" in warning_message.lower()

    assert vlm.calls == []
    assert row["stage"] == "captioned"


@pytest.mark.asyncio
async def test_caption_stage_raises_when_every_image_sent_fails_next_to_a_remote_image():
    class FailingVLM(FakeVLM):
        async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
            raise RuntimeError("VLM down")

    encoded = base64.b64encode(_TINY_PNG).decode()
    source = f"![chart](data:image/png;base64,{encoded}) ![logo](https://example.com/logo.png)"
    processed = await MarkdownParser().parse(
        Document(filename="readme.md", content_type=DocumentType.MARKDOWN, text=source)
    )
    row = {"processed_document": processed}

    with pytest.raises(RuntimeError, match="VLM down"):
        await caption_stage(row, FailingVLM([]))

    assert row["stage"] == "caption_failed"
    assert "degraded_stages" not in row


@pytest.mark.asyncio
async def test_caption_stage_counts_only_images_sent_when_one_fails_next_to_a_remote_image():
    class OneFailingVLM(FakeVLM):
        async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
            if image_bytes == b"bad":
                raise RuntimeError("VLM 400")
            return "a chart"

    remote = ImageBlock(source_url="https://example.com/logo.png")
    processed = ProcessedDocument(
        document_id="doc",
        images=[ImageBlock(image_bytes=b"good"), ImageBlock(image_bytes=b"bad"), remote],
    )
    row = {"processed_document": processed}

    await caption_stage(row, OneFailingVLM([]))

    assert row["degraded_stages"]["caption"].startswith("1/2 image(s) failed captioning")


@pytest.mark.asyncio
async def test_caption_stage_succeeds_on_a_document_with_only_remote_images():
    source = "See ![logo](https://example.com/logo.png)"
    processed = await MarkdownParser().parse(
        Document(filename="readme.md", content_type=DocumentType.MARKDOWN, text=source)
    )
    row = {"processed_document": processed}
    vlm = FakeVLM([])

    await caption_stage(row, vlm)

    assert vlm.calls == []
    assert row["stage"] == "captioned"
    assert "degraded_stages" not in row


def test_drop_uncaptioned_image_refs_keeps_only_text_that_still_means_something():
    """An uncaptioned image's ref points at bytes nothing reads any more: it
    goes, leaving its alt text if any. A captioned image's ref is already gone,
    and a remote image keeps its link, which still resolves."""
    from services.workers.stages.caption import drop_uncaptioned_image_refs

    processed = ProcessedDocument(
        document_id="d",
        text_blocks=[
            TextBlock(text="a ![](docling_img_0) b ![chart](data-0) c", page_number=1),
            TextBlock(text="d ![](https://example.com/x.png) e <image_description>cap</image_description>"),
        ],
        images=[
            ImageBlock(metadata={"markdown_ref": "![](docling_img_0)"}),
            ImageBlock(metadata={"markdown_ref": "![chart](data-0)", "alt": "chart"}),
            ImageBlock(
                source_url="https://example.com/x.png", metadata={"markdown_ref": "![](https://example.com/x.png)"}
            ),
            ImageBlock(caption="cap", metadata={"markdown_ref": "![](docling_img_9)"}),
        ],
    )

    out = drop_uncaptioned_image_refs(processed)

    assert [block.text for block in out.text_blocks] == [
        "a  b chart c",
        "d ![](https://example.com/x.png) e <image_description>cap</image_description>",
    ]
    assert out.text_blocks[0].page_number == 1


@pytest.mark.asyncio
async def test_with_no_collection_yet_the_queue_cleanups_remove_nothing():
    """A deployment that never stored a chunk has no collection; a delete against it would raise."""
    from services.workers.stages.store import remove_job_vectors

    store = FakeVectorStore(count=2)

    async def no_collection(_name: str) -> bool:
        return False

    async def refuse(_filters: dict) -> int:
        raise AssertionError("no delete against a missing collection")

    store.collection_exists = no_collection
    store.delete_by_filter = refuse
    common = {"partition": "p", "file_id": "f", "job_id": "job-1"}

    assert await remove_attempt_vectors(store, **common, attempt=3) == 0
    assert await remove_earlier_attempt_vectors(store, **common, attempt=3, indexed_by_job=None) == 0
    assert await remove_job_vectors(store, **common) == 0
