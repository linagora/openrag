"""Caller-supplied metadata must not be able to overwrite server-managed keys."""

from core.utils.consts import strip_protected_metadata


def test_dense_vector_fields_are_protected():
    # A metadata update re-upserts whole rows with the caller's metadata merged in.
    cleaned, removed = strip_protected_metadata(
        {"author": "alice", "vector": [0.1], "vector_bge_m3": [0.2], "source": "/etc/passwd"}
    )

    assert cleaned == {"author": "alice"}
    assert removed == ["source", "vector", "vector_bge_m3"]


def test_a_replace_keeps_what_the_caller_gave_the_file_and_nothing_that_described_the_old_bytes():
    from core.utils.consts import metadata_kept_on_replace

    stored = {
        # Given by the caller: kept.
        "created_at": "2024-03-01T00:00:00+00:00",
        "title": "Annual report",
        "relationship_id": "thread-7",
        "doc_rev": "3-abc",
        # The previous bytes: the server's upload keys, the parser's mimetype,
        # the language that skips detection, where index_url fetched them.
        "source": "/data/abc_report-v1.pdf",
        "object_key": "originals/p1/f1/old-upload.pdf",
        "filename": "report-v1.pdf",
        "original_filename": "report-v1.pdf",
        "file_size": "2.00 MB",
        "file_id": "f1",
        "content_sha256": "old-hash",
        "mimetype": "application/pdf",
        "language": "fr",
        "source_url": "https://example.com/report-v1.pdf",
        # Catalog columns, protected and internal keys.
        "partition": "p1",
        "indexed_at": "2024-03-01T00:05:00+00:00",
        "degraded_stages": ["captioning"],
        "_openrag_marker": "internal",
    }

    assert metadata_kept_on_replace(stored) == {
        "created_at": "2024-03-01T00:00:00+00:00",
        "title": "Annual report",
        "relationship_id": "thread-7",
        "doc_rev": "3-abc",
    }


def test_a_replace_of_a_file_with_no_stored_metadata_keeps_nothing():
    from core.utils.consts import metadata_kept_on_replace

    assert metadata_kept_on_replace(None) == {}
