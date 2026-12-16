"""Retrieval, reranker, RAG mode, map-reduce, and web search configuration."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from .base import ConfigMixin

# ---------------------------------------------------------------------------
# Reranker
# ---------------------------------------------------------------------------


class _BaseRerankerConfig(ConfigMixin):
    model_name: str = "Alibaba-NLP/gte-multilingual-reranker-base"
    top_k: int = Field(default=10, gt=0)  # RERANKER_TOP_K: top_n of presets that leave it unset
    api_key: str = Field(default="EMPTY", repr=False)
    timeout: float = 60.0
    semaphore: int = 5
    enabled: bool = True


class InfinityRerankerConfig(_BaseRerankerConfig):
    provider: Literal["infinity"] = "infinity"
    base_url: str = "http://reranker:7997"


class OpenAIRerankerConfig(_BaseRerankerConfig):
    provider: Literal["openai"] = "openai"
    base_url: str = "http://reranker:8000/v1"


class TEIRerankerConfig(_BaseRerankerConfig):
    provider: Literal["tei"] = "tei"
    base_url: str = "http://reranker:8080"


RerankerConfig = Annotated[
    InfinityRerankerConfig | OpenAIRerankerConfig | TEIRerankerConfig,
    Field(discriminator="provider"),
]


def _default_reranker_config() -> InfinityRerankerConfig:
    return InfinityRerankerConfig()


# ---------------------------------------------------------------------------
# Retriever
# ---------------------------------------------------------------------------


class RetrieverConfig(ConfigMixin):
    """Static retriever settings that no retrieval preset carries.

    ``type``, ``k_queries`` and ``combine`` (the removed ``multiQuery`` and
    ``hyde`` strategies) are ignored when a config file still sets them.
    """

    top_k: int = 50
    similarity_threshold: float = 0.2
    with_surrounding_chunks: bool = False
    include_related: bool = True
    include_ancestors: bool = True
    related_limit: int = 10
    max_ancestor_depth: int = 10
    # Absolute upper bound on ancestor-CTE recursion regardless of caller-
    # supplied depth — defends against cyclic parent_id chains that would
    # otherwise loop until the DB aborts the query. Operators can tune via
    # the retriever config; the default is well above realistic deep
    # document hierarchies.
    max_ancestor_depth_cap: int = 1000
    allow_filterless_fallback: bool = True
    # Upper bound on how many partition-group retrievals run concurrently within
    # a single request. A multi-partition search (notably a SUPER_ADMIN_MODE
    # ``openrag-all`` that expands to every partition) fans out one embed+search
    # per group of partitions sharing an embedder (and, for chat, a retrieval
    # preset); without a cap that is proportional to the group count and can
    # exhaust the Milvus/embedder pools from one request. Small fan-outs (the
    # common case) stay fully parallel — the cap only engages past it.
    max_partition_concurrency: int = Field(default=16, gt=0)


# ---------------------------------------------------------------------------
# RAG
# ---------------------------------------------------------------------------


class RAGConfig(ConfigMixin):
    mode: str = "ChatBotRag"
    chat_history_depth: int = 4
    max_contextualized_query_len: int = 512


# ---------------------------------------------------------------------------
# Map-Reduce
# ---------------------------------------------------------------------------


class MapReduceConfig(ConfigMixin):
    initial_batch_size: int = 10
    expansion_batch_size: int = 5
    max_total_documents: int = 20
    debug: bool = False


class AttachmentSummaryConfig(ConfigMixin):
    """Summarising the files a request attaches, in full."""

    # Tokens of text read per file (the limit divided among the attached
    # files); a file past it is summarised in part, and the answer says so.
    max_tokens: int = 200_000
    # Tokens of consecutive chunks summarised by one LLM call.
    group_tokens: int = 6000
    # Seconds the router waits for the LLM before treating the request as a question.
    router_timeout: float = 10.0
    # Seconds the digest of all the attached files may take; the partial
    # summaries done by then are kept and the answer says the rest is not covered.
    timeout: float = 120.0


# ---------------------------------------------------------------------------
# WebSearch
# ---------------------------------------------------------------------------


class _BaseWebSearchConfig(ConfigMixin):
    base_url: str
    api_token: str = Field(default="", repr=False)
    top_k: int = 5
    lang: str = "fr-FR"
    max_tokens: int = 2000
    fetch_content: bool = True
    fetch_max_results: int = 3
    fetch_timeout: float = 1.0
    fetch_max_tokens: int = 500
    fetch_verify_ssl: bool = True


class StaanWebSearchConfig(_BaseWebSearchConfig):
    provider: Literal["staan"] = "staan"
    base_url: str = "https://api.staan.ai/search/web"


WebSearchConfig = Annotated[
    StaanWebSearchConfig,
    Field(discriminator="provider"),
]
