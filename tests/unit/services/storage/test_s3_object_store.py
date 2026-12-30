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
import threading
import tracemalloc
import uuid
from pathlib import Path

import boto3
import botocore.config
import httpx
import pytest
from boto3.exceptions import RetriesExceededError
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    HTTPClientError,
    IncompleteReadError,
    NoCredentialsError,
    ProxyConnectionError,
    ReadTimeoutError,
    ResponseStreamingError,
    SSLError,
)
from core.utils import object_keys as keys
from core.utils.exceptions import (
    ObjectExistsError,
    ObjectNotFoundError,
    ObjectStoreError,
    ObjectStoreUnavailableError,
)
from core.utils.failure_kind import classify_failure
from object_store_conformance import ObjectStoreConformance, StreamFailed, chunks, failing, original
from s3transfer.exceptions import S3DownloadFailedError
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
    except ClientError as exc:
        # A server answered and refused the credentials: a setup error, never a skip.
        pytest.fail(f"The S3 server at {ENDPOINT} refused the test credentials: {exc}")
    except Exception as exc:  # noqa: BLE001 - any other failure means no server to test against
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
    KEEPS_SHA256 = False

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


async def test_the_metadata_is_stored_without_a_sha256(store, s3_client, bucket):
    key = original()
    info = await store.put_bytes(key, b"%PDF", {"filename": "rapport été.pdf"})

    head = s3_client.head_object(Bucket=bucket, Key=key)

    # Percent-encoded: S3 sends metadata as ASCII headers. No SHA-256: it is
    # known only once the stream is read, after S3 fixed the metadata (D21).
    assert head["Metadata"] == {"filename": "rapport%20%C3%A9t%C3%A9.pdf"}
    assert head["ContentType"] == "application/pdf"
    assert info.sha256 == hashlib.sha256(b"%PDF").hexdigest()
    assert (await store.stat(key)).sha256 is None


async def test_an_object_the_store_didnt_write_has_no_sha256(store, s3_client, bucket):
    key = keys.legacy_key("1713700000000_a1b2_report.pdf")
    s3_client.put_object(Bucket=bucket, Key=key, Body=b"copied from data_dir")

    info = await store.stat(key)

    assert (info.size, info.sha256, dict(info.metadata)) == (20, None, {})
    copied = await store.copy(key, original())
    assert copied.sha256 is None


async def test_a_large_write_is_one_multipart_upload_and_leaves_no_local_file(store, s3_client, bucket):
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


