"""``classify_failure``: IDX_03B_SPEC section 6 and its error-code table (#1536)."""

from __future__ import annotations

import errno
import pickle
import socket
from pathlib import Path

import pytest
from core.utils.exceptions import (
    ChunkTimeoutError,
    CircuitBreakerOpenError,
    ContextWindowExceededError,
    DocumentNotFoundError,
    EmbeddingAPIError,
    EmbeddingConnectionError,
    EmbeddingTimeoutError,
    FileFenceLostError,
    InferenceConnectionError,
    InferenceTimeoutError,
    NoIndexableContentError,
    ObjectNotFoundError,
    ParseTimeoutError,
    PartitionNotFoundError,
    PipelineError,
    PostgresError,
    PostgresUnavailableError,
    QuotaExceededError,
    ServiceUnavailableError,
    ValidationError,
    VDBConnectionError,
    VDBDeleteError,
    VDBDeleteUnavailableError,
    VDBInsertError,
    VDBUnavailableError,
    WorkerUnavailableError,
)
from core.utils.failure_kind import RETRYABLE_STATUS_CODES, Failure, classify_failure

DEPENDENCY = Failure("dependency", "dependency_unavailable", retryable=True)
UNEXPECTED = Failure("fatal", "unexpected", retryable=False)
CONTENDED_TIMEOUT = Failure("contended", "parse_timeout", retryable=False)
TRANSIENT = Failure("retryable", "transient", retryable=True)


def _fatal(code: str) -> Failure:
    return Failure("fatal", code, retryable=False)


def _raised_from(outer: BaseException, cause: BaseException) -> BaseException:
    try:
        raise outer from cause
    except BaseException as exc:  # noqa: BLE001 - building a chained exception
        return exc


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        # Dependency unavailable: the file is not at fault.
        # 27/11: Milvus refused writes for its rate limit.
        (VDBUnavailableError("rate limit exceeded[rate=0]"), DEPENDENCY),
        (ServiceUnavailableError("indexer pool is shutting down"), DEPENDENCY),
        (CircuitBreakerOpenError("embedder breaker open"), DEPENDENCY),
        (InferenceConnectionError("cannot reach the VLM"), DEPENDENCY),
        (InferenceTimeoutError("VLM timed out"), DEPENDENCY),
        (EmbeddingConnectionError("Cannot reach embedder"), DEPENDENCY),
        (EmbeddingTimeoutError("Embedder request timed out"), DEPENDENCY),
        (VDBConnectionError("Milvus unreachable"), DEPENDENCY),
        # 30/11: the embedder restarting answers 503; any OpenRAGError with a
        # status the inference clients retry on.
        (EmbeddingAPIError("Embedder API error (503)", status_code=503), DEPENDENCY),
        (EmbeddingAPIError("Embedder API error (429)", status_code=429), DEPENDENCY),
        (ConnectionResetError("connection reset by peer"), DEPENDENCY),
        # A name that does not resolve (a stopped Compose service), an unreachable host.
        (
            _raised_from(RuntimeError("catalog write failed"), socket.gaierror(-2, "Name or service not known")),
            DEPENDENCY,
        ),
        (OSError(errno.EHOSTUNREACH, "No route to host"), DEPENDENCY),
        (_raised_from(PostgresError("query failed"), ConnectionRefusedError()), DEPENDENCY),
        (_raised_from(PostgresError("query failed"), socket.gaierror(-2, "Name or service not known")), DEPENDENCY),
        # The adapter audit (#1574): a transaction Postgres rolled back is transient,
        # a server it can't reach an outage.
        (PostgresError("could not serialize access"), TRANSIENT),
        (PostgresUnavailableError("connection was closed"), DEPENDENCY),
        (_raised_from(RuntimeError("ray wrapper"), PostgresError("deadlock detected")), TRANSIENT),
        # Milvus refusing or timing out a delete is an outage too.
        (VDBDeleteUnavailableError("delete deadline"), DEPENDENCY),
        (VDBDeleteError("bad filter"), UNEXPECTED),
        # Not retryable.
        # A whole-file deadline counts slot waits: contended (P6). The public
        # answer is still parse_timeout, not retryable.
        (ParseTimeoutError("parse timed out after 3600s for 'a.pdf'"), CONTENDED_TIMEOUT),
        # One chunk's own bound: the file's fault, whatever else ran.
        (ChunkTimeoutError("marker child timed out"), _fatal("parse_timeout")),
        (ObjectNotFoundError("upload is gone from the store"), _fatal("not_found")),
        (MemoryError("Marker parse of [p0-9] ran out of memory"), _fatal("parse_memory_limit")),
        (NoIndexableContentError("No indexable content"), _fatal("no_indexable_content")),
        (ValidationError("bad metadata"), _fatal("validation")),
        (ContextWindowExceededError(prompt_tokens=9000, max_prompt_tokens=8000), _fatal("validation")),
        (QuotaExceededError("file quota reached"), _fatal("quota_exceeded")),
        (DocumentNotFoundError("gone"), _fatal("not_found")),
        (PartitionNotFoundError("gone"), _fatal("not_found")),
        # The task's upload is gone: deleted with its file meanwhile.
        (ObjectNotFoundError("No object is stored under uploads/x.pdf."), _fatal("not_found")),
        (FileFenceLostError(file_id="f1", partition="p"), UNEXPECTED),
        # Anything else, a parser's own timeout and a refused write included.
        (TimeoutError("Marker child exceeded its limit"), UNEXPECTED),
        (VDBInsertError("message larger than max"), UNEXPECTED),
        (EmbeddingAPIError("Embedder API error (400)", status_code=400), UNEXPECTED),
        (PipelineError("File is not a valid XLSX workbook", code="INVALID_XLSX", status_code=422), UNEXPECTED),
        (FileNotFoundError("missing upload"), UNEXPECTED),
        (OSError(errno.ENOSPC, "No space left on device"), UNEXPECTED),
        # A worker that died running the file: the file may be what killed it.
        (WorkerUnavailableError("Worker service is temporarily unavailable"), UNEXPECTED),
        (ValueError("anything else"), UNEXPECTED),
    ],
)
def test_classify_failure(exc, expected):
    assert classify_failure(exc) == expected


