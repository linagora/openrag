"""Tests for the authorized source-file download route under /static.

Covers the partition-membership check, that the file served is the one its
catalog row names in the upload store, and the range requests media players
send to seek.
"""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from api.dependencies.auth import current_user_or_admin_partitions_list
from api.routers.user.download import _ObjectResponse, _opened, _read
from api.routers.user.download import router as download_router
from core.utils import object_keys
from core.utils.exceptions import ObjectNotFoundError, ObjectStoreError, ObjectStoreUnavailableError
from di.providers import get_config, get_conversion_service, get_upload_store
from fastapi import FastAPI
from fastapi.testclient import TestClient
from services.storage.fs_object_store import FsObjectStore
from starlette.requests import ClientDisconnect

CONTENT = b"%PDF-1.7 0123456789"


class _FakeConversionService:
    def __init__(self, chunk, records=None):
        self.chunk = chunk
        self.records = records or {}
        self.calls: list[str] = []

    async def get_chunk(self, chunk_id):
        self.calls.append(chunk_id)
        return self.chunk

    async def get_file_metadata(self, file_id, partition):
        return self.records.get((partition, file_id))


def _config(*, presign_downloads=False, presign_ttl_seconds=900):
    s3 = SimpleNamespace(presign_downloads=presign_downloads, presign_ttl_seconds=presign_ttl_seconds)
    return SimpleNamespace(upload_store=SimpleNamespace(s3=s3))


def _client(chunk, partitions, *, records=None, store=None, tmp_path=None, config=None):
    app = FastAPI()
    service = _FakeConversionService(chunk, records)
    app.include_router(download_router)
    app.dependency_overrides[current_user_or_admin_partitions_list] = lambda: partitions
    app.dependency_overrides[get_conversion_service] = lambda: service
    upload_store = store or FsObjectStore(tmp_path / "data")
    app.dependency_overrides[get_upload_store] = lambda: upload_store
    settings = config or _config()
    app.dependency_overrides[get_config] = lambda: settings
    return TestClient(app), service


@pytest.fixture
def store(tmp_path) -> FsObjectStore:
    return FsObjectStore(tmp_path / "data")


async def _stored(store, *, partition="p1", file_id="f1", suffix=".pdf", data=CONTENT) -> str:
    key = object_keys.original_key(partition, file_id, object_keys.new_upload_id(), suffix)
    await store.put_bytes(key, data)
    return store.source_for(key)


def _chunk(partition="p1", file_id="f1", source="/irrelevant"):
    return {"metadata": {"partition": partition, "file_id": file_id, "source": source}}


async def _file_client(store, *, filename="report.pdf", suffix=".pdf", data=CONTENT, config=None):
    source = await _stored(store, suffix=suffix, data=data)
    records = {("p1", "f1"): {"source": source, "filename": filename}}
    client, _ = _client(_chunk(), ["p1"], records=records, store=store, config=config)
    return client


class _SigningStore(FsObjectStore):
    """A filesystem store that signs URLs as a bucket would, and records what it signed."""

    def __init__(self, root, *, fails=False):
        super().__init__(root)
        self.fails = fails
        self.signed: list[tuple] = []

    async def presign_get(self, key, ttl_seconds, *, content_type=None, content_disposition=None):
        self.signed.append((key, ttl_seconds, content_type, content_disposition))
        if self.fails:
            raise ObjectStoreError("can't sign")
        return f"https://bucket.example/{key}?X-Amz-Signature=abc"


# --- who may download ------------------------------------------------------------------------------


def test_download_404_when_chunk_missing(tmp_path):
    client, _ = _client(None, ["p1"], tmp_path=tmp_path)
    assert client.get("/static/123").status_code == 404


@pytest.mark.parametrize("partitions", [["p1"], ["all"]])
async def test_download_serves_the_file_of_a_readable_partition(store, partitions):
    # ["all"] is what a super admin (SUPER_ADMIN_MODE) gets.
    source = await _stored(store)
    records = {("p1", "f1"): {"source": source, "filename": "report.pdf"}}
    client, _ = _client(_chunk(), partitions, records=records, store=store)

    response = client.get("/static/123")

    assert response.status_code == 200
    assert response.content == CONTENT


