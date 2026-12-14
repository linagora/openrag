"""Regression test for #370 — document source-link building.

These tests exercise the real ``build_document_source_link`` helper used by
``api/routers/user/chat.py::__prepare_sources``. The helper lives in the
import-light ``api/routers/user/source_links`` module so it can be tested
without importing ``chat.py`` (which pulls in Ray, the audio loaders, and
the OpenAI SDK).

Covered:
- ``Path(source)`` must not crash when ``source`` is missing/None (the #370 bug).
- ``file_url`` must be omitted when there is no filename, and present and
  URL-encoded when there is.
- The chunk's metadata is nested under ``chunk``; server-computed fields and
  retrieval scores stay at the top level and cannot be spoofed from metadata.
"""

from api.routers.user.source_links import build_document_source_link


def _static(extract_id) -> str:
    # Authorized download is keyed by chunk id, not a raw filename.
    return f"https://host/static/{extract_id}"


def _chunk(extract_id) -> str:
    return f"https://host/extract/{extract_id}"


def _build(doc_metadata: dict) -> dict:
    return build_document_source_link(doc_metadata, _static, _chunk)


def test_missing_source_key_does_not_crash_and_omits_file_url():
    link = _build({"_id": "x"})
    assert link["source_type"] == "document"
    assert "file_url" not in link
    assert link["chunk_url"] == "https://host/extract/x"


def test_none_source_value_omits_file_url():
    link = _build({"_id": "x", "source": None})
    assert "file_url" not in link


def test_empty_source_value_omits_file_url():
    link = _build({"_id": "x", "source": ""})
    assert "file_url" not in link


def test_file_url_keyed_by_chunk_id_when_source_present():
    # A chunk with a source gets a download URL keyed by its id (not the raw
    # filename), so the URL never leaks an unguarded filesystem path.
    link = _build({"_id": "42", "source": "/srv/data/my doc.pdf"})
    assert link["file_url"] == "https://host/static/42"


def test_file_url_independent_of_source_basename():
    link = _build({"_id": "7", "source": "/srv/data/doc.pdf"})
    assert link["file_url"] == "https://host/static/7"


def test_metadata_is_nested_under_chunk_and_passed_through_whole():
    link = _build({"_id": "x", "source": "doc.pdf", "author": "alice"})
    assert link["chunk"] == {"_id": "x", "source": "doc.pdf", "author": "alice"}
    assert link["chunk_url"] == "https://host/extract/x"
    # Nothing from the chunk leaks back out to the top level.
    assert set(link) == {"source_type", "chunk", "chunk_url", "file_url"}


def test_retrieval_scores_sit_beside_the_chunk_not_inside_it():
    """Scores describe how *this* query ranked the chunk, not the chunk itself --
    the same chunk retrieved by another query scores differently."""
    link = _build({"_id": "x", "source": "doc.pdf", "rerank_score": 0.64})

    assert link["rerank_score"] == 0.64
    assert "rerank_score" not in link["chunk"]


def test_score_absent_when_no_reranker_ran():
    link = _build({"_id": "x", "source": "doc.pdf"})
    assert "rerank_score" not in link


def test_metadata_cannot_override_authoritative_source_fields():
    link = _build(
        {
            "_id": "42",
            "source": "diagram.png",
            "file_url": "https://attacker.example/file",
            "chunk_url": "https://attacker.example/chunk",
            "source_type": "web",
        }
    )

    assert link["source_type"] == "document"
    assert link["file_url"] == "https://host/static/42"
    assert link["chunk_url"] == "https://host/extract/42"
    # Also scrubbed from the nested dict: a client reading `chunk["file_url"]`
    # must not get the attacker value the top level already rejected.
    assert not {"source_type", "chunk_url", "file_url"} & set(link["chunk"])


def test_metadata_file_url_is_removed_when_source_is_missing():
    link = _build({"_id": "42", "file_url": "https://attacker.example/file"})

    assert "file_url" not in link


def test_the_store_key_is_not_handed_to_the_client():
    # The server's handle on the file; a client gets it through file_url.
    link = _build({"_id": "x", "source": "/data/originals/a/b/c.pdf", "object_key": "originals/a/b/c.pdf"})
    assert "object_key" not in link["chunk"] and "object_key" not in link
    assert link["chunk"]["source"] == "/data/originals/a/b/c.pdf"


# --- file_url only when /static serves the file's original ----------------------------------


def _store(tmp_path):
    from services.storage.fs_object_store import FsObjectStore

    return FsObjectStore(tmp_path / "data")


async def _served(store, record, partition="p", file_id="f") -> bool:
    from api.routers.user.source_links import original_is_served

    return await original_is_served(store, record, partition=partition, file_id=file_id)


async def test_a_kept_original_is_served(tmp_path):
    from core.utils import object_keys

    store = _store(tmp_path)
    for key in (
        object_keys.original_key("p", "f", object_keys.new_upload_id(), ".pdf"),
        object_keys.legacy_key("1713700000000_a1b2_report.pdf"),
    ):
        await store.put_bytes(key, b"%PDF")
        assert await _served(store, {"object_key": key, "source": store.source_for(key)})
        # A row written before the key was recorded names its file by its source.
        assert await _served(store, {"source": store.source_for(key)})


async def test_a_kept_spreadsheet_is_served_by_its_row_s_key(tmp_path):
    from core.utils import object_keys

    store = _store(tmp_path)
    key = object_keys.original_key("p", "f", object_keys.new_upload_id(), ".xlsx")
    await store.put_bytes(key, b"PK")
    # Its chunks name only the file name as source: the row's key says where it is.
    assert await _served(store, {"object_key": key, "source": "report.xlsx"})


async def test_an_upload_deleted_once_indexed_is_not_served_even_before_it_is_gone(tmp_path):
    from core.utils import object_keys

    store = _store(tmp_path)
    for key in (object_keys.upload_key(object_keys.new_upload_id(), ".pdf"), object_keys.tmp_key(".pdf")):
        assert not await _served(store, {"object_key": key})
        await store.put_bytes(key, b"%PDF")
        assert not await _served(store, {"object_key": key})


async def test_an_older_upload_deleted_once_indexed_is_not_served(tmp_path):
    from core.utils import object_keys

    store = _store(tmp_path)
    # Stored directly under DATA_DIR before the store, then deleted once indexed.
    source = store.source_for(object_keys.legacy_key("1713700000000_a1b2_report.pdf"))
    assert not await _served(store, {"source": source})


async def test_a_copy_naming_its_source_s_original_is_not_served(tmp_path):
    from core.utils import object_keys

    store = _store(tmp_path)
    # A copy made as its source was deleted names the source's original: /static refuses it.
    key = object_keys.original_key("p", "source", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(key, b"%PDF")
    assert not await _served(store, {"object_key": key}, file_id="copy")
    assert await _served(store, {"object_key": key}, file_id="source")


async def test_a_file_without_a_row_or_a_key_is_not_served(tmp_path):
    store = _store(tmp_path)
    assert not await _served(store, None)
    assert not await _served(store, {"filename": "report.pdf"})
    assert not await _served(store, {"object_key": "../escape.pdf"})


def test_file_url_follows_original_kept():
    assert _build_kept({"_id": "x", "source": "a.pdf"}, True)["file_url"] == "https://host/static/x"
    link = _build_kept({"_id": "x", "source": "a.pdf"}, False)
    assert "file_url" not in link and link["chunk_url"] == "https://host/extract/x"


def _build_kept(doc_metadata: dict, kept: bool) -> dict:
    return build_document_source_link(doc_metadata, _static, _chunk, lambda _metadata: kept)