async def test_a_large_write_cancelled_while_streaming_leaves_nothing(store, s3_client, bucket):
    key = original()
    part_sent = asyncio.Event()

    async def big_then_hangs():
        yield os.urandom(MIN_PART_BYTES + 1)
        # A part is out once the next bytes come.
        yield b"x" * (1024 * 1024)
        part_sent.set()
        await asyncio.Event().wait()
        yield b"never"

    task = asyncio.create_task(store.put_stream(key, big_then_hangs()))
    await asyncio.wait_for(part_sent.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not await store.exists(key)
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []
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
    # A refusal: trying again won't delete it.
    assert not isinstance(raised.value, ObjectStoreUnavailableError)


async def test_a_delete_slowed_down_for_one_key_is_an_outage_naming_it(store, monkeypatch):
    slowed, gone = original(), original()
    for key in (slowed, gone):
        await store.put_bytes(key, b"x")
    real = store._client.delete_objects

    def slow_down_one(**kwargs):
        objects = [o for o in kwargs["Delete"]["Objects"] if o["Key"] != slowed]
        response = real(**{**kwargs, "Delete": {"Objects": objects, "Quiet": True}})
        return {**response, "Errors": [{"Key": slowed, "Code": "SlowDown"}]}

    monkeypatch.setattr(store._client, "delete_objects", slow_down_one)

    with pytest.raises(ObjectStoreUnavailableError) as raised:
        await store.delete_many([slowed, gone])

    assert raised.value.extra["keys"] == [slowed]
    assert classify_failure(raised.value).retryable
    assert await store.exists(slowed) and not await store.exists(gone)


async def test_a_delete_batch_slowed_down_is_an_outage_naming_its_keys(store, monkeypatch):
    batch = [original(), original()]

    def slow_down(**kwargs):
        raise _client_error("SlowDown", 503)

    monkeypatch.setattr(store._client, "delete_objects", slow_down)

    with pytest.raises(ObjectStoreUnavailableError) as raised:
        await store.delete_many(batch)

    assert raised.value.extra["keys"] == batch


async def test_an_outage_with_a_refusal_is_not_retryable(store, monkeypatch):
    refused, slowed = original(), original()

    def mixed(**kwargs):
        return {"Errors": [{"Key": refused, "Code": "AccessDenied"}, {"Key": slowed, "Code": "SlowDown"}]}

    monkeypatch.setattr(store._client, "delete_objects", mixed)

    with pytest.raises(ObjectStoreError) as raised:
        await store.delete_many([refused, slowed])

    assert not isinstance(raised.value, ObjectStoreUnavailableError)
    assert raised.value.extra["keys"] == [refused, slowed]


async def test_a_source_replaced_while_it_is_copied_fails_the_copy(store, s3_client, bucket, monkeypatch):
    src, dst = original(), original()
    await store.put_bytes(src, b"old bytes")
    real = store._client.copy

    def replaced_first(*args, **kwargs):
        # Between the HEAD that read the metadata and ETag, and the copy.
        s3_client.put_object(Bucket=bucket, Key=src, Body=b"new bytes, another size")
        return real(*args, **kwargs)

    monkeypatch.setattr(store._client, "copy", replaced_first)

    with pytest.raises(ObjectStoreError, match="replaced while it was copied"):
        await store.copy(src, dst)

    # No object whose metadata isn't its bytes'.
    assert not await store.exists(dst)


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


def _loopback_alias(endpoint: str) -> str | None:
    """The same server under its other loopback name, or None for any other host."""
    if "127.0.0.1" in endpoint:
        return endpoint.replace("127.0.0.1", "localhost")
    if "localhost" in endpoint:
        return endpoint.replace("localhost", "127.0.0.1")
    return None


async def test_a_presigned_url_names_the_endpoint_browsers_reach(s3_session, bucket, tmp_path):
    # Signing sends no request, so any host works, whatever the store's own endpoint.
    public = "https://files.example.test"
    store = make_store(s3_session, bucket, tmp_path, presign_endpoint_url=public)

    url = await store.presign_get(original(), 60)

    assert url.startswith(f"{public}/")


async def test_a_url_signed_for_the_public_endpoint_is_accepted_there(s3_session, bucket, tmp_path):
    # SigV4 signs the host: the URL is signed for the public endpoint, not
    # rewritten after signing, so the store accepts it when reached by that name.
    public = _loopback_alias(ENDPOINT)
    if public is None:
        pytest.skip("OPENRAG_TEST_S3_ENDPOINT has no second name to reach it by")
    store = make_store(s3_session, bucket, tmp_path, presign_endpoint_url=public)
    key = original()
    await store.put_bytes(key, b"%PDF public")

    url = await store.presign_get(key, 60)

    assert url.startswith(public)
    async with httpx.AsyncClient() as client:
        response = await client.get(url)
    assert response.status_code == 200 and response.content == b"%PDF public"


# --- errors ------------------------------------------------------------------------------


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
        _client_error("TooManyRequests", 429),
        _client_error("Throttling", 400),
        _client_error("RequestLimitExceeded", 400),
        # A 429 whatever its code says.
        _client_error("429", 429),
        _client_error("SomeOtherThrottle", 429),
        IncompleteReadError(actual_bytes=10, expected_bytes=100),
        ProxyConnectionError(proxy_url="http://proxy.internal:3128", error="refused"),
        HTTPClientError(error="connection broken"),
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


def test_a_download_that_kept_failing_is_an_outage():
    raised = s3_object_store._port_error("k", RetriesExceededError(ReadTimeoutError(**_ENDPOINT)))

    assert isinstance(raised, ObjectStoreUnavailableError)
    assert "s3.internal" not in str(raised)


def test_an_outage_fails_a_job_that_is_retried():
    failure = classify_failure(ObjectStoreUnavailableError("Object store unreachable for 'k'."))

    assert failure.retryable


async def test_a_full_temporary_disk_is_an_object_store_error_that_names_no_path(store, monkeypatch):
    key = original()
    await store.put_bytes(key, b"x")

    def disk_full(bucket, key, filename, **kwargs):
        raise OSError(28, "No space left on device", filename)

    monkeypatch.setattr(store._client, "download_file", disk_full)

    with pytest.raises(ObjectStoreError) as raised:
        async with store.local_copy(key):
            pass
    assert str(store._local_dir) not in str(raised.value) and key in str(raised.value)
    assert local_files(store) == []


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


def test_a_relative_path_recorded_by_1_1_7_or_earlier_names_its_legacy_key(store, tmp_path, monkeypatch):
    # Read against the working directory, as the filesystem store reads it.
    (tmp_path / "openrag").mkdir()
    monkeypatch.chdir(tmp_path / "openrag")
    for source in ("../data/1713700000000_a1b2_report.pdf", "../openrag/../data/1713700000000_a1b2_report.pdf"):
        assert store.key_for_source(source) == "legacy/1713700000000_a1b2_report.pdf"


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


async def test_a_large_write_uses_no_temporary_disk(store, temp_gauge, monkeypatch):
    real = store._client.upload_part
    seen: list[list[str]] = []

    def watched(**kwargs):
        seen.append(local_files(store))
        return real(**kwargs)

    monkeypatch.setattr(store._client, "upload_part", watched)

    await store.put_bytes(original(), b"x" * (MIN_PART_BYTES * 2 + 1))

    assert len(seen) == 3 and seen == [[], [], []]
    assert temp_gauge == []


# --- what the review of this adapter found ---------------------------------------------------


async def test_every_head_based_call_on_a_missing_bucket_is_an_error_not_a_missing_object(s3_session, tmp_path):
    store = make_store(s3_session, f"openrag-missing-{uuid.uuid4().hex[:8]}", tmp_path)
    key = original()

    async def local_copy():
        async with store.local_copy(key):
            pass

    for call in (store.exists(key), store.stat(key), store.copy(key, original(file_id="copy")), local_copy()):
        with pytest.raises(ObjectStoreError) as raised:
            await call
        assert not isinstance(raised.value, ObjectNotFoundError)
    assert local_files(store) == []


async def test_a_missing_key_in_a_bucket_asks_about_the_bucket_once(store, monkeypatch):
    asked: list[str] = []
    real = store._client.head_bucket

    def counted(**kwargs):
        asked.append(kwargs["Bucket"])
        return real(**kwargs)

    monkeypatch.setattr(store._client, "head_bucket", counted)

    for _ in range(3):
        assert not await store.exists(original())
    with pytest.raises(ObjectNotFoundError):
        await store.stat(original())

    assert len(asked) == 1


async def test_a_bucket_that_may_not_be_asked_about_leaves_a_missing_key_missing(store, monkeypatch):
    def forbidden(**kwargs):
        raise _client_error("403", 403)

    monkeypatch.setattr(store._client, "head_bucket", forbidden)

    with pytest.raises(ObjectNotFoundError):
        await store.stat(original())


async def test_an_outage_asking_about_the_bucket_is_retryable_and_asked_again(store, monkeypatch):
    asked: list[str] = []
    real = store._client.head_bucket

    def unavailable_once(**kwargs):
        asked.append(kwargs["Bucket"])
        if len(asked) == 1:
            raise _client_error("503", 503)
        return real(**kwargs)

    monkeypatch.setattr(store._client, "head_bucket", unavailable_once)

    # Neither "missing" nor "there": the key's answer can't be trusted yet.
    with pytest.raises(ObjectStoreUnavailableError):
        await store.exists(original())
    assert not await store.exists(original())
    assert not await store.exists(original())

    assert len(asked) == 2


async def test_a_local_copy_cancelled_while_it_downloads_leaves_no_file(store, monkeypatch):
    key = original()
    await store.put_bytes(key, b"x")
    downloading, finish = threading.Event(), threading.Event()

    def slow(bucket, key, filename, **kwargs):
        Path(filename).write_bytes(b"x" * 1024)
        downloading.set()
        finish.wait(10)

    monkeypatch.setattr(store._client, "download_file", slow)

    async def copy():
        async with store.local_copy(key):
            pytest.fail("the copy was cancelled before it was handed over")

    task = asyncio.create_task(copy())
    try:
        # Cancelled mid-download, or the test proves nothing.
        assert await asyncio.to_thread(downloading.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert local_files(store) == []


async def test_a_local_copy_removed_while_cancelled_leaves_the_gauge_at_zero(store, temp_gauge, monkeypatch):
    key = original()
    await store.put_bytes(key, b"abc")
    removing, finish = threading.Event(), threading.Event()
    real = s3_object_store._remove

    def slow_remove(path):
        removing.set()
        finish.wait(10)
        real(path)

    async def copy():
        async with store.local_copy(key):
            monkeypatch.setattr(s3_object_store, "_remove", slow_remove)

    task = asyncio.create_task(copy())
    try:
        assert await asyncio.to_thread(removing.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert local_files(store) == []
    assert temp_gauge[-1] == 0


async def test_parts_go_out_while_the_stream_is_read(store, s3_client, bucket, monkeypatch):
    real = store._client.upload_part
    sent: list[int] = []

    def counted(**kwargs):
        sent.append(kwargs["PartNumber"])
        return real(**kwargs)

    monkeypatch.setattr(store._client, "upload_part", counted)
    part = b"p" * MIN_PART_BYTES
    sent_before_the_end: list[int] = []

    async def stream():
        for _ in range(3):
            yield part
        sent_before_the_end.extend(sent)
        yield b"tail"

    key = original()
    info = await store.put_stream(key, stream())

    # Two full parts were sent before the stream ended, not after.
    assert sent_before_the_end == [1, 2]
    data = part * 3 + b"tail"
    assert info.size == len(data) and info.sha256 == hashlib.sha256(data).hexdigest()
    assert s3_client.get_object(Bucket=bucket, Key=key)["Body"].read() == data


async def test_a_large_chunk_is_stored_whole(store, s3_client, bucket):
    data = os.urandom(MIN_PART_BYTES * 2 + 3)
    key = original()

    info = await store.put_bytes(key, data)

    assert info.size == len(data) and info.sha256 == hashlib.sha256(data).hexdigest()
    assert s3_client.get_object(Bucket=bucket, Key=key)["Body"].read() == data


async def test_a_legacy_name_with_a_long_suffix_gets_a_local_copy(store):
    key = keys.legacy_key("a." + "b" * 230)
    await store.put_bytes(key, b"text")

    async with store.local_copy(key) as path:
        assert path.read_bytes() == b"text"
        assert len(path.name) <= 255


def test_the_process_directory_is_owner_only(store):
    assert store._local_dir.stat().st_mode & 0o777 == 0o700


async def test_a_signed_url_is_at_most_seven_days(store):
    key = original()
    assert await store.presign_get(key, 7 * 24 * 3600)
    with pytest.raises(ValueError, match="seven days"):
        await store.presign_get(key, 7 * 24 * 3600 + 1)


def test_the_retry_budget_counts_the_first_try(s3_session, bucket, tmp_path):
    store = make_store(s3_session, bucket, tmp_path, max_attempts=1)
    assert store._client.meta.config.retries == {"mode": "adaptive", "total_max_attempts": 1}
    with pytest.raises(ValueError):
        S3StoreSettings(bucket=bucket, max_attempts=0)


def test_a_read_chunk_size_must_be_positive(s3_session, bucket, tmp_path):
    with pytest.raises(ValueError):
        S3ObjectStore(S3StoreSettings(bucket=bucket), session=s3_session, chunk_size=0)


def test_a_relative_source_without_a_working_directory_names_nothing(store, monkeypatch):
    def no_cwd():
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(os, "getcwd", no_cwd)

    assert store.key_for_source("../data/report.pdf") is None


@pytest.mark.parametrize(("status", "outage"), [(507, True), (500, True), (599, True), (501, False), (403, False)])
def test_any_5xx_but_501_is_an_outage(status, outage):
    error = s3_object_store._port_error("k", _client_error(str(status), status))
    assert isinstance(error, ObjectStoreUnavailableError) is outage


def test_a_directory_that_could_not_be_removed_keeps_its_lock_file(tmp_path, monkeypatch):
    base = tmp_path / "base"
    (base / "dead").mkdir(parents=True)
    (base / "dead.lock").touch()
    monkeypatch.setattr(s3_object_store.shutil, "rmtree", lambda *args, **kwargs: None)

    assert purge_dead_process_dirs(base) == []
    assert (base / "dead.lock").exists()


async def test_a_download_of_an_object_that_changed_is_an_object_store_error(store, monkeypatch):
    key = original()
    await store.put_bytes(key, b"x")

    def changed(*args, **kwargs):
        # As s3transfer raises it when a ranged GET's ETag check fails.
        try:
            raise _client_error("PreconditionFailed", 412)
        except ClientError:
            raise S3DownloadFailedError("Contents of stored object changed during download") from None

    monkeypatch.setattr(store._client, "download_file", changed)

    with pytest.raises(ObjectStoreError, match="PreconditionFailed"):
        async with store.local_copy(key):
            pass
    assert local_files(store) == []


def test_a_relative_temp_root_is_resolved_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = process_temp_dir("scratch")
    assert directory.is_absolute() and directory.is_relative_to(tmp_path)


async def test_a_transfer_doesn_t_hold_short_calls_back(s3_session, bucket, tmp_path, monkeypatch):
    store = make_store(s3_session, bucket, tmp_path, max_pool_connections=1)
    big, small = original(), original()
    await store.put_bytes(big, b"x")
    await store.put_bytes(small, b"y")
    downloading, finish = threading.Event(), threading.Event()

    def slow(bucket, key, filename, **kwargs):
        downloading.set()
        finish.wait(10)
        Path(filename).write_bytes(b"x")

    monkeypatch.setattr(store._client, "download_file", slow)

    async def copy():
        async with store.local_copy(big):
            pass

    task = asyncio.create_task(copy())
    try:
        assert await asyncio.to_thread(downloading.wait, 10)
        # The download holds the only transfer thread: the HEAD has its own.
        assert (await asyncio.wait_for(store.stat(small), 5)).size == 1
    finally:
        finish.set()
    await task


async def test_no_checksum_is_sent_unless_the_store_asks(store):
    sent: list[dict] = []
    store._client.meta.events.register("before-send.s3.*", lambda request, **kwargs: sent.append(dict(request.headers)))

    await store.put_bytes(original(), b"small")
    await store.put_bytes(original(), b"x" * (MIN_PART_BYTES + 1))

    assert sent
    for headers in sent:
        names = {str(name).lower() for name in headers}
        assert not {name for name in names if name.startswith("x-amz-checksum-")}
        assert "x-amz-trailer" not in names and "x-amz-sdk-checksum-algorithm" not in names


@pytest.mark.parametrize("size", [5, MIN_PART_BYTES + 1])
async def test_the_store_refuses_a_body_changed_on_the_way(store, size):
    """Each request, a part's too, is signed with the SHA-256 of its body, which the store checks."""

    def change(request, **kwargs):
        request.body = b"Z" * int(request.headers["Content-Length"])

    for operation in ("PutObject", "UploadPart"):
        store._client.meta.events.register(f"before-send.s3.{operation}", change)
    key = original()

    with pytest.raises(ObjectStoreError, match="XAmzContentSHA256Mismatch"):
        await store.put_bytes(key, b"x" * size)
    assert not await store.exists(key)


@pytest.mark.parametrize("size", [5, MIN_PART_BYTES + 1])
async def test_a_write_if_absent_never_replaces_an_object(store, s3_client, bucket, size):
    key = original()
    info = await store.put_stream(key, chunks(b"x" * size, 64 * 1024), {"filename": "a.pdf"}, if_absent=True)
    assert (info.size, (await store.stat(key)).metadata) == (size, {"filename": "a.pdf"})

    with pytest.raises(ObjectExistsError):
        await store.put_stream(key, chunks(b"y" * (size + 1), 64 * 1024), if_absent=True)

    assert (await store.stat(key)).size == size
    # The parts of the refused upload are gone too.
    assert not s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads")


@pytest.mark.parametrize(("size", "operation"), [(5, "put_object"), (MIN_PART_BYTES + 1, "complete_multipart_upload")])
async def test_a_store_without_conditional_writes_gets_a_plain_one(store, monkeypatch, size, operation):
    real, conditions = getattr(store._client, operation), []

    def not_implemented(**kwargs):
        conditions.append(kwargs.get("IfNoneMatch"))
        if "IfNoneMatch" in kwargs:
            raise _client_error("NotImplemented", 501)
        return real(**kwargs)

    monkeypatch.setattr(store._client, operation, not_implemented)
    key = original()

    await store.put_stream(key, chunks(b"x" * size, 64 * 1024), if_absent=True)

    assert conditions == ["*", None]
    assert (await store.stat(key)).size == size


async def test_a_bucket_error_other_than_a_refusal_is_raised_and_asked_again(store, monkeypatch):
    asked: list[str] = []
    real = store._client.head_bucket

    def bad_request_once(**kwargs):
        asked.append(kwargs["Bucket"])
        if len(asked) == 1:
            raise _client_error("400", 400)
        return real(**kwargs)

    monkeypatch.setattr(store._client, "head_bucket", bad_request_once)

    # It says nothing about the key: neither missing nor there.
    with pytest.raises(ObjectStoreError) as raised:
        await store.exists(original())
    assert not isinstance(raised.value, ObjectNotFoundError | ObjectStoreUnavailableError)
    assert not await store.exists(original())
    assert len(asked) == 2


async def test_a_download_outage_survives_a_file_that_cannot_be_removed(store, monkeypatch):
    key = original()
    await store.put_bytes(key, b"x")

    def slow_down(bucket, key, filename, **kwargs):
        Path(filename).write_bytes(b"part")
        raise _client_error("SlowDown", 503)

    real_unlink = Path.unlink

    def stuck(path, *args, **kwargs):
        if path.parent == store._local_dir:
            raise PermissionError(13, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(store._client, "download_file", slow_down)
    monkeypatch.setattr(Path, "unlink", stuck)

    with pytest.raises(ObjectStoreUnavailableError):
        async with store.local_copy(key):
            pass


async def test_a_multipart_upload_whose_part_fails_is_aborted(store, s3_client, bucket, monkeypatch):
    key = original()
    real = store._client.upload_part
    parts: list[int] = []

    def second_part_fails(**kwargs):
        parts.append(kwargs["PartNumber"])
        if len(parts) == 2:
            raise _client_error("InternalError", 500)
        return real(**kwargs)

    monkeypatch.setattr(store._client, "upload_part", second_part_fails)

    with pytest.raises(ObjectStoreUnavailableError):
        await store.put_bytes(key, os.urandom(MIN_PART_BYTES * 2 + 1))

    # A part reached the bucket: the upload was aborted, nothing is left.
    assert len(parts) >= 2
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []
    assert not await store.exists(key)
    assert local_files(store) == []


async def test_a_multipart_upload_cancelled_before_the_stream_ends_leaves_nothing(
    store, s3_client, bucket, monkeypatch
):
    key = original()
    real = store._client.upload_part
    sending, finish = threading.Event(), threading.Event()

    def held(**kwargs):
        sending.set()
        finish.wait(10)
        return real(**kwargs)

    monkeypatch.setattr(store._client, "upload_part", held)

    task = asyncio.create_task(store.put_bytes(key, os.urandom(MIN_PART_BYTES * 2 + 1)))
    try:
        assert await asyncio.to_thread(sending.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The stream wasn't read whole: the upload is aborted.
    assert not await store.exists(key)
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []


async def test_a_multipart_upload_cancelled_once_the_stream_is_read_completes(store, s3_client, bucket, monkeypatch):
    key = original()
    data = os.urandom(MIN_PART_BYTES + 1)
    real = store._client.complete_multipart_upload
    completing, finish = threading.Event(), threading.Event()

    def held(**kwargs):
        completing.set()
        finish.wait(10)
        return real(**kwargs)

    monkeypatch.setattr(store._client, "complete_multipart_upload", held)

    task = asyncio.create_task(store.put_bytes(key, data))
    try:
        assert await asyncio.to_thread(completing.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The stream was read whole: the write completes, then the cancel is raised.
    assert s3_client.get_object(Bucket=bucket, Key=key)["Body"].read() == data
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []


async def test_a_store_used_in_a_forked_child_fails_instead_of_hanging(store, monkeypatch):
    monkeypatch.setattr(store, "_pid", os.getpid() + 1)

    with pytest.raises(ObjectStoreError, match="another process"):
        await store.exists(original())


async def test_a_closed_store_releases_its_pools(s3_session, bucket, tmp_path):
    store = make_store(s3_session, bucket, tmp_path)
    assert not await store.exists(original())

    store.close()

    with pytest.raises(RuntimeError):
        await store.exists(original())


async def test_a_presign_that_fails_is_an_object_store_error(store, monkeypatch):
    def no_credentials(*args, **kwargs):
        raise NoCredentialsError()

    monkeypatch.setattr(store._client, "generate_presigned_url", no_credentials)

    with pytest.raises(ObjectStoreError) as raised:
        await store.presign_get(original(), 60)
    assert type(raised.value) is ObjectStoreError


def test_a_lock_another_purge_holds_for_a_moment_takes_a_new_name(tmp_path, monkeypatch):
    base = tmp_path / "openrag-object-store"
    base.mkdir()
    real = fcntl.flock
    refused: list[int] = []

    def busy_once(fd, operation):
        if not refused:
            refused.append(fd.fileno())
            raise BlockingIOError("held by another process's purge")
        return real(fd, operation)

    monkeypatch.setattr(s3_object_store.fcntl, "flock", busy_once)

    name, lock = s3_object_store._locked_name(base)
    try:
        assert (base / f"{name}.lock").is_file() and refused
    finally:
        lock.close()


def test_a_forked_child_exiting_leaves_its_parent_s_directory(tmp_path):
    directory = tmp_path / "123-parent"
    directory.mkdir()
    lock = open(tmp_path / "123-parent.lock", "w")  # noqa: SIM115 - closed below
    try:
        s3_object_store._remove_process_dir(directory, lock, os.getpid() + 1)
        assert directory.is_dir()
        s3_object_store._remove_process_dir(directory, lock, os.getpid())
        assert not directory.exists()
    finally:
        lock.close()


# --- part sizes, and cancels around a multipart upload -------------------------------------

P = MIN_PART_BYTES


@pytest.mark.parametrize(
    ("pieces", "put_objects", "part_sizes"),
    [
        pytest.param([], 1, [], id="empty"),
        pytest.param([0, 0], 1, [], id="empty-chunks"),
        pytest.param([P], 1, [], id="one-part"),
        pytest.param([P // 2, 0, P - P // 2], 1, [], id="one-part-in-chunks"),
        pytest.param([2 * P], 0, [P, P], id="two-parts"),
        pytest.param([P, 1], 0, [P, 1], id="one-part-and-a-byte"),
    ],
)
async def test_where_a_write_splits_into_parts(store, s3_client, bucket, monkeypatch, pieces, put_objects, part_sizes):
    key, data = original(), os.urandom(sum(pieces))
    puts, parts = [], []
    real_put, real_part = store._client.put_object, store._client.upload_part

    def put(**kwargs):
        puts.append(len(kwargs["Body"]))
        return real_put(**kwargs)

    def part(**kwargs):
        parts.append(len(kwargs["Body"]))
        return real_part(**kwargs)

    monkeypatch.setattr(store._client, "put_object", put)
    monkeypatch.setattr(store._client, "upload_part", part)

    async def stream():
        start = 0
        for size in pieces:
            yield data[start : start + size]
            start += size

    info = await store.put_stream(key, stream())

    assert (len(puts), parts) == (put_objects, part_sizes)
    assert info.sha256 == hashlib.sha256(data).hexdigest()
    assert s3_client.get_object(Bucket=bucket, Key=key)["Body"].read() == data


def test_a_part_grows_by_the_part_size_every_thousand_parts():
    base = 8 * 1024 * 1024
    sizes = [s3_object_store._part_size(base, n) for n in (1, 1000, 1001, 2001, 10_000)]

    assert sizes == [base, base, 2 * base, 3 * base, 10 * base]
    # S3's 10,000 parts hold 55,000 part sizes: about 430 GiB with 8 MiB parts.
    assert sum(s3_object_store._part_size(base, n) for n in range(1, 10_001)) == 55_000 * base
    assert s3_object_store._part_size(1024**3, 10_000) == 5 * 1024**3


async def test_parts_grow_as_the_write_goes_on(store, s3_client, bucket, monkeypatch):
    monkeypatch.setattr(s3_object_store, "_PARTS_PER_STEP", 2)
    key, data = original(), os.urandom(4 * P + 1)
    real = store._client.upload_part
    sizes: list[int] = []

    def part(**kwargs):
        sizes.append(len(kwargs["Body"]))
        return real(**kwargs)

    monkeypatch.setattr(store._client, "upload_part", part)

    await store.put_stream(key, chunks(data, size=256 * 1024))

    assert sizes == [P, P, 2 * P, 1]
    assert s3_client.get_object(Bucket=bucket, Key=key)["Body"].read() == data


async def test_a_stream_too_large_for_s3_s_parts_fails_before_the_last(store, s3_client, bucket, monkeypatch):
    monkeypatch.setattr(s3_object_store, "_MAX_PARTS", 2)
    fits, too_large = original(), original()

    await store.put_bytes(fits, os.urandom(2 * P))
    with pytest.raises(ObjectStoreError, match="parts hold"):
        await store.put_bytes(too_large, os.urandom(2 * P + 1))

    assert await store.exists(fits)
    assert not await store.exists(too_large)
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []


async def test_a_write_holds_one_part_in_memory(store):
    async def stream():
        for _ in range(4 * P // (256 * 1024)):
            yield os.urandom(256 * 1024)

    tracemalloc.start()
    try:
        await store.put_stream(original(), stream())
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # A part, and the chunk being read: no copy of the part beside it.
    assert peak < 1.5 * P


async def test_a_part_s_refusal_stays_a_plain_object_store_error(store, s3_client, bucket, monkeypatch):
    def refused(**kwargs):
        raise _client_error("AccessDenied", 403)

    monkeypatch.setattr(store._client, "upload_part", refused)

    with pytest.raises(ObjectStoreError) as raised:
        await store.put_bytes(original(), os.urandom(P + 1))

    assert not isinstance(raised.value, ObjectStoreUnavailableError)
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []


async def test_a_cancel_while_s3_opens_the_upload_leaves_nothing(store, s3_client, bucket, monkeypatch):
    key = original()
    real = store._client.create_multipart_upload
    opening, finish = threading.Event(), threading.Event()

    def held(**kwargs):
        opening.set()
        finish.wait(10)
        return real(**kwargs)

    monkeypatch.setattr(store._client, "create_multipart_upload", held)

    task = asyncio.create_task(store.put_bytes(key, os.urandom(P + 1)))
    try:
        assert await asyncio.to_thread(opening.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    # S3 opened the upload; the caller never had its id, and it is aborted.
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []


async def test_a_cancel_while_a_failed_write_is_aborted_is_raised(store, s3_client, bucket, monkeypatch):
    key = original()
    real = store._client.abort_multipart_upload
    aborting, finish = threading.Event(), threading.Event()

    def held(**kwargs):
        aborting.set()
        finish.wait(10)
        return real(**kwargs)

    monkeypatch.setattr(store._client, "abort_multipart_upload", held)

    # A part goes out, then the stream fails.
    data = os.urandom(P + 1)
    task = asyncio.create_task(store.put_stream(key, failing(data, fail_after=len(data))))
    try:
        assert await asyncio.to_thread(aborting.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled()
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []


async def test_a_cancelled_local_copy_stays_cancelled_when_its_removal_fails(store, temp_gauge, monkeypatch):
    key = original()
    await store.put_bytes(key, b"abc")
    entered = asyncio.Event()

    def refused(path):
        raise PermissionError(13, "Permission denied")

    async def copy():
        async with store.local_copy(key):
            monkeypatch.setattr(s3_object_store, "_remove", refused)
            entered.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(copy())
    waiting = asyncio.create_task(entered.wait())
    try:
        # The body entered, or the copy failed first: its error, not a hang.
        await asyncio.wait({task, waiting}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if not entered.is_set():
            await asyncio.wait_for(task, 0.1)
            pytest.fail("the copy never entered its body")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        waiting.cancel()
        task.cancel()

    # The file stayed, and so did its bytes on the gauge.
    assert len(local_files(store)) == 1
    assert temp_gauge[-1] == 3


async def test_a_local_copy_whose_removal_fails_is_an_error(store, temp_gauge, monkeypatch):
    key = original()
    await store.put_bytes(key, b"abc")

    def refused(path):
        raise PermissionError(13, "Permission denied")

    with pytest.raises(ObjectStoreError, match="Local disk error"):
        async with store.local_copy(key):
            monkeypatch.setattr(s3_object_store, "_remove", refused)

    assert temp_gauge[-1] == 3


@pytest.mark.parametrize(
    ("method", "transfer"),
    [
        pytest.param("put_object", True, id="small-write"),
        pytest.param("upload_part", True, id="part"),
        pytest.param("copy", True, id="copy"),
        pytest.param("download_file", True, id="download"),
        pytest.param("create_multipart_upload", False, id="open-upload"),
        pytest.param("complete_multipart_upload", False, id="complete-upload"),
        pytest.param("head_object", False, id="head"),
    ],
)
async def test_each_call_runs_on_its_pool(store, monkeypatch, method, transfer):
    threads: list[str] = []
    real = getattr(store._client, method)

    def watched(*args, **kwargs):
        threads.append(threading.current_thread().name)
        return real(*args, **kwargs)

    monkeypatch.setattr(store._client, method, watched)
    src = original()
    await store.put_bytes(src, b"x")
    await store.put_bytes(original(), os.urandom(P + 1))
    await store.copy(src, original())
    async with store.local_copy(src):
        pass

    assert threads
    # Whole-object transfers on their own pool, short calls on the other.
    assert {name.startswith("s3-object-store-transfer") for name in threads} == {transfer}


@pytest.mark.parametrize("failing_call", ["upload_part", "complete_multipart_upload"])
async def test_a_write_that_fails_once_the_stream_is_read_leaves_no_parts(
    store, s3_client, bucket, monkeypatch, failing_call
):
    key = original()
    real = getattr(store._client, failing_call)

    def last_fails(**kwargs):
        # The last part (part 2), or the completion.
        if failing_call == "complete_multipart_upload" or kwargs["PartNumber"] == 2:
            raise _client_error("AccessDenied", 403)
        return real(**kwargs)

    monkeypatch.setattr(store._client, failing_call, last_fails)

    with pytest.raises(ObjectStoreError):
        await store.put_bytes(key, os.urandom(P + 1))

    assert not await store.exists(key)
    assert s3_client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []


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
