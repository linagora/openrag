import asyncio
import io
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from api.dependencies import files as files_dep
from core.utils import object_keys
from core.utils.exceptions import ValidationError
from core.utils.filename import extract_temporal_fields, sanitize_filename
from fastapi import UploadFile
from services.storage.fs_object_store import FsObjectStore


def test_max_upload_size_reads_env_at_call_time(monkeypatch):
    # The cap must be resolved per call: api.main imports this module before
    # load_dotenv() runs, so reading at import would ignore MAX_UPLOAD_SIZE_MB.
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "5")
    assert files_dep._max_upload_size_bytes() == 5 * 1024 * 1024
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "0")
    assert files_dep._max_upload_size_bytes() == 0


@pytest.mark.parametrize(
    "input_name,expected",
    [
        # Basic cases
        ("simple_file.txt", "simple_file.txt"),
        ("file-name.pdf", "file_name.pdf"),
        # Spaces and commas
        ("my file.txt", "my_file.txt"),
        ("file,name.txt", "file_name.txt"),
        ("multiple   spaces.txt", "multiple_spaces.txt"),
        # Special characters
        ("file@name#2024.txt", "file_name_2024.txt"),
        ("doc$with%special&chars.pdf", "doc_with_special_chars.pdf"),
        # Multiple underscores
        ("file___name.txt", "file_name.txt"),
        ("file__name__here.txt", "file_name_here.txt"),
        # Edge cases
        ("", ""),
        ("file(1).txt", "file_1.txt"),
        ("file.with.dot.txt", "file_with_dot.txt"),
    ],
)
def test_sanitize_filename(input_name, expected):
    assert sanitize_filename(input_name) == expected


# --- extract_temporal_fields ---


def test_extract_temporal_fields_field_not_in_metadata():
    assert extract_temporal_fields({}, ["created_at"]) == {}


def test_extract_temporal_fields_naive_datetime_defaults_to_utc():
    metadata = {"created_at": "2024-06-15T12:30:00"}
    result = extract_temporal_fields(metadata, ["created_at"])
    assert result == {"created_at": "2024-06-15T12:30:00+00:00"}


def test_extract_temporal_fields_with_timezone():
    metadata = {"created_at": "2024-06-15T12:30:00+02:00"}
    result = extract_temporal_fields(metadata, ["created_at"])
    assert result == {"created_at": "2024-06-15T12:30:00+02:00"}


@pytest.mark.parametrize("value", ["", "   "])
def test_extract_temporal_fields_empty_string_becomes_none(value):
    result = extract_temporal_fields({"created_at": value}, ["created_at"])
    assert result == {"created_at": None}


def test_extract_temporal_fields_invalid_datetime_raises_400():
    with pytest.raises(ValidationError) as exc_info:
        extract_temporal_fields({"created_at": "not-a-date"}, ["created_at"])
    assert exc_info.value.status_code == 400
    assert "not-a-date" in str(exc_info.value)
    assert "created_at" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Upload content-signature check
# ---------------------------------------------------------------------------


class _LoaderFormats:
    def model_dump(self):
        return {"pdf": "x", "png": "x", "txt": "x", "docx": "x"}


class _Mimetypes:
    def to_dict(self):
        return {"application/pdf": ".pdf", "text/plain": ".txt"}


class _StubConfig:
    class loader:  # noqa: N801 - mirrors the config object's attribute shape
        file_loaders = _LoaderFormats()
        mimetypes = _Mimetypes()


_PDF_BYTES = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n" + b"payload" * 4000
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.mark.asyncio
async def test_validate_file_format_rejects_content_that_contradicts_the_extension():
    upload = UploadFile(file=io.BytesIO(_PNG_BYTES), filename="renamed.pdf")

    with pytest.raises(ValidationError) as exc_info:
        await files_dep.validate_file_format(file=upload, metadata={}, config=_StubConfig)

    assert exc_info.value.status_code == 415


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "mimetype"),
    [
        # The mimetype types an extensionless upload, so the PDF check applies.
        ("report", "application/pdf"),
        # A generic mimetype does not take over a recognised extension, so it
        # cannot switch the check off: text/plain has no signature to verify.
        ("renamed.pdf", "text/plain"),
    ],
)
async def test_validate_file_format_checks_the_content_against_the_resolved_type(filename, mimetype):
    upload = UploadFile(file=io.BytesIO(_PNG_BYTES), filename=filename)

    with pytest.raises(ValidationError) as exc_info:
        await files_dep.validate_file_format(file=upload, metadata={"mimetype": mimetype}, config=_StubConfig)

    assert exc_info.value.status_code == 415