def test_a_quota_refusal_is_not_retryable_though_it_is_a_429():
    """Named failures come before the status rule: the user must act first."""
    assert QuotaExceededError("file quota reached").status_code == 429
    assert classify_failure(QuotaExceededError("file quota reached")) == _fatal("quota_exceeded")


def test_a_failure_wrapped_by_ray_is_classified_by_its_cause():
    """Ray re-raises a remote failure as a RuntimeError whose cause is the original."""
    wrapped = _raised_from(RuntimeError("Indexer actor call failed"), VDBUnavailableError("rate limit exceeded"))

    assert classify_failure(wrapped) == DEPENDENCY


def test_a_memory_error_wrapped_by_ray_is_the_parse_memory_limit():
    wrapped = _raised_from(RuntimeError("MarkerLoader PDF loading failed"), MemoryError())

    assert classify_failure(wrapped) == _fatal("parse_memory_limit")


def test_a_write_error_caused_by_a_lost_connection_is_a_dependency():
    """An error outside every list hands over to its cause."""
    wrapped = _raised_from(VDBInsertError("Milvus insert failed"), ConnectionResetError())

    assert classify_failure(wrapped) == DEPENDENCY


def test_the_first_named_failure_down_the_chain_decides():
    wrapped = _raised_from(NoIndexableContentError("No indexable content"), ConnectionResetError())

    assert classify_failure(wrapped) == _fatal("no_indexable_content")


def test_a_cause_cycle_does_not_hang():
    first, second = RuntimeError("a"), RuntimeError("b")
    first.__cause__, second.__cause__ = second, first

    assert classify_failure(first) == UNEXPECTED