def test_download_in_another_partition_answers_like_a_missing_chunk(tmp_path):
    denied, _ = _client(_chunk(partition="other-tenant"), ["p1"], tmp_path=tmp_path)
    missing, _ = _client(None, ["p1"], tmp_path=tmp_path)

    response = denied.get("/static/123")

    assert response.status_code == 404
    assert response.json() == missing.get("/static/123").json()


def test_download_rejects_invalid_extract_id_before_storage_lookup(tmp_path):
    client, service = _client(None, ["p1"], tmp_path=tmp_path)

    response = client.get("/static/bad%20id")

    assert response.status_code == 400
    assert service.calls == []


# --- which file is served ---------------------------------------------------------------------------


async def test_download_serves_the_original_its_catalog_row_names(store):
    client = await _file_client(store)

    response = client.get("/static/123")

    assert response.status_code == 200
    assert response.content == CONTENT
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-length"] == str(len(CONTENT))
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["etag"] == f'"{hashlib.sha256(CONTENT).hexdigest()}"'
    assert response.headers["x-content-type-options"] == "nosniff"
    # The catalog's name for "Save as", not the stored file's.
    assert response.headers["content-disposition"] == 'inline; filename="report.pdf"'


async def test_a_copy_serves_its_own_original_not_the_one_its_chunks_name(store):
    original = await _stored(store, file_id="f1", data=b"%PDF original")
    copy = await _stored(store, partition="p2", file_id="c1", data=b"%PDF copy")
    chunk = _chunk(partition="p2", file_id="c1", source=original)
    client, _ = _client(chunk, ["p2"], records={("p2", "c1"): {"source": copy, "filename": "a.pdf"}}, store=store)

    assert client.get("/static/123").content == b"%PDF copy"


async def test_the_row_s_key_is_served_wherever_its_source_points(store):
    # A volume mounted elsewhere than when the row was written, or another store.
    key = store.key_for_source(await _stored(store, data=b"%PDF by key"))
    record = {"object_key": key, "source": "/old/mount/report.pdf", "filename": "report.pdf"}
    client, _ = _client(_chunk(), ["p1"], records={("p1", "f1"): record}, store=store)

    response = client.get("/static/123")

    assert response.status_code == 200 and response.content == b"%PDF by key"


async def test_an_invalid_key_on_the_row_is_404_not_its_source(store):
    source = await _stored(store)
    record = {"object_key": "../outside.pdf", "source": source, "filename": "report.pdf"}
    client, _ = _client(_chunk(), ["p1"], records={("p1", "f1"): record}, store=store)

    assert client.get("/static/123").status_code == 404


async def test_a_file_stored_before_the_object_store_is_served(store, tmp_path):
    (tmp_path / "data").mkdir()
    legacy = (tmp_path / "data").resolve() / "1713700000000_a1b2_report.pdf"
    legacy.write_bytes(CONTENT)
    client, _ = _client(
        _chunk(), ["p1"], records={("p1", "f1"): {"source": str(legacy), "filename": "report.pdf"}}, store=store
    )

    response = client.get("/static/123")

    assert response.status_code == 200 and response.content == CONTENT
    # The store didn't write it: no SHA-256, so no ETag.
    assert "etag" not in response.headers


def test_a_file_whose_row_records_a_relative_source_is_served(tmp_path, monkeypatch):
    # A row written by v1.1.7 or earlier, with the default DATA_DIR: the
    # source was never resolved, and /static resolved it from its working directory.
    (tmp_path / "app" / "openrag").mkdir(parents=True)
    data = tmp_path / "app" / "data"
    data.mkdir()
    (data / "1700000000000_ab12_report.pdf").write_bytes(CONTENT)
    monkeypatch.chdir(tmp_path / "app" / "openrag")
    record = {"source": "../data/1700000000000_ab12_report.pdf", "filename": "report.pdf"}
    client, _ = _client(_chunk(), ["p1"], records={("p1", "f1"): record}, store=FsObjectStore("../data"))

    response = client.get("/static/123")

    assert response.status_code == 200 and response.content == CONTENT


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"filename": "a.pdf"},
        {"source": "/etc/passwd", "filename": "a.pdf"},
        {"source": "/srv/old-data-dir/1713700000000_a1b2_report.pdf", "filename": "a.pdf"},
    ],
    ids=["no-row", "no-source", "outside-the-store", "older-data-dir"],
)
def test_download_404_when_the_row_names_no_original_the_store_keeps(tmp_path, record):
    records = {("p1", "f1"): record} if record is not None else {}
    client, _ = _client(_chunk(source="/etc/passwd"), ["p1"], records=records, tmp_path=tmp_path)
    assert client.get("/static/123").status_code == 404