@pytest.mark.asyncio
async def test_validate_file_format_accepts_matching_content():
    upload = UploadFile(file=io.BytesIO(_PDF_BYTES), filename="real.pdf")

    assert await files_dep.validate_file_format(file=upload, metadata={}, config=_StubConfig) is upload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "metadata"),
    [("report.XLS", {}), ("report", {"mimetype": "application/vnd.ms-excel"})],
)
async def test_validate_file_format_accepts_legacy_excel_by_extension_or_mimetype(filename, metadata):
    from core.config.indexation import LoaderConfig

    fixture = Path(__file__).resolve().parents[3] / "resources" / "legacy_workbook.xls"
    body = fixture.read_bytes()
    upload = UploadFile(file=io.BytesIO(body), filename=filename)
    config = type("Config", (), {"loader": LoaderConfig()})
    assert await files_dep.validate_file_format(file=upload, metadata=metadata, config=config) is upload
    assert await upload.read() == body


@pytest.mark.asyncio
async def test_reading_the_head_leaves_the_stream_intact_for_the_save(tmp_path: Path):
    """The check reads the head and rewinds. If it did not, the file written to
    disk afterwards would be silently truncated by however much was sniffed."""
    upload = UploadFile(file=io.BytesIO(_PDF_BYTES), filename="real.pdf")

    await files_dep.validate_file_format(file=upload, metadata={}, config=_StubConfig)
    store = FsObjectStore(tmp_path / "data")
    saved = await files_dep.store_upload(upload, store, partition="p", file_id="f", keep_original=True, chunk_size=1024)

    assert Path(saved.source).read_bytes() == _PDF_BYTES
    assert saved.size_bytes == len(_PDF_BYTES)


@pytest.mark.asyncio
async def test_validate_file_format_accepts_a_real_docx(tmp_path: Path):
    """An OOXML upload is settled by the archive directory at the end of the
    file, so the dependency must read past the head — and the streamed save
    that follows must still get every byte."""
    docx = pytest.importorskip("docx", reason="python-docx is only available transitively")
    buf = io.BytesIO()
    document = docx.Document()
    document.add_paragraph("hello")
    document.save(buf)
    body = buf.getvalue()

    upload = UploadFile(file=io.BytesIO(body), filename="real.docx")
    await files_dep.validate_file_format(file=upload, metadata={}, config=_StubConfig)
    store = FsObjectStore(tmp_path / "data")
    saved = await files_dep.store_upload(upload, store, partition="p", file_id="f", keep_original=True, chunk_size=1024)

    assert Path(saved.source).read_bytes() == body


@pytest.mark.asyncio
async def test_validate_file_format_rejects_a_zip_renamed_docx():
    """The archive the signature matcher reports as a docx: first entry named
    ``word/``, no package inside."""
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("word/not-a-document.txt", "nope")
    upload = UploadFile(file=io.BytesIO(buf.getvalue()), filename="renamed.docx")

    with pytest.raises(ValidationError) as exc_info:
        await files_dep.validate_file_format(file=upload, metadata={}, config=_StubConfig)

    assert exc_info.value.status_code == 415


# --- store_upload: the upload routes write through the object store ------------------------

HELLO_SHA256 = "b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9"


def _stored_files(root: Path) -> list[str]:
    """Objects under a filesystem store's root, its hidden metadata files left out."""
    return sorted(
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts)
    )


@pytest.mark.asyncio
async def test_store_upload_keeps_the_original_under_its_partition_and_file(tmp_path: Path):
    store = FsObjectStore(tmp_path / "data")
    upload = UploadFile(file=io.BytesIO(b"hello world"), filename="report.pdf")

    stored = await files_dep.store_upload(
        upload, store, partition="docs", file_id="f1", keep_original=True, chunk_size=4
    )

    parsed = object_keys.parse_key(stored.key)
    assert (parsed.prefix, parsed.partition, parsed.file_id, parsed.suffix) == ("originals", "docs", "f1", ".pdf")
    assert (stored.sha256, stored.size_bytes) == (HELLO_SHA256, 11)
    # The source the catalog records is the file itself, under data_dir.
    assert stored.source == str((tmp_path / "data").resolve() / stored.key)
    assert Path(stored.source).read_bytes() == b"hello world"
    assert store.key_for_source(stored.source) == stored.key


