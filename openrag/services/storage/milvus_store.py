"""Milvus 3.0 vector store adapter implementing :class:`VectorStore`.

Scope:
    Pure vector operations against a single Milvus collection (the one named
    in ``config.vectordb.collection_name``). Embedding, metadata persistence,
    surrounding-chunk hydration, workspace resolution, and cross-store
    orchestration live elsewhere.

Collection model:
    OpenRAG uses **one shared Milvus collection with a partition_key field**.
    The ``collection`` argument on the :class:`VectorStore` ABC therefore maps
    to the **``partition`` row-value** tagged on each entity, not to a Milvus
    collection name. ``ensure_collection`` / ``drop_collection`` operate at
    partition-row granularity.

Client split (Milvus 3.0):
    ``AsyncMilvusClient`` covers the data plane (``insert``, ``search``,
    ``hybrid_search``, ``query``, ``delete``, ``upsert``). The admin/lifecycle
    plane (``has_collection``, ``create_collection``, ``load_collection``,
    ``describe_collection``,
    ``query_iterator``, ``prepare_index_params``) is sync-only, so the sync
    :class:`MilvusClient` is kept alongside.

Hybrid BM25:
    Milvus 3.0 native ``Function(FunctionType.BM25)`` computes the sparse
    vector server-side from the ``text`` field at both insert and query time.
    Hybrid is config-driven, not a separate entry point: :meth:`search`
    dispatches to :meth:`_hybrid_search` when ``config.hybrid_search`` is on
    and :meth:`_dense_search` otherwise. The ``query_text`` argument carries
    the raw query Milvus's server-side BM25 ``Function`` needs alongside the
    dense embedding; the dense-only path ignores it.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import math
import numbers
import re
import secrets
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import grpc
import numpy as np
from core.config.infrastructure import VectorDBConfig
from core.models.chunk import Chunk
from core.models.retrieval_trace import RemovalReasonCode, TraceCandidate, TraceRemovalReason
from core.retrieval.trace import TRACE_FILE_SCOPE_KIND_KEY, RetrievalTraceBuilder, candidates_from_chunks
from core.utils.exceptions import (
    UnexpectedVDBError,
    VDBConnectionError,
    VDBCreateOrLoadCollectionError,
    VDBDeleteError,
    VDBDeleteUnavailableError,
    VDBError,
    VDBInsertError,
    VDBSchemaMigrationRequiredError,
    VDBSearchError,
    VDBUnavailableError,
)
from core.utils.logging import get_logger
from core.vector_stores import VectorStore, VectorWrite, VectorWriteGuard
from core.vector_stores.vector_field import VECTOR_FIELD_PREFIX, is_vector_field_key, resolve_vector_field
from pymilvus import (
    AnnSearchRequest,
    AsyncMilvusClient,
    DataType,
    Function,
    FunctionType,
    MilvusClient,
    MilvusException,
    RRFRanker,
)
from pymilvus.client.entity_helper import convert_to_json
from pymilvus.client.utils import check_status
from pymilvus.exceptions import ErrorCode
from pymilvus.grpc_gen import common_pb2

logger = get_logger()

# ---------------------------------------------------------------------------
# Module constants — lifted verbatim from the legacy MilvusDB so the schema
# is bit-for-bit identical and existing collections load without migration.
# ---------------------------------------------------------------------------

#: Milvus VARCHAR upper bound used for ``text`` / ``partition`` / ``file_id``.
MAX_LENGTH = 65_535

#: Default cap matching Milvus's common.JSONMaxLength. A deployment can
#: override it through VectorDBConfig to match its server configuration.
MAX_DYNAMIC_FIELD_BYTES = 65_536
DEFAULT_JSON_SAFETY_MARGIN_BYTES = 1_024

#: Dynamic keys shortened first when a row is over that cap: ``content``
#: repeats the chunk body ``text`` already holds, ``context`` is a summary.
SHRINKABLE_DYNAMIC_KEYS = ("content", "context")

#: Identity, routing, cleanup, and timestamp metadata must survive fitting unchanged,
#: including when these keys appear inside nested user metadata.
PROTECTED_DYNAMIC_KEYS = frozenset(
    {
        "source",
        "filename",
        "original_filename",
        "_id",
        "id",
        "document_id",
        "file_id",
        "chunk_id",
        "partition",
        "section_id",
        "prev_section_id",
        "next_section_id",
        "chunk_type",
        "_openrag_indexing_task_id",
        "indexed_at",
        "created_at",
        "updated_at",
    }
)

#: Custom collection property holding the schema version integer.
SCHEMA_VERSION_PROPERTY_KEY = "openrag.schema_version"

#: Scalar time fields that get an ``STL_SORT`` index.
INDEXED_TIME_FIELDS = ["created_at"]

#: Dense vector types. Each embedder owns one dense field.
_DENSE_VECTOR_TYPES = frozenset(
    {
        DataType.BINARY_VECTOR,
        DataType.FLOAT_VECTOR,
        DataType.FLOAT16_VECTOR,
        DataType.BFLOAT16_VECTOR,
        DataType.INT8_VECTOR,
    }
)

#: Milvus caps a collection at ten vector fields, ``sparse`` included.
MAX_VECTOR_FIELDS = 10

#: Largest section ID. Keep section IDs below float64's exact-integer limit so
#: older Milvus 3.0 builds can round-trip them without breaking neighbour
#: links. OpenRAG keeps this folding on newer builds too, so IDs stay stable.
MAX_SECTION_ID = 2**53 - 1
SECTION_ID_KEYS = ("prev_section_id", "section_id", "next_section_id")


#: Dense ANN search params for the HNSW/COSINE index on each dense field. ``ef``
#: governs the search-time candidate pool size and trades recall for latency.
DEFAULT_DENSE_SEARCH_PARAMS: dict[str, Any] = {
    "metric_type": "COSINE",
    "params": {"ef": 64},
}

#: COSINE upper bound for range search. With ``metric_type="COSINE"`` Milvus
#: keeps hits whose similarity is in ``(radius, range_filter]``; cosine
#: similarity maxes at 1.0, so this is the inclusive ceiling and
#: ``similarity_threshold`` supplies the exclusive ``radius`` floor.
COSINE_RANGE_FILTER_MAX = 1.0

#: BM25 search params for the SPARSE_INVERTED_INDEX on ``sparse``.
#: ``drop_ratio_build`` matches the legacy MilvusDB tuning.
DEFAULT_BM25_SEARCH_PARAMS: dict[str, Any] = {
    "metric_type": "BM25",
    "params": {"drop_ratio_build": 0.2},
}

#: Native Milvus 3.0 RRF fusion constant — k=100 matches the legacy MilvusDB
#: tuning and the rank-fusion literature default.
RRF_K = 100

#: Per-call timeout for the construction-time schema-version probe. Deliberately
#: short and independent of ``VectorDBConfig.timeout``: the probe only produces a
#: log line, so a slow metadata RPC must not hold up building the store. An
#: *unreachable* server is already handled — ``MilvusClient`` connects eagerly in
#: ``__init__`` and raises :class:`VDBConnectionError` before the probe runs.
_SCHEMA_PROBE_TIMEOUT = 5.0


def _stored_schema_version(desc: dict[str, Any]) -> int:
    """The schema version in a ``describe_collection`` result.

    Missing or unparseable values read as ``0`` so existing pre-versioning
    collections always look out of date rather than silently passing.
    """
    raw = desc.get("properties", {}).get(SCHEMA_VERSION_PROPERTY_KEY)
    try:
        return int(raw) if raw is not None else 0
    except (ValueError, TypeError):
        return 0


# Avoid serial five-second version probes when a Milvus server's management
# endpoint is temporarily unavailable. Retry after this short cooldown.
_SERVER_VERSION_PROBE_FAILURE_TTL_SECONDS = 30.0

#: How long :meth:`MilvusVectorStore.make_searchable` waits for a flushed field
#: to answer, and how often it asks.
_SEARCHABLE_TIMEOUT = 120.0
_SEARCHABLE_POLL = 0.5

#: Fallback dense-vector dimension for page sizing when the real one is
#: unknown — i.e. a read-only process that never ran ``initialize`` AND the
#: collection-schema probe also failed. Conservatively large so a vector page
#: stays under Milvus's result-size cap for any realistic embedder.
_UNKNOWN_VECTOR_DIM = 4096

#: BM25 analyzer for the ``text`` field. A custom analyzer (``tokenizer`` +
#: ``filter``) inherits nothing, unlike the built-in ``{"type": "standard"}``,
#: so ``lowercase`` is listed explicitly and must come first: Milvus runs this
#: analyzer on the query too, and the ``_english_`` / ``_french_`` lists are
#: lowercase. The marker stop words are inert — the tokenizer splits
#: ``<image_description>`` into ``image`` + ``description`` — and are left as a
#: no-op rather than stop-listed as those (far too common) words.
analyzer_params: dict[str, Any] = {
    "tokenizer": "standard",
    "filter": [
        "lowercase",
        {
            "type": "stop",
            "stop_words": [
                "<image_description>",
                "</image_description>",
                "[Image Placeholder]",
                "_english_",
                "_french_",
                "[CHUNK_START]",
                "[CHUNK_END]",
                "[CONTEXT]",
            ],
        },
    ],
}


def _dense_fields(description: dict[str, Any]) -> dict[str, int]:
    """Dense vector fields of a described collection, with their dimension."""
    return {
        field["name"]: int(field.get("params", {}).get("dim") or 0)
        for field in description.get("fields", [])
        if field.get("type") in _DENSE_VECTOR_TYPES
    }


def _vector_field_count(description: dict[str, Any]) -> int:
    dense_or_sparse = _DENSE_VECTOR_TYPES | {DataType.SPARSE_FLOAT_VECTOR}
    return sum(1 for field in description.get("fields", []) if field.get("type") in dense_or_sparse)


def _scalar_output_fields(description: dict[str, Any]) -> list[str]:
    """Every field of a described collection but the vectors, as ``output_fields``.

    The static fields are named one by one, and the dynamic ones come back
    through ``$meta``. Only fields on the schema are named: Milvus reads an
    unknown name as a dynamic key, and then returns no other dynamic key.
    """
    dense_or_sparse = _DENSE_VECTOR_TYPES | {DataType.SPARSE_FLOAT_VECTOR}
    fields = [field["name"] for field in description.get("fields", []) if field.get("type") not in dense_or_sparse]
    if description.get("enable_dynamic_field"):
        fields.append("$meta")
    return fields


_MILVUS_EXACT_DYNAMIC_INT64_BUILDS = frozenset({"3.0-20261030-af15c80751"})


def _milvus_preserves_dynamic_int64(server_version: Any) -> bool:
    """Whether this Milvus server build preserves large dynamic-field integers.

    Milvus 3.0.5's tested build reports a date-based version string. Accept
    normal semantic versions from 3.0.5 onward too; unrecognized build strings
    remain conservative because intermediate or vendor builds are unverified.
    """
    if isinstance(server_version, Mapping):
        server_version = server_version.get("version")
    if not isinstance(server_version, str):
        return False
    if server_version in _MILVUS_EXACT_DYNAMIC_INT64_BUILDS:
        return True
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", server_version)
    return bool(match and tuple(map(int, match.groups())) >= (3, 0, 5))


def _changed_by_float64(value: Any) -> bool:
    """Whether *value*, or an integer nested in it, would change via float64.

    This models the dynamic-field round trip measured on Milvus 3.0.2. Milvus
    3.0.5 preserves these integers; callers use this only for older or
    unverified server builds.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return int(Decimal(repr(float(value)))) != value
    if isinstance(value, dict):
        return any(_changed_by_float64(item) for item in value.values())
    if isinstance(value, list):
        return any(_changed_by_float64(item) for item in value)
    return False


def _json_bytes(value: Any) -> int:
    """Size of *value* using the serializer PyMilvus uses for dynamic fields."""
    return len(convert_to_json(value))


