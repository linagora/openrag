"""Unified exception hierarchy for OpenRAG.

All exceptions inherit from OpenRAGError and carry a machine-readable
``code``, an HTTP ``status_code``, and an optional ``extra`` dict.

The hierarchy is organised by concern:

    OpenRAGError
    +-- ConfigError
    +-- RegistryError
    +-- PipelineError
    |   +-- NoIndexableContentError     (422)
    +-- AuthError
    |   +-- AuthenticationError          (401)
    +-- ValidationError                  (422)
    |   +-- InvalidDocumentError
    |   +-- AmbiguousWorkspaceError
    |   +-- InvalidObjectKeyError        (400)
    |   +-- InvalidByteRangeError        (416)
    +-- NotFoundError                    (404)
    |   +-- DocumentNotFoundError
    |   +-- PartitionNotFoundError
    |   +-- UserNotFoundError
    |   +-- WorkspaceNotFoundError
    |   +-- ObjectNotFoundError
    +-- ConflictError                    (409)
    +-- QuotaExceededError               (429)
    +-- ServiceUnavailableError          (503)
    |   +-- CircuitBreakerOpenError
    |   +-- WorkerUnavailableError
    +-- InferenceError                   (503)
    |   +-- LLMParsingError              (502)
    |   +-- InferenceTimeoutError        (504)
    |   +-- InferenceConnectionError     (503)
    +-- StorageError                     (500)
    |   +-- MilvusError
    |   +-- PostgresError
    |   +-- ObjectStoreError
    |       +-- ObjectStoreUnavailableError (503)
    +-- EmbeddingError                   (500)
    |   +-- EmbeddingAPIError
    |   +-- EmbeddingResponseError       (422)
    |   +-- UnexpectedEmbeddingError
    +-- VDBError                         (500)
        +-- VDBConnectionError           (503)
        +-- VDBInsertError               (422)
        |   +-- VDBUnavailableError      (503)
        +-- VDBDeleteError               (422)
        +-- VDBSearchError               (422)
        +-- VDBFileIDAlreadyExistsError  (409)
        +-- VDBPartitionNotFound         (404)
        +-- VDBFileNotFoundError         (404)
        +-- VDBUserNotFound              (404)
        +-- VDBMembershipNotFound        (404)
        +-- VDBSchemaMigrationRequiredError (503)
        +-- VDBCreateOrLoadCollectionError  (422)
        +-- UnexpectedVDBError           (500)
"""

from __future__ import annotations

import functools

# ---------------------------------------------------------------------------
# Root
# ---------------------------------------------------------------------------


class OpenRAGError(Exception):
    """Base class for all OpenRAG exceptions.

    Preserves the existing API: message, code, status_code, to_dict().
    """

    def __init__(
        self,
        message: str,
        code: str = "OPENRAG_ERROR",
        status_code: int = 500,
        **kwargs,
    ):
        self.message = message
        self.code = code
        self.status_code = status_code
        self.extra = kwargs or {}
        super().__init__(f"{self.code}: {self.message}")

    def to_dict(self) -> dict:
        return {
            "detail": f"[{self.code}]: {self.message}",
            "extra": self.extra,
        }


# ---------------------------------------------------------------------------
# Config & registry
# ---------------------------------------------------------------------------


class ConfigError(OpenRAGError):
    """Configuration-related errors.

    Accepts a custom ``code`` (same shape as :class:`ValidationError`) so a
    caller can name a specific failure. Hard-coding it made ``code=`` collide
    with the forwarded ``**kwargs`` and raise ``TypeError`` from the ``raise``
    statement itself, replacing the intended error with an unrelated one.
    """

    def __init__(self, message: str, *, code: str = "CONFIG_ERROR", **kwargs):
        super().__init__(message, code=code, status_code=500, **kwargs)


