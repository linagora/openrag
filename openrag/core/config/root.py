"""Root configuration — composes all sub-models into a single Settings object."""

from __future__ import annotations

from core.models.preset import PartitionConfig
from pydantic import Field

from .auth import AuthConfig
from .base import ConfigMixin
from .chunking import ChunkerConfig
from .endpoints import (
    EmbedderConfig,
    LanguageDetectionConfig,
    LLMConfig,
    LLMContextConfig,
    SemaphoreConfig,
    VLMConfig,
)
from .indexation import IndexingCallbackConfig, LoaderConfig
from .infrastructure import (
    PathsConfig,
    PromptsConfig,
    RayConfig,
    RDBConfig,
    ServerConfig,
    UploadStoreConfig,
    VectorDBConfig,
    VerboseConfig,
)
from .mcp import MCPServerConfig
from .model_endpoints import ModelsConfig
from .presets import PresetsConfig
from .retrieval import (
    AttachmentSummaryConfig,
    MapReduceConfig,
    RAGConfig,
    RerankerConfig,
    RetrieverConfig,
    StaanWebSearchConfig,
    WebSearchConfig,
    _default_reranker_config,
)


class Settings(ConfigMixin):
    """Root configuration.

    Defaults here are fallbacks only. In production, values come from
    conf/config.yaml merged with environment variable overrides.
    """

    llm: LLMConfig = Field(default_factory=LLMConfig)
    vlm: VLMConfig = Field(default_factory=VLMConfig)
    semaphore: SemaphoreConfig = Field(default_factory=SemaphoreConfig)
    language_detection: LanguageDetectionConfig = Field(default_factory=LanguageDetectionConfig)
    embedder: EmbedderConfig = Field(default_factory=EmbedderConfig)
    vectordb: VectorDBConfig = Field(default_factory=VectorDBConfig)
    rdb: RDBConfig = Field(default_factory=RDBConfig)
    reranker: RerankerConfig = Field(default_factory=_default_reranker_config)
    map_reduce: MapReduceConfig = Field(default_factory=MapReduceConfig)
    attachment_summary: AttachmentSummaryConfig = Field(default_factory=AttachmentSummaryConfig)
    verbose: VerboseConfig = Field(default_factory=VerboseConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    llm_context: LLMContextConfig = Field(default_factory=LLMContextConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    upload_store: UploadStoreConfig = Field(default_factory=UploadStoreConfig)
    prompts: PromptsConfig = Field(default_factory=PromptsConfig)
    loader: LoaderConfig = Field(default_factory=LoaderConfig)
    indexing_callback: IndexingCallbackConfig = Field(default_factory=IndexingCallbackConfig)
    ray: RayConfig = Field(default_factory=RayConfig)
    chunker: ChunkerConfig = Field(default_factory=ChunkerConfig)
    retriever: RetrieverConfig = Field(default_factory=RetrieverConfig)
    rag: RAGConfig = Field(default_factory=RAGConfig)
    websearch: WebSearchConfig = Field(default_factory=StaanWebSearchConfig)
    mcp: MCPServerConfig = Field(default_factory=MCPServerConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    presets: PresetsConfig = Field(default_factory=PresetsConfig)
    partitions: dict[str, PartitionConfig] = Field(default_factory=dict)
    auth: AuthConfig = Field(default_factory=AuthConfig)