def test_download_404_when_the_chunk_has_no_file_id(tmp_path):
    chunk = {"metadata": {"partition": "p1", "source": "/irrelevant"}}
    client, _ = _client(chunk, ["p1"], tmp_path=tmp_path)
    assert client.get("/static/123").status_code == 404


async def test_download_404_when_the_original_is_gone(store):
    key = object_keys.original_key("p1", "f1", object_keys.new_upload_id(), ".pdf")
    client, _ = _client(
        _chunk(), ["p1"], records={("p1", "f1"): {"source": store.source_for(key), "filename": "a.pdf"}}, store=store
    )
    assert client.get("/static/123").status_code == 404


async def test_a_store_outage_is_503_not_a_missing_file(store, monkeypatch):
    source = await _stored(store)
    client, _ = _client(_chunk(), ["p1"], records={("p1", "f1"): {"source": source, "filename": "a.pdf"}}, store=store)

    async def unavailable(key):
        raise ObjectStoreUnavailableError(f"Object store unavailable for {key!r}: SlowDown.", key=key)

    monkeypatch.setattr(store, "stat", unavailable)

    response = client.get("/static/123")
    # A 404 would tell the client the file is gone.
    assert response.status_code == 503
    assert "originals" not in response.text


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        pytest.param(ObjectStoreUnavailableError("Object store unavailable: SlowDown."), 503, id="outage"),
        # Deleted between the lookup and the read.
        pytest.param(ObjectNotFoundError("No object."), 404, id="gone"),
    ],
)
@pytest.mark.parametrize("asked", [{}, {"Range": "bytes=0-3"}], ids=["whole", "range"])
async def test_an_object_that_can_t_be_opened_is_an_error_not_an_empty_200(
    store, monkeypatch, error, status_code, asked
):
    source = await _stored(store)
    client, _ = _client(_chunk(), ["p1"], records={("p1", "f1"): {"source": source, "filename": "a.pdf"}}, store=store)

    # The lookup succeeds; the read fails before any byte.
    @asynccontextmanager
    async def unreadable(key, byte_range=None):
        raise error
        yield

    monkeypatch.setattr(store, "open_stream", unreadable)

    response = client.get("/static/123", headers=asked)
    assert response.status_code == status_code
    assert "originals" not in response.text


async def test_download_404_when_a_symlink_leads_out_of_the_data_dir(store, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.pdf").write_bytes(b"secret")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "escape").symlink_to(outside, target_is_directory=True)
    source = str((tmp_path / "data").resolve() / "escape" / "secret.pdf")
    client, _ = _client(_chunk(), ["p1"], records={("p1", "f1"): {"source": source, "filename": "a.pdf"}}, store=store)

    assert client.get("/static/123").status_code == 404


# --- how it is served ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "suffix", "content_type", "disposition"),
    [
        # The stored suffix is the type the file was parsed as.
        ("memo", ".mp3", "audio/mpeg", "inline"),
        ("clip.mp4", ".mp4", "video/mp4", "inline"),
        ("photo.png", ".png", "image/png", "inline"),
        ("page.html", ".html", "text/html", "attachment"),
        ("logo.svg", ".svg", "image/svg+xml", "attachment"),
        ("notes.txt", ".txt", "text/plain", "attachment"),
    ],
)
async def test_only_types_that_cannot_run_script_are_served_inline(store, filename, suffix, content_type, disposition):
    client = await _file_client(store, filename=filename, suffix=suffix)

    response = client.get("/static/123")

    assert response.headers["content-type"].split(";")[0] == content_type
    assert response.headers["content-disposition"].startswith(f"{disposition};")