class RegistryError(OpenRAGError):
    """Registry lookup errors (unknown component name)."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="REGISTRY_ERROR", status_code=500, **kwargs)


class PipelineError(OpenRAGError):
    """Pipeline execution errors."""

    def __init__(self, message: str, *, code: str = "PIPELINE_ERROR", status_code: int = 500, **kwargs):
        super().__init__(message, code=code, status_code=status_code, **kwargs)


class NoIndexableContentError(PipelineError):
    """The pipeline produced no content that retrieval could return."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="NO_INDEXABLE_CONTENT", status_code=422, **kwargs)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


class AuthError(OpenRAGError):
    """Authentication / authorization errors."""

    def __init__(self, message: str, *, code: str = "AUTH_ERROR", status_code: int = 403, **kwargs):
        super().__init__(message, code=code, status_code=status_code, **kwargs)


class AuthenticationError(AuthError):
    """Missing or invalid credentials. Maps to HTTP 401."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="AUTHENTICATION_ERROR", status_code=401, **kwargs)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class ValidationError(OpenRAGError):
    """Input validation or business rule violation. Maps to HTTP 422 by default.

    Accepts a custom ``status_code`` so callers can preserve more specific
    semantics (e.g. 400 Bad Request for malformed input, 415 Unsupported
    Media Type for rejected file formats).
    """

    def __init__(self, message: str, *, status_code: int = 422, code: str = "VALIDATION_ERROR", **kwargs):
        super().__init__(message, code=code, status_code=status_code, **kwargs)


class InvalidDocumentError(ValidationError):
    """A file that is not a readable document of its type: corrupt, truncated or encrypted.

    The file's own outcome, not a failure of the service: the same bytes fail
    the same way on every attempt, so nothing retries them. ``code`` says what
    is wrong (``INVALID_PDF``, ``ENCRYPTED_PDF``), and the message is written
    for the client, so it never names a server path.
    """

    def __init__(self, message: str, *, code: str = "INVALID_DOCUMENT", **kwargs):
        super().__init__(message, status_code=422, code=code, **kwargs)

    def __reduce__(self):
        # Rebuilt from its fields, not from ``args``: those hold "CODE: message",
        # which ``__init__`` would prefix with a code again once the error is
        # unpickled in another process (a Ray actor, a PyMuPDF pool child).
        return functools.partial(type(self), code=self.code, **self.extra), (self.message,)


class AmbiguousWorkspaceError(ValidationError):
    """A workspace id matched several partitions the caller may search.

    ``workspace_id`` is only unique per partition, so a multi-partition
    request must be narrowed to one partition before it can be scoped.
    """

    def __init__(self, workspace_id: str, partitions: list[str], **kwargs):
        super().__init__(
            f"Workspace '{workspace_id}' exists in several partitions ({', '.join(partitions)}); "
            "target a single partition.",
            code="WORKSPACE_AMBIGUOUS",
            workspace_id=workspace_id,
            partitions=list(partitions),
            **kwargs,
        )


class InvalidObjectKeyError(ValidationError):
    """An object key, or a part of one, that ``core.utils.object_keys`` would not build.

    400: the parts come from the request (partition, file id, suffix), so a
    refusal is the caller's input, never a server fault.
    """

    def __init__(self, message: str, **kwargs):
        super().__init__(message, status_code=400, code="INVALID_OBJECT_KEY", **kwargs)


class InvalidByteRangeError(ValidationError):
    """A byte range that starts past the end of the object it reads (HTTP 416)."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, status_code=416, code="INVALID_BYTE_RANGE", **kwargs)


class ContextWindowExceededError(ValidationError):
    """The answer instructions and the request alone don't fit in the answering model's context window.

    The router's preflight counts the caller's messages and the output budget,
    not the instructions the answer prompt adds; this catches what that leaves,
    instead of sending the provider a request it would reject.
    """

    def __init__(self, prompt_tokens: int, max_prompt_tokens: int, **kwargs):
        super().__init__(
            f"Request exceeds the answering model's context window: the instructions and the request take "
            f"{prompt_tokens} tokens, and {max_prompt_tokens} are left once the requested output is reserved.",
            status_code=413,
            code="CONTEXT_WINDOW_EXCEEDED",
            prompt_tokens=prompt_tokens,
            max_prompt_tokens=max_prompt_tokens,
            **kwargs,
        )


