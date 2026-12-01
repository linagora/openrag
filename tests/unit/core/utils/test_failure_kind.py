"""``classify_failure``: what an indexing failure was, and whether a retry can help (#1536)."""

from __future__ import annotations

import pytest
from core.utils.exceptions import (
    EmbeddingAPIError,
    EmbeddingConnectionError,
    EmbeddingTimeoutError,
    NoIndexableContentError,
    PipelineError,
    VDBInsertError,
)
from core.utils.failure_kind import RETRYABLE_STATUS_CODES, FailureKind, classify_failure


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        # 27/11: Milvus refused writes for its rate limit (the adapter raises a 503).
        (VDBInsertError("rate limit exceeded[rate=0]", status_code=503), FailureKind("VDB_INSERT_ERROR", True)),
        (VDBInsertError("message larger than max"), FailureKind("VDB_INSERT_ERROR", False)),
        # 30/11: the embedder restarting answers 503.
        (EmbeddingAPIError("Embedder API error (503)", status_code=503), FailureKind("EMBEDDING_API_ERROR", True)),
        (EmbeddingAPIError("Embedder API error (400)", status_code=400), FailureKind("EMBEDDING_API_ERROR", False)),
        (EmbeddingConnectionError("Cannot reach embedder"), FailureKind("EMBEDDING_API_ERROR", True)),
        (EmbeddingTimeoutError("Embedder request timed out"), FailureKind("EMBEDDING_API_ERROR", True)),
        (NoIndexableContentError("No indexable content"), FailureKind("NO_INDEXABLE_CONTENT", False)),
        (
            PipelineError("File is not a valid XLSX workbook", code="INVALID_XLSX", status_code=422),
            FailureKind("INVALID_XLSX", False),
        ),
        (MemoryError("Marker parse of [p0-9] ran out of memory"), FailureKind("OUT_OF_MEMORY", False)),
        (ValueError("anything else"), FailureKind("UNEXPECTED_ERROR", False)),
    ],
)
def test_classify_failure(exc, expected):
    assert classify_failure(exc) == expected


def _raised_from(outer: BaseException, cause: BaseException) -> BaseException:
    try:
        raise outer from cause
    except BaseException as exc:  # noqa: BLE001 - building a chained exception
        return exc


def test_a_failure_wrapped_by_ray_is_classified_by_its_cause():
    """Ray re-raises a remote failure as a RuntimeError whose cause is the original."""
    wrapped = _raised_from(
        RuntimeError("Indexer actor call failed"), VDBInsertError("rate limit exceeded", status_code=503)
    )

    assert classify_failure(wrapped) == FailureKind("VDB_INSERT_ERROR", True)


def test_a_memory_error_wrapped_by_ray_is_out_of_memory():
    wrapped = _raised_from(RuntimeError("MarkerLoader PDF loading failed"), MemoryError())

    assert classify_failure(wrapped) == FailureKind("OUT_OF_MEMORY", False)


def test_a_cause_cycle_does_not_hang():
    first, second = RuntimeError("a"), RuntimeError("b")
    first.__cause__, second.__cause__ = second, first

    assert classify_failure(first) == FailureKind("UNEXPECTED_ERROR", False)


def test_the_inference_clients_retry_on_the_same_statuses():
    from services.inference import _retry

    assert _retry._RETRYABLE_STATUS_CODES is RETRYABLE_STATUS_CODES