@pytest.mark.parametrize(
    ("filename", "suffix", "save_as"),
    [
        # Sent with a mimetype and no extension: stored, and served, as that type.
        ("draco_report", ".pdf", "draco_report.pdf"),
        ("report.v2", ".pdf", "report.v2.pdf"),
        ("Report.PDF", ".pdf", "Report.PDF"),
        # No suffix a key can hold (minutes.cozy-note): nothing to add.
        ("minutes.cozy-note", "", "minutes.cozy-note"),
    ],
)
async def test_save_as_ends_with_the_type_the_file_is_served_as(store, filename, suffix, save_as):
    client = await _file_client(store, filename=filename, suffix=suffix)

    disposition = client.get("/static/123").headers["content-disposition"]

    assert disposition.endswith(f'filename="{save_as}"')


@pytest.mark.parametrize("filename", [123, ["a.pdf"], {"name": "a.pdf"}, ""])
async def test_a_filename_that_is_no_name_saves_as_the_key_s_name(store, filename):
    # A metadata update can set ``filename`` to any JSON value.
    client = await _file_client(store, filename=filename)

    response = client.get("/static/123")

    assert response.status_code == 200 and response.content == CONTENT
    assert response.headers["content-disposition"].endswith('.pdf"')
    assert "filename=" in response.headers["content-disposition"]


@pytest.mark.parametrize(
    ("filename", "kept"),
    [("a" * 1000 + ".pdf", "a" * 251 + ".pdf"), ("b" * 1000, "b" * 251 + ".pdf")],
    ids=["with-suffix", "without"],
)
async def test_a_long_filename_is_cut_keeping_its_suffix(store, filename, kept):
    # A metadata update can set ``filename`` to any length.
    client = await _file_client(store, filename=filename)

    disposition = client.get("/static/123").headers["content-disposition"]

    assert disposition == f'inline; filename="{kept}"'


async def test_an_original_stored_for_another_file_is_not_served(store):
    # A key a client could set before the upgrade: another file's original.
    other = await _stored(store, partition="p2", file_id="secret", data=b"%PDF secret")
    record = {"object_key": store.key_for_source(other), "source": other, "filename": "a.pdf"}
    client, _ = _client(_chunk(), ["p1"], records={("p1", "f1"): record}, store=store)

    assert client.get("/static/123").status_code == 404


async def test_a_non_ascii_name_is_sent_encoded(store):
    client = await _file_client(store, filename="rapport été.pdf")

    disposition = client.get("/static/123").headers["content-disposition"]

    assert disposition == "inline; filename*=utf-8''rapport%20%C3%A9t%C3%A9.pdf"


@pytest.mark.parametrize(
    ("header", "start", "end"),
    [
        ("bytes=2-5", 2, 5),
        ("bytes=5-", 5, len(CONTENT) - 1),
        ("bytes=-4", len(CONTENT) - 4, len(CONTENT) - 1),
        ("bytes=3-1000", 3, len(CONTENT) - 1),
        ("bytes=-1000", 0, len(CONTENT) - 1),
    ],
)
async def test_a_range_is_served_as_partial_content(store, header, start, end):
    client = await _file_client(store)

    response = client.get("/static/123", headers={"Range": header})

    assert response.status_code == 206
    assert response.content == CONTENT[start : end + 1]
    assert response.headers["content-range"] == f"bytes {start}-{end}/{len(CONTENT)}"
    assert response.headers["content-length"] == str(end - start + 1)


@pytest.mark.parametrize(
    "header",
    [
        f"bytes={len(CONTENT)}-",
        f"bytes={len(CONTENT) + 5}-{len(CONTENT) + 9}",
        "bytes=-0",
        f"bytes={len(CONTENT)}-,{len(CONTENT) + 5}-",
    ],
)
async def test_a_range_past_the_end_is_416(store, header):
    client = await _file_client(store)

    response = client.get("/static/123", headers={"Range": header})

    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{len(CONTENT)}"