# ---------------------------------------------------------------------------
# Not found
# ---------------------------------------------------------------------------


class NotFoundError(OpenRAGError):
    """Requested resource not found. Maps to HTTP 404."""

    def __init__(self, message: str, code: str = "NOT_FOUND", **kwargs):
        super().__init__(message, code=code, status_code=404, **kwargs)


class DocumentNotFoundError(NotFoundError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="DOCUMENT_NOT_FOUND", **kwargs)


class PartitionNotFoundError(NotFoundError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="PARTITION_NOT_FOUND", **kwargs)


class UserNotFoundError(NotFoundError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="USER_NOT_FOUND", **kwargs)


class WorkspaceNotFoundError(NotFoundError):
    """Workspace missing or not accessible in the requested partition(s).

    Used for both "no such workspace" and "workspace exists in a partition
    the caller cannot access" — the two are intentionally indistinguishable
    so an inaccessible workspace never reveals its existence.
    """

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="WORKSPACE_NOT_FOUND", **kwargs)


class ObjectNotFoundError(NotFoundError):
    """No object is stored under the key."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="OBJECT_NOT_FOUND", **kwargs)


# ---------------------------------------------------------------------------
# Conflict
# ---------------------------------------------------------------------------


class ConflictError(OpenRAGError):
    """Requested action conflicts with the resource's current state. Maps to HTTP 409."""

    def __init__(self, message: str, code: str = "CONFLICT", **kwargs):
        super().__init__(message, code=code, status_code=409, **kwargs)


class PdfLoaderNeedsRayError(ConflictError):
    """A PDF whose loader converts on Ray, read by a process that has none.

    ``extractText`` parses in the API process. With ``INDEXING_BACKEND=queue``
    that process runs no Ray, so a PDF read by Marker or Docling is refused
    (#1602). Indexing the same file works: a queue worker converts it.
    """

    def __init__(self, loader: str, **kwargs):
        super().__init__(
            f"This server can't extract the text of a PDF on request: its PDF loader ({loader}) runs in the "
            "indexing workers only. Index the file instead, or ask an administrator to set another PDFLOADER.",
            code="PDF_LOADER_NEEDS_RAY",
            **kwargs,
        )


class FileFenceLostError(ConflictError):
    """A catalog write whose operation no longer holds the file's fence (#1430).

    Another operation took the fence meanwhile, most often a delete, which wins
    over indexing. The write is refused so the file is not made visible again;
    the caller's failure path removes the vectors it stored.
    """

    def __init__(self, file_id: str, partition: str, **kwargs):
        super().__init__(
            f"File '{file_id}' in partition '{partition}' was changed by another operation while this one ran.",
            code="FILE_FENCE_LOST",
            **kwargs,
        )


class IndexingCancelledError(ConflictError):
    """The run of an indexing task stopped before a stage because its task was cancelled.

    A queue worker asks the pipeline to stop when its job's cancel is
    requested; the pipeline raises this before its next stage, and the run's
    failure path removes what it stored. The task state ends the job
    ``CANCELLED``, without a callback.
    """

    def __init__(self, stage: str, **kwargs):
        super().__init__(f"Indexing was cancelled before its {stage} stage.", code="INDEXING_CANCELLED", **kwargs)


# ---------------------------------------------------------------------------
# Quota
# ---------------------------------------------------------------------------


