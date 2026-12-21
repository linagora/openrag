PARTITION_PREFIX = "openrag-"
LEGACY_PARTITION_PREFIX = "ragondin-"

# Seeded at startup and never deletable, so a deployment always has at least
# one partition and the in-memory partition cache is never empty.
DEFAULT_PARTITION_NAME = "default"

# Names no partition may take, because they already mean something when
# partitions are selected (``openrag-all``, ``?partitions=all``). Matched
# case-insensitively.
RESERVED_PARTITION_NAMES = frozenset({"all"})


def is_reserved_partition_name(name: str) -> bool:
    return name.strip().lower() in RESERVED_PARTITION_NAMES


# The admin account seeded at startup: undeletable, cannot lose admin rights,
# and the owner the default partition is seeded with.
DEFAULT_ADMIN_USER_ID = 1

FILE_READ_CHUNK_SIZE = 1024 * 1024  # Read file in blocks of 1MB to preserve RAM


IMG_WRAPPER_OPEN = "<image_description>\n\n"
IMG_WRAPPER_CLOSE = "\n\n</image_description>"

IMAGE_PLACEHOLDER = f"""{IMG_WRAPPER_OPEN}[Image Placeholder]{IMG_WRAPPER_CLOSE}"""

INTERNAL_METADATA_PREFIX = "_openrag"


def is_internal_metadata_key(key: object) -> bool:
    return isinstance(key, str) and key.startswith(INTERNAL_METADATA_PREFIX)


def strip_internal_metadata(row: dict) -> dict:
    return {key: value for key, value in row.items() if not is_internal_metadata_key(key)}


# Where the upload store keeps a file: the server's to act on, never shown to a
# client, which gets the file through ``/static`` (a source's ``file_url``).
STORE_METADATA_KEYS: frozenset[str] = frozenset({"object_key"})


def without_store_keys(metadata: dict) -> dict:
    """``metadata`` as a client sees it: without :data:`STORE_METADATA_KEYS`."""
    return {key: value for key, value in metadata.items() if key not in STORE_METADATA_KEYS}


# Catalog/store-managed fields a caller must never be able to spoof through the
# free-form metadata dict on a write path. ``object_key`` and ``source`` are the
# load-bearing ones: they name the upload ``GET /static/{extract_id}`` serves and
# the cleaner deletes, so letting a caller set either turns a metadata write
# into a cross-tenant file read (#713) or delete.
#
# ``content_sha256`` is the server-computed dedup hash: a caller-set value would
# corrupt dedup (spoofed ``DOCUMENT_CONTENT_EXISTS``), so it is protected here and
# re-set from the server side on the copy path after this strip runs.
# ``indexed_at`` controls reconciliation's grace period and repair eligibility,
# so only storage paths may assign it.
#
# ``partition`` is not here: a metadata update naming any partition but the
# file's own is refused (``IndexingService.update_metadata``), and the copy
# path sets it from the server side.
#
# Lives in core/ (not in one orchestrator) so every transport shares one guard:
# the upload path, the MCP tools, and the REST PATCH path previously each
# re-implemented this and the REST one simply omitted it.
PROTECTED_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "file_id",
        "source",
        "object_key",
        "created_by",
        "file_size",
        "file_count",
        "_id",
        "vector",
        "text",
        "content_sha256",
        "indexed_at",
        "degraded_stages",
    }
)


def strip_protected_metadata(metadata: dict | None) -> tuple[dict, list[str]]:
    """Drop server-managed keys from caller-supplied metadata.

    Returns the cleaned dict and the sorted list of dropped keys so the caller
    can log the rejection with its own context. Never mutates the input.
    """
    # Imported here: core.vector_stores pulls in core.models, which imports
    # this module.
    from core.vector_stores.vector_field import is_vector_field_key

    md = dict(metadata or {})
    # A metadata update re-upserts whole rows, so a caller-set dense field
    # would overwrite that embedder's vectors.
    removed = sorted(k for k in md if k in PROTECTED_METADATA_KEYS or is_vector_field_key(k))
    for key in removed:
        del md[key]
    return md, removed