def _is_dense_vector(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and (not value or isinstance(value[0], numbers.Real))


def _estimated_row_bytes(entity: Mapping[str, Any]) -> int:
    """A row's share of an insert or upsert request, erring high.

    A dense vector travels as float32, four bytes a dimension. The rest is
    counted as JSON, which is what the dynamic fields are sent as, and is larger
    than the protobuf encoding of the static ones (key names, quotes). A value
    under a vector field's name that is not a list of numbers is metadata:
    rows indexed before 2.3.0 can carry such keys.
    """
    vector_bytes = 0
    other: dict[str, Any] = {}
    for key, value in entity.items():
        if is_vector_field_key(key) and _is_dense_vector(value):
            vector_bytes += 4 * len(value)
        else:
            other[key] = value
    try:
        return vector_bytes + len(convert_to_json(other))
    except (MilvusException, TypeError, ValueError, RecursionError):
        # The write reports the real problem; the estimate only has to be large enough.
        return vector_bytes + len(str(other).encode("utf-8"))


async def _finish_write(request: asyncio.Future[Any]) -> Any:
    """Return the write's result; a cancelled caller waits for the request to finish first.

    Milvus can apply a request whose caller gave up on it, after the caller has
    deleted what it wrote. The deadline each write carries bounds the wait.
    """
    cancelled = False
    while not request.done():
        try:
            await asyncio.shield(request)
        except asyncio.CancelledError:
            if request.cancelled():
                raise  # the event loop is closing and cancelled the request itself
            cancelled = True
        except BaseException:
            break  # the request failed: its error is read below
    if cancelled:
        raise asyncio.CancelledError
    return request.result()


def _is_settled(request: asyncio.Future[Any]) -> bool:
    """Whether Milvus acknowledged the write, which is then taken as over.

    Only a success counts, and it answers the last try alone: an earlier one
    that lost its connection could still land after it (D40). An error may be a deadline, a lost connection, or
    Milvus's own timeout on a write it has already logged. Even a refusal for a
    rate limit, which Milvus checks before it writes, only speaks for the last
    try: pymilvus retries a lost connection inside the call, and an earlier try
    may have reached Milvus.
    """
    return request.done() and not request.cancelled() and request.exception() is None


class _PreparationCancelled(Exception):
    """The caller gave up while its rows were being prepared; nothing was written."""


def _stop_if_cancelled(cancelled: threading.Event | None) -> None:
    if cancelled is not None and cancelled.is_set():
        raise _PreparationCancelled


# Preparing a large spreadsheet's rows takes minutes of a thread. Its own
# threads keep several of them from filling the event loop's default executor,
# which the chunk stage and the store's other reads use. Preparation is pure
# Python and holds the GIL, so a third thread would add no throughput; the
# second keeps a small write from waiting behind one large file.
_PREPARATION_THREADS = 2
_preparation_executor = ThreadPoolExecutor(max_workers=_PREPARATION_THREADS, thread_name_prefix="milvus-prepare")


async def _prepare_off_loop[T](prepare: Callable[[threading.Event], T]) -> T:
    """Run *prepare* on the preparation threads, and tell it to stop when the caller is cancelled.

    Fitting a row to Milvus's limits and estimating its share of a request
    cost about 0.1 s for a spreadsheet row with large metadata. On the event
    loop, one 10k-row batch held it for minutes, and every worker lease on the
    actor lapsed meanwhile (#1489). A thread cannot be interrupted, so
    *prepare* checks the event between rows; a caller cancelled while its
    preparation still waits for a thread drops it unrun. Preparation ends
    before the first write, so a row Milvus would refuse fails the call before
    any batch lands.

    *prepare* runs in a copy of the caller's context, as under
    :func:`asyncio.to_thread`, so the truncation warnings it logs keep the
    caller's bound values (the request id, for one).
    """
    cancelled = threading.Event()
    context = contextvars.copy_context()
    try:
        return await asyncio.get_running_loop().run_in_executor(_preparation_executor, context.run, prepare, cancelled)
    except asyncio.CancelledError:
        cancelled.set()
        raise


def _json_string_bytes(value: str, *, ensure_ascii: bool = False) -> int:
    """Size of a string value as encoded inside a JSON container."""
    if ensure_ascii:
        return len(json.dumps(value))
    # Wrapping avoids convert_to_json's special case for top-level JSON strings.
    return len(convert_to_json([value])) - 2


def _truncate_json_string(value: str, max_bytes: int, *, ensure_ascii: bool) -> str:
    """Keep the longest prefix whose JSON encoding fits, including its quotes."""
    if max_bytes <= 2:
        return ""
    if _json_string_bytes(value, ensure_ascii=ensure_ascii) == len(value.encode("utf-8")) + 2:
        return _truncate_utf8(value, max_bytes - 2)

    # Most strings use the UTF-8 fast path above. Only the partially retained
    # escaped string needs a search; exhausted strings return immediately.
    lower, upper = 0, min(len(value), max_bytes - 2)
    while lower < upper:
        middle = (lower + upper + 1) // 2
        if _json_string_bytes(value[:middle], ensure_ascii=ensure_ascii) <= max_bytes:
            lower = middle
        else:
            upper = middle - 1
    return value[:lower]


def _has_cyclic_json_reference(value: Any) -> bool:
    """Return whether JSON containers in *value* refer back to an ancestor.

    PyMilvus converts NumPy object arrays, mappings, and sequences before JSON
    encoding. Its converter walks mappings and lists with a work stack, so a
    cyclic reference can keep that stack growing instead of raising a normal
    serialization error. Track the active traversal path to detect cycles
    while still allowing shared but acyclic values.
    """

    def children(container: Any) -> Iterable[Any] | None:
        if isinstance(container, dict):
            return container.values()
        if isinstance(container, (list, tuple)):
            return container
        if isinstance(container, np.ndarray) and container.dtype.hasobject:
            return container.flat
        return None

    root_children = children(value)
    if root_children is None:
        return False

    active = {id(value)}
    visited: set[int] = set()
    pending: list[tuple[Any, Iterator[Any]]] = [(value, iter(root_children))]
    while pending:
        container, values = pending[-1]
        try:
            child = next(values)
        except StopIteration:
            pending.pop()
            active.remove(id(container))
            visited.add(id(container))
            continue

        child_values = children(child)
        if child_values is None:
            continue
        child_id = id(child)
        if child_id in active:
            return True
        if child_id in visited:
            continue
        active.add(child_id)
        pending.append((child, iter(child_values)))

    return False


def _metadata_values_match(actual: Any, expected: Any) -> bool:
    if actual is expected:
        return True
    # Cycles are reported by the row fitter itself; don't ask PyMilvus's
    # serializer to compare them while deciding which values to protect.
    if _has_cyclic_json_reference([actual, expected]):
        return False
    try:
        actual_json = json.loads(convert_to_json({"value": actual}))
        expected_json = json.loads(convert_to_json({"value": expected}))
        return json.dumps(actual_json, sort_keys=True, separators=(",", ":")) == json.dumps(
            expected_json, sort_keys=True, separators=(",", ":")
        )
    except (MilvusException, TypeError, ValueError, RecursionError):
        return False


def _matching_metadata_keys(entity: dict[str, Any], metadata: Mapping[str, Any] | None) -> frozenset[str]:
    """Return catalog keys whose serialized values match the current row."""
    if not metadata:
        return frozenset()
    return frozenset(
        key for key, expected in metadata.items() if key in entity and _metadata_values_match(entity[key], expected)
    )


def _truncate_utf8(value: str, max_bytes: int) -> str:
    """*value* cut to at most *max_bytes* UTF-8 bytes, never mid-character."""
    return value.encode("utf-8")[: max(max_bytes, 0)].decode("utf-8", errors="ignore")


def _fit_milvus_row_limits(
    entity: dict[str, Any],
    *,
    static_fields: set[str],
    json_max_length: int = MAX_DYNAMIC_FIELD_BYTES,
    json_safety_margin_bytes: int = DEFAULT_JSON_SAFETY_MARGIN_BYTES,
    protected_metadata: Mapping[str, Any] | None = None,
) -> None:
    """Shorten *entity* in place so Milvus accepts it, instead of failing the insert.

    Two per-row limits are counted in bytes: the ``text`` VARCHAR
    (:data:`MAX_LENGTH`) and the configured JSON limit for dynamic metadata.
    Rows already within that limit are left alone; oversized rows must fit
    below it by the configured safety margin. A degenerate output — a caption
    padded with whitespace up to its token budget, say — can exceed either, and
    one such chunk used to fail its whole file. ``content`` and ``context`` are
    shortened first, then the longest remaining strings at any nesting depth;
    each cut is logged. If protected or non-string metadata alone still
    exceeds the limit, fail before sending the row to Milvus.
    """
    fit_target_bytes = json_max_length - json_safety_margin_bytes
    file_id = entity.get("file_id")
    text = entity.get("text")
    if isinstance(text, str) and len(text.encode("utf-8")) > MAX_LENGTH:
        text_is_protected = "text" in PROTECTED_DYNAMIC_KEYS or (
            protected_metadata is not None
            and "text" in protected_metadata
            and _metadata_values_match(text, protected_metadata["text"])
        )
        if text_is_protected:
            raise VDBInsertError(
                f"Protected metadata field 'text' for chunk {file_id!r} exceeds Milvus's {MAX_LENGTH}-byte limit.",
                file_id=file_id,
                field="text",
                bytes=len(text.encode("utf-8")),
                limit=MAX_LENGTH,
            )
        entity["text"] = _truncate_utf8(text, MAX_LENGTH)
        logger.bind(file_id=file_id, field="text", bytes=len(text.encode("utf-8")), limit=MAX_LENGTH).warning(
            "Chunk field over the Milvus limit; truncated."
        )

    dynamic_payload = {k: v for k, v in entity.items() if k not in static_fields}
    if _has_cyclic_json_reference(dynamic_payload):
        raise VDBInsertError(
            f"Cyclic dynamic metadata for chunk {file_id!r} cannot be serialized.",
            file_id=file_id,
        )
    try:
        serialized_dynamic = convert_to_json(dynamic_payload)
    except (MilvusException, TypeError, ValueError, RecursionError) as exc:
        raise VDBInsertError(
            f"Failed to serialize dynamic metadata for chunk {file_id!r}.",
            file_id=file_id,
        ) from exc
    if len(serialized_dynamic) <= json_max_length:
        return

    protected_keys = PROTECTED_DYNAMIC_KEYS | _matching_metadata_keys(entity, protected_metadata)

    # Work on the same JSON-shaped values PyMilvus will store. This also
    # exposes strings nested in tuples and NumPy arrays to the truncator
    # without mutating the source Chunk metadata.
    entity.update(json.loads(serialized_dynamic))

    def json_children(value: dict[str, Any] | list[Any]) -> Iterator[tuple[str | int, Any]]:
        return iter(value.items()) if isinstance(value, dict) else enumerate(value)

    def without_reducible_strings(value: Any) -> Any:
        if isinstance(value, str):
            return ""
        if not isinstance(value, (dict, list)):
            return value

        result: Any = {} if isinstance(value, dict) else [None] * len(value)
        pending: list[tuple[Iterator[tuple[str | int, Any]], Any]] = [(json_children(value), result)]
        while pending:
            children, target = pending[-1]
            try:
                key, child = next(children)
            except StopIteration:
                pending.pop()
                continue

            if key in PROTECTED_DYNAMIC_KEYS:
                target[key] = child
            elif isinstance(child, str):
                target[key] = ""
            elif isinstance(child, (dict, list)):
                replacement: Any = {} if isinstance(child, dict) else [None] * len(child)
                target[key] = replacement
                pending.append((json_children(child), replacement))
            else:
                target[key] = child
        return result

    minimum_payload = {
        key: value if key in protected_keys else without_reducible_strings(value)
        for key, value in entity.items()
        if key not in static_fields
    }
    serialized_minimum = convert_to_json(minimum_payload)
    minimum_bytes = len(serialized_minimum)

    def fail_oversized_metadata(actual_bytes: int) -> None:
        raise VDBInsertError(
            f"Dynamic metadata for chunk {file_id!r} cannot fit the {fit_target_bytes}-byte truncation target "
            f"below Milvus's {json_max_length}-byte limit "
            f"(current size: {actual_bytes}; size after removing reducible strings: {minimum_bytes} bytes).",
            file_id=file_id,
            dynamic_bytes=actual_bytes,
            minimum_bytes=minimum_bytes,
            limit=json_max_length,
            target_bytes=fit_target_bytes,
        )

    if minimum_bytes > fit_target_bytes:
        fail_oversized_metadata(len(serialized_dynamic))

    # Emptying string values preserves container depth and therefore PyMilvus's
    # serializer choice. Its standard-json fallback also escapes non-ASCII.
    ensure_ascii = serialized_minimum == json.dumps(minimum_payload).encode("utf-8")

    def nested_string_slots(parent: Any, key: str | int) -> Iterable[tuple[Any, str | int, str]]:
        value = parent[key]
        if isinstance(value, str):
            yield parent, key, value
            return
        if not isinstance(value, (dict, list)):
            return

        # JSON normalization makes the tree acyclic and gives each nested
        # value its own container. Keeping parent/key slots avoids copying an
        # entire path at every level while preserving depth-first order.
        pending = [(value, json_children(value))]
        while pending:
            current, children = pending[-1]
            try:
                child_key, child = next(children)
            except StopIteration:
                pending.pop()
                continue
            if child_key in PROTECTED_DYNAMIC_KEYS:
                continue
            if isinstance(child, str):
                yield current, child_key, child
            elif isinstance(child, (dict, list)):
                pending.append((child, json_children(child)))

    shrink_first = [
        (entity, key, entity[key])
        for key in SHRINKABLE_DYNAMIC_KEYS
        if key not in static_fields and key not in protected_keys and isinstance(entity.get(key), str)
    ]
    shrink_first_keys = {key for _, key, _ in shrink_first}
    remaining_strings = [
        item
        for key in entity
        if key not in static_fields and key not in protected_keys and key not in shrink_first_keys
        for item in nested_string_slots(entity, key)
    ]
    remaining_strings.sort(key=lambda item: -len(item[2].encode("utf-8")))

    actual_bytes = len(serialized_dynamic)
    truncated_fields = 0
    for parent, key, original in (*shrink_first, *remaining_strings):
        over = actual_bytes - fit_target_bytes
        if over <= 0:
            break
        if not original:
            continue
        value = parent[key]
        if not isinstance(value, str) or not value:
            continue
        string_bytes = _json_string_bytes(value, ensure_ascii=ensure_ascii)
        value = _truncate_json_string(value, string_bytes - over, ensure_ascii=ensure_ascii)
        actual_bytes += _json_string_bytes(value, ensure_ascii=ensure_ascii) - string_bytes
        parent[key] = value
        if value != original:
            truncated_fields += 1

    if actual_bytes > fit_target_bytes:
        fail_oversized_metadata(actual_bytes)
    if truncated_fields:
        logger.bind(
            file_id=file_id,
            fields_truncated=truncated_fields,
            dynamic_bytes_before=len(serialized_dynamic),
            dynamic_bytes_after=actual_bytes,
            limit=json_max_length,
            target_bytes=fit_target_bytes,
        ).warning("Chunk metadata over the Milvus limit; strings truncated.")


_PYMILVUS_DEADLINE = re.compile(r"\[\w+\] Retry (?:timeout: |run out of )")

#: Milvus's own code for an invalid input (pymilvus ``client/utils.py`` reads
#: it so). The deadline message keeps the last try's code and drops its
#: ``is_input_error`` flag, so the code is all that tells a refusal apart.
_INPUT_REFUSAL_CODES = frozenset({1100})

#: Milvus refusing a request for its rate limit or its write quota, in the
#: current codes and the pre-2.4 ``compatible_code`` ones.
_QUOTA_REFUSAL_CODES = frozenset({ErrorCode.RATE_LIMIT, ErrorCode.FORCE_DENY})
_QUOTA_REFUSAL_COMPATIBLE_CODES = frozenset({common_pb2.RateLimit, common_pb2.ForceDeny})


# gRPC codes pymilvus re-raises as they are (its IGNORE_RETRY_CODES) or that
# mean the server is down or out of capacity: the call is fine, Milvus isn't.
_TRANSIENT_RPC_CODES = frozenset(
    {grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.RESOURCE_EXHAUSTED}
)


def _is_transient_rpc(exc: grpc.RpcError) -> bool:
    """A raw gRPC error from a Milvus call that a later try can get through.

    pymilvus re-raises some gRPC errors without wrapping them, a call's own
    deadline (``DEADLINE_EXCEEDED``) among them; the adapter translates them
    as it translates a ``MilvusException``, by their code.
    """
    code = getattr(exc, "code", None)
    if not callable(code) or code() not in _TRANSIENT_RPC_CODES:
        return False
    # gRPC also answers RESOURCE_EXHAUSTED for a message over its size limit,
    # which waiting can't fix: its fixed text says so (grpc core's
    # message_size_filter), as no code does.
    details = getattr(exc, "details", None)
    text = details() if callable(details) else None
    return not (
        code() == grpc.StatusCode.RESOURCE_EXHAUSTED and isinstance(text, str) and _MESSAGE_SIZE_DETAILS in text.lower()
    )


#: gRPC's own text for a message over its size limit (``RESOURCE_EXHAUSTED``),
#: in every form it takes: the C core's "CLIENT: Received message larger than
#: max (5 vs. 4)" and "SERVER: Sent ...", grpc-go's (Milvus's server) "grpc:
#: received message larger than max (5 vs. 4)" and "grpc: trying to send
#: message larger than max ...". Matched lower-cased, anywhere in the details.
_MESSAGE_SIZE_DETAILS = "message larger than max"


def _read_unavailable(exc: BaseException) -> bool:
    """A filter read Milvus couldn't answer for now: the transient errors a write is retried on."""
    if isinstance(exc, MilvusException):
        return _is_transient(exc)
    if isinstance(exc, grpc.RpcError):
        return _is_transient_rpc(exc)
    return False


def _is_quota_refusal(exc: MilvusException) -> bool:
    """Milvus refused the write for its rate limit or its quota, before writing anything."""
    return exc.code in _QUOTA_REFUSAL_CODES or getattr(exc, "compatible_code", None) in _QUOTA_REFUSAL_COMPATIBLE_CODES


def _is_transient(exc: MilvusException) -> bool:
    """Milvus refused the write for its rate limit or its quota, or the write's deadline ran out (#1536).

    A rate-limited write carries ``ErrorCode.RATE_LIMIT`` (``compatible_code``
    is the pre-2.4 field), as pymilvus itself tests it. A write Milvus denies
    outright carries ``ErrorCode.FORCE_DENY``: its memory or disk protection
    stopped writes ("quota exceeded[reason=memory quota exceeded ...]"), or an
    administrator turned them off. Neither is the file's fault, and pymilvus
    doesn't retry it, so it is raised at once and the job waits for Milvus. pymilvus retries such a
    write in place until the call's timeout, and once its deadline runs out it
    raises a *new* ``MilvusException`` with the default code and its own
    message, ``"[<func>] Retry timeout: <t>s"`` or ``"[<func>] Retry run out of
    <n> retry times"``, possibly followed by ``", message=<last error>"``
    (pymilvus 3.0.1, ``retry_on_rpc_failure``); its ``error_handler``
    re-raises it ``from`` itself, so no cause tells the deadline apart. The
    match is anchored on that shape, the ``[<func>] `` prefix included, never
    on the words elsewhere: a refusal of the input is answered at once, and
    its message may quote the user's own text.

    pymilvus checks its deadline before whether the last error is worth a
    retry, and keeps that error's code: a write throttled until the deadline
    whose last try was refused for its input carries the deadline message
    and the refusal's code. The refusal decides.
    """
    if _is_quota_refusal(exc):
        return True
    if exc.code in _INPUT_REFUSAL_CODES:
        return False
    return _PYMILVUS_DEADLINE.match(getattr(exc, "message", "") or "") is not None


class MilvusVectorStore(VectorStore):
    """Milvus 3.0 implementation of :class:`VectorStore`.

    Construction is cheap — one best-effort, short-timeout schema-version probe
    to report a pending migration in the startup logs, and nothing else; the
    collection is materialised on the first :meth:`initialize` call.
    ``initialize`` is idempotent and takes the embedding dimension as an
    argument so the schema does not need to import the embedder.
    """

    def __init__(self, config: VectorDBConfig, *, retry_on_rate_limit: bool = True) -> None:
        """``retry_on_rate_limit=False`` fails a write Milvus refuses for its
        rate limit at once, rather than retrying it in pymilvus until
        ``vectordb.timeout``: the queue worker's store does, so the job goes back
        to the queue as a dependency failure and frees its worker (fail fast).
        The Ray path keeps pymilvus's retry.
        """
        self._config = config
        self._write_retry_kwargs: dict[str, Any] = {} if retry_on_rate_limit else {"retry_on_rate_limit": False}
        self._collection_name = config.collection_name
        self._hybrid = config.hybrid_search
        self._uri = f"http://{config.host}:{config.port}"
        self._timeout = config.timeout
        try:
            self._client = MilvusClient(uri=self._uri, timeout=self._timeout)
            self._async_client = AsyncMilvusClient(uri=self._uri, timeout=self._timeout)
        except MilvusException as e:
            client = getattr(self, "_client", None)
            if client is not None:
                try:
                    client.close()
                except Exception as close_error:
                    logger.warning("Failed to close partially constructed Milvus client", error=str(close_error))
            raise VDBConnectionError(
                f"Failed to connect to Milvus: {e!s}",
                db_url=self._uri,
                db_type="Milvus",
            ) from e

        self._embedding_dimension: int | None = None
        # The dense field a fresh collection is created with: the first writer's.
        self._initial_vector_field: str | None = None
        self._loaded = False
        self._load_lock = asyncio.Lock()
        self._search_schema_checked = False
        self._health_schema_confirmed = False
        self._server_version_checked = False
        self._server_version: str | None = None
        self._server_version_probe_failed_at: float | None = None
        self._server_version_lock = asyncio.Lock()
        # Serializes adding and dropping dense fields.
        self._vector_field_lock = asyncio.Lock()
        # Dense fields this process added and has not flushed a write into yet.
        self._unflushed_fields: set[str] = set()
        # Dense field names on the live schema, ``None`` until read.
        self._dense_fields_cache: frozenset[str] | None = None
        # Default projection of `query_chunks_by_filter`, ``None`` until read.
        # Only dense fields are added or dropped at runtime, so it never goes stale.
        self._scalar_output_fields: list[str] | None = None
        # Connection healing: PyMilvus 3.0 exposes no documented client-level
        # reconnect knob (no retry/keepalive params on MilvusClient or
        # AsyncMilvusClient). Trust the gRPC
        # channel's internal handling, same as the legacy MilvusDB. If
        # production drops surface a real issue, revisit with evidence
        # rather than racing pymilvus's internal channel state.

        # One describe_collection at construction so a pending migration shows
        # up in the startup logs. The API process builds this store while
        # wiring the container and never calls `initialize` afterwards, so
        # without this the mismatch stays invisible until the first upload.
        self.warn_if_migration_pending()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def aclose(self) -> None:
        """Release both clients when a standalone operator command finishes."""
        try:
            await self._async_client.close()
        finally:
            await asyncio.to_thread(self._client.close)

    async def initialize(self, embedding_dimension: int, vector_field: str | None = None) -> None:
        """Materialise the backing Milvus collection.

        Safe to call multiple times. The first caller wins; concurrent callers
        block on the same lock and observe ``_loaded`` set on exit.

        Args:
            embedding_dimension: Dimensionality of the dense vectors that will
                be upserted. Used to size ``vector_field`` in a fresh
                collection. Ignored if the collection already exists.
            vector_field: The caller's dense field, which a fresh collection
                is created with. Required only to create one.
        """
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return
            self._embedding_dimension = embedding_dimension
            self._initial_vector_field = vector_field
            await asyncio.to_thread(self._ensure_loaded)
            self._loaded = True

    def _ensure_loaded(self) -> None:
        """Create-if-absent + load the configured collection.

        Synchronous because the Milvus 3.0 admin/lifecycle endpoints
        (``has_collection``, ``create_collection``, ``load_collection``,
        ``describe_collection``) have no
        async equivalents.
        """
        try:
            if self._client.has_collection(self._collection_name):
                self._check_schema_version()
            else:
                schema = self._create_schema()
                index_params = self._create_index()
                try:
                    self._client.create_collection(
                        collection_name=self._collection_name,
                        schema=schema,
                        consistency_level="Strong",
                        index_params=index_params,
                        enable_dynamic_field=True,
                        properties={SCHEMA_VERSION_PROPERTY_KEY: str(self._config.schema_version)},
                    )
                except MilvusException as e:
                    # A duplicate-create error means another worker may have
                    # won the race after the initial existence check. Other
                    # Milvus errors must keep their original failure state.
                    if "already exist" not in str(e).lower():
                        raise VDBCreateOrLoadCollectionError(
                            f"Failed to create collection `{self._collection_name}`: {e!s}",
                            collection_name=self._collection_name,
                            operation="create_collection",
                        ) from e
                    if not self._client.has_collection(self._collection_name):
                        raise VDBCreateOrLoadCollectionError(
                            f"Failed to create collection `{self._collection_name}`: {e!s}",
                            collection_name=self._collection_name,
                            operation="create_collection",
                        ) from e
                    self._check_schema_version()

            indexed_here = self._wait_for_vector_indexes()
            try:
                self._client.load_collection(self._collection_name)
                if indexed_here:
                    # load_collection does not add a field to an already loaded collection.
                    self._reload_for_new_field()
            except MilvusException as e:
                raise VDBCreateOrLoadCollectionError(
                    f"Failed to load collection `{self._collection_name}`: {e!s}",
                    collection_name=self._collection_name,
                    operation="load_collection",
                ) from e

        except VDBCreateOrLoadCollectionError:
            raise
        except VDBSchemaMigrationRequiredError:
            raise
        except Exception as e:
            raise UnexpectedVDBError(
                f"Unexpected error preparing collection `{self._collection_name}`: {e!s}",
                collection_name=self._collection_name,
            ) from e

    def _wait_for_vector_indexes(self) -> bool:
        """Wait until Milvus exposes every required vector index.

        A dense field with no index is indexed here instead: its creator died
        between adding and indexing it, and only a write to the field would
        index it otherwise, which never comes while loading fails. Returns
        whether this call requested an index.
        """
        deadline = time.monotonic() + self._timeout
        remaining = deadline - time.monotonic()

        if remaining <= 0:
            raise VDBCreateOrLoadCollectionError(
                f"Timed out waiting for vector indexes on collection `{self._collection_name}`.",
                collection_name=self._collection_name,
                operation="wait_for_indexes",
            )

        try:
            description = self._client.describe_collection(
                self._collection_name,
                timeout=remaining,
            )
        except MilvusException as e:
            raise VDBCreateOrLoadCollectionError(
                f"Failed to inspect collection `{self._collection_name}`: {e!s}",
                collection_name=self._collection_name,
                operation="describe_collection",
            ) from e
        fields = {field.get("name") for field in description.get("fields", [])}

        if self._hybrid and "sparse" not in fields:
            raise VDBCreateOrLoadCollectionError(
                f"Collection `{self._collection_name}` has no `sparse` field, but hybrid search is enabled.",
                collection_name=self._collection_name,
                operation="validate_collection_schema",
            )

        # Loading fails on any vector field without an index.
        dense_fields = list(_dense_fields(description))
        required_fields = [*dense_fields, "sparse"] if self._hybrid else dense_fields
        indexed_here: list[str] = []

        while True:
            missing_field = None

            for field in required_fields:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VDBCreateOrLoadCollectionError(
                        f"Timed out waiting for vector indexes on collection `{self._collection_name}`.",
                        collection_name=self._collection_name,
                        operation="wait_for_indexes",
                    )

                try:
                    indexes = self._client.list_indexes(
                        self._collection_name,
                        field_name=field,
                        timeout=remaining,
                    )
                except MilvusException as e:
                    raise VDBCreateOrLoadCollectionError(
                        f"Failed to inspect indexes for collection `{self._collection_name}`: {e!s}",
                        collection_name=self._collection_name,
                        operation="list_indexes",
                    ) from e

                if not indexes:
                    missing_field = field
                    break

            if missing_field is None:
                return bool(indexed_here)

            if missing_field in dense_fields and missing_field not in indexed_here:
                self._index_dense_field(missing_field, timeout=remaining)
                indexed_here.append(missing_field)
                continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VDBCreateOrLoadCollectionError(
                    f"Timed out waiting for vector indexes on collection `{self._collection_name}`.",
                    collection_name=self._collection_name,
                    operation="wait_for_indexes",
                )

            time.sleep(min(0.1, remaining))

    def _index_dense_field(self, field: str, *, timeout: float) -> None:
        index_params = self._client.prepare_index_params()
        self._add_dense_index(index_params, field)
        try:
            # sync=False, as in ensure_vector_field: the build can take minutes.
            self._client.create_index(self._collection_name, index_params, sync=False, timeout=timeout)
        except MilvusException as e:
            raise VDBCreateOrLoadCollectionError(
                f"Failed to index vector field `{field}` of `{self._collection_name}`: {e!s}",
                collection_name=self._collection_name,
                operation="create_index",
            ) from e
        logger.bind(field=field).warning("Indexed a dense vector field its creator left without an index")

    # ------------------------------------------------------------------
    # Schema / index
    # ------------------------------------------------------------------

    def _create_schema(self):
        """Build the OpenRAG hybrid schema.

        Fields: auto-id ``_id`` (INT64 PK), ``text`` (VARCHAR + analyzer),
        ``partition`` (VARCHAR, partition_key), ``file_id`` (VARCHAR), the
        creating embedder's dense field (FLOAT_VECTOR, name and dim from
        :meth:`initialize`), one TIMESTAMPTZ per field in
        :data:`INDEXED_TIME_FIELDS`, and — when ``hybrid_search`` is on —
        ``sparse`` (SPARSE_FLOAT_VECTOR) wired to a native :class:`Function`
        of type :data:`FunctionType.BM25` over ``text``.

        Other embedders' fields are added on their first write by
        :meth:`ensure_vector_field`. The creating one is declared here because
        Milvus refuses a collection without any vector field.
        """
        if self._embedding_dimension is None or self._initial_vector_field is None:
            raise VDBCreateOrLoadCollectionError(
                "embedding_dimension and vector_field must be set before building the schema; "
                "call MilvusVectorStore.initialize(dim, vector_field) first.",
                collection_name=self._collection_name,
                operation="create_schema",
            )

        schema = self._client.create_schema(enable_dynamic_field=True)
        schema.add_field(field_name="_id", datatype=DataType.INT64, is_primary=True, auto_id=True)
        schema.add_field(
            field_name="text",
            datatype=DataType.VARCHAR,
            enable_analyzer=True,
            max_length=MAX_LENGTH,
            analyzer_params=analyzer_params,
        )
        schema.add_field(
            field_name="partition",
            datatype=DataType.VARCHAR,
            max_length=MAX_LENGTH,
            is_partition_key=True,
        )
        schema.add_field(
            field_name="file_id",
            datatype=DataType.VARCHAR,
            max_length=MAX_LENGTH,
        )
        schema.add_field(
            field_name=self._initial_vector_field,
            datatype=DataType.FLOAT_VECTOR,
            dim=self._embedding_dimension,
            # Other embedders' rows leave it null, as they do the fields added later.
            nullable=True,
        )

        for time_field in INDEXED_TIME_FIELDS:
            schema.add_field(field_name=time_field, datatype=DataType.TIMESTAMPTZ, nullable=True)

        if self._hybrid:
            schema.add_field(
                field_name="sparse",
                datatype=DataType.SPARSE_FLOAT_VECTOR,
                index_type="SPARSE_INVERTED_INDEX",
            )
            schema.add_function(
                Function(
                    name="text_bm25_emb",
                    function_type=FunctionType.BM25,
                    input_field_names=["text"],
                    output_field_names=["sparse"],
                )
            )

        return schema

    @staticmethod
    def _add_dense_index(index_params, field_name: str) -> None:
        """Attach the dense-vector index recipe every embedder's field shares."""
        index_params.add_index(
            field_name=field_name,
            index_type="HNSW",
            metric_type="COSINE",
            index_params={"M": 128, "efConstruction": 256, "metric_type": "COSINE"},
        )

    def _create_index(self):
        """Build index params: HNSW/COSINE on the dense field, inverted on scalars,
        STL_SORT on every :data:`INDEXED_TIME_FIELDS` entry, and — only when
        ``hybrid_search`` is enabled — SPARSE_INVERTED_INDEX/BM25 on
        ``sparse`` (k1=1.2, b=0.75) to mirror the schema gating in
        :meth:`_create_schema`.
        """
        index_params = self._client.prepare_index_params()
        index_params.add_index(
            field_name="file_id",
            index_type="INVERTED",
            index_name="file_id_idx",
        )
        index_params.add_index(
            field_name="partition",
            index_type="INVERTED",
            index_name="partition_idx",
        )
        self._add_dense_index(index_params, self._initial_vector_field)
        if self._hybrid:
            index_params.add_index(
                field_name="sparse",
                index_name="sparse_idx",
                index_type="SPARSE_INVERTED_INDEX",
                index_params={
                    "metric_type": "BM25",
                    "inverted_index_algo": "DAAT_MAXSCORE",
                    "bm25_k1": 1.2,
                    "bm25_b": 0.75,
                },
            )
        for time_field in INDEXED_TIME_FIELDS:
            index_params.add_index(
                field_name=time_field,
                index_type="STL_SORT",
                index_name=f"{time_field}_idx",
            )
        return index_params

    # ------------------------------------------------------------------
    # Schema versioning
    # ------------------------------------------------------------------

    def _read_schema_version(self, *, timeout: float | None = None) -> int:
        """The schema version stamped on the live collection.

        ``timeout`` overrides the client default for callers that must not
        block, such as the construction-time probe.
        """
        try:
            desc = self._client.describe_collection(self._collection_name, timeout=timeout)
        except MilvusException as e:
            raise VDBCreateOrLoadCollectionError(
                f"Failed to inspect collection `{self._collection_name}`: {e!s}",
                collection_name=self._collection_name,
                operation="describe_collection",
            ) from e
        return _stored_schema_version(desc)

    def _schema_mismatch_warning(self, stored_version: int, expected_version: int) -> str:
        """Operator-facing description of a schema-version mismatch."""
        if stored_version < expected_version:
            return (
                f"Collection `{self._collection_name}` is at schema version {stored_version}, but this build "
                f"expects {expected_version}. Search and indexing fail until the pending migration(s) are applied. "
                "Run, with OpenRAG stopped: uv run python "
                "services/persistence/migrations/milvus/migrate.py --dry-run (then without --dry-run)."
            )
        warning = (
            f"Collection `{self._collection_name}` is at schema version {stored_version}, ahead of the "
            f"{expected_version} this build expects. It was migrated by a newer OpenRAG: run that version, "
            f"or downgrade the collection with that version's migration runner (--downgrade --target {expected_version})."
        )
        if expected_version < 2 <= stored_version:
            # Reverting version 2 swaps its pre-upgrade backup back in: say so
            # before the operator copies the command, not after the swap.
            warning += (
                " That downgrade reverts version 2, which puts the pre-upgrade backup back in place: "
                "rows indexed since that upgrade leave the live collection."
            )
        return warning

    def warn_if_migration_pending(self) -> None:
        """Log a warning when the collection is not at the configured version.

        The non-raising counterpart to :meth:`_check_schema_version`, for
        callers that want the mismatch visible in the logs without failing —
        a startup probe, say. Best-effort throughout: a collection that does
        not exist yet is not a mismatch, and an unreachable or unreadable
        Milvus is logged and swallowed, because a warning must never be the
        thing that stops the caller. Both RPCs carry
        :data:`_SCHEMA_PROBE_TIMEOUT`, so a server that answers slowly cannot
        hold up construction either.
        """
        try:
            if not self._client.has_collection(self._collection_name, timeout=_SCHEMA_PROBE_TIMEOUT):
                return
            stored_version = self._read_schema_version(timeout=_SCHEMA_PROBE_TIMEOUT)
        except Exception as e:
            logger.warning(
                f"Could not read the schema version of collection `{self._collection_name}`: {e!s}. "
                "Skipping the schema-version check."
            )
            return

        expected_version = self._config.schema_version
        if stored_version == expected_version:
            logger.info(f"Collection `{self._collection_name}` is at schema version {expected_version}.")
            return
        logger.warning(self._schema_mismatch_warning(stored_version, expected_version))

    def _check_schema_version(self) -> None:
        """Compare stored vs. configured schema version; raise on mismatch.

        Logs the mismatch before raising: the exception surfaces to the caller
        as an API error, while the log line carries the command that fixes it.
        """
        expected_version = self._config.schema_version
        stored_version = self._read_schema_version()

        if stored_version != expected_version:
            logger.warning(self._schema_mismatch_warning(stored_version, expected_version))
            raise VDBSchemaMigrationRequiredError(
                f"Collection `{self._collection_name}` is at schema version "
                f"{stored_version} but the application requires version "
                f"{expected_version}. Please perform the migration script.",
                collection_name=self._collection_name,
                stored_version=stored_version,
                expected_version=expected_version,
            )

    # ------------------------------------------------------------------
    # Collection-arg discipline
    # ------------------------------------------------------------------
    #
    # The :class:`VectorStore` ABC carries a ``collection`` argument on most
    # methods; in Milvus terminology a *collection* is the top-level data
    # container (one per store, set by config) while a *partition* is a row
    # tag implemented via ``partition_key``. This store services exactly one
    # Milvus collection, so the ABC's ``collection`` arg either:
    #
    #   * equals ``self._collection_name``    -> accepted, no-op.
    #   * equals the ABC default ``"default"`` -> treated as "use mine".
    #   * anything else                        -> :class:`ValueError`.
    #
    # Partition row-tagging lives exclusively in ``filters['partition']`` (or
    # in ``Chunk.partition`` on the write path).

    _COLLECTION_DEFAULT_SENTINEL = "default"

    def _resolve_collection(self, collection: str) -> str:
        if collection in (self._collection_name, self._COLLECTION_DEFAULT_SENTINEL):
            return self._collection_name
        raise ValueError(
            f"MilvusVectorStore is bound to collection `{self._collection_name}`; "
            f"got `{collection}`. One store services exactly one Milvus collection — "
            "partitions go in filters, not in the `collection` argument."
        )

    # ------------------------------------------------------------------
    # Filter-expression construction
    # ------------------------------------------------------------------

    #: Filter keys with dedicated semantics, pulled out before the generic
    #: ``key == value`` loop runs. ``partition`` is the partition_key row
    #: tag; ``expr`` is a raw-expression escape hatch.
    _SPECIAL_FILTER_KEYS = frozenset({"partition", "expr", TRACE_FILE_SCOPE_KIND_KEY})

    #: Partition values that mean "do not filter by partition".
    _PARTITION_WILDCARDS = frozenset({"all"})

    # Whitespace-stripped, lowercased raw expressions that match every row.
    # ``delete_by_filter`` rejects these so callers don't accidentally wipe
    # the collection through ``filters={"expr": "1==1"}`` — explicit drops
    # must go through :meth:`drop_collection`.
    _TAUTOLOGICAL_EXPRS = frozenset({"true", "1==1"})

    # Always-false predicate for an empty ``IN`` list. Milvus 3.0 rejects a
    # bare ``false`` literal ("predicate is not a boolean expression"), so the
    # match-nothing sentinel must be a comparison it can plan.
    _MATCH_NOTHING_EXPR = "1 == 0"

    @staticmethod
    def _format_value(value: Any) -> str:
        """Render a scalar as a Milvus filter literal.

        Strings are double-quoted with ``\\`` and ``"`` escaped; bools are
        rendered lower-case; ints / floats pass through unquoted.
        """
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return str(value)
        s = str(value).replace("\\", "\\\\").replace('"', '\\"')
        return f'"{s}"'

    def _build_filter_expr(self, filters: dict[str, Any] | None) -> str:
        """Translate a filter dict into a Milvus boolean expression.

        Rules:
            * ``filters['partition']`` builds the partition_key clause.
              Value ``"all"`` (or ``["all"]``) is the explicit wildcard and
              skips the clause. A non-empty list/tuple becomes
              ``partition in [...]``. An **empty** list/tuple means "no
              accessible partition" and short-circuits to
              :data:`_MATCH_NOTHING_EXPR` (fail closed) — it must never widen
              to every partition. Mixing a wildcard with explicit partitions
              in the same list raises ``ValueError`` — that combination is
              rejected rather than silently widened to every partition.
            * ``filters['expr']`` is appended verbatim as an escape hatch
              for callers that need operators the dict form cannot express.
            * Any other key with a scalar value becomes ``key == <literal>``.
            * Any other key with a list/tuple value becomes ``key in [...]``.
              Empty list/tuple short-circuits to :data:`_MATCH_NOTHING_EXPR`
              (an always-false comparison Milvus can plan — a bare ``false``
              literal is rejected).

        Workspace-id resolution, role checks, and other PG concerns are
        upstream concerns — they resolve to ``file_id`` lists before reaching
        this store.
        """
        filters = dict(filters or {})
        parts: list[str] = []

        partition = filters.pop("partition", None)
        if isinstance(partition, (list, tuple)):
            has_wildcard = any(p in self._PARTITION_WILDCARDS for p in partition)
            if has_wildcard and len(partition) > 1:
                raise ValueError("`partition` cannot mix wildcard with explicit values.")
            if has_wildcard:
                pass  # explicit "all" wildcard → intentionally unscoped, no clause
            elif not partition:
                # SECURITY (fail closed): an empty partition list means the
                # caller resolved to *no* accessible partition (e.g. a user
                # with zero memberships hitting `openrag-all`). It must match
                # NOTHING, never every partition. Failing open here dropped the
                # clause entirely and leaked cross-tenant rows — a query scoped
                # to one partition returning another tenant's chunks. Restore
                # the pre-refactor behaviour (`partition in []` matched nothing).
                return self._MATCH_NOTHING_EXPR
            else:
                quoted = ", ".join(self._format_value(p) for p in partition)
                parts.append(f"partition in [{quoted}]")
        elif partition is not None and partition not in self._PARTITION_WILDCARDS:
            parts.append(f"partition == {self._format_value(partition)}")

        raw_expr = filters.pop("expr", None)

        for key, value in filters.items():
            if key in self._SPECIAL_FILTER_KEYS:
                continue  # already handled above
            if isinstance(value, (list, tuple)):
                if not value:
                    return self._MATCH_NOTHING_EXPR  # empty IN list — match nothing
                quoted = ", ".join(self._format_value(v) for v in value)
                parts.append(f"{key} in [{quoted}]")
            else:
                parts.append(f"{key} == {self._format_value(value)}")

        if raw_expr:
            parts.append(str(raw_expr))

        if len(parts) <= 1:
            return parts[0] if parts else ""
        # Multiple predicates: wrap each in parentheses when joining so a
        # user-supplied filter (the ``expr`` escape hatch) cannot escape the
        # partition scope via operator precedence — Milvus binds ``and`` tighter
        # than ``or``, so an unparenthesised
        # ``partition == 'p' and text != "" or partition == 'q'`` would leak
        # another tenant's chunks.
        return " and ".join(f"({part})" for part in parts)

    # ------------------------------------------------------------------
    # Sync paginated query helper (Milvus 3.0 query_iterator is sync-only)
    # ------------------------------------------------------------------

    def _vector_dim(self) -> int:
        """Best-effort dense-vector width of one row, for page sizing.

        The sum of every dense field's dimension, since ``"*"`` returns them
        all. Read from the live schema on each call, because another process
        may have added a field; too small a value re-introduces the
        oversized-page failure this guard exists to prevent. Falls back to the
        :meth:`initialize` value, then to :data:`_UNKNOWN_VECTOR_DIM`.
        """
        try:
            width = sum(
                _dense_fields(self._client.describe_collection(self._collection_name, timeout=self._timeout)).values()
            )
        except Exception:
            width = 0
        return width or self._embedding_dimension or _UNKNOWN_VECTOR_DIM

    def _safe_batch_size(self, output_fields: list[str]) -> int:
        """Cap the batch so one page stays under Milvus's ~64MB result limit.

        Only matters when a dense field rides along (~dim*4 bytes/row);
        explicit scalar projections are small, so they keep the large default.
        Milvus 3.0 returns the vectors for the ``"*"`` wildcard too — the search
        path strips them post-hoc and ``query_chunks_by_filter(["*"])`` leaks
        them — so ``"*"`` counts as vector-inclusive here. The dimension comes
        from :meth:`_vector_dim`, not a fixed guess, so a read-only process
        still sizes pages to the real collection.
        """
        if "*" not in output_fields and not any(is_vector_field_key(f) for f in output_fields):
            return 16_000
        dim = self._vector_dim()
        budget = 32 * 1024 * 1024  # ~half of Milvus's ~64MB cap
        per_row = dim * 4 + 6_144  # float32 vector + text/metadata headroom
        return max(1, min(16_000, budget // per_row))

    def _bounded_query_iterator(self, **kwargs: Any) -> Any:
        """``query_iterator`` with the configured VDB timeout on what pymilvus lets it reach.

        The timeout bounds each page's query, which pymilvus passes it to. It
        does not reach the ``describe_collection`` the iterator's constructor
        sends (pymilvus 3.0.2 to 3.0.4 call it without a deadline), so a
        bounded one is sent first: a Milvus that has stopped answering fails
        here within the timeout instead of holding the thread in the
        constructor. Only one that stops in the moment between the two calls
        is still not bounded. Synchronous, like the iterator.
        """
        self._client.describe_collection(collection_name=kwargs["collection_name"], timeout=self._timeout)
        return self._client.query_iterator(**kwargs, timeout=self._timeout)

    def _iter_query(
        self,
        expr: str,
        output_fields: list[str],
        batch_size: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Drain a Milvus 3.0 ``query_iterator`` into a list.

        ``batch_size`` defaults to :meth:`_safe_batch_size`, which shrinks the
        page for vector-inclusive projections so one page stays under Milvus's
        result-size limit. Without ``limit`` the iterator drains the filter;
        with it, iteration stops as soon as the requested number of rows exists.

        Synchronous; call via :func:`asyncio.to_thread` from async methods.
        """
        if batch_size is None:
            batch_size = self._safe_batch_size(output_fields)
        if limit is not None:
            if limit <= 0:
                return []
            batch_size = min(batch_size, limit)
        iterator = self._bounded_query_iterator(
            collection_name=self._collection_name,
            filter=expr,
            batch_size=batch_size,
            output_fields=output_fields,
        )
        out: list[dict[str, Any]] = []
        try:
            while True:
                batch = iterator.next()
                if not batch:
                    break
                out.extend(batch)
                if limit is not None and len(out) >= limit:
                    break
        finally:
            iterator.close()
        return out if limit is None else out[:limit]

    # ------------------------------------------------------------------
    # ID round-trip (Chunk.id: str  <-->  Milvus _id: INT64 auto_id PK)
    # ------------------------------------------------------------------

    @staticmethod
    def _str_id_to_milvus(id_str: str) -> int | None:
        """Coerce a ``Chunk.id`` string to a Milvus INT64 ``_id``.

        Returns ``None`` for non-numeric IDs (e.g. fresh UUIDs that have not
        been round-tripped through Milvus yet) so callers can skip them
        rather than crash a batch delete.
        """
        try:
            return int(id_str)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _milvus_id_to_str(id_int: int) -> str:
        """Convert a Milvus ``_id`` (INT64) back to the domain string form."""
        return str(id_int)

    # ------------------------------------------------------------------
    # Entity construction
    # ------------------------------------------------------------------

    @staticmethod
    def _gen_chunk_order_metadata(n: int) -> list[dict[str, int | None]]:
        """Generate prev/section/next IDs for a batch of ``n`` chunks.

        The batch is one file, and neighbour lookups are scoped to that file,
        so the IDs only need to be consecutive within it. The random base keeps
        them unique across a partition too, for readers that predate the file
        scoping. Every ID stays at or below :data:`MAX_SECTION_ID`.
        """
        if n <= 0:
            return []
        base = secrets.randbelow(MAX_SECTION_ID - n + 1)
        ids = [base + i for i in range(n)]
        return [
            {
                "prev_section_id": ids[i - 1] if i > 0 else None,
                "section_id": ids[i],
                "next_section_id": ids[i + 1] if i < n - 1 else None,
            }
            for i in range(n)
        ]

    @staticmethod
    def _chunk_to_entity(
        chunk: Chunk,
        *,
        indexed_at: str,
        order: dict[str, int | None],
        vector_field: str,
        json_max_length: int = MAX_DYNAMIC_FIELD_BYTES,
        json_safety_margin_bytes: int = DEFAULT_JSON_SAFETY_MARGIN_BYTES,
        protected_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the Milvus insert payload for one chunk.

        Layering: start from the free-form ``chunk.metadata`` dict, then
        overwrite with the typed Chunk fields so the strict domain model
        always wins over caller-supplied metadata keys with the same name.
        ``_id`` is intentionally omitted — Milvus assigns it via ``auto_id``.
        """
        entity: dict[str, Any] = dict(chunk.metadata)
        entity.update(
            {
                "text": chunk.text,
                vector_field: chunk.embedding,
                "partition": chunk.partition,
                "file_id": chunk.document_id,
                "chunk_type": chunk.chunk_type.value,
                "page": chunk.page_number,
                "indexed_at": indexed_at,
                **order,
            }
        )
        # Optional typed fields only emitted when set, to avoid stamping
        # nulls into the dynamic schema.
        for field, value in (
            ("chunk_index", chunk.chunk_index),
            ("token_count", chunk.token_count),
            ("header", chunk.header),
            ("context", chunk.context),
            ("content", chunk.content),
        ):
            if value is not None:
                entity[field] = value
        _fit_milvus_row_limits(
            entity,
            static_fields={"text", "partition", "file_id", vector_field, *INDEXED_TIME_FIELDS},
            json_max_length=json_max_length,
            json_safety_margin_bytes=json_safety_margin_bytes,
            protected_metadata=protected_metadata,
        )
        return entity

    def _write_batches(
        self, entities: list[dict[str, Any]], cancelled: threading.Event | None = None
    ) -> list[list[dict[str, Any]]]:
        """Split *entities* into requests Milvus accepts.

        Milvus refuses a request larger than its ``proxy.grpc.serverMaxRecvSize``
        (128 MiB by default), and a file's rows are not bounded: one worksheet
        can make tens of thousands of chunks, about 10 KB each with a
        1024-dimension vector. Well below that limit, a 56 MiB request put
        Milvus 3.0.5's WAL rate limiter (``streaming.walRateLimit.recoveryStorage``)
        into recovery, and the next write waited about a minute. A batch ends
        before its estimated size passes ``insert_batch_max_bytes`` (16 MiB) or
        its row count ``insert_batch_max_rows``. A row over the byte budget on
        its own is sent alone.

        Synchronous and proportional to the rows' size; call it through
        :meth:`_prepare_batches`, which stops it with *cancelled*.
        """
        max_bytes = self._config.insert_batch_max_bytes
        max_rows = self._config.insert_batch_max_rows
        batches: list[list[dict[str, Any]]] = []
        batch: list[dict[str, Any]] = []
        batch_bytes = 0
        for entity in entities:
            _stop_if_cancelled(cancelled)
            row_bytes = _estimated_row_bytes(entity)
            if batch and (batch_bytes + row_bytes > max_bytes or len(batch) >= max_rows):
                batches.append(batch)
                batch, batch_bytes = [], 0
            batch.append(entity)
            batch_bytes += row_bytes
        if batch:
            batches.append(batch)
        return batches

    async def _prepare_batches(
        self, rows: Callable[[threading.Event], list[dict[str, Any]]]
    ) -> list[list[dict[str, Any]]]:
        """Build the rows with *rows* and split them into requests, off the event loop.

        *rows* receives the cancellation event and checks it between rows with
        :func:`_stop_if_cancelled`. PyMilvus still builds each request on the
        loop, about 2 s for a full 16 MiB batch, and yields at the RPC.
        """
        return await _prepare_off_loop(lambda cancelled: self._write_batches(rows(cancelled), cancelled))

    async def _write_in_batches(
        self,
        write: Callable[..., Awaitable[Any]],
        batches: list[list[dict[str, Any]]],
        *,
        operation: str,
        count_key: str,
        write_guard: VectorWriteGuard | None = None,
        **kwargs: Any,
    ) -> int:
        """Send *batches* (from :meth:`_prepare_batches`) through *write*, in order; return the rows written.

        A failed batch raises, and the batches before it stay written. Indexing
        and copies mark their rows with the task and delete them by that mark
        when the task fails, a metadata change writes the file's rows back as
        they were, and a vector write is completed by sending it again. A cancel stops the write once the batch in flight has
        finished, so no batch lands after that delete.

        Each batch carries ``vectordb.timeout`` as its deadline: PyMilvus applies
        the client's own timeout only when connecting, and a write without one
        would keep a cancel waiting for as long as Milvus does not answer.

        *write_guard* is entered around each batch, with that deadline: a
        writer that may no longer write stops there, before the batch is sent.
        """
        written = 0
        for number, batch in enumerate(batches, 1):
            where = f" (batch {number} of {len(batches)})" if len(batches) > 1 else ""
            # The guard's own errors go through as they are: only the write's are Milvus's.
            admission = nullcontext(VectorWrite()) if write_guard is None else write_guard(self._timeout)
            async with admission as admitted:
                request = asyncio.ensure_future(
                    write(
                        collection_name=self._collection_name,
                        data=batch,
                        timeout=self._timeout,
                        **self._write_retry_kwargs,
                        **kwargs,
                    )
                )
                try:
                    result = await _finish_write(request)
                except MilvusException as e:
                    # Milvus refusing the write for its rate limit, or pymilvus running
                    # out of time retrying it, is a dependency outage, not a bad write
                    # (#1536): the classifier sees our class.
                    error_class = VDBUnavailableError if _is_transient(e) else VDBInsertError
                    raise error_class(
                        f"Milvus {operation} failed{where}: {e!s}",
                        collection_name=self._collection_name,
                    ) from e
                except grpc.RpcError as e:
                    raise (VDBUnavailableError if _is_transient_rpc(e) else VDBInsertError)(
                        f"Milvus {operation} failed{where}: {e!s}",
                        collection_name=self._collection_name,
                    ) from e
                except Exception as e:
                    raise UnexpectedVDBError(
                        f"Unexpected error during Milvus {operation}{where}: {e!s}",
                        collection_name=self._collection_name,
                    ) from e
                finally:
                    admitted.settled = _is_settled(request)
            # Milvus 3.0 returns {"insert_count": N, "ids": [...], "cost": ...};
            # count the batch if the server omits the count.
            written += int(result.get(count_key, len(batch))) if isinstance(result, dict) else len(batch)
        return written

    # ------------------------------------------------------------------
    # VectorStore ABC — writes
    # ------------------------------------------------------------------

    async def upsert(
        self,
        chunks: list[Chunk],
        collection: str = "default",
        *,
        indexed_at: datetime | None = None,
        vector_field: str | None = None,
        protected_metadata: Mapping[str, Any] | None = None,
        write_guard: VectorWriteGuard | None = None,
    ) -> int:
        """Insert pre-embedded chunks into the backing Milvus collection.

        ``chunk.partition`` is authoritative — the ``collection`` argument is
        accepted for ABC compatibility but does not override per-chunk
        partition values. Every chunk MUST carry a populated ``embedding``;
        embedding is an upstream pipeline concern, not a store concern.

        ``indexed_at`` lets the caller pin a single indexation timestamp so the
        Milvus chunks and the Postgres ``files`` row agree; when omitted it
        defaults to the current time (legacy behaviour).

        Large inputs are written in several requests (:meth:`_write_batches`),
        once every row is prepared (:meth:`_prepare_batches`). ``write_guard``
        is entered around each.
        """
        self._resolve_collection(collection)
        if not chunks:
            return 0

        missing = [c.id for c in chunks if c.embedding is None]
        if missing:
            raise VDBInsertError(
                f"upsert received {len(missing)} chunk(s) with no embedding; embed before calling the vector store.",
                collection_name=self._collection_name,
            )

        indexed_at = (indexed_at or datetime.now(UTC)).isoformat()
        order_metadata = self._gen_chunk_order_metadata(len(chunks))
        field = resolve_vector_field(vector_field)

        def rows(cancelled: threading.Event) -> list[dict[str, Any]]:
            entities = []
            for c, o in zip(chunks, order_metadata, strict=True):
                _stop_if_cancelled(cancelled)
                entities.append(
                    self._chunk_to_entity(
                        c,
                        indexed_at=indexed_at,
                        order=o,
                        vector_field=field,
                        json_max_length=self._config.json_max_length,
                        json_safety_margin_bytes=self._config.json_safety_margin_bytes,
                        protected_metadata=protected_metadata,
                    )
                )
            return entities

        batches = await self._prepare_batches(rows)
        inserted = await self._write_in_batches(
            self._async_client.insert,
            batches,
            operation="insert",
            count_key="insert_count",
            write_guard=write_guard,
        )
        await self._flush_new_fields([field])
        return inserted

    def _parse_search_response(self, response: Any) -> list[dict[str, Any]]:
        """Normalise a Milvus 3.0 search/hybrid_search response to raw dicts.

        Each record has ``id`` (stringified for :class:`Chunk` round-trip),
        ``score`` (distance for dense, fused RRF score for hybrid), and the
        entity's output fields except the dense vectors.
        """
        if not response:
            return []
        out: list[dict[str, Any]] = []
        for hit in response[0]:
            entity = hit.get("entity", {}) if isinstance(hit, dict) else {}
            record = {k: v for k, v in entity.items() if not is_vector_field_key(k)}
            # The primary key field is named ``_id`` (auto_id INT64), so Milvus
            # exposes it on the hit as ``_id`` and also inside ``entity`` — NOT
            # under the generic ``id`` key. Reading ``id`` yielded a literal
            # "None" string for every search result.
            pk = hit.get("_id")
            if pk is None:
                pk = entity.get("_id")
            record["id"] = self._milvus_id_to_str(pk) if pk is not None else None
            record["score"] = hit.get("distance")
            out.append(record)
        return out

    @staticmethod
    def _trace_candidates(
        rows: list[dict[str, Any]],
        score_name: str | None,
        *,
        limit: int | None = None,
    ) -> list[TraceCandidate]:
        """Project store rows through Task 1's content-free candidate serializer."""
        chunks: list[Chunk] = []
        scores: list[float | None] = []
        visible_rows = rows if limit is None else rows[: max(limit, 0)]
        for row in visible_rows:
            raw_id = row.get("id")
            if raw_id is None:
                continue
            raw_document_id = row.get("file_id")
            chunks.append(
                Chunk(
                    id=str(raw_id),
                    document_id=str(raw_document_id) if raw_document_id is not None else "",
                    partition=str(row["partition"]) if row.get("partition") is not None else "default",
                )
            )
            raw_score = row.get("score")
            score = float(raw_score) if isinstance(raw_score, (int, float)) else None
            scores.append(score if score is not None and math.isfinite(score) else None)

        candidates = candidates_from_chunks(chunks)
        if score_name is None:
            return candidates
        return [
            candidate.model_copy(update={"scores": {score_name: score}}) if score is not None else candidate
            for candidate, score in zip(candidates, scores, strict=True)
        ]

    @staticmethod
    def _row_ids(rows: list[dict[str, Any]]) -> set[str]:
        return {str(row["id"]) for row in rows if row.get("id") is not None}

    @staticmethod
    def _mark_removed_candidates(
        candidates: list[TraceCandidate],
        advanced_ids: set[str],
        code: RemovalReasonCode,
        explanation: str,
    ) -> list[TraceCandidate]:
        reason = TraceRemovalReason(code=code, explanation=explanation)
        return [
            candidate if candidate.id in advanced_ids else candidate.model_copy(update={"removal_reason": reason})
            for candidate in candidates
        ]

    @staticmethod
    def _scope_relaxed_diagnostic_filters(
        filters: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], object | None, str | None]:
        """Relax only a recognized file scope for its own diagnostic query."""
        relaxed = dict(filters or {})
        file_scope_kind = relaxed.pop(TRACE_FILE_SCOPE_KIND_KEY, None)
        candidate_scope = relaxed.get("file_id")
        if file_scope_kind in {"workspace", "attachment", "file"} and candidate_scope:
            file_scope = relaxed.pop("file_id", None)
        else:
            file_scope = None
            file_scope_kind = None
        return relaxed, file_scope, file_scope_kind

    @staticmethod
    def _temporal_relaxed_diagnostic_filters(filters: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
        """Relax only a simple temporal filter for its own diagnostic query."""
        relaxed = dict(filters or {})
        relaxed.pop(TRACE_FILE_SCOPE_KIND_KEY, None)
        raw_expr = relaxed.get("expr")
        temporal_relaxed = isinstance(raw_expr, str) and re.fullmatch(
            r'\s*(?:created_at|indexed_at)\s*(?:==|!=|>=|<=|>|<)\s*(?:ISO\s+)?(?:"[^"\r\n]*"|\'[^\'\r\n]*\')\s*',
            raw_expr,
            re.I,
        )
        if temporal_relaxed:
            relaxed.pop("expr", None)
        return relaxed, bool(temporal_relaxed)

    @classmethod
    def _relaxed_diagnostic_filters(
        cls,
        filters: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], object | None, bool, str | None]:
        """Return combined relaxations for compatibility with direct callers."""
        scope_filters, file_scope, file_scope_kind = cls._scope_relaxed_diagnostic_filters(filters)
        _, temporal_relaxed = cls._temporal_relaxed_diagnostic_filters(filters)
        if temporal_relaxed:
            scope_filters.pop("expr", None)
        return scope_filters, file_scope, temporal_relaxed, file_scope_kind

    @staticmethod
    def _merge_diagnostic_candidates(
        results: list[tuple[list[TraceCandidate], set[str], int, float, Exception | None]],
    ) -> tuple[list[TraceCandidate], int]:
        """Merge result sets, prioritizing the primary scoped query for trace budget."""
        by_id: dict[str, TraceCandidate] = {}
        result_ids: set[str] = set()
        for candidates, ids, _count, _duration, _error in results:
            result_ids.update(ids)
            for candidate in candidates:
                by_id.setdefault(candidate.id, candidate)
        merged = [candidate.model_copy(update={"rank": rank}) for rank, candidate in enumerate(by_id.values(), 1)]
        return merged, len(result_ids)

    @staticmethod
    def _mark_dense_filter_removals(
        candidates: list[TraceCandidate],
        advanced_ids: set[str],
        *,
        file_scope: object | None,
        file_scope_kind: str | None,
        temporal_relaxed: bool,
        similarity_threshold: float | None,
    ) -> list[TraceCandidate]:
        file_reasons: dict[str, tuple[RemovalReasonCode, str]] = {
            "workspace": ("workspace_filter", "Candidate was outside the authorized workspace file scope."),
            "attachment": ("attachment_filter", "Candidate was outside the requested attachment scope."),
            "file": ("file_filter", "Candidate was outside the requested file scope."),
        }
        if file_scope is None or file_scope_kind not in file_reasons:
            allowed_file_ids = None
            file_reason = None
            file_explanation = None
        else:
            values = file_scope if isinstance(file_scope, (list, tuple, set)) else [file_scope]
            allowed_file_ids = {str(value) for value in values}
            file_reason, file_explanation = file_reasons[file_scope_kind]

        marked: list[TraceCandidate] = []
        for candidate in candidates:
            if candidate.id in advanced_ids:
                marked.append(candidate)
                continue
            if (
                allowed_file_ids is not None
                and file_reason is not None
                and file_explanation is not None
                and candidate.document_id not in allowed_file_ids
            ):
                reason = TraceRemovalReason(code=file_reason, explanation=file_explanation)
            elif (
                similarity_threshold is not None
                and candidate.scores.get("dense") is not None
                and candidate.scores["dense"] <= similarity_threshold
            ):
                reason = TraceRemovalReason(
                    code="dense_threshold",
                    explanation="Candidate did not pass the configured dense similarity threshold.",
                )
            elif temporal_relaxed:
                reason = TraceRemovalReason(
                    code="temporal_filter",
                    explanation="Candidate did not pass the request's temporal filter.",
                )
            else:
                marked.append(candidate)
                continue
            marked.append(candidate.model_copy(update={"removal_reason": reason}))
        return marked

    async def _diagnostic_search(
        self,
        *,
        data: list[Any],
        anns_field: str,
        search_params: dict[str, Any],
        top_k: int,
        expr: str,
        score_name: str,
        candidate_limit: int,
    ) -> tuple[list[TraceCandidate], set[str], int, float, Exception | None]:
        started = time.perf_counter()
        try:
            response = await self._async_client.search(
                collection_name=self._collection_name,
                data=data,
                anns_field=anns_field,
                search_params=search_params,
                limit=top_k,
                filter=expr,
                output_fields=["file_id", "partition"],
            )
            rows = self._parse_search_response(response)
            return (
                self._trace_candidates(rows, score_name, limit=candidate_limit),
                self._row_ids(rows),
                len(rows),
                time.perf_counter() - started,
                None,
            )
        except Exception as error:
            return [], set(), 0, time.perf_counter() - started, error

    @staticmethod
    def _record_diagnostic_stage(
        trace: RetrievalTraceBuilder,
        name: str,
        candidates: list[TraceCandidate],
        candidate_count: int,
        duration: float,
        error: Exception | None,
    ) -> None:
        if error is None:
            trace.record_stage(
                name,
                status="complete",
                candidates=candidates,
                candidate_count=candidate_count,
                duration_seconds=duration,
            )
            return
        trace.record_stage(
            name,
            status="error",
            candidates=candidates,
            candidate_count=candidate_count,
            duration_seconds=duration,
            error=str(error),
        )
        trace.record_error(name, error)

    async def _record_hybrid_diagnostics(
        self,
        *,
        trace: RetrievalTraceBuilder,
        embedding: list[float],
        query_text: str,
        top_k: int,
        filters: dict[str, Any] | None,
        similarity_threshold: float | None,
        fused_rows: list[dict[str, Any]],
        vector_field: str,
    ) -> None:
        """Run opt-in ANN legs after production ordering is already fixed."""
        scope_filters, file_scope, file_scope_kind = self._scope_relaxed_diagnostic_filters(filters)
        temporal_filters, temporal_relaxed = self._temporal_relaxed_diagnostic_filters(filters)
        expr = self._build_filter_expr(filters)
        calls = [
            self._diagnostic_search(
                data=[embedding],
                anns_field=vector_field,
                search_params=self._dense_search_params(None),
                top_k=top_k,
                expr=expr,
                score_name="dense",
                candidate_limit=trace.candidate_capacity_for_stage("dense_before_threshold"),
            ),
            self._diagnostic_search(
                data=[embedding],
                anns_field=vector_field,
                search_params=self._dense_search_params(similarity_threshold),
                top_k=top_k,
                expr=expr,
                score_name="dense",
                candidate_limit=trace.candidate_capacity_for_stage("dense_after_threshold"),
            ),
            self._diagnostic_search(
                data=[query_text],
                anns_field="sparse",
                search_params=DEFAULT_BM25_SEARCH_PARAMS,
                top_k=top_k,
                expr=expr,
                score_name="sparse",
                candidate_limit=trace.candidate_capacity_for_stage("sparse"),
            ),
        ]
        if file_scope is not None and file_scope_kind is not None:
            calls.append(
                self._diagnostic_search(
                    data=[embedding],
                    anns_field=vector_field,
                    search_params=self._dense_search_params(similarity_threshold),
                    top_k=top_k,
                    expr=self._build_filter_expr(scope_filters),
                    score_name="dense",
                    candidate_limit=trace.candidate_capacity_for_stage("dense_before_threshold"),
                )
            )
        if temporal_relaxed:
            calls.append(
                self._diagnostic_search(
                    data=[embedding],
                    anns_field=vector_field,
                    search_params=self._dense_search_params(similarity_threshold),
                    top_k=top_k,
                    expr=self._build_filter_expr(temporal_filters),
                    score_name="dense",
                    candidate_limit=trace.candidate_capacity_for_stage("dense_before_threshold"),
                )
            )
        results = await asyncio.gather(*calls)
        before_result, after_result, sparse_result = results[:3]
        before_results = [before_result, *results[3:]]
        before, before_count = self._merge_diagnostic_candidates(before_results)
        before_duration = max(result[3] for result in before_results)
        first_error_index = next(
            (index for index, result in enumerate(before_results) if result[4] is not None),
            None,
        )
        before_error = before_results[first_error_index][4] if first_error_index is not None else None
        for index, result in enumerate(before_results):
            if result[4] is not None and index != first_error_index:
                trace.record_error("dense_before_threshold", result[4])
        after, after_ids, after_count, after_duration, after_error = after_result
        sparse, _sparse_ids, sparse_count, sparse_duration, sparse_error = sparse_result
        fused_ids = self._row_ids(fused_rows)
        fused = self._trace_candidates(
            fused_rows,
            "fused",
            limit=trace.candidate_capacity_for_stage("hybrid_fused"),
        )

        if before_error is None and after_error is None:
            before = self._mark_dense_filter_removals(
                before,
                after_ids,
                file_scope=file_scope,
                file_scope_kind=file_scope_kind,
                temporal_relaxed=temporal_relaxed,
                similarity_threshold=similarity_threshold,
            )
        if after_error is None:
            after = self._mark_removed_candidates(
                after,
                fused_ids,
                "hybrid_top_k",
                "Candidate did not advance into the production hybrid top-k.",
            )
        if sparse_error is None:
            sparse = self._mark_removed_candidates(
                sparse,
                fused_ids,
                "hybrid_top_k",
                "Candidate did not advance into the production hybrid top-k.",
            )

        trace.timings["dense_search"] = max(before_duration, after_duration)
        trace.timings["sparse_search"] = sparse_duration
        self._record_diagnostic_stage(
            trace, "dense_before_threshold", before, before_count, before_duration, before_error
        )
        self._record_diagnostic_stage(trace, "dense_after_threshold", after, after_count, after_duration, after_error)
        self._record_diagnostic_stage(trace, "sparse", sparse, sparse_count, sparse_duration, sparse_error)
        trace.record_stage(
            "hybrid_fused",
            status="complete",
            candidates=fused,
            candidate_count=len(fused_rows),
        )

    async def _record_dense_diagnostics(
        self,
        *,
        trace: RetrievalTraceBuilder,
        embedding: list[float],
        top_k: int,
        filters: dict[str, Any] | None,
        similarity_threshold: float | None,
        dense_rows: list[dict[str, Any]],
        production_duration: float,
        vector_field: str,
    ) -> None:
        after = self._trace_candidates(
            dense_rows,
            "dense",
            limit=trace.candidate_capacity_for_stage("dense_after_threshold"),
        )
        after_ids = self._row_ids(dense_rows)
        after_count = len(dense_rows)
        scope_filters, file_scope, file_scope_kind = self._scope_relaxed_diagnostic_filters(filters)
        temporal_filters, temporal_relaxed = self._temporal_relaxed_diagnostic_filters(filters)
        if similarity_threshold is None:
            before_result = (
                self._trace_candidates(
                    dense_rows,
                    "dense",
                    limit=trace.candidate_capacity_for_stage("dense_before_threshold"),
                ),
                after_ids,
                after_count,
                production_duration,
                None,
            )
        else:
            before_result = await self._diagnostic_search(
                data=[embedding],
                anns_field=vector_field,
                search_params=self._dense_search_params(None),
                top_k=top_k,
                expr=self._build_filter_expr(filters),
                score_name="dense",
                candidate_limit=trace.candidate_capacity_for_stage("dense_before_threshold"),
            )
        before_results = [before_result]
        calls = []
        if file_scope is not None and file_scope_kind is not None:
            calls.append(
                self._diagnostic_search(
                    data=[embedding],
                    anns_field=vector_field,
                    search_params=self._dense_search_params(similarity_threshold),
                    top_k=top_k,
                    expr=self._build_filter_expr(scope_filters),
                    score_name="dense",
                    candidate_limit=trace.candidate_capacity_for_stage("dense_before_threshold"),
                )
            )
        if temporal_relaxed:
            calls.append(
                self._diagnostic_search(
                    data=[embedding],
                    anns_field=vector_field,
                    search_params=self._dense_search_params(similarity_threshold),
                    top_k=top_k,
                    expr=self._build_filter_expr(temporal_filters),
                    score_name="dense",
                    candidate_limit=trace.candidate_capacity_for_stage("dense_before_threshold"),
                )
            )
        extra_results = await asyncio.gather(*calls) if calls else []
        before_results.extend(extra_results)
        before, before_count = self._merge_diagnostic_candidates(before_results)
        first_error_index = next(
            (index for index, result in enumerate(before_results) if result[4] is not None),
            None,
        )
        before_error = before_results[first_error_index][4] if first_error_index is not None else None
        for index, result in enumerate(before_results):
            if result[4] is not None and index != first_error_index:
                trace.record_error("dense_before_threshold", result[4])
        if similarity_threshold is None:
            extra_duration = max((result[3] for result in extra_results), default=0.0)
            before_duration = production_duration + extra_duration
            dense_duration = before_duration
        else:
            before_duration = max(result[3] for result in before_results)
            dense_duration = production_duration + before_duration
        if before_error is None:
            before = self._mark_dense_filter_removals(
                before,
                after_ids,
                file_scope=file_scope,
                file_scope_kind=file_scope_kind,
                temporal_relaxed=temporal_relaxed,
                similarity_threshold=similarity_threshold,
            )
        trace.timings["dense_search"] = dense_duration
        self._record_diagnostic_stage(
            trace, "dense_before_threshold", before, before_count, before_duration, before_error
        )
        trace.record_stage(
            "dense_after_threshold",
            status="complete",
            candidates=after,
            candidate_count=after_count,
            duration_seconds=production_duration,
        )
        trace.record_stage("sparse", status="unavailable", candidates=[])
        trace.record_stage("hybrid_fused", status="unavailable", candidates=[])

    def _dense_search_params(self, similarity_threshold: float | None) -> dict[str, Any]:
        """Build the dense COSINE search params, optionally range-filtered.

        Returns a fresh dict each call so the frozen
        :data:`DEFAULT_DENSE_SEARCH_PARAMS` module default is never mutated.
        When ``similarity_threshold`` is set, Milvus range search keeps only
        hits whose COSINE similarity falls in
        ``(similarity_threshold, COSINE_RANGE_FILTER_MAX]`` — the same
        ``radius`` / ``range_filter`` pair the legacy MilvusDB used. ``None``
        leaves it an unbounded top-k search.
        """
        params = dict(DEFAULT_DENSE_SEARCH_PARAMS["params"])
        if similarity_threshold is not None:
            params["radius"] = similarity_threshold
            params["range_filter"] = COSINE_RANGE_FILTER_MAX
        return {"metric_type": DEFAULT_DENSE_SEARCH_PARAMS["metric_type"], "params": params}

    async def _search_error_is_empty_result(
        self,
        error: MilvusException,
        expr: str,
        verify_empty_result: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        """Verify Milvus 3.0 server errors before treating them as no results.

        This is a compatibility workaround, not a stable Milvus API contract.
        The v3.0.0 result converter emits the generic ``unsupported ID type``
        internal error when a filtered hybrid request produces no IDs:
        https://github.com/milvus-io/milvus/blob/v3.0.0/internal/util/function/chain/converter.go#L385

        The error code and message are therefore never sufficient on their
        own. A second server call must prove that the collection is absent or
        that every ANN leg returned no IDs. Verification failures return
        ``False`` so the original error remains visible. Remove this
        workaround when the supported Milvus release returns an empty search
        result directly.
        """
        message = str(error)
        if error.code == 100 and "collection not found" in message:
            try:
                exists = await asyncio.to_thread(self._client.has_collection, self._collection_name)
            except Exception:
                return False
            if not exists:
                logger.bind(
                    collection_name=self._collection_name,
                    filter=expr,
                    reason="missing_collection",
                    error_code=error.code,
                ).warning("Milvus search error verified as an empty result")
                return True
            return False

        if error.code == 5 and "unsupported ID type" in message and verify_empty_result is not None:
            try:
                is_empty = await verify_empty_result()
            except Exception:
                return False
            if is_empty:
                logger.bind(
                    collection_name=self._collection_name,
                    filter=expr,
                    reason="empty_ann_result",
                    error_code=error.code,
                ).warning("Milvus search error verified as an empty result")
                return True
            return False

        return False

    async def _search_error_or_empty(
        self,
        error: MilvusException,
        kind: str,
        expr: str,
        verify_empty_result: Callable[[], Awaitable[bool]] | None = None,
    ) -> list[dict[str, Any]]:
        """Return no results for a verified empty scope, otherwise map the error."""
        if await self._search_error_is_empty_result(error, expr, verify_empty_result):
            return []
        raise VDBSearchError(
            f"Milvus {kind} failed: {error!s}",
            collection_name=self._collection_name,
        ) from error

    async def search(
        self,
        embedding: list[float],
        query_text: str | None = None,
        top_k: int = 10,
        collection: str = "default",
        filters: dict[str, Any] | None = None,
        similarity_threshold: float | None = None,
        trace: RetrievalTraceBuilder | None = None,
        vector_field: str | None = None,
    ) -> list[dict[str, Any]]:
        """Similarity search — single entry point for dense and hybrid.

        Hybrid is a collection-build property, not a caller choice: the
        store dispatches to :meth:`_hybrid_search` when ``config.hybrid_search``
        was on (the backing collection then has a ``sparse`` BM25 field) and
        to :meth:`_dense_search` otherwise. ``query_text`` is only consumed on
        the hybrid path — Milvus's server-side BM25 ``Function`` generates the
        sparse vector from it; the dense path ignores it.

        Returns raw dicts (``id``, ``score``, plus entity fields except the
        dense vectors). ``similarity_threshold`` (when set) is the range-search
        ``radius`` floor on the dense leg; see :meth:`_dense_search_params`.

        Refuses a collection below the configured schema version, whose
        per-embedder fields do not exist yet.
        """
        field = resolve_vector_field(vector_field)
        await self._check_search_schema_version()
        if not await self._has_dense_field(field):
            # Nothing was indexed with this embedder yet.
            return []
        if self._hybrid:
            result = await self._hybrid_search(
                embedding,
                query_text,
                top_k,
                collection,
                filters,
                similarity_threshold,
                field,
            )
            if trace is not None and query_text is not None:
                try:
                    await self._record_hybrid_diagnostics(
                        trace=trace,
                        embedding=embedding,
                        query_text=query_text,
                        top_k=top_k,
                        filters=filters,
                        similarity_threshold=similarity_threshold,
                        fused_rows=result,
                        vector_field=field,
                    )
                except Exception as error:
                    trace.record_error("hybrid_diagnostics", error)
            return result

        production_started = time.perf_counter() if trace is not None else None
        result = await self._dense_search(embedding, top_k, collection, filters, similarity_threshold, field)
        if trace is not None and production_started is not None:
            production_duration = time.perf_counter() - production_started
            try:
                await self._record_dense_diagnostics(
                    trace=trace,
                    embedding=embedding,
                    top_k=top_k,
                    filters=filters,
                    similarity_threshold=similarity_threshold,
                    dense_rows=result,
                    production_duration=production_duration,
                    vector_field=field,
                )
            except Exception as error:
                trace.record_error("dense_diagnostics", error)
        return result

    async def _has_dense_field(self, field: str) -> bool:
        """Whether ``field`` is on the live schema.

        A miss re-reads the schema, since another process may have added the
        field. The read runs off the event loop, and its failure is a search
        error, not a missing field.
        """
        if self._dense_fields_cache is not None and field in self._dense_fields_cache:
            return True
        try:
            self._dense_fields_cache = await asyncio.to_thread(self._read_dense_field_names)
        except MilvusException as e:
            raise VDBSearchError(
                f"Milvus could not describe `{self._collection_name}`: {e!s}",
                collection_name=self._collection_name,
            ) from e
        return field in self._dense_fields_cache

    def _read_dense_field_names(self) -> frozenset[str]:
        if not self._client.has_collection(self._collection_name):
            return frozenset()
        return frozenset(_dense_fields(self._client.describe_collection(self._collection_name)))

    async def _check_search_schema_version(self) -> None:
        """Run :meth:`_check_schema_version` once per process on the search path.

        Indexing checks it in :meth:`initialize`, which the API process never
        calls. A collection that does not exist yet is not a mismatch.
        """
        if self._search_schema_checked:
            return

        def _check() -> None:
            if self._client.has_collection(self._collection_name):
                self._check_schema_version()

        await asyncio.to_thread(_check)
        self._search_schema_checked = True

    async def _hybrid_search_legs_are_empty(
        self,
        embedding: list[float],
        query_text: str,
        top_k: int,
        expr: str,
        similarity_threshold: float | None,
        vector_field: str,
    ) -> bool:
        """Verify that dense and BM25 searches both produced no candidates."""
        dense_response, sparse_response = await asyncio.gather(
            self._async_client.search(
                collection_name=self._collection_name,
                data=[embedding],
                anns_field=vector_field,
                search_params=self._dense_search_params(similarity_threshold),
                limit=top_k,
                filter=expr,
                output_fields=["_id"],
            ),
            self._async_client.search(
                collection_name=self._collection_name,
                data=[query_text],
                anns_field="sparse",
                search_params=DEFAULT_BM25_SEARCH_PARAMS,
                limit=top_k,
                filter=expr,
                output_fields=["_id"],
            ),
        )
        return all(not response or not response[0] for response in (dense_response, sparse_response))

    async def _dense_search(
        self,
        embedding: list[float],
        top_k: int,
        collection: str,
        filters: dict[str, Any] | None,
        similarity_threshold: float | None,
        vector_field: str,
    ) -> list[dict[str, Any]]:
        """Dense ANN search on ``vector_field``.

        Uses HNSW with COSINE distance and ``ef=64`` — same tuning as the
        legacy MilvusDB.
        """
        self._resolve_collection(collection)
        expr = self._build_filter_expr(filters)

        try:
            response = await self._async_client.search(
                collection_name=self._collection_name,
                data=[embedding],
                anns_field=vector_field,
                search_params=self._dense_search_params(similarity_threshold),
                limit=top_k,
                filter=expr,
                output_fields=["*"],
            )
        except MilvusException as e:
            return await self._search_error_or_empty(e, "dense search", expr)
        except Exception as e:
            raise UnexpectedVDBError(
                f"Unexpected error during Milvus dense search: {e!s}",
                collection_name=self._collection_name,
            ) from e

        return self._parse_search_response(response)

    async def _hybrid_search(
        self,
        embedding: list[float],
        query_text: str | None,
        top_k: int,
        collection: str,
        filters: dict[str, Any] | None,
        similarity_threshold: float | None,
        vector_field: str,
    ) -> list[dict[str, Any]]:
        """Dense + Milvus-native BM25 sparse, fused via ``RRFRanker``.

        Only reached when the backing collection was built with
        ``hybrid_search=True`` (it then has the ``sparse`` field). The
        ``query_text`` is required here — Milvus's server-side
        ``Function(FunctionType.BM25)`` generates the sparse vector from it,
        so a missing query would silently drop the lexical signal.

        ``similarity_threshold`` (when set) range-filters the dense leg only;
        the BM25 leg has no comparable distance metric, matching the legacy
        MilvusDB behaviour.

        Raises:
            VDBSearchError: ``query_text`` is ``None`` — the BM25 leg has no
                input.
        """
        self._resolve_collection(collection)
        if query_text is None:
            raise VDBSearchError(
                f"hybrid search on collection `{self._collection_name}` requires "
                "query_text for the server-side BM25 leg; got None.",
                collection_name=self._collection_name,
            )
        expr = self._build_filter_expr(filters)

        dense_req = AnnSearchRequest(
            data=[embedding],
            anns_field=vector_field,
            param=self._dense_search_params(similarity_threshold),
            limit=top_k,
            expr=expr,
        )
        sparse_req = AnnSearchRequest(
            data=[query_text],
            anns_field="sparse",
            param=DEFAULT_BM25_SEARCH_PARAMS,
            limit=top_k,
            expr=expr,
        )

        try:
            response = await self._async_client.hybrid_search(
                collection_name=self._collection_name,
                reqs=[dense_req, sparse_req],
                ranker=RRFRanker(RRF_K),
                limit=top_k,
                output_fields=["*"],
            )
        except MilvusException as e:
            return await self._search_error_or_empty(
                e,
                "hybrid search",
                expr,
                lambda: self._hybrid_search_legs_are_empty(
                    embedding,
                    query_text,
                    top_k,
                    expr,
                    similarity_threshold,
                    vector_field,
                ),
            )
        except Exception as e:
            raise UnexpectedVDBError(
                f"Unexpected error during Milvus hybrid search: {e!s}",
                collection_name=self._collection_name,
            ) from e

        return self._parse_search_response(response)

    async def _send_delete(self, expr: str) -> int:
        """Delete the rows matching ``expr``, raising if Milvus refuses; returns Milvus's count.

        pymilvus 3.0's async ``delete`` doesn't check the status of Milvus's
        answer, unlike its async insert and upsert: a delete Milvus refuses
        (writes denied for its memory quota, say) returns normally there, and
        the rows stay while the caller goes on as if they were gone. So this
        sends it on the async client's connection and checks the status
        itself, raising the refusal as the sync client would
        (``MilvusException``). Not the sync client in a thread: that call
        can't be cancelled, so it would outlive its caller's timeout and a
        worker's shutdown, and could land after a re-upload of the file. The
        delete carries the store's deadline. pymilvus doesn't retry an async
        delete, so a rate-limited one raises at once.
        """
        connection = await self._async_client._get_connection()
        result = await connection.delete(self._collection_name, expr, timeout=self._timeout)
        status = getattr(getattr(result, "_raw", None), "status", None)
        if status is None:
            # pymilvus changed what its handler returns: an answer this can't
            # read must not pass for a delete that went through.
            raise UnexpectedVDBError(
                "Milvus delete: pymilvus returned no status to check",
                collection_name=self._collection_name,
            )
        check_status(status)
        return int(getattr(result, "delete_count", 0) or 0)

    async def delete(self, ids: list[str], collection: str = "default") -> int:
        """Delete chunks by Milvus ``_id``.

        ``Chunk.id`` is a string while the Milvus primary key is INT64.
        Non-numeric IDs are silently dropped (they cannot exist in Milvus by
        construction) so a partially-fresh batch doesn't fail the whole call.
        The ``collection`` argument is accepted for ABC compatibility; the
        Milvus delete is scoped to the backing collection regardless, and
        rows are uniquely keyed by ``_id``.
        """
        self._resolve_collection(collection)
        if not ids:
            return 0

        numeric_ids = [n for n in (self._str_id_to_milvus(i) for i in ids) if n is not None]
        if not numeric_ids:
            return 0

        try:
            deleted = await self._send_delete(f"_id in {numeric_ids}")
        except MilvusException as e:
            raise (VDBDeleteUnavailableError if _is_transient(e) else VDBDeleteError)(
                f"Milvus delete failed: {e!s}",
                collection_name=self._collection_name,
            ) from e
        except grpc.RpcError as e:
            raise (VDBDeleteUnavailableError if _is_transient_rpc(e) else VDBDeleteError)(
                f"Milvus delete failed: {e!s}",
                collection_name=self._collection_name,
            ) from e
        except Exception as e:
            raise UnexpectedVDBError(
                f"Unexpected error during Milvus delete: {e!s}",
                collection_name=self._collection_name,
            ) from e

        return deleted

    def _fit_raw_entities(
        self,
        entities: list[dict[str, Any]],
        *,
        protected_metadata: Mapping[str, Any] | None = None,
        cancelled: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """Fit dynamic metadata in raw rows before metadata updates or copies are written.

        Synchronous; call it through :meth:`_prepare_batches`, which stops it with *cancelled*.
        """
        static_fields = {"_id", "text", "partition", "file_id", *INDEXED_TIME_FIELDS}
        if self._hybrid:
            static_fields.add("sparse")
        for entity in entities:
            _stop_if_cancelled(cancelled)
            static_fields.update(key for key in entity if is_vector_field_key(key))
        fitted_entities = []
        for entity in entities:
            _stop_if_cancelled(cancelled)
            fitted = dict(entity)
            _fit_milvus_row_limits(
                fitted,
                static_fields=static_fields,
                json_max_length=self._config.json_max_length,
                json_safety_margin_bytes=self._config.json_safety_margin_bytes,
                protected_metadata=protected_metadata,
            )
            fitted_entities.append(fitted)
        return fitted_entities

    async def upsert_entities(
        self,
        entities: list[dict[str, Any]],
        collection: str = "default",
        *,
        protected_metadata: Mapping[str, Any] | None = None,
    ) -> int:
        """Upsert raw Milvus entities that already include vector data.

        This is intentionally narrower than the VectorStore port: it supports
        file metadata patch/copy paths where re-embedding would be wrong and
        the existing Milvus rows already carry the vectors to preserve.
        """
        self._resolve_collection(collection)
        if not entities:
            return 0
        batches = await self._prepare_batches(
            lambda cancelled: self._fit_raw_entities(
                entities, protected_metadata=protected_metadata, cancelled=cancelled
            )
        )
        upserted = await self._write_in_batches(
            self._async_client.upsert, batches, operation="raw entity upsert", count_key="upsert_count"
        )
        await self._flush_new_fields(batches[0][0])
        return upserted

    async def write_vectors(self, field: str, vectors: dict[str, list[float] | None]) -> int:
        """Partial upsert of ``{_id, field}`` per chunk.

        Milvus keeps every field the upsert does not name, including the
        dynamic ones, and accepts ``None`` for a nullable vector: the chunk then
        drops out of that field's searches. On an auto-id collection it refuses
        the whole batch when any ``_id`` no longer exists, so a chunk deleted
        concurrently fails the write instead of leaving a row holding only a
        vector (all verified on Milvus 3.0.1).

        Milvus 3.0.2 rewrites dynamic-field numbers through float64, which can
        round integers beyond ±2**53, including nested values. The tested
        Milvus 3.0.5 build preserves them. On older or unverified builds, this
        method warns when the 3.0.2 conversion would change a value. Section
        IDs above :data:`MAX_SECTION_ID` remain deliberately folded so chunk
        neighbour links are stable across server versions.

        A partial upsert changes only the requested vector field and preserves
        the other row fields. Full-row upserts can also preserve the existing
        auto-generated ``_id`` on Milvus 3.0.5, but require sending the full row.

        Once Storage V3 is enabled, Milvus can generate a field from a function
        and backfill existing rows itself (``add_function_field``). Today that
        backfill covers BM25 and MinHash only, and embedding providers are read
        from ``milvus.yaml`` at startup; when Milvus supports text-embedding
        functions on existing rows, re-embedding could move there instead of
        computing vectors client-side and writing them here.
        """
        if not field.startswith(VECTOR_FIELD_PREFIX):
            raise ValueError(f"'{field}' is not a per-embedder dense vector field.")
        if not vectors:
            return 0

        entities = {int(chunk_id): {"_id": int(chunk_id), field: vector} for chunk_id, vector in vectors.items()}
        rounded: dict[str, set[str]] = {}
        try:
            rows = await asyncio.to_thread(self._iter_query, f"_id in {list(entities)}", ["file_id", "$meta"])
            for row in rows:
                entities[row["_id"]].update(
                    (key, row[key] & MAX_SECTION_ID)
                    for key in SECTION_ID_KEYS
                    if isinstance(row.get(key), int) and not 0 <= row[key] <= MAX_SECTION_ID
                )
                keys = {
                    key
                    for key, value in row.items()
                    if key not in ("_id", "file_id", *SECTION_ID_KEYS) and _changed_by_float64(value)
                }
                if keys:
                    rounded.setdefault(str(row.get("file_id")), set()).update(keys)
            if rounded and await self._server_preserves_dynamic_int64():
                rounded.clear()
        except MilvusException as e:
            raise (VDBUnavailableError if _is_transient(e) else VDBInsertError)(
                f"Milvus partial upsert into `{field}` failed: {e!s}",
                collection_name=self._collection_name,
            ) from e
        except grpc.RpcError as e:
            raise (VDBUnavailableError if _is_transient_rpc(e) else VDBInsertError)(
                f"Milvus partial upsert into `{field}` failed: {e!s}",
                collection_name=self._collection_name,
            ) from e
        except Exception as e:
            raise UnexpectedVDBError(
                f"Unexpected error during Milvus partial upsert into `{field}`: {e!s}",
                collection_name=self._collection_name,
            ) from e
        # Rewriting a batch that went through is harmless: a retry after a
        # refused batch sends the same vectors again.
        # Only the sizing moves off the loop: the rows are small, and the
        # metadata scan above belongs to the embedder swap, not to indexing.
        vector_rows = list(entities.values())
        batches = await self._prepare_batches(lambda _cancelled: vector_rows)
        written = await self._write_in_batches(
            self._async_client.upsert,
            batches,
            operation=f"partial upsert into `{field}`",
            count_key="upsert_count",
            partial_update=True,
        )

        if rounded:
            logger.bind(
                field=field,
                server_version=self._server_version or "unknown",
                rounded={file_id: sorted(keys) for file_id, keys in rounded.items()},
            ).warning(
                "Milvus server version is older than 3.0.5 or unverified; large integers in these files' "
                "chunk metadata may be rounded by partial upsert. Postgres keeps each file's exact upload metadata."
            )
        await self._flush_new_fields([field])
        return written

    async def _server_preserves_dynamic_int64(self) -> bool:
        """Probe Milvus's version; briefly cache failures to avoid serial retries."""
        if self._server_version_checked:
            return _milvus_preserves_dynamic_int64(self._server_version)
        failed_at = self._server_version_probe_failed_at
        if failed_at is not None and time.monotonic() - failed_at < _SERVER_VERSION_PROBE_FAILURE_TTL_SECONDS:
            return False

        if not self._server_version_checked:
            async with self._server_version_lock:
                if self._server_version_checked:
                    return _milvus_preserves_dynamic_int64(self._server_version)
                failed_at = self._server_version_probe_failed_at
                if failed_at is not None and time.monotonic() - failed_at < _SERVER_VERSION_PROBE_FAILURE_TTL_SECONDS:
                    return False
                try:
                    response = await asyncio.to_thread(
                        self._client.get_server_version,
                        timeout=_SCHEMA_PROBE_TIMEOUT,
                        detail=True,
                    )
                except Exception:
                    self._server_version_probe_failed_at = time.monotonic()
                    return False
                if isinstance(response, Mapping):
                    version = response.get("version")
                else:
                    version = response
                if not isinstance(version, str):
                    self._server_version_probe_failed_at = time.monotonic()
                    return False
                self._server_version = version
                self._server_version_checked = True
                self._server_version_probe_failed_at = None
        return _milvus_preserves_dynamic_int64(self._server_version)

    async def insert_entities(
        self,
        entities: list[dict[str, Any]],
        collection: str = "default",
        *,
        protected_metadata: Mapping[str, Any] | None = None,
    ) -> int:
        """Insert raw Milvus entities that already include vector data."""
        self._resolve_collection(collection)
        if not entities:
            return 0
        batches = await self._prepare_batches(
            lambda cancelled: self._fit_raw_entities(
                entities, protected_metadata=protected_metadata, cancelled=cancelled
            )
        )
        inserted = await self._write_in_batches(
            self._async_client.insert, batches, operation="raw entity insert", count_key="insert_count"
        )
        await self._flush_new_fields(batches[0][0])
        return inserted

    async def make_searchable(self, field: str) -> None:
        """Flush, then wait until ``field`` answers a search.

        Milvus refuses searches on a dense field added to a loaded collection
        until some of its data is flushed (verified on Milvus 3.0.2), and by
        default seals a segment under 16 MB by itself only once it is a day old.
        The flushed data then takes a moment to be indexed and loaded. After
        that, later writes into the field are searchable at once.
        """
        try:
            await asyncio.to_thread(self._client.flush, self._collection_name, timeout=self._timeout)
        except MilvusException as e:
            raise (VDBUnavailableError if _is_transient(e) else VDBInsertError)(
                f"Milvus flush failed: {e!s}", collection_name=self._collection_name
            ) from e
        except grpc.RpcError as e:
            raise (VDBUnavailableError if _is_transient_rpc(e) else VDBInsertError)(
                f"Milvus flush failed: {e!s}", collection_name=self._collection_name
            ) from e
        try:
            dimension = await self.vector_dimension(field)
        except (MilvusException, grpc.RpcError) as e:
            # Classified as the flush is: the caller keeps the field to flush
            # again on its next write.
            transient = _is_transient(e) if isinstance(e, MilvusException) else _is_transient_rpc(e)
            raise (VDBUnavailableError if transient else VDBInsertError)(
                f"Milvus schema read after a flush failed: {e!s}", collection_name=self._collection_name
            ) from e
        if not dimension:
            return
        probe = [1.0] + [0.0] * (dimension - 1)
        deadline = time.monotonic() + _SEARCHABLE_TIMEOUT
        logger.bind(field=field).info("Flushed; waiting for the vector field to answer searches")
        while True:
            try:
                await self._async_client.search(
                    collection_name=self._collection_name,
                    data=[probe],
                    anns_field=field,
                    limit=1,
                    timeout=self._timeout,
                )
                return
            except (MilvusException, grpc.RpcError) as e:
                if time.monotonic() >= deadline:
                    raise VDBSearchError(
                        f"`{field}` still refuses searches {_SEARCHABLE_TIMEOUT:.0f}s after a flush: {e!s}",
                        collection_name=self._collection_name,
                    ) from e
            await asyncio.sleep(_SEARCHABLE_POLL)

    async def _flush_new_fields(self, fields: Iterable[str]) -> None:
        """After the first write into a field this process added, make it searchable."""
        for field in self._unflushed_fields.intersection(fields):
            try:
                await self.make_searchable(field)
            except VDBError as e:
                # The write itself landed; the next one into the field retries.
                logger.bind(field=field).warning(f"New vector field not searchable yet: {e!s}")
                continue
            self._unflushed_fields.discard(field)

    async def ensure_collection(self, name: str, dimension: int, **kwargs: Any) -> None:
        """Public entry point for materialising the backing collection.

        Thin wrapper over :meth:`initialize`: validates ``name`` against the
        bound collection (so a future per-tenant store factory cannot
        accidentally cross-wire one tenant's collection name into another's
        store) and forwards ``dimension`` and the ``vector_field`` keyword, which
        a fresh collection is created with. Idempotent.

        Raises:
            ValueError: ``name`` is neither ``self._collection_name`` nor
                the ABC sentinel ``"default"``.
        """
        self._resolve_collection(name)
        await self.initialize(dimension, kwargs.get("vector_field"))

    async def ensure_vector_field(self, field: str, dimension: int) -> bool:
        """Add ``field`` to the live collection if missing, and index and load it.

        Reads the schema on every call rather than remembering the field:
        another process may have dropped it, and Milvus silently stores a write
        to a missing field in the dynamic field.
        """
        async with self._vector_field_lock:
            return await asyncio.to_thread(self._ensure_vector_field_sync, field, dimension)

    def _ensure_vector_field_sync(self, field: str, dimension: int) -> bool:
        description = self._client.describe_collection(self._collection_name)
        existing_dimension = _dense_fields(description).get(field)
        if existing_dimension is not None and existing_dimension != dimension:
            # Left by an earlier model: a deleted embedder whose field could not
            # be dropped, recreated under the same name, or an edited model.
            raise ValueError(
                f"Vector field '{field}' of `{self._collection_name}` holds {existing_dimension}-dimensional "
                f"vectors, but its embedder now produces {dimension}-dimensional ones. Register this model as an "
                "embedder with another name, which gets a field of its own."
            )
        created = False
        if existing_dimension is None:
            if _vector_field_count(description) >= MAX_VECTOR_FIELDS:
                raise ValueError(
                    f"Collection `{self._collection_name}` already holds {MAX_VECTOR_FIELDS} vector fields, "
                    f"the most Milvus allows. Delete an unused embedder to make room for '{field}'."
                )
            try:
                self._client.add_collection_field(
                    collection_name=self._collection_name,
                    field_name=field,
                    data_type=DataType.FLOAT_VECTOR,
                    dim=dimension,
                    # Rows written before the field existed stay null, and searches skip them.
                    nullable=True,
                )
                created = True
            except MilvusException as e:
                # Another process may have added it since the describe.
                if "already exist" not in str(e).lower():
                    raise VDBCreateOrLoadCollectionError(
                        f"Failed to add vector field `{field}` to `{self._collection_name}`: {e!s}",
                        collection_name=self._collection_name,
                        operation="add_collection_field",
                    ) from e

        # Checked even for an existing field: its creator may have failed, or
        # still be about to index it.
        if created or not self._client.list_indexes(self._collection_name, field_name=field):
            try:
                index_params = self._client.prepare_index_params()
                self._add_dense_index(index_params, field)
                # sync=False: waiting for the build takes ~60 s on a collection
                # with data, and the field is searchable without it.
                self._client.create_index(self._collection_name, index_params, sync=False)
                self._reload_for_new_field()
            except MilvusException as e:
                raise VDBCreateOrLoadCollectionError(
                    f"Could not index and load vector field `{field}` of `{self._collection_name}`: {e!s}",
                    collection_name=self._collection_name,
                    operation="create_index",
                ) from e
            self._dense_fields_cache = None
            self._unflushed_fields.add(field)
            logger.bind(field=field, dimension=dimension).info("Indexed per-embedder dense vector field")
        return created

    def _reload_for_new_field(self) -> None:
        """Make a newly indexed field searchable; Milvus fails searches on it until then.

        ``refresh_load`` keeps the other fields serving, but on an empty
        collection it does not load the new field, so an empty collection is
        released and loaded instead.
        """
        # count(*), not get_collection_stats: the stats lag behind flushed rows.
        rows = self._client.query(self._collection_name, filter="", output_fields=["count(*)"])
        if rows and int(rows[0].get("count(*)", 0)) > 0:
            self._client.refresh_load(self._collection_name)
            return
        self._client.release_collection(self._collection_name)
        self._client.load_collection(self._collection_name)

    async def drop_vector_field(self, field: str) -> bool:
        """Drop a deleted embedder's dense field, its index and its vectors.

        Milvus drops it from a loaded collection in place, without a reload.
        """
        if not field.startswith(VECTOR_FIELD_PREFIX):
            raise ValueError(f"'{field}' is not a per-embedder dense vector field.")
        async with self._vector_field_lock:
            dropped = await asyncio.to_thread(self._drop_vector_field_sync, field)
            self._dense_fields_cache = None
        return dropped

    def _drop_vector_field_sync(self, field: str) -> bool:
        if not self._client.has_collection(self._collection_name):
            return False
        description = self._client.describe_collection(self._collection_name)
        if field not in _dense_fields(description):
            return False
        if _vector_field_count(description) <= 1:
            raise ValueError(
                f"'{field}' is the only vector field of `{self._collection_name}`, which Milvus cannot drop."
            )
        try:
            self._client.drop_collection_field(self._collection_name, field)
        except MilvusException as e:
            raise VDBDeleteError(
                f"Failed to drop vector field `{field}` from `{self._collection_name}`: {e!s}",
                collection_name=self._collection_name,
            ) from e
        logger.bind(field=field).info("Dropped per-embedder dense vector field")
        return True

    async def drop_collection(self, name: str) -> None:
        """Destructive: drop the entire backing Milvus collection.

        For administrative / test fixture use only. To remove rows for a
        specific partition or any filterable subset, call
        :meth:`delete_by_filter` instead — that is the surface the 7C shim
        uses for partition-level deletion.
        """
        self._resolve_collection(name)
        try:
            await asyncio.to_thread(self._client.drop_collection, self._collection_name)
        except MilvusException as e:
            raise VDBDeleteError(
                f"Failed to drop collection `{self._collection_name}`: {e!s}",
                collection_name=self._collection_name,
            ) from e
        except Exception as e:
            raise UnexpectedVDBError(
                f"Unexpected error dropping collection `{self._collection_name}`: {e!s}",
                collection_name=self._collection_name,
            ) from e
        self._loaded = False
        self._embedding_dimension = None
        self._dense_fields_cache = None

    # ------------------------------------------------------------------
    # Milvus-specific (not on the VectorStore ABC)
    # ------------------------------------------------------------------

    async def delete_by_filter(self, filters: dict[str, Any]) -> int:
        """Delete every row whose entity matches the filter expression.

        Used by callers that want to remove a partition's worth of rows
        without first paginating all chunk IDs (e.g. the legacy
        ``delete_partition`` flow). Guarded so an accidental empty /
        wildcard filter does NOT nuke the entire collection — explicit
        drop is :meth:`drop_collection`.

        Raises:
            ValueError: ``filters`` builds an empty Milvus expression
                (no clauses, or only a wildcard partition), or resolves to
                a tautological raw expression such as ``"1==1"``/``"true"``
                that would wipe the collection.
        """
        expr = self._build_filter_expr(filters)
        normalized = "".join(expr.lower().split()) if expr else ""
        if not expr or normalized in self._TAUTOLOGICAL_EXPRS:
            raise ValueError(
                "delete_by_filter requires a non-empty, non-tautological "
                "filter expression. To delete every row, call "
                "drop_collection() explicitly."
            )
        try:
            deleted = await self._send_delete(expr)
        except MilvusException as e:
            raise (VDBDeleteUnavailableError if _is_transient(e) else VDBDeleteError)(
                f"Milvus delete-by-filter failed (expr=`{expr}`): {e!s}",
                collection_name=self._collection_name,
            ) from e
        except grpc.RpcError as e:
            raise (VDBDeleteUnavailableError if _is_transient_rpc(e) else VDBDeleteError)(
                f"Milvus delete-by-filter failed (expr=`{expr}`): {e!s}",
                collection_name=self._collection_name,
            ) from e
        except Exception as e:
            raise UnexpectedVDBError(
                f"Unexpected error during Milvus delete-by-filter: {e!s}",
                collection_name=self._collection_name,
            ) from e

        return deleted

    async def check_health(self) -> None:
        # A missing collection is normal before the first upload. A failed RPC
        # is not. Use the async data-plane client so cancellation stops the RPC.
        if not await self._async_client.has_collection(self._collection_name, timeout=2.0):
            return
        if self._health_schema_confirmed:
            return
        # Searches and uploads refuse a collection at another schema version, so
        # neither is this replica ready (#1064). Only a match is remembered: the
        # migration runs while the pod is up, and readiness recovers once it ends.
        desc = await self._async_client.describe_collection(self._collection_name, timeout=2.0)
        stored_version = _stored_schema_version(desc)
        expected_version = self._config.schema_version
        if stored_version != expected_version:
            raise VDBSchemaMigrationRequiredError(
                f"Collection `{self._collection_name}` is at schema version {stored_version}, "
                f"but this build expects {expected_version}.",
                collection_name=self._collection_name,
                stored_version=stored_version,
                expected_version=expected_version,
            )
        self._health_schema_confirmed = True

    async def vector_dimension(self, vector_field: str | None = None) -> int | None:
        """Dimension of ``vector_field`` on the live schema, or ``None`` if it is not there.

        Deliberately *not* :meth:`_vector_dim`, which guesses so page sizing
        always has a number. A reported dimension must not guess.
        """
        if not vector_field:
            return None

        def _read() -> int | None:
            if not self._client.has_collection(self._collection_name):
                return None
            return _dense_fields(self._client.describe_collection(self._collection_name)).get(vector_field)

        return await asyncio.to_thread(_read)

    async def collection_exists(self, name: str) -> bool:
        """Report whether the Milvus collection exists on the server.

        Accepts ``self._collection_name`` or the ABC default ``"default"``;
        any other name falsifies (we don't query other collections — this
        store services exactly one).
        """
        if name not in (self._collection_name, self._COLLECTION_DEFAULT_SENTINEL):
            return False
        return await asyncio.to_thread(self._client.has_collection, self._collection_name)

    async def query_ids_by_filter(
        self,
        collection: str,
        filters: dict[str, Any],
    ) -> list[str]:
        """Return ``Chunk.id`` strings for every row matching ``filters``.

        Uses Milvus 3.0 ``query_iterator`` under the hood so result-set size
        is bounded only by Milvus pagination, not by a server-side
        ``limit``. The returned IDs are the INT64 ``_id`` values stringified
        for round-trip with :class:`Chunk`.
        """
        self._resolve_collection(collection)
        expr = self._build_filter_expr(filters)
        try:
            rows = await asyncio.to_thread(self._iter_query, expr, ["_id"])
        except (MilvusException, grpc.RpcError) as e:
            self._raise_if_read_unavailable(e)
            raise
        return [self._milvus_id_to_str(r["_id"]) for r in rows if "_id" in r]

    def _raise_if_read_unavailable(self, exc: BaseException) -> None:
        """A filter read on the indexing path (a replace's old chunks, a copy's) that Milvus can't answer now.

        ``VDBConnectionError`` (503) is a dependency failure to the queue, as a
        refused write is: waited out, not charged. Any other error is left as
        it is.
        """
        if _read_unavailable(exc):
            raise VDBConnectionError(
                f"Milvus filter query failed: {exc!s}", collection_name=self._collection_name
            ) from exc

    async def iter_chunk_metadata(
        self, collection: str, *, partition: str, file_ids: list[str] | None = None, batch_size: int = 500
    ) -> AsyncIterator[list[dict[str, Any]]]:
        self._resolve_collection(collection)
        if not partition or partition in self._PARTITION_WILDCARDS or not 1 <= batch_size <= 1000:
            raise ValueError("A concrete partition (not 'all') and a batch size between 1 and 1000 are required")
        if file_ids == []:
            return
        filters: dict[str, Any] = {"partition": partition}
        if file_ids is not None:
            filters["file_id"] = file_ids
        creation = asyncio.create_task(
            asyncio.to_thread(
                self._bounded_query_iterator,
                collection_name=self._collection_name,
                filter=self._build_filter_expr(filters),
                output_fields=["_id", "partition", "file_id", "indexed_at"],
                batch_size=batch_size,
                consistency_level="Strong",
            )
        )
        pending = None

        async def cleanup():
            # Thread calls cannot be cancelled. Retain ownership until creation
            # and any in-flight next() finish, then close exactly once.
            await asyncio.gather(creation, return_exceptions=True)
            if creation.cancelled() or creation.exception() is not None:
                return
            if pending is not None:
                await asyncio.gather(pending, return_exceptions=True)
            await asyncio.to_thread(creation.result().close)

        try:
            iterator = await asyncio.shield(creation)
            while True:
                pending = asyncio.create_task(asyncio.to_thread(iterator.next))
                page = await asyncio.shield(pending)
                if not page:
                    break
                yield page
        finally:
            closing = asyncio.create_task(cleanup())
            cancelled = False
            while True:
                try:
                    await asyncio.shield(closing)
                    break
                except asyncio.CancelledError:
                    # Event-loop shutdown may cancel the cleanup task itself;
                    # retrying an already cancelled task would spin forever.
                    if closing.cancelled():
                        raise
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError

    async def query_chunks_by_filter(
        self,
        collection: str,
        filters: dict[str, Any],
        output_fields: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return full row data for chunks matching ``filters``, optionally bounded.

        ``output_fields`` defaults to every field but the vectors. Callers that
        write the rows back need the vectors too and pass ``["*"]``, which in
        Milvus 3.0 includes every dense vector field (unlike :meth:`search`,
        which strips them).
        """
        self._resolve_collection(collection)
        if limit is not None and limit <= 0:
            return []
        expr = self._build_filter_expr(filters)
        try:
            if not output_fields:
                if self._scalar_output_fields is None:
                    description = await asyncio.to_thread(
                        self._client.describe_collection, self._collection_name, timeout=self._timeout
                    )
                    self._scalar_output_fields = _scalar_output_fields(description)
                output_fields = list(self._scalar_output_fields)
            return await asyncio.to_thread(self._iter_query, expr, output_fields, limit=limit)
        except (MilvusException, grpc.RpcError) as e:
            self._raise_if_read_unavailable(e)
            raise