def test_the_new_errors_keep_their_class_and_code_across_a_pickle():
    """Ray pickles a remote failure on its way back to the caller."""
    unavailable = pickle.loads(pickle.dumps(VDBUnavailableError("rate limit", collection_name="c")))
    timeout = pickle.loads(pickle.dumps(ParseTimeoutError("parse timed out")))

    assert isinstance(unavailable, VDBInsertError)
    assert (unavailable.code, unavailable.status_code) == ("VDB_UNAVAILABLE", 503)
    assert isinstance(timeout, TimeoutError)
    assert classify_failure(unavailable) == DEPENDENCY
    assert classify_failure(timeout) == CONTENDED_TIMEOUT


def test_the_inference_clients_retry_on_the_same_statuses():
    from services.inference import _retry

    assert _retry._RETRYABLE_STATUS_CODES is RETRYABLE_STATUS_CODES


def test_a_dead_worker_is_not_retryable_though_it_is_a_503():
    """A ServiceUnavailableError for every handler, but a file that kills its
    worker would be resent forever if a resend were called safe."""
    dead = _raised_from(
        RuntimeError("DoclingPool failed"), WorkerUnavailableError("Worker service is temporarily unavailable")
    )

    assert isinstance(WorkerUnavailableError("x"), ServiceUnavailableError)
    assert WorkerUnavailableError("x").code == "RAY_ACTOR_UNAVAILABLE"
    assert classify_failure(dead) == UNEXPECTED


def test_a_ray_actor_death_is_raised_as_a_worker_unavailable_error():
    from ray.exceptions import RayActorError
    from services.workers.ray_utils import _actor_unavailable

    error = _actor_unavailable("DoclingWorker.process", RayActorError())

    assert isinstance(error, WorkerUnavailableError)
    assert (error.code, error.status_code) == ("RAY_ACTOR_UNAVAILABLE", 503)


@pytest.mark.parametrize(
    ("code", "retryable"),
    [
        ("dependency_unavailable", True),
        ("poison", False),  # failed max_attempts times on its own
        ("parse_timeout", False),
        ("unexpected", False),
        ("transient", True),
        ("interrupted", True),
    ],
)
def test_a_stored_code_gives_back_the_callbacks_retryable(code, retryable):
    from core.utils.failure_kind import failure_for_code

    failure = failure_for_code(code)
    assert (failure.error_code, failure.retryable) == (code, retryable)


_API_DOC = Path(__file__).resolve().parents[4] / "docs" / "content" / "docs" / "documentation" / "API.mdx"


def _documented_error_codes() -> dict[str, bool]:
    """The callback error-code table of API.mdx: each code and its ``retryable`` column."""
    lines = _API_DOC.read_text(encoding="utf-8").splitlines()
    start = lines.index("| `error_code` | What failed | `retryable` |")
    codes: dict[str, bool] = {}
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        code = cells[0].strip("`")
        assert code not in codes, f"{code} is listed twice"
        assert cells[-1] in {"`true`", "`false`"}, f"{code}: retryable is {cells[-1]!r}"
        codes[code] = cells[-1] == "`true`"
    return codes


def test_the_api_docs_list_every_callback_error_code_and_no_other():
    from core.utils.failure_kind import CALLBACK_ERROR_CODES

    assert set(_documented_error_codes()) == CALLBACK_ERROR_CODES


def test_the_api_docs_give_each_callback_error_code_its_retryable():
    from core.utils.failure_kind import failure_for_code

    for code, retryable in _documented_error_codes().items():
        assert failure_for_code(code).retryable is retryable, code


def test_the_cancel_codes_are_not_callback_error_codes():
    from core.utils.failure_kind import CALLBACK_ERROR_CODES, CANCELLED, DELETED, SUPERSEDED

    assert not {CANCELLED, SUPERSEDED, DELETED} & CALLBACK_ERROR_CODES