@pytest.mark.asyncio
async def test_store_upload_without_saved_uploads_writes_under_uploads(tmp_path: Path):
    store = FsObjectStore(tmp_path / "data")
    upload = UploadFile(file=io.BytesIO(b"hello world"), filename="memo.docx")

    stored = await files_dep.store_upload(upload, store, partition="docs", file_id="f1", keep_original=False)

    parsed = object_keys.parse_key(stored.key)
    assert (parsed.prefix, parsed.suffix) == ("uploads", ".docx")
    assert _stored_files(tmp_path / "data") == [stored.key]


@pytest.mark.asyncio
async def test_store_upload_gives_each_revision_its_own_object(memory_object_store):
    first = await files_dep.store_upload(
        UploadFile(file=io.BytesIO(b"v1"), filename="a.pdf"),
        memory_object_store,
        partition="docs",
        file_id="f1",
        keep_original=True,
    )
    second = await files_dep.store_upload(
        UploadFile(file=io.BytesIO(b"v2"), filename="a.pdf"),
        memory_object_store,
        partition="docs",
        file_id="f1",
        keep_original=True,
    )

    assert first.key != second.key
    assert set(memory_object_store.objects) == {first.key, second.key}


@pytest.mark.parametrize(
    ("filename", "mimetype", "suffix"),
    [
        ("memo", "audio/mpeg", ".mp3"),
        ("report", "application/pdf", ".pdf"),
        ("Report.PDF", None, ".PDF"),
        ("Report.PDF", "text/plain", ".PDF"),
        ("notes.cozy-note", "text/markdown", ".md"),
        # No key can end with ".cozy-note": stored without a suffix.
        ("notes.cozy-note", None, ""),
    ],
)
@pytest.mark.asyncio
async def test_store_upload_keys_the_object_by_the_suffix_it_is_parsed_as(
    memory_object_store, filename, mimetype, suffix
):
    stored = await files_dep.store_upload(
        UploadFile(file=io.BytesIO(b"x"), filename=filename),
        memory_object_store,
        partition="docs",
        file_id="f1",
        keep_original=True,
        mimetype=mimetype,
    )

    assert object_keys.parse_key(stored.key).suffix == suffix


@pytest.mark.parametrize("keep_original", [True, False])
@pytest.mark.parametrize(
    ("filename", "mimetype", "suffix"),
    [
        # 150 Cyrillic letters: 300 bytes of UTF-8 for 150 characters.
        ("Д" * 150 + ".pdf", None, ".pdf"),
        # 4-byte characters.
        ("\U0001f600" * 70 + ".docx", None, ".docx"),
        # No suffix of its own: the mimetype's.
        ("é" * 200, "application/pdf", ".pdf"),
        # An unknown extension of 241 bytes.
        ("a." + "x" * 240, "application/pdf", ".pdf"),
    ],
)
@pytest.mark.asyncio
async def test_store_upload_stores_a_name_over_255_bytes(tmp_path: Path, keep_original, filename, mimetype, suffix):
    """A file system refuses a name over 255 bytes. The stored name holds none of
    the client's: the upload id and the suffix, so its markdown copy fits too."""
    store = FsObjectStore(tmp_path / "data")

    stored = await files_dep.store_upload(
        UploadFile(file=io.BytesIO(b"content"), filename=filename),
        store,
        partition="docs",
        file_id="f1",
        keep_original=keep_original,
        mimetype=mimetype,
    )

    assert Path(stored.source).read_bytes() == b"content"
    assert Path(stored.source).name == object_keys.parse_key(stored.key).upload_id + suffix
    # SAVE_MARKDOWN's copy, the stored name plus ``.md``.
    await store.put_bytes(object_keys.markdown_sidecar_key(stored.key), b"parsed")
    assert Path(f"{stored.source}.md").read_bytes() == b"parsed"


@pytest.mark.asyncio
async def test_store_upload_over_the_cap_is_413_and_stores_nothing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("api.dependencies.files._max_upload_size_bytes", lambda: 8)
    store = FsObjectStore(tmp_path / "data")
    upload = UploadFile(file=io.BytesIO(b"x" * 100), filename="big.pdf")

    with pytest.raises(ValidationError) as exc:
        await files_dep.store_upload(upload, store, partition="docs", file_id="f1", keep_original=True, chunk_size=4)

    assert exc.value.status_code == 413
    assert _stored_files(tmp_path / "data") == []


