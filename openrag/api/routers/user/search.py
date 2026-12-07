"""Semantic search routes — thin HTTP layer over RetrievalService.

Phase 8C.1: the retrieval call (was ``indexer.asearch.remote`` + the
legacy ``_expand_with_related_chunks``) moved to
``services.orchestrators.retrieval_service.RetrievalService.search``.
This module keeps HTTP transport only: request-scoped authorization,
partition resolution from the authenticated user, the byte-identical
workspace-not-found 404 guard, ``request.url_for`` links, and response
shaping (domain ``Chunk`` → ``{link, metadata, content}``).
"""

import asyncio
import uuid
from contextlib import AbstractContextManager
from typing import Annotated

from api.dependencies.auth import (
    current_user_or_admin_partitions_list,
    require_partition_viewer,
    require_partitions_viewer,
)
from api.dependencies.files import validate_file_id
from api.dependencies.retrieval_diagnostics import get_retrieval_diagnostics_guard
from api.routers.user.chat import _token_budget, check_tokens_limit
from api.schemas.user.chat import OpenAIChatCompletionRequest, OpenAIMessage
from api.schemas.user.retrieval_diagnostics import (
    RetrievalDiagnosticRequest,
    RetrievalDiagnosticResponse,
)
from core.retrieval.trace import (
    TRACE_FILE_SCOPE_KIND_KEY,
    RetrievalDiagnosticsContext,
    RetrievalTraceBuilder,
    canonical_fingerprint,
)
from core.usage import bind_usage_context, question_context
from core.utils.consts import MAX_RERANK_CANDIDATES, RETRIEVAL_SCORE_KEYS
from core.utils.filter_validation import validate_search_filter
from core.utils.logging import get_logger
from di.providers import (
    get_config,
    get_query_service,
    get_retrieval_service,
    get_retrieval_snapshot_service,
    get_workspace_service,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

logger = get_logger()

router = APIRouter()
MAX_TRACE_TOP_K = 1000


class RelatedDocSearchParams:
    def __init__(
        self,
        include_related: bool = Query(False, description="Include chunks from files with same relationship_id"),
        include_ancestors: bool = Query(False, description="Include chunks from ancestor files in hierarchy"),
        related_limit: int = Query(
            20,
            ge=0,
            description="Maximum number of related/ancestor chunks to fetch per result",
        ),
        max_ancestor_depth: int | None = Query(
            None,
            ge=0,
            description="Maximum depth of ancestor files to include. None means unlimited.",
        ),
    ):
        self.include_related = include_related
        self.include_ancestors = include_ancestors
        self.related_limit = related_limit
        self.max_ancestor_depth = max_ancestor_depth


class CommonSearchParams:
    def __init__(
        self,
        text: str = Query(..., description="Text to search semantically"),
        top_k: int = Query(5, ge=1, description="Number of top results to return"),
        similarity_threshold: float = Query(
            0.2,
            ge=0,
            le=1,
            description=(
                "Minimum similarity score (0 to 1) for the semantic (dense) candidates, applied before "
                "they are merged with the keyword (BM25) results, which it does not filter"
            ),
        ),
        filter: str | None = Query(
            default=None,
            description="""Milvus filter expression string.""",
        ),
        rerank: bool = Query(False, description="Rerank the vector search candidates and return the best `top_k`"),
        rerank_candidates: int | None = Query(
            None,
            ge=1,
            le=MAX_RERANK_CANDIDATES,
            description="Number of vector search candidates sent to the reranker (only with `rerank=true`). "
            "Defaults to the partition's retrieval `top_k` (`retriever.top_k` for a search over several "
            f"partitions); never lower than `top_k`, never above {MAX_RERANK_CANDIDATES}.",
        ),
        include_retrieval_trace: bool = Query(
            False,
            description="Include opt-in retrieval diagnostics. This performs additional search legs.",
        ),
    ):
        # Reject filter expressions that could break out of the partition
        # scope (unbalanced parens rebalancing the `(partition …) and (…)`
        # wrapper) before the raw string reaches the store. Raises 400.
        validate_search_filter(filter)
        if include_retrieval_trace and top_k > MAX_TRACE_TOP_K:
            raise HTTPException(
                status_code=422,
                detail=f"top_k must be <= {MAX_TRACE_TOP_K} when retrieval tracing is enabled",
            )
        self.text = text
        self.top_k = top_k
        self.similarity_threshold = similarity_threshold
        self.filter = filter
        self.rerank = rerank
        self.rerank_candidates = rerank_candidates
        self.include_retrieval_trace = include_retrieval_trace


def _documents(request: Request, chunks) -> list[dict]:
    docs: list[dict] = []
    for c in chunks:
        # Restore the legacy response metadata shape. Chunk.from_langchain
        # lifts file_id / partition / page / _id out of the free-form
        # metadata into typed Chunk fields; to_langchain merges them back so
        # the API contract (metadata.file_id, _id, …) matches the
        # pre-Phase-8 router that returned the raw Document metadata.
        meta = c.to_langchain().metadata
        # Scores describe how this query ranked the chunk, not the chunk
        # itself: lift them out of metadata to sit beside it, as chat sources do.
        scores = {key: meta.pop(key) for key in RETRIEVAL_SCORE_KEYS if key in meta}
        docs.append(
            {
                "link": str(request.url_for("get_extract", extract_id=meta.get("_id") or c.id)),
                "metadata": meta,
                "content": c.text,
                **scores,
            }
        )
    return docs


def _usage_of_search(user: dict | None, partitions: list[str]) -> AbstractContextManager[None]:
    """Make the user whose key made the request the one a search is for.

    The query embeddings and the reranking that a search makes are attributed to
    them, in the partition it searches when it searches exactly one. A search
    carries no ``user`` field, so it is for no end user.
    """
    user_id = (user or {}).get("id")
    if user_id is None:
        return bind_usage_context(None)
    return bind_usage_context(question_context(user_id=user_id, partitions=partitions, request_user=None))


def _new_trace(request: Request, search_params: CommonSearchParams) -> RetrievalTraceBuilder | None:
    if not search_params.include_retrieval_trace:
        return None
    request_id = getattr(request.state, "request_id", None) or request.headers.get("X-Request-ID") or str(uuid.uuid4())
    return RetrievalTraceBuilder(
        request_id=request_id,
        original_query=search_params.text,
        diagnostics=RetrievalDiagnosticsContext(
            query_mode="original",
            effective_options={
                "top_k": search_params.top_k,
                "similarity_threshold": search_params.similarity_threshold,
            },
        ),
    )


def _effective_search_options(
    search_params: CommonSearchParams,
    related_params: RelatedDocSearchParams | None = None,
) -> dict[str, object]:
    return {
        "top_k": search_params.top_k,
        "similarity_threshold": search_params.similarity_threshold,
        "include_related": related_params.include_related if related_params is not None else False,
        "include_ancestors": related_params.include_ancestors if related_params is not None else False,
        "related_limit": related_params.related_limit if related_params is not None else 20,
        "max_ancestor_depth": related_params.max_ancestor_depth if related_params is not None else None,
        "rerank": search_params.rerank,
        "rerank_candidates": search_params.rerank_candidates,
    }


async def _response_payload(
    request: Request,
    chunks,
    trace,
    service,
    partitions: list[str],
    effective_options: dict[str, object],
    filter_expression: str | None = None,
    filter_params: dict | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {"documents": _documents(request, chunks)}
    if trace is None:
        return payload
    fingerprint_options = dict(effective_options)
    if filter_expression:
        fingerprint_options["filter"] = filter_expression
    if filter_params:
        fingerprint_filter_params = dict(filter_params)
        file_ids = fingerprint_filter_params.get("file_id")
        if isinstance(file_ids, (list, tuple, set)):
            fingerprint_filter_params["file_id"] = sorted(file_ids)
        fingerprint_options["filter_params"] = fingerprint_filter_params
    try:
        search_fingerprint = getattr(service, "search_configuration_fingerprint", None)
        if search_fingerprint is not None:
            fingerprint = search_fingerprint(partitions, fingerprint_options)
        else:
            resolved_fingerprint = getattr(service, "resolved_configuration_fingerprint", None)
            stored_fingerprint = (
                await resolved_fingerprint(partitions)
                if resolved_fingerprint is not None
                else service.configuration_fingerprint(partitions)
            )
            fingerprint = canonical_fingerprint(
                {
                    "stored_configuration_fingerprint": stored_fingerprint,
                    "effective_request_overrides": fingerprint_options,
                }
            )
    except Exception as error:
        trace.record_error("configuration_fingerprint", error)
        fingerprint = "unavailable"
    payload["retrieval_trace"] = trace.finish(configuration_fingerprint=fingerprint)
    return payload


@router.get(
    "/partition/{partition}/snapshot",
    description="Return the administrator-only retrieval and index configuration used to reproduce benchmark runs.",
)
async def retrieval_snapshot(
    partition: str,
    include_document_ids: bool = Query(
        False,
        description="Include sorted indexed document identifiers for index-health checks.",
    ),
    partition_viewer=Depends(require_partition_viewer),
    service=Depends(get_retrieval_snapshot_service),
    diagnostics_guard=Depends(get_retrieval_diagnostics_guard),
):
    await diagnostics_guard.authorize(partition_viewer)
    return await service.snapshot(partition, include_document_ids=include_document_ids)


@router.post(
    "/partition/{partition}/diagnostics",
    response_model=RetrievalDiagnosticResponse,
    description="Run administrator-only retrieval diagnostics without answer generation.",
)
async def retrieval_diagnostics(
    request: Request,
    partition: str,
    payload: RetrievalDiagnosticRequest,
    partition_viewer=Depends(require_partition_viewer),
    service=Depends(get_query_service),
    config=Depends(get_config),
    diagnostics_guard=Depends(get_retrieval_diagnostics_guard),
):
    await diagnostics_guard.authorize(partition_viewer)
    await service.refresh_partition_configs()
    partitions = [partition]
    resolved = service.resolve_chat_request(partitions)
    budget = _token_budget(config, resolved.endpoint_name)
    token_request = OpenAIChatCompletionRequest(
        messages=[OpenAIMessage(**message.model_dump()) for message in payload.messages],
        max_tokens=config.rag.max_contextualized_query_len,
    )
    # Off the event loop, as in the chat routes.
    await asyncio.to_thread(
        check_tokens_limit,
        token_request,
        logger.bind(endpoint="/search/partition/{partition}/diagnostics"),
        budget,
    )
    request_id = getattr(request.state, "request_id", None) or request.headers.get("X-Request-ID")
    with _usage_of_search(partition_viewer, partitions):
        trace = await service.diagnose_retrieval(
            partitions=partitions,
            messages=[message.model_dump() for message in payload.messages],
            query_mode=payload.query_mode,
            top_k=payload.top_k,
            similarity_threshold=payload.similarity_threshold,
            disable_reranker=payload.disable_reranker,
            disable_expansion=payload.disable_expansion,
            request_id=request_id,
            resolved_request=resolved,
        )
    return RetrievalDiagnosticResponse(
        partition=partition,
        query_mode=payload.query_mode,
        retrieval_trace=trace,
    )


@router.get(
    "",
    description="""Perform semantic search across multiple partitions.

**Query Parameters:**
- `partitions`: List of partition names (default: ["all"])
- `text`: Search query text (required)
- `top_k`: Number of results to return (default: 5)
- `similarity_threshold`: Minimum similarity score for the semantic (dense) candidates, applied before they are merged with the keyword (BM25) results, which it does not filter (0 to 1, default: 0.2)
- `rerank`: Rerank the vector search candidates and return the best `top_k` (default: false). A search over one partition uses that partition's reranker preset, a search over several partitions uses the default reranker. Each reranked document carries a `rerank_score`; its scale depends on the reranker, compare it within one response only. Related and ancestor chunks are appended after the reranked `top_k`, without a score.
- `rerank_candidates`: Number of candidates fetched from the vector search and sent to the reranker (default: the partition's retrieval `top_k`, or `retriever.top_k` for a search over several partitions; at most 1000). Only used with `rerank=true`.
- `include_related`: Include chunks from files with same relationship_id (default: false)
- `include_ancestors`: Include chunks from ancestor files in hierarchy (default: false)
- `related_limit`: Maximum number of related/ancestor chunks to fetch per result (default: 20). This is used when `include_related` or `include_ancestors` is true.
- `max_ancestor_depth`: Maximum depth of ancestor files to include. None means unlimited. (default: None)
- `filter`: Milvus filter expression string for additional filtering (optional)
    Milvus supports the following operators:
    - Comparison: ==, !=, >, <, >=, <=
    - Range: IN, LIKE
    - Logical: AND, OR, NOT (see https://milvus.io/docs/boolean.md)
    Examples:
    - `file_id == "abc123"`
    - `created_at > ISO "2024-01-01T00:00:00+00:00"`
    - `page >= 5 AND page <= 10`
    - `file_id in ["id1", "id2", "id3"]`

**Behavior:**
- `partitions=["all"]`: Search all accessible partitions
- Specific partitions: Search only those partitions
- Uses vector similarity for semantic search
- When `include_related=true`: Expands results to include all chunks from files
  that share the same relationship_id (e.g., email thread, folder contents)
- When `include_ancestors=true`: Expands results to include chunks from parent
  files in the document hierarchy (e.g., parent emails in thread)

**Permissions:**
- Requires viewer role on specified partitions
- Regular users: Limited to their assigned partitions
- Admins: Can search any partition

**Response:**
Returns matching documents with:
- `content`: Document chunk text
- `metadata`: File and chunk metadata
- `link`: URL to detailed chunk view
- `rerank_score`: Reranker score, only on documents reranked with `rerank=true`

**Use Case:**
Find relevant information across your entire document collection.
Use relationship expansion for context-aware retrieval in email threads or folder structures.
""",
)
async def search_multiple_partitions(
    request: Request,
    search_params: Annotated[CommonSearchParams, Depends()],
    related_params: Annotated[RelatedDocSearchParams, Depends()],
    partitions: list[str] | None = Query(default=["all"], description="List of partitions to search"),
    workspace: str | None = Query(None, description="Workspace ID to filter results"),
    partition_viewer=Depends(require_partitions_viewer),
    user_partitions=Depends(current_user_or_admin_partitions_list),
    service=Depends(get_retrieval_service),
    workspaces=Depends(get_workspace_service),
    diagnostics_guard=Depends(get_retrieval_diagnostics_guard),
):
    if partitions == ["all"]:
        partitions = user_partitions
    if not partitions:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No accessible partitions")

    log = logger.bind(
        partitions=partitions,
        query_len=len(search_params.text),
        top_k=search_params.top_k,
        workspace=workspace,
        include_related=related_params.include_related,
        include_ancestors=related_params.include_ancestors,
    )

    filter_params = None
    if workspace:
        scope = await workspaces.resolve_scope(workspace, partitions)
        if scope is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")
        # A workspace belongs to exactly one partition — narrow the search to
        # it, otherwise file_id-only filtering could match a same-named file
        # in another partition the caller also has access to (#706).
        partitions = [scope.partition]
        filter_params = {"file_id": scope.file_ids}

    if search_params.include_retrieval_trace:
        await diagnostics_guard.authorize(partition_viewer)
    trace = _new_trace(request, search_params)
    if trace is not None and filter_params is not None:
        filter_params[TRACE_FILE_SCOPE_KIND_KEY] = "workspace"
    effective_options = _effective_search_options(search_params, related_params)
    with _usage_of_search(partition_viewer, partitions):
        results = await service.search(
            text=search_params.text,
            partitions=partitions,
            filter=search_params.filter,
            filter_params=filter_params,
            trace=trace,
            **effective_options,
        )
    log.info("Semantic search on multiple partitions completed.", result_count=len(results))

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=await _response_payload(
            request,
            results,
            trace,
            service,
            partitions,
            effective_options,
            filter_expression=search_params.filter,
            filter_params=filter_params,
        ),
    )


@router.get(
    "/partition/{partition}",
    description="""Perform semantic search within a single partition.

**Parameters:**
- `partition`: The partition name to search

**Query Parameters:**
- `text`: Search query text (required)
- `top_k`: Number of results to return (default: 5)
- `similarity_threshold`: Minimum similarity score for the semantic (dense) candidates, applied before they are merged with the keyword (BM25) results, which it does not filter (0 to 1, default: 0.2)
- `rerank`: Rerank the vector search candidates with the partition's reranker and return the best `top_k` (default: false). Each reranked document carries a `rerank_score`; its scale depends on the reranker, compare it within one response only. Related and ancestor chunks are appended after the reranked `top_k`, without a score.
- `rerank_candidates`: Number of candidates fetched from the vector search and sent to the reranker (default: the partition's retrieval `top_k`, at most 1000). Only used with `rerank=true`.
- `include_related`: Include chunks from files with same relationship_id (default: false)
- `include_ancestors`: Include chunks from ancestor files in hierarchy (default: false)
- `related_limit`: Maximum number of related/ancestor chunks to fetch per result (default: 20). This is used when `include_related` or `include_ancestors` is true.
- `max_ancestor_depth`: Maximum depth of ancestor files to include. None means unlimited. (default: None)
- `filter`: Milvus filter expression string for additional filtering (optional)
    Milvus supports the following operators:
    - Comparison: ==, !=, >, <, >=, <=
    - Range: IN, LIKE
    - Logical: AND, OR, NOT (see https://milvus.io/docs/boolean.md)
    Examples:
    - `file_id == "abc123"`
    - `created_at > ISO "2024-01-01T00:00:00+00:00"`
    - `page >= 5 AND page <= 10`
    - `file_id in ["id1", "id2", "id3"]`

**Permissions:**
- Requires viewer role on the partition

**Response:**
Returns matching documents with:
- `content`: Document chunk text
- `metadata`: File and chunk metadata (file_id, filename, page, timestamps, etc.)
- `link`: URL to detailed chunk view
- `rerank_score`: Reranker score, only on documents reranked with `rerank=true`

**Use Case:**
Search within a specific document collection or project partition.
Use relationship expansion for context-aware retrieval in email threads or folder structures.
""",
)
async def search_one_partition(
    request: Request,
    partition: str,
    search_params: Annotated[CommonSearchParams, Depends()],
    related_params: Annotated[RelatedDocSearchParams, Depends()],
    workspace: str | None = Query(None, description="Workspace ID to filter results"),
    partition_viewer=Depends(require_partition_viewer),
    service=Depends(get_retrieval_service),
    workspaces=Depends(get_workspace_service),
    diagnostics_guard=Depends(get_retrieval_diagnostics_guard),
):
    log = logger.bind(
        partition=partition,
        query_len=len(search_params.text),
        top_k=search_params.top_k,
        workspace=workspace,
        include_related=related_params.include_related,
        include_ancestors=related_params.include_ancestors,
    )
    filter_params = None
    if workspace:
        scope = await workspaces.resolve_scope(workspace, [partition])
        if scope is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")
        filter_params = {"file_id": scope.file_ids}

    if search_params.include_retrieval_trace:
        await diagnostics_guard.authorize(partition_viewer)
    trace = _new_trace(request, search_params)
    if trace is not None and filter_params is not None:
        filter_params[TRACE_FILE_SCOPE_KIND_KEY] = "workspace"
    effective_options = _effective_search_options(search_params, related_params)
    with _usage_of_search(partition_viewer, [partition]):
        results = await service.search(
            text=search_params.text,
            partitions=partition,
            filter=search_params.filter,
            filter_params=filter_params,
            trace=trace,
            **effective_options,
        )
    log.info("Semantic search on single partition completed.", result_count=len(results))

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=await _response_payload(
            request,
            results,
            trace,
            service,
            [partition],
            effective_options,
            filter_expression=search_params.filter,
            filter_params=filter_params,
        ),
    )


