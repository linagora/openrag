import asyncio
import errno
import io
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from api.dependencies import files as files_dep
from api.dependencies.files import save_file_to_disk, save_file_to_disk_with_sha256
from core.utils.exceptions import ValidationError
from core.utils.filename import extract_temporal_fields, sanitize_filename, truncate_filename
from fastapi import UploadFile
from services.storage.orphan_originals import UPLOAD_NAME


@pytest.mark.asyncio
async def test_save_file_to_disk_writes_content(tmp_path: Path):
    content = b"hello world"
    upload = UploadFile(
        file=io.BytesIO(content),
        filename="test.bin",
    )

    dest_dir = tmp_path / "uploads"

    saved_path = await save_file_to_disk(file=upload, dest_dir=dest_dir, chunk_size=4)

    assert saved_path.exists()
    assert saved_path.parent == dest_dir
    assert saved_path.name == "test.bin"

    with open(saved_path, "rb") as f:
        saved_content = f.read()

    assert saved_content == content


@pytest.mark.asyncio
async def test_save_file_to_disk_calculates_sha256_while_streaming(tmp_path: Path):
    upload = UploadFile(file=io.BytesIO(b"hello world"), filename="test.bin")

    saved = await save_file_to_disk_with_sha256(upload, tmp_path, chunk_size=4)

    assert saved.path.read_bytes() == b"hello world"
    assert saved.sha256 == "b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9"
    assert saved.size_bytes == 11


@pytest.mark.asyncio
async def test_save_file_to_disk_rejects_oversize_upload(tmp_path: Path, monkeypatch):
    # Cap at ~8 bytes; a larger upload must be rejected (413) and not left on disk.
    monkeypatch.setattr("api.dependencies.files._max_upload_size_bytes", lambda: 8)
    upload = UploadFile(file=io.BytesIO(b"x" * 100), filename="big.bin")
    dest_dir = tmp_path / "uploads"

    with pytest.raises(ValidationError) as exc:
        await save_file_to_disk(file=upload, dest_dir=dest_dir, chunk_size=4)

    assert exc.value.status_code == 413
    # The partially written file must have been cleaned up.
    assert not (dest_dir / "big.bin").exists()


@pytest.mark.asyncio
async def test_save_file_to_disk_removes_partial_file_when_upload_is_cancelled(tmp_path: Path):
    upload = UploadFile(file=io.BytesIO(), filename="cancelled.bin")
    upload.read = AsyncMock(side_effect=[b"partial", asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        await save_file_to_disk(file=upload, dest_dir=tmp_path, chunk_size=4)

    assert not (tmp_path / "cancelled.bin").exists()


def test_max_upload_size_reads_env_at_call_time(monkeypatch):
    # The cap must be resolved per call: api.main imports this module before
    # load_dotenv() runs, so reading at import would ignore MAX_UPLOAD_SIZE_MB.
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "5")
    assert files_dep._max_upload_size_bytes() == 5 * 1024 * 1024
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "0")
    assert files_dep._max_upload_size_bytes() == 0


@pytest.mark.asyncio
async def test_save_file_to_disk_with_random_prefix(tmp_path, monkeypatch):
    def fake_make_unique_filename(filename: str) -> str:
        assert filename == "test.txt"
        return "PREFIX_1234_test.txt"

    monkeypatch.setattr(
        "api.dependencies.files.make_unique_filename",
        fake_make_unique_filename,
    )

    file_content = b"hello world"
    upload = UploadFile(
        filename="test.txt",
        file=io.BytesIO(file_content),
    )

    saved_path = await save_file_to_disk(
        file=upload,
        dest_dir=tmp_path,
        chunk_size=1024,
        with_random_prefix=True,
    )

    assert saved_path.parent == tmp_path
    assert saved_path.name == "PREFIX_1234_test.txt"
    assert saved_path.exists()
    assert saved_path.read_bytes() == file_content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "mimetype", "saved_name"),
    [
        ("report", "application/pdf", "report.pdf"),
        ("minutes.cozy-note", "text/markdown", "minutes.cozy-note.md"),
        ("Report.PDF", "text/plain", "Report.PDF"),
        ("minutes.cozy-note", None, "minutes.cozy-note"),
    ],
)
async def test_save_file_to_disk_stores_the_upload_under_the_suffix_it_is_parsed_as(
    tmp_path, filename, mimetype, saved_name
):
    """The path-based parsers only take the saved upload when its suffix is the
    parsed type's; otherwise they get a node-local copy another node cannot open."""
    upload = UploadFile(filename=filename, file=io.BytesIO(b"content"))

    saved_path = await save_file_to_disk(file=upload, dest_dir=tmp_path, mimetype=mimetype)

    assert saved_path.name == saved_name
    assert saved_path.read_bytes() == b"content"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "mimetype", "suffix"),
    [
        # 150 Cyrillic letters: 300 bytes of UTF-8 for 150 characters.
        ("Д" * 150 + ".pdf", None, ".pdf"),
        # 4-byte characters, so a cut at a byte count can fall inside one.
        ("\U0001f600" * 70 + ".docx", None, ".docx"),
        # No suffix of its own: the one it is parsed as is added after the cut.
        ("é" * 200, "application/pdf", ".pdf"),
    ],
)
async def test_save_file_to_disk_fits_a_long_name_in_255_bytes(tmp_path, filename, mimetype, suffix):
    """A name over 255 bytes of UTF-8 was refused by the file system with a 500 (#1532)."""
    upload = UploadFile(filename=filename, file=io.BytesIO(b"content"))

    saved_path = await save_file_to_disk(file=upload, dest_dir=tmp_path, with_random_prefix=True, mimetype=mimetype)

    assert saved_path.read_bytes() == b"content"
    assert saved_path.name.endswith(suffix)
    assert UPLOAD_NAME.match(saved_path.name), "the orphan scan must still recognise the upload"
    assert filename.removesuffix(suffix).startswith(saved_path.name[files_dep._RANDOM_PREFIX_BYTES : -len(suffix)])
    # SAVE_MARKDOWN's copy, the upload's name plus ``.md``, fits as well.
    Path(f"{saved_path}.md").write_text("parsed")