@pytest.mark.asyncio
async def test_store_upload_cancelled_mid_body_stores_nothing(tmp_path: Path):
    store = FsObjectStore(tmp_path / "data")
    upload = UploadFile(file=io.BytesIO(), filename="cancelled.pdf")
    upload.read = AsyncMock(side_effect=[b"partial", asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        await files_dep.store_upload(upload, store, partition="docs", file_id="f1", keep_original=True)

    assert _stored_files(tmp_path / "data") == []


@pytest.mark.parametrize("read_once", [False, True], ids=["upload", "read-once"])
@pytest.mark.asyncio
async def test_store_upload_cancelled_once_its_object_is_written_leaves_nothing(memory_object_store, read_once):
    # A filesystem write cancelled during its commit runs to its end in its
    # thread, then raises: the object is stored, and no caller learns its key.
    put_stream = memory_object_store.put_stream

    async def write_then_cancel(key, stream, metadata=None):
        await put_stream(key, stream, metadata)
        raise asyncio.CancelledError

    memory_object_store.put_stream = write_then_cancel
    upload = UploadFile(file=io.BytesIO(b"hello world"), filename="report.pdf")

    with pytest.raises(asyncio.CancelledError):
        if read_once:
            await files_dep.store_upload_to_read_once(upload, memory_object_store)
        else:
            await files_dep.store_upload(
                upload, memory_object_store, partition="docs", file_id="f1", keep_original=True
            )

    assert memory_object_store.objects == {}


@pytest.mark.parametrize(
    ("filename", "partition", "file_id"),
    [
        ("", "docs", "f1"),
        ("dir/", "docs", "f1"),
        ("a.pdf", "docs", "f" * 192),
        ("a.pdf", "p" * 192, "f1"),
    ],
    ids=["no-filename", "directory-only", "file-id-too-long", "partition-too-long"],
)
@pytest.mark.parametrize("keep_original", [True, False])
@pytest.mark.asyncio
async def test_store_upload_refuses_before_reading_the_body(
    memory_object_store, filename, partition, file_id, keep_original
):
    upload = UploadFile(file=io.BytesIO(b"x"), filename=filename)
    upload.read = AsyncMock(side_effect=AssertionError("the body was read"))

    with pytest.raises(ValidationError) as exc:
        await files_dep.store_upload(
            upload, memory_object_store, partition=partition, file_id=file_id, keep_original=keep_original
        )

    assert exc.value.status_code == 400
    assert memory_object_store.objects == {}


@pytest.mark.asyncio
async def test_store_upload_keeps_no_part_of_a_path_in_the_filename(tmp_path: Path):
    store = FsObjectStore(tmp_path / "data")
    upload = UploadFile(filename="../../nested/evil.txt", file=io.BytesIO(b"content"))

    stored = await files_dep.store_upload(upload, store, partition="docs", file_id="f1", keep_original=True)

    assert object_keys.parse_key(stored.key).suffix == ".txt"
    assert _stored_files(tmp_path / "data") == [stored.key]
    assert not (tmp_path / "nested").exists()


@pytest.mark.parametrize(("mimetype", "suffix"), [("application/pdf", ".pdf"), (None, "")])
@pytest.mark.asyncio
async def test_store_upload_to_read_once_writes_under_tmp(memory_object_store, mimetype, suffix):
    upload = UploadFile(file=io.BytesIO(b"hello world"), filename="scan")

    stored = await files_dep.store_upload_to_read_once(upload, memory_object_store, mimetype=mimetype)

    parsed = object_keys.parse_key(stored.key)
    assert (parsed.prefix, parsed.suffix) == ("tmp", suffix)
    assert (stored.sha256, stored.size_bytes) == (HELLO_SHA256, 11)


@pytest.mark.asyncio
async def test_store_upload_to_read_once_over_the_cap_is_413_and_stores_nothing(memory_object_store, monkeypatch):
    monkeypatch.setattr("api.dependencies.files._max_upload_size_bytes", lambda: 8)
    upload = UploadFile(file=io.BytesIO(b"x" * 100), filename="big.pdf")

    with pytest.raises(ValidationError) as exc:
        await files_dep.store_upload_to_read_once(upload, memory_object_store)

    assert exc.value.status_code == 413
    assert memory_object_store.objects == {}