@router.get(
    "/partition/{partition}/file/{file_id}",
    description="""Perform semantic search within a specific file.

**Parameters:**
- `partition`: The partition name
- `file_id`: The file identifier

**Query Parameters:**
- `text`: Search query text (required)
- `top_k`: Number of results to return (default: 5)
- `similarity_threshold`: Minimum similarity score for the semantic (dense) candidates, applied before they are merged with the keyword (BM25) results, which it does not filter (0 to 1, default: 0.2)
- `rerank`: Rerank the vector search candidates with the partition's reranker and return the best `top_k` (default: false). Each reranked document carries a `rerank_score`; its scale depends on the reranker, compare it within one response only.
- `rerank_candidates`: Number of candidates fetched from the vector search and sent to the reranker (default: the partition's retrieval `top_k`, at most 1000). Only used with `rerank=true`.
- `filter`: Milvus filter expression string for additional filtering (optional)
    Milvus supports the following operators:
    - Comparison: ==, !=, >, <, >=, <=
    - Range: IN, LIKE
    - Logical: AND, OR, NOT (see https://milvus.io/docs/boolean.md)
    Examples:
    - `file_id == "abc123"`
    - `created_at > ISO "2024-01-01T00:00:00+00:00"`
    - `page >= 5 AND page <= 10`
    - `file_id in ["id1", "id2", "id3"]`

**Permissions:**
- Requires viewer role on the partition

**Response:**
Returns matching chunks from the file with:
- `content`: Chunk text content
- `metadata`: Chunk metadata (page number, timestamps, etc.)
- `link`: URL to detailed chunk view
- `rerank_score`: Reranker score, only on documents reranked with `rerank=true`

**Use Case:**
Find specific information within a single document using semantic search.
""",
)
async def search_file(
    request: Request,
    partition: str,
    search_params: Annotated[CommonSearchParams, Depends()],
    file_id: str = Depends(validate_file_id),
    partition_viewer=Depends(require_partition_viewer),
    service=Depends(get_retrieval_service),
    diagnostics_guard=Depends(get_retrieval_diagnostics_guard),
):
    log = logger.bind(
        partition=partition, file_id=file_id, query_len=len(search_params.text), top_k=search_params.top_k
    )

    # The file_id restriction goes through filter_params (parameterized), not
    # string-templated into `filter` — the store ANDs every filter_params key
    # with the raw `filter` expr and parenthesises each operand, so a caller
    # filter like ``page > 5 OR 1==1`` cannot widen the file_id scope. It is
    # already validated by CommonSearchParams.
    if search_params.include_retrieval_trace:
        await diagnostics_guard.authorize(partition_viewer)
    trace = _new_trace(request, search_params)
    filter_params = {"file_id": file_id}
    if trace is not None:
        filter_params[TRACE_FILE_SCOPE_KIND_KEY] = "file"
    effective_options = _effective_search_options(search_params)
    with _usage_of_search(partition_viewer, [partition]):
        results = await service.search(
            text=search_params.text,
            partitions=partition,
            filter=search_params.filter,
            filter_params=filter_params,
            trace=trace,
            **effective_options,
        )
    log.info("Semantic search on specific file completed.", result_count=len(results))

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=await _response_payload(
            request,
            results,
            trace,
            service,
            [partition],
            effective_options,
            filter_expression=search_params.filter,
            filter_params=filter_params,
        ),
    )
