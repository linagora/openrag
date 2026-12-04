from core.utils.exceptions import (
    EmbeddingAPIError,
    ObjectNotFoundError,
    ObjectStoreUnavailableError,
    ServiceUnavailableError,
    VDBUnavailableError,
)
from core.utils.failure_kind import ChunkTimeoutError, ParseTimeoutError, classify_failure


def test_dependency_failures_are_retryable():
    result = classify_failure(ServiceUnavailableError("vector store is down"))
    assert (result.kind, result.error_code, result.retryable) == ("dependency", "dependency_unavailable", True)


def test_status_based_dependency_classification_covers_embedding_503():
    result = classify_failure(EmbeddingAPIError("upstream", status_code=503))
    assert result.kind == "dependency"
    assert result.error_code == "dependency_unavailable"


def test_storage_adapters_mark_temporary_outages_as_dependencies():
    for error in (ObjectStoreUnavailableError("store down"), VDBUnavailableError("milvus throttled")):
        result = classify_failure(error)
        assert (result.kind, result.error_code, result.retryable) == ("dependency", "dependency_unavailable", True)


def test_missing_objects_are_not_found_and_not_retryable():
    result = classify_failure(ObjectNotFoundError("gone"))
    assert (result.kind, result.error_code, result.retryable) == ("fatal", "not_found", False)


def test_parse_timeout_depends_on_whether_the_run_is_solo():
    assert classify_failure(ParseTimeoutError(), run_alone=False).kind == "contended"
    assert classify_failure(ParseTimeoutError(), run_alone=True).kind == "fatal"
    assert classify_failure(ChunkTimeoutError()).error_code == "parse_timeout"