@pytest.mark.parametrize(
    "header",
    [
        "bytes",
        "items=0-5",
        "bytes=abc",
        "bytes=5-2",
        "bytes=-",
        # One malformed range makes the whole header malformed.
        "bytes=0-1,abc",
        # What int() takes but a range can't hold.
        "bytes=+5-",
        "bytes=1_0-",
        "bytes=0-+3",
    ],
)
async def test_a_malformed_range_is_400(store, header):
    client = await _file_client(store)
    assert client.get("/static/123", headers={"Range": header}).status_code == 400


@pytest.mark.parametrize("header", ["bytes=0-1,5-6", f"bytes=0-1,{len(CONTENT) + 5}-"])
async def test_several_ranges_get_the_whole_file(store, header):
    # One satisfiable range is enough not to answer 416 (RFC 9110 15.5.17).
    client = await _file_client(store)

    response = client.get("/static/123", headers={"Range": header})

    assert response.status_code == 200 and response.content == CONTENT


ETAG = f'"{hashlib.sha256(CONTENT).hexdigest()}"'


@pytest.mark.parametrize("if_range", [ETAG, f" {ETAG} "])
async def test_if_range_with_the_strong_etag_served_gets_the_range(store, if_range):
    client = await _file_client(store)

    response = client.get("/static/123", headers={"Range": "bytes=0-3", "If-Range": if_range})

    assert (response.status_code, response.content) == (206, CONTENT[:4])
    assert response.headers["content-range"] == f"bytes 0-3/{len(CONTENT)}"


@pytest.mark.parametrize(
    "if_range",
    [
        pytest.param('"another"', id="changed file"),
        # If-Range compares strongly: a weak tag never matches, even on the same hash.
        pytest.param(f"W/{ETAG}", id="weak tag, same hash"),
        pytest.param('W/"another"', id="weak tag, other hash"),
        # A date matches only the Last-Modified a 200 carries, and none is sent.
        pytest.param("Wed, 21 Oct 2015 07:28:00 GMT", id="date before the upload"),
        pytest.param("Fri, 31 Dec 9999 23:59:59 GMT", id="date after the upload"),
        pytest.param("not a validator", id="garbage"),
        pytest.param("", id="empty"),
    ],
)
async def test_if_range_that_does_not_hold_gets_the_whole_file(store, if_range):
    client = await _file_client(store)

    response = client.get("/static/123", headers={"Range": "bytes=0-3", "If-Range": if_range})

    assert (response.status_code, response.content) == (200, CONTENT)
    assert "content-range" not in response.headers


async def test_no_last_modified_is_sent_so_no_date_can_hold(store):
    client = await _file_client(store)

    assert "last-modified" not in client.get("/static/123").headers


async def test_if_range_on_a_file_served_without_an_etag_gets_the_whole_file(store, tmp_path):
    (tmp_path / "data").mkdir()
    legacy = (tmp_path / "data").resolve() / "1713700000000_a1b2_report.pdf"
    legacy.write_bytes(CONTENT)
    client, _ = _client(
        _chunk(), ["p1"], records={("p1", "f1"): {"source": str(legacy), "filename": "report.pdf"}}, store=store
    )

    with_validator = client.get("/static/123", headers={"Range": "bytes=0-3", "If-Range": ETAG})
    without = client.get("/static/123", headers={"Range": "bytes=0-3"})

    assert (with_validator.status_code, with_validator.content) == (200, CONTENT)
    assert (without.status_code, without.content) == (206, CONTENT[:4])


async def test_an_empty_file_is_served(store):
    client = await _file_client(store, data=b"")

    response = client.get("/static/123")

    assert response.status_code == 200 and response.content == b""
    assert response.headers["content-length"] == "0"


class _TwoChunkStore:
    def __init__(self):
        self.closed = False

    @asynccontextmanager
    async def open_stream(self, key, byte_range=None):
        async def chunks():
            yield b"first"
            yield b"second"

        try:
            yield chunks()
        finally:
            self.closed = True