# The server-computed keys ``IndexingService._build_metadata`` merges into
# upload metadata. The indexing-status callback excludes exactly these before
# echoing metadata to a caller-supplied URL. Keep in sync with
# ``_build_metadata`` — enforced by
# ``test_build_metadata_only_adds_keys_in_upload_metadata_server_keys``.
UPLOAD_METADATA_SERVER_KEYS: frozenset[str] = frozenset(
    {"source", "object_key", "filename", "original_filename", "file_size", "file_id", "content_sha256"}
)


# Stored keys a replace does not carry over to the new version. They describe
# the previous bytes: the server's upload keys, ``mimetype`` (which picks the
# parser), ``language`` (which skips the new text's detection, so a French
# file replaced by an English one would get French contexts and topic tags)
# and ``source_url`` (where the MCP ``index_url`` tool fetched them). Or they
# come from a catalog column (``partition``). The new version sets them again,
# or goes without.
NOT_KEPT_ON_REPLACE_KEYS: frozenset[str] = UPLOAD_METADATA_SERVER_KEYS | {
    "mimetype",
    "language",
    "source_url",
    "partition",
}


def metadata_kept_on_replace(stored: dict | None) -> dict:
    """What a replace keeps of the previous version's stored metadata.

    The keys a caller gave the file (``created_at``, ``title``,
    ``relationship_id``, any custom key), as stored: without internal and
    protected keys, nor those in :data:`NOT_KEPT_ON_REPLACE_KEYS`.
    """
    kept = {
        key: value
        for key, value in strip_internal_metadata(stored or {}).items()
        if key not in NOT_KEPT_ON_REPLACE_KEYS
    }
    return strip_protected_metadata(kept)[0]


# Retrieval scores are *request-scoped*: they say how one query ranked a chunk,
# not what the chunk is. They live as typed fields on ``ScoredChunk`` and are
# stamped into metadata only at ``to_langchain()``, the boundary the API
# response is built from.
#
# Listed here so the two ends agree on the spelling: the read boundary
# (``vector_store_searcher._dict_to_chunk``) drops them, and the response
# builder (``api/routers/user/source_links``) promotes them. Without the read
# guard, a caller who wrote ``metadata: {"rerank_score": 0.99}`` on upload would
# have it persisted in Milvus (the collection has a dynamic field), read back
# into ``Chunk.metadata``, and promoted to a top-level sibling of ``chunk`` —
# indistinguishable from the score this retrieval actually computed.
#
# A tuple, not a frozenset: the promotion order is the response's key order.
RETRIEVAL_SCORE_KEYS: tuple[str, ...] = ("vector_score", "rerank_score", "combined_score")


# Upper bound on the vector candidates an explicit ``/search?rerank=true`` hands
# to the reranker, whatever ``rerank_candidates`` or ``top_k`` the caller asks
# for. Each candidate is scored by the reranker (TEI sends every 32-document
# batch concurrently), so an unbounded value turns one request into thousands of
# reranker calls. Same ceiling as a retrieval preset's ``top_k``, the candidate
# count an admin can already give the chat pipeline.
MAX_RERANK_CANDIDATES = 1000


# XLSX display formats worth stating in chunk text. Dates are readable in the
# cells and plain or scientific number formats only restate the raw value, so
# those groups stay in metadata (number_format_groups) only.
XLSX_TEXT_NUMBER_FORMAT_KINDS = frozenset({"percentage", "currency"})

# XLSX blocks chunked as prose; every other XLSX block is a worksheet table
# whose rows chunk_table splits under a repeated header. Loose cells, charts
# and text boxes carry no table row metadata.
WORKBOOK_TABULAR_FORMATS = frozenset({"xls", "xlsx"})
XLSX_TEXT_CONTENT_KINDS = frozenset({"cells", "chart", "text_box"})