class QuotaExceededError(OpenRAGError):
    """File quota exceeded. Maps to HTTP 429."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="QUOTA_EXCEEDED", status_code=429, **kwargs)


# ---------------------------------------------------------------------------
# Infrastructure — service availability
# ---------------------------------------------------------------------------


class ServiceUnavailableError(OpenRAGError):
    """External service unavailable after retry exhaustion. Maps to HTTP 503."""

    def __init__(self, message: str, *, code: str = "SERVICE_UNAVAILABLE", status_code: int = 503, **kwargs):
        super().__init__(message, code=code, status_code=status_code, **kwargs)


class EmbedderChangedDuringIndexingError(ConflictError):
    """A catalog write refused because the partition's embedder changed while the file indexed (#958).

    Raised inside the write's transaction, before any insert: nothing was
    written, so the caller's failure path removes the vectors it stored, as it
    does for a lost file fence. A plain ``ConflictError`` with the same code
    would land in the unknown-outcome branch and keep them.
    """

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="EMBEDDER_CHANGED_DURING_INDEXING", **kwargs)


class CatalogWriteNotStartedError(ServiceUnavailableError):
    """A catalog write that failed before its transaction began: no connection, or no BEGIN.

    Nothing was written, which the bare driver error doesn't say: a connection
    lost at the COMMIT raises the same one. Raised only before the BEGIN.
    """

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="CATALOG_UNAVAILABLE", **kwargs)


class FileFenceUnavailableError(ServiceUnavailableError):
    """An operation stopped because its file fence could not be renewed (#1430).

    The catalog database did not answer the renewals until the lease was about
    to end, so the operation stopped before another one could take the file.
    Nothing else changed the file: unlike ``FileFenceLostError``, retrying is
    the answer once the database is reachable again.
    """

    def __init__(self, file_id: str, partition: str, *, message: str | None = None, **kwargs):
        super().__init__(
            message
            or (
                f"The operation on file '{file_id}' in partition '{partition}' stopped: the catalog database "
                "did not answer while it ran. Please retry."
            ),
            code="FILE_FENCE_UNAVAILABLE",
            **kwargs,
        )


class CircuitBreakerOpenError(ServiceUnavailableError):
    """Circuit breaker is open. Maps to HTTP 503."""

    def __init__(self, service_type: str, **kwargs):
        self.service_type = service_type
        super().__init__(
            f"Circuit breaker open for {service_type} — service unavailable",
            code="CIRCUIT_BREAKER_OPEN",
            **kwargs,
        )


# ---------------------------------------------------------------------------
# Inference
# ---------------------------------------------------------------------------


class WorkerUnavailableError(ServiceUnavailableError):
    """A worker actor died or could not be reached while it ran a task.

    Still a 503 ``ServiceUnavailableError`` for every handler, but its own
    class for ``classify_failure``: the file the worker was running may be
    what killed it (a parse that runs the actor out of memory), so a resend
    is not known to be safe (#1536). The queue tells the two apart by running
    the file alone (IDX_03B_SPEC P3); the Ray path cannot.
    """

    def __init__(self, message: str, **kwargs):
        kwargs.setdefault("code", "RAY_ACTOR_UNAVAILABLE")
        super().__init__(message, **kwargs)


class InferenceError(OpenRAGError):
    """Base for all inference service failures. Maps to HTTP 503.

    ``caller_shaped`` marks a call sent with the caller's own endpoint and key
    (an honoured ``llm_override.base_url``): the API answers its 401 or 403 as
    the caller's error rather than an upstream failure. A model-only override
    still sends OpenRag's key, and a 401 there cannot be told from that key
    being revoked, so it is not caller-shaped. Kept off ``extra``, which is
    serialised into the response body.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "INFERENCE_ERROR",
        status_code: int = 503,
        caller_shaped: bool = False,
        **kwargs,
    ):
        super().__init__(message, code=code, status_code=status_code, **kwargs)
        self.caller_shaped = caller_shaped


class LLMParsingError(InferenceError):
    """LLM returned invalid JSON. Maps to HTTP 502."""

    def __init__(self, raw_response: str, parse_error: str | None = None, **kwargs):
        self.raw_response = raw_response[:500]
        self.parse_error = parse_error
        super().__init__(
            f"LLM returned invalid JSON: {self.raw_response[:100]}...",
            code="LLM_PARSING_ERROR",
            status_code=502,
            **kwargs,
        )


class InferenceTimeoutError(InferenceError):
    """Inference request timed out. Maps to HTTP 504."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="INFERENCE_TIMEOUT", status_code=504, **kwargs)


class InferenceConnectionError(InferenceError):
    """Cannot reach inference service. Maps to HTTP 503."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="INFERENCE_CONNECTION_ERROR", **kwargs)


class RemoteProviderBusyError(ServiceUnavailableError):
    """A remote parser answered ``429``: ask again after ``retry_after`` seconds.

    The remote-parsing engine waits and asks again without charging the file;
    one that escapes it is a busy service, ``dependency_unavailable``.
    """

    def __init__(self, message: str, *, retry_after: float | None = None, **kwargs):
        self.retry_after = retry_after
        super().__init__(message, code="REMOTE_PROVIDER_BUSY", status_code=429, **kwargs)


class RemoteParseFailedError(OpenRAGError):
    """The remote parser reported the job failed, with its own ``provider_code``.

    ``retryable`` is the provider's word: true, a service-side failure
    (``dependency_unavailable``); false, the document's own failure.
    """

    def __init__(self, message: str, *, provider_code: str | None = None, retryable: bool = False, **kwargs):
        self.provider_code = provider_code
        self.retryable = retryable
        super().__init__(message, code="REMOTE_PARSE_FAILED", status_code=502, **kwargs)


class RemoteParseTimeoutError(OpenRAGError):
    """The remote job did not finish within the provider's ``max_wait_s``.

    Not a ``TimeoutError``: it is no bound of this process, and the Ray path's
    timeout handlers must not read it as one.
    """

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="REMOTE_TIMEOUT", status_code=504, **kwargs)