@pytest.mark.asyncio
async def test_save_file_to_disk_never_cuts_the_random_prefix(tmp_path):
    """The random prefix is never cut, however long an unknown extension a client
    sends: two uploads of the same name always get two paths."""
    name = "a." + "x" * 240  # an extension format validation lets through with a mimetype

    paths = [
        await save_file_to_disk(
            file=UploadFile(filename=name, file=io.BytesIO(content)),
            dest_dir=tmp_path,
            with_random_prefix=True,
            mimetype="application/pdf",
        )
        for content in (b"first", b"second")
    ]

    assert paths[0] != paths[1]
    assert [p.read_bytes() for p in paths] == [b"first", b"second"]
    for path in paths:
        assert UPLOAD_NAME.match(path.name)
        assert path.name.endswith(".pdf")
        assert len(path.name.encode()) <= 252


@pytest.mark.asyncio
async def test_save_file_to_disk_keeps_a_name_that_fits(tmp_path):
    name = "Д" * 113 + ".pdf"  # 230 bytes: with the prefix, 249 of the 252 allowed

    saved_path = await save_file_to_disk(
        file=UploadFile(filename=name, file=io.BytesIO(b"x")), dest_dir=tmp_path, with_random_prefix=True
    )

    assert saved_path.name.endswith("_" + name)


@pytest.mark.asyncio
async def test_save_file_to_disk_answers_400_when_the_file_system_refuses_the_name(tmp_path, monkeypatch):
    """A file system with shorter names than 255 bytes: a 400, not a 500 the client retries."""

    def refuse(*_args, **_kwargs):
        raise OSError(errno.ENAMETOOLONG, "File name too long")

    monkeypatch.setattr(files_dep.aiofiles, "open", refuse)
    upload = UploadFile(filename="report.pdf", file=io.BytesIO(b"x"))

    with pytest.raises(ValidationError) as exc:
        await save_file_to_disk(file=upload, dest_dir=tmp_path)

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_save_file_to_disk_lets_other_open_errors_through(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(files_dep.aiofiles, "open", refuse)
    upload = UploadFile(filename="report.pdf", file=io.BytesIO(b"x"))

    with pytest.raises(OSError) as exc:
        await save_file_to_disk(file=upload, dest_dir=tmp_path)

    assert exc.value.errno == errno.ENOSPC


@pytest.mark.parametrize(
    ("filename", "max_bytes", "expected"),
    [
        ("report.pdf", 10, "report.pdf"),
        ("report.pdf", 8, "repo.pdf"),
        # The cut never splits a character: "é" is 2 bytes, so 5 bytes keep 2 of them.
        ("éééé.md", 8, "éé.md"),
        # A suffix that leaves no room for a stem is cut with the rest of the name.
        ("a." + "x" * 20, 5, "a.xxx"),
        ("no_suffix_at_all", 4, "no_s"),
        # A suffix exactly as long as the limit leaves no room: cut with the rest.
        ("a.pdfx", 5, "a.pdf"),
        # 3- and 4-byte characters are never split.
        ("\u20ac\u20ac\u20ac.md", 8, "\u20ac.md"),
        ("\U0001f600\U0001f600.md", 9, "\U0001f600.md"),
        # A stem that would be cut to nothing is not left as a dotfile.
        ("\U0001f600." + "x" * 10, 4, "\U0001f600"),
    ],
)
def test_truncate_filename(filename, max_bytes, expected):
    result = truncate_filename(filename, max_bytes)

    assert result == expected
    assert len(result.encode()) <= max_bytes


@pytest.mark.asyncio
async def test_save_file_to_disk_strips_path_components(tmp_path):
    upload = UploadFile(
        filename="../../nested/evil.txt",
        file=io.BytesIO(b"content"),
    )

    saved_path = await save_file_to_disk(file=upload, dest_dir=tmp_path)

    assert saved_path.parent == tmp_path.resolve()
    assert saved_path.name == "evil.txt"
    assert saved_path.read_bytes() == b"content"


@pytest.mark.asyncio
async def test_save_file_to_disk_rejects_empty_filename(tmp_path):
    upload = UploadFile(
        filename="",
        file=io.BytesIO(b"content"),
    )

    with pytest.raises(ValidationError):
        await save_file_to_disk(file=upload, dest_dir=tmp_path)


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
    saved = await save_file_to_disk_with_sha256(upload, tmp_path, chunk_size=1024)

    assert saved.path.read_bytes() == _PDF_BYTES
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
    saved = await save_file_to_disk_with_sha256(upload, tmp_path, chunk_size=1024)

    assert saved.path.read_bytes() == body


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


def test_truncate_filename_refuses_a_limit_below_one_byte():
    with pytest.raises(ValueError):
        truncate_filename("abc", 0)
