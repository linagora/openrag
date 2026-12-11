"""The superseded-upload sweep, against an in-memory repository and store."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from core.utils.object_keys import legacy_key, markdown_sidecar_key, original_key, tmp_key, upload_key
from services.workers import superseded_upload_cleanup
from services.workers.superseded_upload_cleanup import sweep_superseded_uploads, watch_superseded_uploads

LEASE = datetime(2026, 1, 1, tzinfo=UTC)


class _Repository:
    def __init__(self, records: list[tuple[str, str]], *, failures: int = 0) -> None:
        self.records = dict(records)
        self.failures = failures
        self.claims = 0
        self.prefixes: list[str] = []

    async def claim_superseded_uploads(self, *, limit: int, source_prefix: str) -> list[tuple[str, str, datetime]]:
        self.claims += 1
        self.prefixes.append(source_prefix)
        if self.failures:
            self.failures -= 1
            raise ConnectionError("database restarting")
        return [(job_id, key, LEASE) for job_id, key in list(self.records.items())[:limit]]

    async def complete_superseded_upload(self, *, job_id: str, lease: datetime) -> None:
        assert lease == LEASE
        self.records.pop(job_id, None)


class _Store:
    """Names an upload by its key, as S3 does."""

    def __init__(self, *, hang_on: str | None = None) -> None:
        self.deleted: list[str] = []
        self.hang_on = hang_on

    def source_for(self, key: str) -> str:
        return key

    async def delete(self, key: str) -> None:
        if key == self.hang_on:
            await asyncio.Event().wait()
        self.deleted.append(key)


_UPLOAD_ID = "0" * 32
_KEYS = {
    "uploads": upload_key(_UPLOAD_ID, ".pdf"),
    "originals": original_key("p", "f", _UPLOAD_ID, ".pdf"),
    "tmp": tmp_key(".pdf"),
    "legacy": legacy_key("some/dir/file.pdf"),
    "sidecar": markdown_sidecar_key(upload_key(_UPLOAD_ID, ".pdf")),
    "unparseable": "not a key/../x",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "deleted"), [(kind, kind in {"uploads", "originals"}) for kind in _KEYS])
async def test_only_staged_uploads_and_originals_are_deleted_and_every_record_is_dropped(kind, deleted, tmp_path):
    # A tmp/ key belongs to an upload still being written, a legacy/ one can
    # alias an original the catalog serves, and a sidecar goes with its
    # original: none is the superseded job's to delete.
    repository = _Repository([("job", _KEYS[kind])])
    store = _Store()

    await sweep_superseded_uploads(repository, store)

    assert store.deleted == ([_KEYS[kind]] if deleted else [])
    assert repository.records == {}


@pytest.mark.asyncio
async def test_a_hanging_delete_keeps_its_record_and_lets_the_others_finish(monkeypatch, tmp_path):
    monkeypatch.setattr(superseded_upload_cleanup, "DELETE_TIMEOUT_SECONDS", 0.05)
    hanging = upload_key("1" * 32, ".pdf")
    repository = _Repository([("hangs", hanging), ("deletes", _KEYS["uploads"])])
    store = _Store(hang_on=hanging)

    await asyncio.wait_for(sweep_superseded_uploads(repository, store), timeout=5)

    assert store.deleted == [_KEYS["uploads"]]
    assert repository.records == {"hangs": hanging}


@pytest.mark.asyncio
async def test_the_watch_outlives_a_failed_round(monkeypatch, tmp_path):
    monkeypatch.setattr(superseded_upload_cleanup, "SWEEP_INTERVAL_SECONDS", 0)
    repository = _Repository([("job", _KEYS["uploads"])], failures=2)
    store = _Store()

    watch = asyncio.create_task(watch_superseded_uploads(repository, store))
    try:
        for _ in range(200):
            if store.deleted:
                break
            await asyncio.sleep(0)
        assert not watch.done()
        assert repository.claims >= 3
        assert store.deleted == [_KEYS["uploads"]]
    finally:
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)


@pytest.mark.asyncio
async def test_rows_are_matched_by_the_source_the_store_records(tmp_path, memory_object_store):
    # On the filesystem a row's source is the upload's path under the data
    # directory; on S3 (and in memory) it is the key itself. A prefix taken
    # from DATA_DIR would make the sweep miss an S3 row naming the key.
    from services.storage.fs_object_store import FsObjectStore

    for store, prefix in (
        (FsObjectStore(tmp_path / "data"), f"{(tmp_path / 'data').resolve()}/"),
        (memory_object_store, ""),
    ):
        repository = _Repository([])
        await sweep_superseded_uploads(repository, store)
        assert repository.prefixes == [prefix]


def test_a_store_whose_source_doesnt_end_with_the_key_is_refused():
    class _Elsewhere(_Store):
        def source_for(self, key: str) -> str:
            return f"s3://bucket/{key}?versionId=1"

    with pytest.raises(ValueError, match="doesn't end with its key"):
        superseded_upload_cleanup.source_prefix(_Elsewhere())
