"""The S3 ObjectStore: the conformance suite against a real S3 server, then what only S3 does.

Needs an S3-compatible server (SILO, as the stacks run for Milvus):
``OPENRAG_TEST_S3_ENDPOINT`` (default ``http://127.0.0.1:9000``), with the
credentials in ``OPENRAG_TEST_S3_ACCESS_KEY`` and ``OPENRAG_TEST_S3_SECRET_KEY``.
Skipped when it can't be reached, unless ``REQUIRE_S3_TESTS`` is set, as in CI,
which turns the skip into a failure. Each test gets a bucket of its own.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import uuid
from pathlib import Path

import boto3
import botocore.config
import httpx
import pytest
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    ReadTimeoutError,
    ResponseStreamingError,
    SSLError,
)
from core.utils import object_keys as keys
from core.utils.exceptions import ObjectNotFoundError, ObjectStoreError, ObjectStoreUnavailableError
from object_store_conformance import ObjectStoreConformance, StreamFailed, chunks, failing, original
from services.storage import s3_object_store
from services.storage.s3_object_store import (
    MIN_PART_BYTES,
    S3ObjectStore,
    S3StoreSettings,
    process_temp_dir,
    purge_dead_process_dirs,
)

ENDPOINT = os.environ.get("OPENRAG_TEST_S3_ENDPOINT", "http://127.0.0.1:9000")
ACCESS_KEY = os.environ.get("OPENRAG_TEST_S3_ACCESS_KEY", "minioadmin")
SECRET_KEY = os.environ.get("OPENRAG_TEST_S3_SECRET_KEY", "minioadmin")
REGION = "us-east-1"

# botocore signs with datetime.utcnow().
pytestmark = pytest.mark.filterwarnings("ignore:datetime.datetime.utcnow:DeprecationWarning")


@pytest.fixture(scope="session")
def s3_session() -> boto3.session.Session:
    session = boto3.session.Session(aws_access_key_id=ACCESS_KEY, aws_secret_access_key=SECRET_KEY)
    probe = session.client(
        "s3",
        endpoint_url=ENDPOINT,
        region_name=REGION,
        config=botocore.config.Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 1}),
    )
    try:
        probe.list_buckets()
    except Exception as exc:  # noqa: BLE001 - any failure means no server to test against
        if os.environ.get("REQUIRE_S3_TESTS", "").strip().lower() in {"1", "true", "yes"}:
            pytest.fail(f"REQUIRE_S3_TESTS is set but no S3 server answers at {ENDPOINT}: {exc}")
        pytest.skip(f"No S3 server at {ENDPOINT}")
    return session


@pytest.fixture
def s3_client(s3_session):
    return s3_session.client("s3", endpoint_url=ENDPOINT, region_name=REGION)


@pytest.fixture
def bucket(s3_client):
    name = f"openrag-test-{uuid.uuid4().hex[:12]}"
    s3_client.create_bucket(Bucket=name)
    yield name
    for upload in s3_client.list_multipart_uploads(Bucket=name).get("Uploads", []):
        s3_client.abort_multipart_upload(Bucket=name, Key=upload["Key"], UploadId=upload["UploadId"])
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=name):
        objects = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if objects:
            s3_client.delete_objects(Bucket=name, Delete={"Objects": objects, "Quiet": True})
    s3_client.delete_bucket(Bucket=name)


def make_store(session, bucket: str, tmp_path: Path, **overrides) -> S3ObjectStore:
    settings = {
        "bucket": bucket,
        "endpoint_url": ENDPOINT,
        "region": REGION,
        # The smallest part, so a 6 MiB object goes multipart.
        "part_size": MIN_PART_BYTES,
        "max_attempts": 2,
        "temp_dir": tmp_path / "tmp",
        **overrides,
    }
    return S3ObjectStore(S3StoreSettings(**settings), legacy_root=tmp_path / "data", session=session)


class TestS3ObjectStore(ObjectStoreConformance):
    LOCAL_COPY_IS_STORED_FILE = False

    @pytest.fixture
    def store(self, s3_session, bucket, tmp_path):
        return make_store(s3_session, bucket, tmp_path)


@pytest.fixture
def store(s3_session, bucket, tmp_path) -> S3ObjectStore:
    return make_store(s3_session, bucket, tmp_path)


def local_files(store: S3ObjectStore) -> list[str]:
    """What the store left in its temporary directory."""
    return sorted(p.name for p in store._local_dir.iterdir())


# --- what S3 holds ---------------------------------------------------------------------


async def test_the_sha256_and_metadata_are_stored_with_the_object(store, s3_client, bucket):
    key = original()
    await store.put_bytes(key, b"%PDF", {"filename": "rapport été.pdf"})

    head = s3_client.head_object(Bucket=bucket, Key=key)

    # Percent-encoded: S3 sends metadata as ASCII headers.
    assert head["Metadata"] == {
        "filename": "rapport%20%C3%A9t%C3%A9.pdf",
        "openrag-sha256": hashlib.sha256(b"%PDF").hexdigest(),
    }
    assert head["ContentType"] == "application/pdf"


async def test_an_object_the_store_didnt_write_has_no_sha256(store, s3_client, bucket):
    key = keys.legacy_key("1713700000000_a1b2_report.pdf")
    s3_client.put_object(Bucket=bucket, Key=key, Body=b"copied from data_dir")

    info = await store.stat(key)

    assert (info.size, info.sha256, dict(info.metadata)) == (20, None, {})
    copied = await store.copy(key, original())
    assert copied.sha256 is None


async def test_a_large_write_is_one_multipart_upload_and_leaves_no_spool(store, s3_client, bucket):
    key = original()
    data = os.urandom(MIN_PART_BYTES * 2 + 17)

    info = await store.put_stream(key, chunks(data, size=256 * 1024))

    assert info.sha256 == hashlib.sha256(data).hexdigest()
    # A multipart upload's ETag ends with its part count.
    assert s3_client.head_object(Bucket=bucket, Key=key)["ETag"].strip('"').endswith("-3")
    assert local_files(store) == []


async def test_a_large_write_that_fails_leaves_nothing_anywhere(store, s3_client, bucket):
    key = original()
    data = os.urandom(MIN_PART_BYTES + 4096)

    async def then_fails():
        async for chunk in chunks(data, size=512 * 1024):
            yield chunk
        raise StreamFailed("client went away")

    with pytest.raises(StreamFailed):
        await store.put_stream(key, then_fails())

    assert not await store.exists(key)
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []
    assert local_files(store) == []


async def test_a_large_write_cancelled_while_streaming_leaves_nothing(store, bucket):
    key = original()
    spooled = asyncio.Event()

    async def big_then_hangs():
        yield os.urandom(MIN_PART_BYTES + 1)
        yield b"x" * (1024 * 1024)
        spooled.set()
        await asyncio.Event().wait()
        yield b"never"

    task = asyncio.create_task(store.put_stream(key, big_then_hangs()))
    await asyncio.wait_for(spooled.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not await store.exists(key)
    assert local_files(store) == []


async def test_delete_many_names_the_keys_it_could_not_delete(store, s3_client, bucket, monkeypatch):
    kept, gone = original(), original()
    for key in (kept, gone):
        await store.put_bytes(key, b"x")
    real = store._client.delete_objects

    def one_refused(**kwargs):
        response = real(
            **{
                **kwargs,
                "Delete": {"Objects": [o for o in kwargs["Delete"]["Objects"] if o["Key"] != kept], "Quiet": True},
            }
        )
        return {**response, "Errors": [{"Key": kept, "Code": "AccessDenied"}]}

    monkeypatch.setattr(store._client, "delete_objects", one_refused)

    with pytest.raises(ObjectStoreError) as raised:
        await store.delete_many([kept, gone])

    assert raised.value.extra["keys"] == [kept]
    assert await store.exists(kept) and not await store.exists(gone)


# --- presigned URLs ----------------------------------------------------------------------


async def test_a_presigned_url_reads_the_object_without_credentials(store):
    key = keys.legacy_key("1713700000000_a1b2_rapport été.pdf")
    await store.put_bytes(key, b"%PDF signed")

    url = await store.presign_get(key, 60)

    async with httpx.AsyncClient() as client:
        response = await client.get(url)
        unsigned = await client.get(url.split("?", 1)[0])
    assert response.status_code == 200 and response.content == b"%PDF signed"
    assert unsigned.status_code == 403


async def test_a_presigned_url_answers_with_the_headers_it_was_signed_with(store):
    key = original(".html")
    await store.put_bytes(key, b"<script>alert(1)</script>")
    disposition = "attachment; filename*=utf-8''rapport%20%C3%A9t%C3%A9.html"

    url = await store.presign_get(key, 60, content_type="text/plain", content_disposition=disposition)

    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers={"Range": "bytes=0-7"})
    assert response.status_code == 206 and response.content == b"<script>"
    assert response.headers["content-type"] == "text/plain"
    assert response.headers["content-disposition"] == disposition


async def test_a_presigned_url_names_the_endpoint_browsers_reach(s3_session, bucket, tmp_path):
    # SigV4 signs the host: the URL is signed for the public endpoint, not
    # rewritten after signing.
    public = (
        ENDPOINT.replace("127.0.0.1", "localhost")
        if "127.0.0.1" in ENDPOINT
        else ENDPOINT.replace("localhost", "127.0.0.1")
    )
    assert public != ENDPOINT
    store = make_store(s3_session, bucket, tmp_path, presign_endpoint_url=public)
    key = original()
    await store.put_bytes(key, b"%PDF public")

    url = await store.presign_get(key, 60)

    assert url.startswith(public)
    async with httpx.AsyncClient() as client:
        response = await client.get(url)
    assert response.status_code == 200 and response.content == b"%PDF public"


# --- errors ------------------------------------------------------------------------------


async def test_an_unreachable_store_is_an_error_that_names_no_endpoint(s3_session, tmp_path):
    unreachable = "http://127.0.0.1:1"
    store = make_store(s3_session, "any-bucket", tmp_path, endpoint_url=unreachable, max_attempts=1, connect_timeout=1)
    key = original()

    for call in (store.stat(key), store.put_bytes(key, b"x"), store.delete(key)):
        # An outage, which a job is retried on.
        with pytest.raises(ObjectStoreUnavailableError) as raised:
            await call
        assert raised.value.status_code == 503
        assert "127.0.0.1" not in str(raised.value) and key in str(raised.value)


async def test_a_missing_bucket_is_an_error_not_a_missing_object(s3_session, tmp_path):
    store = make_store(s3_session, f"openrag-missing-{uuid.uuid4().hex[:8]}", tmp_path)

    with pytest.raises(ObjectStoreError) as raised:
        await store.put_bytes(original(), b"x")

    assert not isinstance(raised.value, ObjectNotFoundError | ObjectStoreUnavailableError)


async def test_a_refused_credential_is_an_error_not_an_outage(bucket, tmp_path):
    wrong = boto3.session.Session(aws_access_key_id=ACCESS_KEY, aws_secret_access_key=f"{SECRET_KEY}-wrong")
    store = make_store(wrong, bucket, tmp_path)

    with pytest.raises(ObjectStoreError) as raised:
        await store.put_bytes(original(), b"x")

    assert not isinstance(raised.value, ObjectStoreUnavailableError)
    assert raised.value.status_code == 500


def _client_error(code: str, status: int) -> ClientError:
    return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject")


_ENDPOINT = {"endpoint_url": "http://s3.internal:9000"}


@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(**_ENDPOINT),
        ConnectTimeoutError(**_ENDPOINT),
        ReadTimeoutError(**_ENDPOINT),
        ConnectionClosedError(**_ENDPOINT),
        ResponseStreamingError(error="connection reset"),
        _client_error("InternalError", 500),
        _client_error("BadGateway", 502),
        _client_error("ServiceUnavailable", 503),
        _client_error("SlowDown", 503),
        _client_error("GatewayTimeout", 504),
        _client_error("RequestTimeout", 400),
    ],
    ids=lambda error: type(error).__name__ if not isinstance(error, ClientError) else error.response["Error"]["Code"],
)
def test_an_outage_is_a_503_a_job_is_retried_on(error):
    raised = s3_object_store._port_error("k", error)

    assert isinstance(raised, ObjectStoreUnavailableError)
    assert raised.status_code == 503
    assert "s3.internal" not in str(raised)


@pytest.mark.parametrize(
    "error",
    [
        _client_error("AccessDenied", 403),
        _client_error("InvalidAccessKeyId", 403),
        _client_error("SignatureDoesNotMatch", 403),
        _client_error("NoSuchBucket", 404),
        NoCredentialsError(),
        SSLError(endpoint_url="https://s3.internal", error="certificate verify failed"),
    ],
    ids=lambda error: type(error).__name__ if not isinstance(error, ClientError) else error.response["Error"]["Code"],
)
def test_what_retrying_wont_change_stays_a_plain_object_store_error(error):
    raised = s3_object_store._port_error("k", error)

    assert type(raised) is ObjectStoreError
    assert raised.status_code == 500


def test_a_missing_object_is_still_not_found():
    assert isinstance(s3_object_store._port_error("k", _client_error("NoSuchKey", 404)), ObjectNotFoundError)


# --- sources -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("1713700000000_a1b2_report.pdf", "legacy/1713700000000_a1b2_report.pdf"),
        ("sub/dir/x.docx", "legacy/sub/dir/x.docx"),
        ("legacy/x.pdf", None),
    ],
)
def test_a_path_recorded_under_data_dir_names_the_key_its_file_was_copied_to(store, tmp_path, relative, expected):
    source = str((tmp_path / "data").resolve() / relative)
    assert store.key_for_source(source) == expected


def test_a_path_under_data_dir_in_the_new_layout_names_that_key(store, tmp_path):
    key = original()
    assert store.key_for_source(str((tmp_path / "data").resolve() / key)) == key


def test_a_new_upload_s_source_is_its_key(store):
    key = original()
    assert store.source_for(key) == key


def test_without_a_data_dir_a_path_names_nothing(s3_session, tmp_path):
    store = S3ObjectStore(S3StoreSettings(bucket="b", endpoint_url=ENDPOINT, temp_dir=tmp_path), session=s3_session)
    assert store.key_for_source("/app/data/1713700000000_a1b2_report.pdf") is None


# --- settings ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [{"bucket": ""}, {"part_size": MIN_PART_BYTES - 1}, {"max_pool_connections": 0}, {"addressing_style": "dns"}],
    ids=["no-bucket", "part-too-small", "no-connection", "bad-addressing"],
)
def test_settings_refuse_what_s3_cannot_do(overrides):
    with pytest.raises(ValueError):
        S3StoreSettings(**{"bucket": "b", **overrides})


# --- this process's temporary directory --------------------------------------------------


def test_the_process_directory_is_made_once_per_process(tmp_path):
    first, second = process_temp_dir(tmp_path), process_temp_dir(tmp_path)

    assert first == second and first.is_dir()
    assert Path(f"{first}.lock").is_file()


def test_a_dead_process_s_directory_is_purged_and_a_live_one_kept(tmp_path):
    base = tmp_path / "openrag-object-store"
    base.mkdir()
    # A process that died: its lock file is there, unlocked.
    (base / "123-dead").mkdir()
    (base / "123-dead" / "left.pdf").write_bytes(b"x")
    (base / "123-dead.lock").touch()
    # A live one: its lock is held.
    (base / "456-live").mkdir()
    held = open(base / "456-live.lock", "w")  # noqa: SIM115 - closed below
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert purge_dead_process_dirs(base) == ["123-dead"]
    finally:
        held.close()

    assert not (base / "123-dead").exists() and not (base / "123-dead.lock").exists()
    assert (base / "456-live").is_dir()


def test_a_new_process_purges_what_a_dead_one_left(tmp_path, monkeypatch):
    base = tmp_path / "openrag-object-store"
    base.mkdir()
    (base / "123-dead").mkdir()
    (base / "123-dead.lock").touch()
    monkeypatch.setattr(s3_object_store, "_process_dirs", {})

    process_temp_dir(tmp_path)

    assert not (base / "123-dead").exists()


async def test_local_copies_land_in_the_process_directory_and_go(store):
    key = original(".docx")
    await store.put_bytes(key, b"PK local")

    async with store.local_copy(key) as path:
        assert path.parent == store._local_dir
        assert path.read_bytes() == b"PK local"
    assert local_files(store) == []


async def test_a_failed_download_leaves_no_file(store, monkeypatch):
    key = original()
    await store.put_bytes(key, b"x")

    def broken(bucket, key, filename, **kwargs):
        Path(filename).write_bytes(b"partial")
        raise ObjectStoreError("broken")

    monkeypatch.setattr(store._client, "download_file", broken)

    with pytest.raises(ObjectStoreError):
        async with store.local_copy(key):
            pass
    assert local_files(store) == []


async def test_the_stream_that_fails_on_a_small_write_sends_nothing(store, s3_client, bucket):
    key = original()
    with pytest.raises(StreamFailed):
        await store.put_stream(key, failing(b"partial", fail_after=3))
    assert s3_client.list_objects_v2(Bucket=bucket).get("KeyCount", 0) == 0


# --- the temporary disk gauge ------------------------------------------------------------


@pytest.fixture
def temp_gauge(monkeypatch) -> list[int]:
    published: list[int] = []
    monkeypatch.setattr(s3_object_store, "_temp_bytes", 0)
    monkeypatch.setattr(s3_object_store, "set_object_store_temp_bytes", lambda *, store, count: published.append(count))
    return published


async def test_a_local_copy_is_on_the_gauge_while_it_exists(store, temp_gauge):
    key = original()
    await store.put_bytes(key, b"0123456789")

    async with store.local_copy(key):
        assert temp_gauge == [10]

    assert temp_gauge == [10, 0]


async def test_a_spooled_write_is_on_the_gauge_until_it_is_sent(store, temp_gauge):
    data = os.urandom(MIN_PART_BYTES + 3 * 1024 * 1024)

    await store.put_stream(original(), chunks(data, size=1024 * 1024))

    assert max(temp_gauge) == len(data)
    assert temp_gauge[-1] == 0


async def test_a_spooled_write_that_fails_leaves_the_gauge_at_zero(store, temp_gauge):
    async def big_then_fails():
        async for chunk in chunks(os.urandom(MIN_PART_BYTES + 2 * 1024 * 1024), size=1024 * 1024):
            yield chunk
        raise StreamFailed("client went away")

    with pytest.raises(StreamFailed):
        await store.put_stream(original(), big_then_fails())

    assert max(temp_gauge) > 0 and temp_gauge[-1] == 0


# --- listing and sources -----------------------------------------------------------------


async def test_a_listing_reads_every_page(store, monkeypatch):
    written = sorted(original() for _ in range(3))
    for key in written:
        await store.put_bytes(key, b"x")
    list_page = store._client.list_objects_v2
    pages: list[int] = []

    def one_per_page(**params):
        page = list_page(**params, MaxKeys=1)
        pages.append(len(page.get("Contents", ())))
        return page

    monkeypatch.setattr(store._client, "list_objects_v2", one_per_page)

    assert sorted([item.key async for item in store.list_objects("originals")]) == written
    assert len(pages) >= 3


async def test_a_listing_skips_what_the_port_did_not_write(store, s3_client, bucket):
    s3_client.put_object(Bucket=bucket, Key="originals/not-a-key", Body=b"x")
    s3_client.put_object(Bucket=bucket, Key="originals-elsewhere/x.pdf", Body=b"x")
    key = original()
    await store.put_bytes(key, b"x")

    assert [item.key async for item in store.list_objects("originals")] == [key]


def test_an_object_copied_from_data_dir_is_named_by_its_key_and_its_old_path(store, tmp_path):
    data_dir = (tmp_path / "data").resolve()
    legacy = keys.legacy_key("1713700000000_a1b2_report.pdf")
    current = original()

    assert store.sources_for(legacy) == [legacy, str(data_dir / "1713700000000_a1b2_report.pdf")]
    assert store.sources_for(current) == [current, str(data_dir / current)]
    for key in (legacy, current):
        assert all(store.key_for_source(source) == key for source in store.sources_for(key))


def test_without_a_data_dir_an_object_is_named_by_its_key_only(s3_session, bucket, tmp_path):
    store = S3ObjectStore(S3StoreSettings(bucket=bucket, endpoint_url=ENDPOINT, region=REGION), session=s3_session)
    key = original()

    assert store.sources_for(key) == [key]
