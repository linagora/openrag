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


# --- file_url only when the original is kept (SAVE_UPLOADED_FILES) --------------------------


def _store(tmp_path):
    from services.storage.fs_object_store import FsObjectStore

    return FsObjectStore(tmp_path / "data")


def _kept_link(tmp_path, source: str, object_key: str | None = None) -> dict:
    from api.routers.user.source_links import original_may_be_kept

    store = _store(tmp_path)
    metadata = {"_id": "x", "source": source}
    if object_key is not None:
        metadata["object_key"] = object_key
    return build_document_source_link(metadata, _static, _chunk, lambda m: original_may_be_kept(store, m))


def test_an_upload_deleted_once_indexed_gets_no_file_url(tmp_path):
    from core.utils import object_keys

    for key in (object_keys.upload_key(object_keys.new_upload_id(), ".pdf"), object_keys.tmp_key(".pdf")):
        # A chunk named by its source only, and one that carries its key.
        for link in (_kept_link(tmp_path, _store(tmp_path).source_for(key)), _kept_link(tmp_path, "x.pdf", key)):
            assert "file_url" not in link and link["chunk_url"] == "https://host/extract/x"


def test_a_spreadsheet_uploaded_to_be_deleted_once_indexed_gets_no_file_url(tmp_path):
    from core.utils import object_keys

    # Its chunks name only the file name; their object_key says where the upload went.
    link = _kept_link(tmp_path, "report.xlsx", object_keys.upload_key(object_keys.new_upload_id(), ".xlsx"))
    assert "file_url" not in link


def test_a_kept_spreadsheet_gets_its_file_url(tmp_path):
    from core.utils import object_keys

    key = object_keys.original_key("p", "f", object_keys.new_upload_id(), ".xlsx")
    assert _kept_link(tmp_path, "report.xlsx", key)["file_url"] == "https://host/static/x"


def test_the_chunk_s_key_wins_over_its_source(tmp_path):
    from core.utils import object_keys

    store = _store(tmp_path)
    # A copy's chunks name the copy's own original; their source may still be the source's.
    kept_key = object_keys.original_key("p", "f", object_keys.new_upload_id(), ".pdf")
    deleted_source = store.source_for(object_keys.upload_key(object_keys.new_upload_id(), ".pdf"))
    assert _kept_link(tmp_path, deleted_source, kept_key)["file_url"] == "https://host/static/x"


def test_a_kept_original_gets_its_file_url(tmp_path):
    from core.utils import object_keys

    store = _store(tmp_path)
    for key in (
        object_keys.original_key("p", "f", object_keys.new_upload_id(), ".pdf"),
        object_keys.legacy_key("1713700000000_a1b2_report.pdf"),
    ):
        assert _kept_link(tmp_path, store.source_for(key))["file_url"] == "https://host/static/x"
        assert _kept_link(tmp_path, "x.pdf", key)["file_url"] == "https://host/static/x"


def test_a_source_the_store_cannot_map_keeps_its_file_url(tmp_path):
    # An older spreadsheet's chunks name only the file name and no key: /static reads the file's row.
    assert _kept_link(tmp_path, "report.xlsx")["file_url"] == "https://host/static/x"