class RemoteInvalidResultError(OpenRAGError):
    """A remote parser's result breaks a rule indexing depends on; nothing of it is indexed."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="REMOTE_INVALID_RESULT", status_code=502, **kwargs)


class RemoteParseCancelledError(OpenRAGError):
    """The job's cancel was seen while its remote parse ran; the remote job was asked to stop."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="REMOTE_PARSE_CANCELLED", status_code=409, **kwargs)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


class StorageError(OpenRAGError):
    """Base for storage failures. Maps to HTTP 500."""

    def __init__(self, message: str, *, code: str = "STORAGE_ERROR", status_code: int = 500, **kwargs):
        super().__init__(message, code=code, status_code=status_code, **kwargs)


class MilvusError(StorageError):
    """Milvus-specific failures."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="MILVUS_ERROR", **kwargs)


class PostgresError(StorageError):
    """Postgres-specific failures."""

    def __init__(self, message: str, **kwargs):
        kwargs.setdefault("code", "POSTGRES_ERROR")
        super().__init__(message, **kwargs)


class PostgresUnavailableError(PostgresError):
    """Postgres can't be reached, or dropped the session.

    A dependency outage, not the request's fault: a 503, so every handler of a
    Postgres error still catches it and the status rule classifies it. Raised
    by the repositories' translation of the driver's connection errors
    (``services/persistence/errors.py``).
    """

    def __init__(self, message: str, **kwargs):
        kwargs.setdefault("status_code", 503)
        kwargs.setdefault("code", "POSTGRES_UNAVAILABLE")
        super().__init__(message, **kwargs)


class ObjectStoreError(StorageError):
    """An object store that failed to read, write or delete an object."""

    def __init__(self, message: str, *, code: str = "OBJECT_STORE_ERROR", **kwargs):
        super().__init__(message, code=code, **kwargs)


class ObjectStoreUnavailableError(ObjectStoreError):
    """An object store that can't be reached, or answers that it can't serve now. Maps to 503: retryable.

    Unreachable endpoint, timeouts, 5xx answers, throttling. A missing object
    and a refused credential are not this: retrying won't change them.
    """

    def __init__(self, message: str, *, code: str = "OBJECT_STORE_UNAVAILABLE", status_code: int = 503, **kwargs):
        super().__init__(message, code=code, status_code=status_code, **kwargs)


class ObjectExistsError(ObjectStoreError):
    """A write that must not replace an object, under a key that holds one."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="OBJECT_EXISTS", **kwargs)