async def test_the_object_s_stream_is_closed_when_the_client_goes_away():
    store = _TwoChunkStore()
    response = _ObjectResponse(_read(store, "k", None))

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("client gone")

    async def receive():
        return {"type": "http.disconnect"}

    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)

    # Closed now, not when the garbage collector finalizes the suspended read.
    assert store.closed


@pytest.mark.parametrize("gone_on", ["http.response.start", "http.response.body"], ids=["headers", "body"])
async def test_an_opened_stream_is_closed_when_the_client_goes_away(gone_on):
    # As the route serves it: opened, its first chunk read, before the status.
    store = _TwoChunkStore()
    first, body = await _opened(store, "k", None)
    response = _ObjectResponse(body, first=first)

    async def send(message):
        if message["type"] == gone_on:
            raise OSError("client gone")

    async def receive():
        return {"type": "http.disconnect"}

    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)

    assert store.closed


# --- signed URLs (S3_PRESIGN_DOWNLOADS) ----------------------------------------------------------


async def test_with_presigned_downloads_the_browser_is_sent_to_the_store(tmp_path):
    store = _SigningStore(tmp_path / "data")
    client = await _file_client(store, config=_config(presign_downloads=True, presign_ttl_seconds=120))

    response = client.get("/static/123", headers={"Range": "bytes=0-3"}, follow_redirects=False)

    assert response.status_code == 302
    [(key, ttl, content_type, disposition)] = store.signed
    assert response.headers["location"] == f"https://bucket.example/{key}?X-Amz-Signature=abc"
    assert response.headers["cache-control"] == "private, no-store"
    # The store answers with the headers the API would have sent.
    assert (ttl, content_type, disposition) == (120, "application/pdf", 'inline; filename="report.pdf"')


async def test_a_signed_url_keeps_script_types_as_attachments(tmp_path):
    store = _SigningStore(tmp_path / "data")
    client = await _file_client(store, filename="page.html", suffix=".html", config=_config(presign_downloads=True))

    assert client.get("/static/123", follow_redirects=False).status_code == 302
    [(_, _, content_type, disposition)] = store.signed
    assert (content_type, disposition) == ("text/html; charset=utf-8", 'attachment; filename="page.html"')


async def test_without_presigned_downloads_the_api_serves_the_file(tmp_path):
    store = _SigningStore(tmp_path / "data")
    client = await _file_client(store)

    response = client.get("/static/123", follow_redirects=False)

    assert response.status_code == 200 and response.content == CONTENT
    assert store.signed == []


@pytest.mark.parametrize("fails", [False, True], ids=["store-cannot-sign", "signing-fails"])
async def test_a_store_that_signs_no_url_is_served_by_the_api(tmp_path, fails):
    store = _SigningStore(tmp_path / "data", fails=True) if fails else FsObjectStore(tmp_path / "data")
    client = await _file_client(store, config=_config(presign_downloads=True))

    response = client.get("/static/123", follow_redirects=False)

    assert response.status_code == 200 and response.content == CONTENT


async def test_a_missing_original_is_404_not_a_signed_url(tmp_path):
    store = _SigningStore(tmp_path / "data")
    source = await _stored(store)
    await store.delete(store.key_for_source(source))
    records = {("p1", "f1"): {"source": source, "filename": "a.pdf"}}
    client, _ = _client(_chunk(), ["p1"], records=records, store=store, config=_config(presign_downloads=True))

    assert client.get("/static/123", follow_redirects=False).status_code == 404
    assert store.signed == []


@pytest.mark.parametrize(
    ("suffix", "declared"), [(".md", "text/markdown; charset=utf-8"), (".bin", "application/octet-stream")]
)
async def test_a_signed_url_declares_the_type_the_api_sends(tmp_path, suffix, declared):
    store = _SigningStore(tmp_path / "data")
    client = await _file_client(store, filename=f"a{suffix}", suffix=suffix)
    streamed = client.get("/static/123").headers["content-type"]
    signing = await _file_client(store, filename=f"a{suffix}", suffix=suffix, config=_config(presign_downloads=True))

    assert signing.get("/static/123", follow_redirects=False).status_code == 302
    assert store.signed[-1][2] == declared == streamed
