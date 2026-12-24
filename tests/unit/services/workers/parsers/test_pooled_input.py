"""A parser pool reads the upload by its key, on the node it runs on.

Marker, Docling and Whisper run as Ray actors that may not share a disk with
the indexer worker or the API that hands them a file. They get the upload's
key with its path (``Document.pooled_file``), and each actor that reads the
file takes its own local copy from the store (``pooled_input.local_path``).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from core.models.document import Document, DocumentType, PooledFile
from core.utils import object_keys
from services.workers.parsers import pooled_input
from services.workers.parsers.pooled_input import local_path, pool_actor_name


@pytest.fixture
def store(memory_object_store, monkeypatch):
    monkeypatch.setattr(pooled_input, "_upload_store", lambda: memory_object_store)
    return memory_object_store


def _key(suffix=".pdf") -> str:
    return object_keys.original_key("p", "f", object_keys.new_upload_id(), suffix)


# --- the pool names ---------------------------------------------------------------------


def test_the_pool_names_carry_the_protocol_version():
    # A pool of a release that only reads paths keeps its old name, so this
    # release never hands it a key.
    assert pool_actor_name("MarkerPool") == "MarkerPool-v2"


# --- what the actor reads ---------------------------------------------------------------


async def test_a_file_with_a_key_is_read_from_the_store(store):
    key = _key()
    await store.put_bytes(key, b"%PDF from the store")
    # The path names the copy on the dispatcher's node, which this one can't see.
    file = PooledFile("/node-a/tmp/copy.pdf", key)

    async with local_path(file) as path:
        assert path != file.path
        assert Path(path).read_bytes() == b"%PDF from the store"
        assert path.endswith(".pdf")

    # The copy is this actor's, gone once read.
    assert not Path(path).exists()


@pytest.mark.parametrize("file", ["/data/a.pdf", Path("/data/a.pdf"), PooledFile("/data/a.pdf")])
async def test_a_file_without_a_key_is_read_where_it_is(store, file):
    async with local_path(file) as path:
        assert path == "/data/a.pdf"


async def test_a_key_the_store_lacks_fails_the_read(store):
    from core.utils.exceptions import ObjectNotFoundError

    with pytest.raises(ObjectNotFoundError):
        async with local_path(PooledFile("/node-a/a.pdf", _key())):
            pass


# --- what the dispatcher hands over -------------------------------------------------------


def _upload(tmp_path, key="originals/x.pdf") -> Document:
    copy = tmp_path / "copy.pdf"
    copy.write_bytes(b"%PDF")
    return Document(
        filename="report.pdf",
        content_type=DocumentType.PDF,
        raw_bytes=b"%PDF",
        source_path=str(copy),
        object_key=key,
    )


async def test_the_upload_s_local_copy_is_handed_over_with_its_key(tmp_path):
    document = _upload(tmp_path)

    async with document.as_temporary_file() as path:
        file = document.pooled_file(path)

    assert file == PooledFile(document.source_path, "originals/x.pdf")
    assert os.fspath(file) == document.source_path
    assert str(file) == "originals/x.pdf"


async def test_the_upload_written_under_another_suffix_keeps_its_key_with_that_suffix(tmp_path, store):
    # A file stored before its name's type decided its suffix: parsed as .pdf.
    blob = tmp_path / "renamed.blob"
    blob.write_bytes(b"%PDF stored as a blob")
    key = "legacy/renamed.blob"
    await store.put_bytes(key, blob.read_bytes())
    document = Document(
        filename="report.pdf",
        content_type=DocumentType.PDF,
        raw_bytes=blob.read_bytes(),
        source_path=str(blob),
        object_key=key,
    )

    async with document.as_temporary_file() as path:
        file = document.pooled_file(path)
        assert file == PooledFile(str(path), key, ".pdf") and str(path) != document.source_path
        # The pool's own copy, on another node, takes the suffix the parser needs.
        async with local_path(file) as copy:
            assert copy.endswith(".pdf") and copy != str(path)
            assert Path(copy).read_bytes() == b"%PDF stored as a blob"

    # Once that file is gone, its path names nothing of the upload.
    assert document.pooled_file(path).key is None


async def test_a_file_converted_from_the_upload_has_no_key(tmp_path):
    document = _upload(tmp_path)
    converted = tmp_path / "copy.wav"
    converted.write_bytes(b"RIFF")

    async with document.as_temporary_file(suffix=".docx") as path:
        assert document.pooled_file(path).key is not None
        assert document.pooled_file(converted) == PooledFile(str(converted))


def test_a_document_with_no_object_has_no_key(tmp_path):
    document = _upload(tmp_path, key=None)

    assert document.pooled_file(document.source_path) == PooledFile(document.source_path)


@pytest.mark.parametrize(
    ("module_name", "loader_name", "content_type", "suffix"),
    [
        ("services.workers.parsers.marker_workers", "MarkerLoader", DocumentType.PDF, ".pdf"),
        ("services.workers.parsers.docling_workers", "DoclingLoader", DocumentType.PDF, ".pdf"),
        ("services.workers.parsers.whisper_workers", "LocalWhisperLoader", DocumentType.AUDIO, ".mp3"),
    ],
)
async def test_each_pooled_loader_hands_its_pool_the_key(
    monkeypatch, tmp_path, module_name, loader_name, content_type, suffix
):
    import importlib
    from types import SimpleNamespace

    module = importlib.import_module(module_name)
    copy = tmp_path / f"copy{suffix}"
    copy.write_bytes(b"bytes")
    document = Document(
        filename=f"a{suffix}",
        content_type=content_type,
        raw_bytes=b"bytes",
        source_path=str(copy),
        object_key=f"originals/a{suffix}",
    )
    handed: list = []

    class _Stop(Exception):
        pass

    class _Conversion:
        """What the PDF loaders hand the file to: the Ray pool in production."""

        async def convert(self, file, **_kwargs):
            handed.append(file)
            raise _Stop

    def transcribe(file):
        handed.append(file)
        raise _Stop

    if loader_name == "LocalWhisperLoader":
        loader = getattr(module, loader_name)()
        monkeypatch.setattr(loader, "_pool", lambda: SimpleNamespace(transcribe=SimpleNamespace(remote=transcribe)))
    elif loader_name == "DoclingLoader":
        loader = getattr(module, loader_name)(_Conversion(), memory_limit_mb=0)
    else:
        loader = getattr(module, loader_name)(_Conversion())

    with pytest.raises(_Stop):
        await loader.parse(document)

    assert handed == [PooledFile(str(copy), f"originals/a{suffix}")]


# --- each actor reads its own copy --------------------------------------------------------


class _ReadingExecutor:
    """Runs the parse in this thread and records the bytes at the path it is given."""

    def __init__(self) -> None:
        self.read: list[bytes] = []

    def submit(self, fn, path, config, max_page_megapixels):
        import concurrent.futures
        from types import SimpleNamespace

        self.read.append(Path(path).read_bytes())
        future = concurrent.futures.Future()
        future.set_result(SimpleNamespace(markdown="text", images={}))
        return future


async def test_a_marker_worker_parses_its_own_copy_of_the_upload(store):
    import threading
    from types import SimpleNamespace

    from services.workers.parsers import marker_workers

    key = _key()
    await store.put_bytes(key, b"%PDF marker")
    worker_class = marker_workers.MarkerWorker.__ray_metadata__.modified_class
    worker = worker_class.__new__(worker_class)
    worker.executors = [_ReadingExecutor()]
    worker._executor_locks = [threading.Lock()]
    worker.converter_config = {}
    worker.config = SimpleNamespace(loader=SimpleNamespace(marker_child_timeout=5, marker_max_page_megapixels=0))

    assert (await worker.process_pdf(PooledFile("/node-a/copy.pdf", key), slot=0)).markdown == "text"
    assert worker.executors[0].read == [b"%PDF marker"]


async def test_the_marker_pool_counts_pages_on_its_own_copy_and_hands_on_the_key(store):
    from types import SimpleNamespace

    from services.workers.parsers import marker_workers

    key = _key()
    await store.put_bytes(key, b"%PDF pool")
    pool_class = marker_workers.MarkerPool.__ray_metadata__.modified_class
    pool = pool_class.__new__(pool_class)
    pool.config = SimpleNamespace(loader=SimpleNamespace(marker_chunk_size=0, marker_max_image_mb_per_document=0))
    counted, chunks = [], []
    pool._get_page_count = lambda path: counted.append(Path(path).read_bytes()) or 3

    async def process_chunk(file, page_range, label, **_kwargs):
        chunks.append(file)
        return "text", {}

    pool._process_chunk = process_chunk
    file = PooledFile("/node-a/copy.pdf", key)

    await pool.process_pdf(file)

    assert counted == [b"%PDF pool"] and chunks == [file]


async def test_a_docling_worker_converts_its_own_copy_of_the_upload(store):
    from types import SimpleNamespace

    from services.workers.parsers import docling_workers

    key = _key()
    await store.put_bytes(key, b"%PDF docling")
    worker_class = docling_workers.DoclingWorker.__ray_metadata__.modified_class
    worker = worker_class.__new__(worker_class)
    worker.document_timeout = None
    worker.converter = SimpleNamespace(
        initialize_pipeline=lambda input_format: None, convert=lambda path, page_range: Path(path).read_bytes()
    )

    assert await worker.convert(PooledFile("/node-a/copy.pdf", key)) == b"%PDF docling"


async def test_the_docling_pool_checks_its_own_copy_and_hands_on_the_key(store, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from services.workers.parsers import docling_workers

    key = _key()
    await store.put_bytes(key, b"%PDF docling pool")
    checked, converted = [], []
    monkeypatch.setattr(docling_workers, "pdfium_page_count", lambda path: checked.append(Path(path).read_bytes()))
    pool_class = docling_workers.DoclingPool.__ray_metadata__.modified_class
    pool = pool_class.__new__(pool_class)
    pool.logger = SimpleNamespace(warning=lambda *a, **k: None)
    pool.config = SimpleNamespace(
        loader=SimpleNamespace(docling_timeout=5, docling_max_task_retry=1, docling_retry_base_delay=0.01)
    )

    async def convert(file, page_range=None):
        converted.append(file)
        return "conversion"

    pool._queue = asyncio.Queue()
    pool._queue.put_nowait(SimpleNamespace(convert=SimpleNamespace(remote=convert)))
    file = PooledFile("/node-a/copy.pdf", key)

    assert await pool.process_pdf(file) == "conversion"
    assert checked == [b"%PDF docling pool"] and converted == [file]


async def test_a_whisper_actor_transcribes_and_detects_on_its_own_copy(store, monkeypatch):
    from types import SimpleNamespace

    from services.workers.parsers import whisper_workers

    key = _key(".mp3")
    await store.put_bytes(key, b"ID3 audio")
    actor_class = whisper_workers.WhisperActor.__ray_metadata__.modified_class
    actor = actor_class.__new__(actor_class)
    actor.logger = SimpleNamespace(info=lambda *a, **k: None, exception=lambda *a, **k: None)
    heard: list[bytes] = []

    def transcribe(path, **kwargs):
        heard.append(Path(path).read_bytes())
        return [SimpleNamespace(text="hello")], None

    actor.model = SimpleNamespace(transcribe=transcribe)

    async def detect(self, path, fallback_language, sample_ms):
        heard.append(path.read_bytes())
        return "fr"

    monkeypatch.setattr(actor_class, "_detect_local_language", detect)
    file = PooledFile("/node-a/copy.mp3", key)

    assert await actor.transcribe(file) == "hello"
    assert await actor.detect_language(file) == "fr"
    assert heard == [b"ID3 audio", b"ID3 audio"]
    # A copy that can't be read is an error, not the fallback language: the
    # transcription, which reads its own, then detects the language itself.
    from core.utils.exceptions import ObjectNotFoundError

    with pytest.raises(ObjectNotFoundError):
        await actor.detect_language(PooledFile("/node-a/gone.mp3", _key(".mp3")), "en")


# --- overlapping reads share one copy -------------------------------------------------------


class _GatedStore:
    """Counts the copies it gives, each held at ``gate`` until the test opens it."""

    def __init__(self, inner):
        import asyncio

        self.inner = inner
        self.copies = 0
        self.gate = asyncio.Event()
        self.gate.set()

    def local_copy(self, key, suffix=None):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def copy():
            self.copies += 1
            await self.gate.wait()
            async with self.inner.local_copy(key, suffix) as path:
                yield path

        return copy()


@pytest.fixture
def gated(memory_object_store, monkeypatch):
    store = _GatedStore(memory_object_store)
    monkeypatch.setattr(pooled_input, "_upload_store", lambda: store)
    return store


async def test_overlapping_reads_of_an_object_share_one_copy(gated):
    import asyncio

    key = _key()
    await gated.inner.put_bytes(key, b"%PDF shared")
    gated.gate.clear()
    file = PooledFile("/node-a/copy.pdf", key)
    first_done = asyncio.Event()
    seen: list[str] = []

    async def read(wait_for=None):
        async with local_path(file) as path:
            seen.append(path)
            if wait_for is not None:
                await wait_for.wait()
            assert Path(path).read_bytes() == b"%PDF shared"
        return path

    first = asyncio.create_task(read())
    second = asyncio.create_task(read(wait_for=first_done))
    await asyncio.sleep(0)
    gated.gate.set()
    path = await first
    # The first read is done; the second still holds the copy.
    assert Path(path).exists()
    first_done.set()
    await second

    assert gated.copies == 1 and seen == [path, path]
    assert not Path(path).exists() and pooled_input._copies == {}
    async with local_path(file):
        pass
    assert gated.copies == 2


async def test_a_failed_copy_fails_every_read_waiting_for_it(gated):
    import asyncio

    from core.utils.exceptions import ObjectNotFoundError

    gated.gate.clear()
    file = PooledFile("/node-a/gone.pdf", _key())

    async def read():
        async with local_path(file):
            pass

    reads = [asyncio.create_task(read()) for _ in range(2)]
    await asyncio.sleep(0)
    gated.gate.set()
    outcomes = await asyncio.gather(*reads, return_exceptions=True)

    assert all(isinstance(outcome, ObjectNotFoundError) for outcome in outcomes)
    assert gated.copies == 1 and pooled_input._copies == {}


async def test_a_read_waiting_on_a_cancelled_copy_takes_its_own(gated):
    import asyncio

    key = _key()
    await gated.inner.put_bytes(key, b"%PDF again")
    gated.gate.clear()
    file = PooledFile("/node-a/copy.pdf", key)

    async def read():
        async with local_path(file) as path:
            return Path(path).read_bytes()

    first = asyncio.create_task(read())
    await asyncio.sleep(0)
    second = asyncio.create_task(read())
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    gated.gate.set()

    assert await second == b"%PDF again"
    with pytest.raises(asyncio.CancelledError):
        await first
    assert gated.copies == 2 and pooled_input._copies == {}


async def test_a_cancelled_waiting_read_leaves_the_copy_to_the_others(gated):
    import asyncio

    key = _key()
    await gated.inner.put_bytes(key, b"%PDF kept")
    gated.gate.clear()
    file = PooledFile("/node-a/copy.pdf", key)

    async def read():
        async with local_path(file) as path:
            await asyncio.sleep(0)
            return Path(path).read_bytes()

    first = asyncio.create_task(read())
    await asyncio.sleep(0)
    waiting = asyncio.create_task(read())
    await asyncio.sleep(0)
    waiting.cancel()
    gated.gate.set()

    assert await first == b"%PDF kept"
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert gated.copies == 1 and pooled_input._copies == {}


async def test_reads_waiting_on_a_cancelled_copy_take_it_again(gated):
    import asyncio

    key = _key()
    await gated.inner.put_bytes(key, b"%PDF twice")
    gated.gate.clear()
    file = PooledFile("/node-a/copy.pdf", key)

    async def read():
        async with local_path(file) as path:
            return Path(path).read_bytes()

    first = asyncio.create_task(read())
    await asyncio.sleep(0)
    waiting = [asyncio.create_task(read()) for _ in range(2)]
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    gated.gate.set()

    # Each takes the copy again, or shares the other's: neither spins on the cancelled one.
    assert await asyncio.wait_for(asyncio.gather(*waiting), 5) == [b"%PDF twice", b"%PDF twice"]
    assert pooled_input._copies == {}