class ObjectOutsideStoreError(ObjectStoreError):
    """An object whose file is outside the filesystem store's root: a symlink on its path leaves it."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="OBJECT_OUTSIDE_STORE", **kwargs)


# ---------------------------------------------------------------------------
# Embedding (preserves existing OpenRAG exception classes)
# ---------------------------------------------------------------------------


class EmbeddingError(OpenRAGError):
    """Base exception for all embedding-related errors."""

    def __init__(self, message: str, code: str = "EMBEDDING_ERROR", status_code: int = 500, **kwargs):
        super().__init__(message, code=code, status_code=status_code, **kwargs)


class EmbeddingAPIError(EmbeddingError):
    """API error with the embedding provider.

    ``status_code`` is overridable so transport failures can carry a *retryable*
    code. ``_retry._is_retryable`` only retries ``OpenRAGError`` when the status
    is in {429, 502, 503, 504}; hardcoding 500 here made ``@with_retry`` on the
    embedder dead code (#704). Callers should prefer the two subclasses below.
    """

    def __init__(self, message: str, *, status_code: int = 500, **kwargs):
        super().__init__(message, code="EMBEDDING_API_ERROR", status_code=status_code, **kwargs)


class EmbeddingTimeoutError(EmbeddingAPIError):
    """Embedding request timed out. Maps to HTTP 504 — retryable.

    Mirrors :class:`InferenceTimeoutError`, which the LLM/VLM/reranker clients
    already use; the embedder was the only client whose transport failures
    landed on a non-retryable 500.
    """

    def __init__(self, message: str, **kwargs):
        super().__init__(message, status_code=504, **kwargs)


class EmbeddingConnectionError(EmbeddingAPIError):
    """Cannot reach the embedding provider. Maps to HTTP 503 — retryable.

    Mirrors :class:`InferenceConnectionError`.
    """

    def __init__(self, message: str, **kwargs):
        super().__init__(message, status_code=503, **kwargs)


class EmbeddingResponseError(EmbeddingError):
    """Invalid or unexpected response from embedding provider."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="EMBEDDING_RESPONSE_ERROR", status_code=422, **kwargs)


class UnexpectedEmbeddingError(EmbeddingError):
    """Unexpected error in embedding operations."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="EMBEDDING_UNEXPECTED_ERROR", status_code=500, **kwargs)


# ---------------------------------------------------------------------------
# Vector database (preserves existing OpenRAG exception classes)
# ---------------------------------------------------------------------------


class VDBError(OpenRAGError):
    """Base exception for all vector database-related errors."""

    def __init__(self, message: str, code: str = "VDB_ERROR", status_code: int = 500, **kwargs):
        super().__init__(message, code=code, status_code=status_code, **kwargs)


class VDBConnectionError(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_CONNECTION_ERROR", status_code=503, **kwargs)


class VDBCreateOrLoadCollectionError(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_COLLECTION_ERROR", status_code=422, **kwargs)


class VDBInsertError(VDBError):
    def __init__(self, message: str, status_code: int = 422, **kwargs):
        super().__init__(message, code="VDB_INSERT_ERROR", status_code=status_code, **kwargs)


class VDBUnavailableError(VDBInsertError):
    """Milvus refused a write that is itself fine: its rate limit (its memory
    protection sets the rate to 0), or the write's deadline ran out while
    pymilvus retried it in place. The write goes through once Milvus accepts
    writes again (#1536). A ``VDBInsertError``, so every handler of a failed
    write still catches it."""

    def __init__(self, message: str, **kwargs):
        kwargs.pop("status_code", None)
        VDBError.__init__(self, message, code="VDB_UNAVAILABLE", status_code=503, **kwargs)


class VDBFileIDAlreadyExistsError(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_FILE_ALREADY_EXISTS", status_code=409, **kwargs)


class VDBDeleteError(VDBError):
    def __init__(self, message: str, status_code: int = 422, **kwargs):
        super().__init__(message, code="VDB_DELETE_ERROR", status_code=status_code, **kwargs)


class VDBDeleteUnavailableError(VDBDeleteError):
    """A Milvus delete that is itself fine, refused or timed out.

    As :class:`VDBUnavailableError` is for a write: the rate limit, writes
    denied for Milvus's quota (``FORCE_DENY``), pymilvus running out of time
    retrying, or the server not answering within the call's deadline. A ``VDBDeleteError``, so every handler of a failed delete still
    catches it; ``classify_failure`` sees a dependency outage.
    """

    def __init__(self, message: str, **kwargs):
        kwargs.pop("status_code", None)
        VDBError.__init__(self, message, code="VDB_UNAVAILABLE", status_code=503, **kwargs)


class VDBSearchError(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_SEARCH_ERROR", status_code=422, **kwargs)


class VDBPartitionNotFound(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_PARTITION_NOT_FOUND", status_code=404, **kwargs)


class VDBFileNotFoundError(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_FILE_NOT_FOUND", status_code=404, **kwargs)


class VDBUserNotFound(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_USER_NOT_FOUND", status_code=404, **kwargs)


class VDBMembershipNotFound(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_MEMBERSHIP_NOT_FOUND", status_code=404, **kwargs)


class VDBSchemaMigrationRequiredError(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_SCHEMA_MIGRATION_REQUIRED", status_code=503, **kwargs)


class UnexpectedVDBError(VDBError):
    def __init__(self, message: str, **kwargs):
        super().__init__(message, code="VDB_UNEXPECTED_ERROR", status_code=500, **kwargs)


# ``IndexerPool.submit`` launches the worker task before it returns, so a lost
# or timed-out submit response can leave a worker running against the uploaded
# file. The dispatcher preserves the task and its content claim in that case
# (``submission_outcome_unknown``) and marks the propagating exception, so
# upload handlers keep the file instead of unlinking input the live worker has
# not read yet. The worker deletes its own input once it settles — see
# ``services.workers.indexer_actor.delete_uploaded_file``.
_INDEXING_WORKER_MAY_BE_RUNNING_ATTR = "_openrag_indexing_worker_may_be_running"


def mark_indexing_worker_may_be_running(exc: BaseException) -> None:
    """Flag ``exc`` as propagating while an indexing worker may still be live."""
    try:
        setattr(exc, _INDEXING_WORKER_MAY_BE_RUNNING_ATTR, True)
    except AttributeError:
        # A few built-in exceptions forbid attribute assignment; losing the
        # marker only restores the previous (delete-the-upload) behaviour.
        pass


def indexing_worker_may_be_running(exc: BaseException) -> bool:
    """Whether ``exc`` was raised while an indexing worker may still be live."""
    return getattr(exc, _INDEXING_WORKER_MAY_BE_RUNNING_ATTR, False) is True


class ChunkTimeoutError(TimeoutError):
    """One chunk's own work ran past its bound (IDX_03B_SPEC P6).

    A Marker child's limit, a chunk's call to its pool: the chunk already held
    its slot, so the time is the file's own, whatever else was running. Fatal,
    ``parse_timeout``, on either path. Still a ``TimeoutError`` for every
    handler of a timeout; the class lets ``classify_failure`` tell it from a
    whole-file deadline (:class:`ParseTimeoutError`) without a message.
    """


class ParseTimeoutError(TimeoutError):
    """The parse stage's own deadline (``PARSE_TIMEOUT``) ran out (#1536).

    Still a ``TimeoutError``, so every handler of a timeout keeps working; its
    own class lets ``classify_failure`` tell it from a parser's inner bound
    (a pool deadline, a Marker child's limit) without reading the message.
    """
