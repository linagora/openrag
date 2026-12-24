"""Configuration loader — reads YAML defaults, merges env var overrides, validates with Pydantic.

Copied from config/loader.py. The original will be updated to re-export
from here for backward compatibility.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from .auth import SEED_USERS_ENV_VAR
from .root import Settings

logger = logging.getLogger(__name__)

_DEFAULT_CONF_DIR = Path(__file__).resolve().parent.parent.parent.parent / "conf"

# ---------------------------------------------------------------------------
# Env var mappings: {env_var_name: dotted.config.path}
# ---------------------------------------------------------------------------
_ENV_OVERRIDES: list[tuple[str, str, type]] = [
    # LLM
    ("BASE_URL", "llm.base_url", str),
    ("MODEL", "llm.model", str),
    ("API_KEY", "llm.api_key", str),
    ("LLM_ENABLE_THINKING", "llm.enable_thinking", bool),
    # VLM
    ("VLM_BASE_URL", "vlm.base_url", str),
    ("VLM_MODEL", "vlm.model", str),
    ("VLM_API_KEY", "vlm.api_key", str),
    ("VLM_ENABLE_THINKING", "vlm.enable_thinking", bool),
    ("VLM_TIMEOUT", "vlm.timeout", float),
    # Semaphore
    ("LLM_SEMAPHORE", "semaphore.llm_semaphore", int),
    ("VLM_SEMAPHORE", "semaphore.vlm_semaphore", int),
    ("LLM_INDEXING_CONCURRENCY", "semaphore.llm_indexing_concurrency", int),
    ("EMBEDDER_GLOBAL_CONCURRENCY", "semaphore.embedder_global_concurrency", int),
    ("CONCURRENCY_LIMITER_PODS", "semaphore.limiter_pods", int),
    # Language detection
    ("LANGDETECT_MODEL", "language_detection.model", str),
    # Embedder
    ("EMBEDDER_PROVIDER", "embedder.provider", str),
    ("EMBEDDER_MODEL_NAME", "embedder.model_name", str),
    ("EMBEDDER_BASE_URL", "embedder.base_url", str),
    ("EMBEDDER_API_KEY", "embedder.api_key", str),
    ("MAX_MODEL_LEN", "embedder.max_model_len", int),
    ("EMBEDDER_TIMEOUT", "embedder.timeout", float),
    ("EMBEDDER_BATCH_SIZE", "embedder.batch_size", int),
    ("EMBEDDER_CONCURRENCY", "embedder.embed_concurrency", int),
    # Model endpoint registry
    ("MODEL_ENDPOINT_SYNC_ON_BOOT", "models.sync_on_boot", bool),
    ("PROMPTS_REFRESH_DEFAULTS", "prompts.refresh_defaults", bool),
    ("READINESS_REQUIRE_EMBEDDER", "models.readiness_requires_embedder", bool),
    # VectorDB
    ("VDB_HOST", "vectordb.host", str),
    ("VDB_iPORT", "vectordb.port", int),
    ("VDB_PORT", "vectordb.port", int),
    ("VDB_CONNECTOR_NAME", "vectordb.connector_name", str),
    ("VDB_COLLECTION_NAME", "vectordb.collection_name", str),
    ("VDB_HYBRID_SEARCH", "vectordb.hybrid_search", bool),
    ("VDB_ENABLE_INSERTION", "vectordb.enable", bool),
    ("VDB_TIMEOUT", "vectordb.timeout", float),
    ("VDB_JSON_MAX_LENGTH", "vectordb.json_max_length", int),
    ("VDB_JSON_SAFETY_MARGIN_BYTES", "vectordb.json_safety_margin_bytes", int),
    ("VDB_INSERT_BATCH_MAX_BYTES", "vectordb.insert_batch_max_bytes", int),
    ("VDB_INSERT_BATCH_MAX_ROWS", "vectordb.insert_batch_max_rows", int),
    # RDB (Postgres)
    ("POSTGRES_HOST", "rdb.host", str),
    ("POSTGRES_PORT", "rdb.port", int),
    ("POSTGRES_USER", "rdb.user", str),
    ("POSTGRES_PASSWORD", "rdb.password", str),
    ("DEFAULT_FILE_QUOTA", "rdb.default_file_quota", int),
    ("INDEXING_MAX_UNFINISHED_JOBS_PER_PARTITION", "rdb.indexing_max_unfinished_jobs_per_partition", int),
    ("INDEXING_MAX_UNFINISHED_JOBS_PER_USER", "rdb.indexing_max_unfinished_jobs_per_user", int),
    ("INDEXING_DEPENDENCY_RETRY_BUDGET", "rdb.indexing_dependency_retry_budget", int),
    ("POSTGRES_DATABASE", "rdb.database", str),
    ("POSTGRES_AUTO_CREATE_DB", "rdb.auto_create_database", bool),
    ("POSTGRES_RUN_MIGRATIONS", "rdb.run_migrations", bool),
    ("POSTGRES_POOL_MIN_SIZE", "rdb.pool_min_size", int),
    ("POSTGRES_POOL_MAX_SIZE", "rdb.pool_max_size", int),
    ("POSTGRES_COMMAND_TIMEOUT", "rdb.command_timeout", int),
    # Reranker
    ("RERANKER_PROVIDER", "reranker.provider", str),
    ("RERANKER_ENABLED", "reranker.enabled", bool),
    ("RERANKER_MODEL", "reranker.model_name", str),
    ("RERANKER_TOP_K", "reranker.top_k", int),
    ("RERANKER_BASE_URL", "reranker.base_url", str),
    ("RERANKER_API_KEY", "reranker.api_key", str),
    ("RERANKER_TIMEOUT", "reranker.timeout", float),
    ("RERANKER_SEMAPHORE", "reranker.semaphore", int),
    # Map-Reduce
    ("MAP_REDUCE_INITIAL_BATCH_SIZE", "map_reduce.initial_batch_size", int),
    ("MAP_REDUCE_EXPANSION_BATCH_SIZE", "map_reduce.expansion_batch_size", int),
    ("MAP_REDUCE_MAX_TOTAL_DOCUMENTS", "map_reduce.max_total_documents", int),
    ("MAP_REDUCE_DEBUG", "map_reduce.debug", bool),
    # Attachment summary
    ("ATTACHMENT_SUMMARY_MAX_TOKENS", "attachment_summary.max_tokens", int),
    ("ATTACHMENT_SUMMARY_GROUP_TOKENS", "attachment_summary.group_tokens", int),
    ("ATTACHMENT_SUMMARY_ROUTER_TIMEOUT", "attachment_summary.router_timeout", float),
    ("ATTACHMENT_SUMMARY_TIMEOUT", "attachment_summary.timeout", float),
    # Verbose
    ("LOG_LEVEL", "verbose.level", str),
    ("LOG_FORMAT", "verbose.format", str),
    ("LOG_PERSONAL_DATA", "verbose.personal_data", bool),
    # Server
    ("PREFERRED_URL_SCHEME", "server.preferred_url_scheme", str),
    ("METRICS_TOKEN", "server.metrics_token", str),
    ("METRICS_ALLOW_UNAUTHENTICATED", "server.metrics_allow_unauthenticated", bool),
    ("ASSISTANT_NAME", "server.assistant_name", str),
    # LLM Context
    ("MAX_LLM_CONTEXT_SIZE", "llm_context.max_llm_context_size", int),
    ("MAX_OUTPUT_TOKENS", "llm_context.max_output_tokens", int),
    # Paths
    ("PROMPTS_DIR", "paths.prompts_dir", str),
    ("DATA_DIR", "paths.data_dir", str),
    ("DB_DIR", "paths.db_dir", str),
    # Upload store
    ("UPLOAD_STORE", "upload_store.type", str),
    ("S3_ENDPOINT_URL", "upload_store.s3.endpoint_url", str),
    ("S3_BUCKET", "upload_store.s3.bucket", str),
    ("S3_REGION", "upload_store.s3.region", str),
    ("S3_ADDRESSING_STYLE", "upload_store.s3.addressing_style", str),
    ("S3_MAX_POOL_CONNECTIONS", "upload_store.s3.max_pool_connections", int),
    ("S3_CONNECT_TIMEOUT", "upload_store.s3.connect_timeout", float),
    ("S3_READ_TIMEOUT", "upload_store.s3.read_timeout", float),
    ("S3_MAX_ATTEMPTS", "upload_store.s3.max_attempts", int),
    ("S3_PART_SIZE_MB", "upload_store.s3.part_size_mb", int),
    ("S3_TEMP_DIR", "upload_store.s3.temp_dir", str),
    ("S3_PRESIGN_DOWNLOADS", "upload_store.s3.presign_downloads", bool),
    ("S3_PRESIGN_TTL_SECONDS", "upload_store.s3.presign_ttl_seconds", int),
    ("S3_PRESIGN_ENDPOINT_URL", "upload_store.s3.presign_endpoint_url", str),
    # Loader
    ("IMAGE_CAPTIONING", "loader.image_captioning", bool),
    ("SAVE_MARKDOWN", "loader.save_markdown", bool),
    ("SAVE_UPLOADED_FILES", "loader.save_uploaded_files", bool),
    ("CONTENT_DEDUPLICATION_ENABLED", "loader.content_deduplication_enabled", bool),
    ("FILE_FENCES", "loader.file_fences", str),
    ("INDEXING_BACKEND", "loader.indexing_backend", str),
    ("CSV_BATCH_SIZE", "loader.csv_batch_size", int),
    ("CSV_DELIMITER", "loader.csv_delimiter", str),
    ("XLSX_BATCH_SIZE", "loader.xlsx_batch_size", int),
    ("XLSX_CHARTS", "loader.xlsx_charts", str),
    # Indexing callback
    ("INDEXING_CALLBACK_ALLOW_PRIVATE_URLS", "indexing_callback.allow_private_urls", bool),
    ("PDFLOADER", "loader.file_loaders.pdf", str),
    ("AUDIOLOADER", "loader.file_loaders.wav", str),
    ("MARKER_MAX_TASKS_PER_CHILD", "loader.marker_max_tasks_per_child", int),
    ("MARKER_PARSE_MEMORY_LIMIT_MB", "loader.marker_parse_memory_limit_mb", int),
    ("MARKER_MAX_PAGE_MEGAPIXELS", "loader.marker_max_page_megapixels", float),
    ("MARKER_MAX_IMAGE_MB_PER_DOCUMENT", "loader.marker_max_image_mb_per_document", int),
    ("PYMUPDF_POOL_SIZE", "loader.pymupdf_pool_size", int),
    ("PYMUPDF_PARSE_MEMORY_LIMIT_MB", "loader.pymupdf_parse_memory_limit_mb", int),
    ("PYMUPDF_MAX_TASKS_PER_CHILD", "loader.pymupdf_max_tasks_per_child", int),
    ("MARKER_POOL_SIZE", "loader.marker_pool_size", int),
    ("MARKER_MAX_PROCESSES", "loader.marker_max_processes", int),
    ("MARKER_NUM_GPUS", "loader.marker_num_gpus", float),
    ("MARKER_TIMEOUT", "loader.marker_timeout", int),
    ("MARKER_CHILD_TIMEOUT_RATIO", "loader.marker_child_timeout_ratio", float),
    ("MARKER_PDFTEXT_WORKERS", "loader.marker_pdftext_workers", int),
    ("MARKER_CHUNK_SIZE", "loader.marker_chunk_size", int),
    ("DOCLING_NUM_GPUS", "loader.docling_num_gpus", float),
    ("DOCLING_POOL_SIZE", "loader.docling_pool_size", int),
    ("DOCLING_MAX_TASKS_PER_WORKER", "loader.docling_max_tasks_per_worker", int),
    ("DOCLING_DOCUMENT_TIMEOUT_RATIO", "loader.docling_document_timeout_ratio", float),
    ("DOCLING_CHUNK_SIZE", "loader.docling_chunk_size", int),
    ("DOCLING_PARSE_MEMORY_LIMIT_MB", "loader.docling_parse_memory_limit_mb", int),
    ("DOCLING_MAX_TASKS_PER_CHILD", "loader.docling_max_tasks_per_child", int),
    ("PARSE_TIMEOUT", "loader.parse_timeout", int),
    ("WHISPER_MODEL", "loader.local_whisper.model", str),
    ("WHISPER_N_WORKERS", "loader.local_whisper.whisper_n_workers", int),
    ("WHISPER_NUM_GPUS", "loader.local_whisper.whisper_num_gpus", float),
    ("WHISPER_CONCURRENCY_PER_WORKER", "loader.local_whisper.whisper_concurrency_per_worker", int),
    ("TRANSCRIBER_BASE_URL", "loader.transcriber.base_url", str),
    ("TRANSCRIBER_API_KEY", "loader.transcriber.api_key", str),
    ("TRANSCRIBER_MODEL", "loader.transcriber.model_name", str),
    ("TRANSCRIBER_TIMEOUT", "loader.transcriber.timeout", int),
    ("TRANSCRIBER_MAX_CONCURRENT_CHUNKS", "loader.transcriber.max_concurrent_chunks", int),
    ("TRANSCRIBER_DIRECT_UPLOAD_SUFFIXES", "loader.transcriber.direct_upload_suffixes", str),
    ("USE_WHISPER_LANG_DETECTOR", "loader.transcriber.use_whisper_lang_detector", bool),
    ("OPENAI_LOADER_BASE_URL", "loader.openai.base_url", str),
    ("OPENAI_LOADER_API_KEY", "loader.openai.api_key", str),
    ("OPENAI_LOADER_MODEL", "loader.openai.model", str),
    ("OPENAI_LOADER_TEMPERATURE", "loader.openai.temperature", float),
    ("OPENAI_LOADER_TIMEOUT", "loader.openai.timeout", int),
    ("OPENAI_LOADER_MAX_RETRIES", "loader.openai.max_retries", int),
    ("OPENAI_LOADER_TOP_P", "loader.openai.top_p", float),
    ("OPENAI_LOADER_CONCURRENCY_LIMIT", "loader.openai.concurrency_limit", int),
    ("OPENAI_LOADER_ENABLE_THINKING", "loader.openai.enable_thinking", bool),
    # Ray
    ("RAY_POOL_SIZE", "ray.indexer.pool_size", int),
    ("RAY_MAX_TASKS_PER_WORKER", "ray.indexer.max_tasks_per_worker", int),
    ("ENABLE_RAY_SERVE", "ray.serve.enable", bool),
    ("RAY_SERVE_NUM_REPLICAS", "ray.serve.num_replicas", int),
    ("RAY_SERVE_HOST", "ray.serve.host", str),
    ("RAY_SERVE_PORT", "ray.serve.port", int),
    ("CHAINLIT_PORT", "ray.serve.chainlit_port", int),
    # Chunker
    ("CHUNKER", "chunker.name", str),
    ("CONTEXTUAL_RETRIEVAL", "chunker.contextual_retrieval", bool),
    ("CONTEXTUALIZATION_TIMEOUT", "chunker.contextualization_timeout", int),
    ("MAX_CONCURRENT_CONTEXTUALIZATION", "chunker.max_concurrent_contextualization", int),
    ("CHUNK_SIZE", "chunker.chunk_size", int),
    ("CHUNK_OVERLAP_RATE", "chunker.chunk_overlap_rate", float),
    # Retriever
    ("RETRIEVER_TOP_K", "retriever.top_k", int),
    ("SIMILARITY_THRESHOLD", "retriever.similarity_threshold", float),
    ("WITH_SURROUNDING_CHUNKS", "retriever.with_surrounding_chunks", bool),
    ("INCLUDE_RELATED", "retriever.include_related", bool),
    ("INCLUDE_ANCESTORS", "retriever.include_ancestors", bool),
    ("RELATED_LIMIT", "retriever.related_limit", int),
    ("MAX_DEPTH", "retriever.max_ancestor_depth", int),
    ("RETRIEVER_ALLOW_FILTERLESS_FALLBACK", "retriever.allow_filterless_fallback", bool),
    ("RETRIEVER_MAX_PARTITION_CONCURRENCY", "retriever.max_partition_concurrency", int),
    # RAG
    ("RAG_MODE", "rag.mode", str),
    # WebSearch
    ("WEBSEARCH_PROVIDER", "websearch.provider", str),
    ("WEBSEARCH_API_TOKEN", "websearch.api_token", str),
    ("WEBSEARCH_BASE_URL", "websearch.base_url", str),
    ("WEBSEARCH_TOP_K", "websearch.top_k", int),
    ("WEBSEARCH_LANG", "websearch.lang", str),
    ("WEBSEARCH_MAX_TOKENS", "websearch.max_tokens", int),
    ("WEBSEARCH_FETCH_CONTENT", "websearch.fetch_content", bool),
    ("WEBSEARCH_FETCH_MAX_RESULTS", "websearch.fetch_max_results", int),
    ("WEBSEARCH_FETCH_TIMEOUT", "websearch.fetch_timeout", float),
    ("WEBSEARCH_FETCH_MAX_TOKENS", "websearch.fetch_max_tokens", int),
    ("WEBSEARCH_FETCH_VERIFY_SSL", "websearch.fetch_verify_ssl", bool),
    # MCP server
    ("OPENRAG_MCP_SERVER_NAME", "mcp.server_name", str),
    ("OPENRAG_MCP_HOST", "mcp.host", str),
    ("OPENRAG_MCP_PORT", "mcp.port", int),
    ("OPENRAG_MCP_PATH", "mcp.path", str),
    ("OPENRAG_MCP_DEFAULT_TOP_K", "mcp.default_top_k", int),
    ("OPENRAG_MCP_MAX_TOP_K", "mcp.max_top_k", int),
    ("OPENRAG_MCP_SIMILARITY_THRESHOLD", "mcp.similarity_threshold", float),
    ("OPENRAG_MCP_DOWNLOAD_TIMEOUT", "mcp.download_timeout", float),
    ("OPENRAG_MCP_MAX_DOWNLOAD_BYTES", "mcp.max_download_bytes", int),
]

_AUDIO_EXTENSIONS = ("mp3", "flac", "ogg", "aac", "flv", "wma", "mp4")


def _load_yaml(path: Path) -> dict[str, Any]:
    """Load a YAML file, returning empty dict if not found."""
    if not path.exists():
        logger.warning("Config file not found: %s — using defaults", path)
        return {}
    with open(path) as f:
        data = yaml.safe_load(f)
    return data or {}


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge override into base."""
    merged = base.copy()
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _set_nested(data: dict, dotted_path: str, value: Any) -> None:
    """Set a value in a nested dict using a dotted path."""
    keys = dotted_path.split(".")
    current = data
    for key in keys[:-1]:
        current = current.setdefault(key, {})
    current[keys[-1]] = value


def _coerce(value: str, target_type: type, env_var: str = "") -> Any:
    """Coerce a string env var value to the target type."""
    if target_type is bool:
        lower = value.lower()
        if lower in ("true", "1", "yes"):
            return True
        if lower in ("false", "0", "no"):
            return False
        raise ValueError(f"Invalid value for {env_var}: expected bool, got {value!r}")
    try:
        if target_type is int:
            return int(value)
        if target_type is float:
            return float(value)
    except ValueError:
        raise ValueError(f"Invalid value for {env_var}: expected {target_type.__name__}, got {value!r}")
    return value


def _parse_seed_users(raw: str) -> list[Any]:
    """Parse ``SEED_USERS``: a JSON or YAML list of ``auth.seed_users`` entries.

    The value should carry env var *names* only, but a token pasted in by
    mistake would be quoted back by PyYAML's error snippet, so the complaint
    names the problem and its position, never the text. A value that is not a
    list fails the boot: a silently dropped list would leave service accounts
    unprovisioned.
    """
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        problem = getattr(exc, "problem", None) or "parse error"
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ValueError(f"Invalid value for {SEED_USERS_ENV_VAR}: not valid JSON or YAML ({problem}{where})") from None
    if not isinstance(parsed, list):
        raise ValueError(f"Invalid value for {SEED_USERS_ENV_VAR}: expected a list, got {type(parsed).__name__}")
    return parsed


def _apply_env_overrides(data: dict) -> dict:
    """Apply environment variable overrides to the config dict."""
    for env_var, dotted_path, target_type in _ENV_OVERRIDES:
        value = os.environ.get(env_var)
        if value is not None and value != "":
            _set_nested(data, dotted_path, _coerce(value, target_type, env_var))

    semaphore = os.environ.get("SEMAPHORE")
    if semaphore:
        sem_value = _coerce(semaphore, int, "SEMAPHORE")
        sem = data.setdefault("semaphore", {})
        sem.setdefault("llm_semaphore", sem_value)
        sem.setdefault("vlm_semaphore", sem_value)

    seed_users = os.environ.get(SEED_USERS_ENV_VAR, "")
    if seed_users.strip():
        data.setdefault("auth", {})["seed_users"] = _parse_seed_users(seed_users)

    audio_loader = os.environ.get("AUDIOLOADER")
    if audio_loader:
        file_loaders = data.setdefault("loader", {}).setdefault("file_loaders", {})
        for ext in _AUDIO_EXTENSIONS:
            file_loaders[ext] = audio_loader

    return data


def load_config(
    conf_dir: Path | str | None = None,
    overrides: dict[str, Any] | None = None,
) -> Settings:
    """Load configuration: YAML defaults -> env var overrides -> Pydantic validation.

    Args:
        conf_dir: Path to the configuration directory. Defaults to ``conf/``
                  at the project root, overridable via ``OPENRAG_CONF_DIR``.
        overrides: Programmatic overrides (useful for tests).
    """
    from dotenv import load_dotenv

    load_dotenv()

    env_conf_dir = os.environ.get("OPENRAG_CONF_DIR")
    if conf_dir:
        conf_dir = Path(conf_dir)
    elif env_conf_dir:
        conf_dir = Path(env_conf_dir)
    else:
        conf_dir = _DEFAULT_CONF_DIR

    data = _load_yaml(conf_dir / "config.yaml")
    data = {k: v for k, v in data.items() if not k.startswith("_")}
    data = _apply_env_overrides(data)

    reranker = data.get("reranker")
    if isinstance(reranker, dict) and not reranker.get("base_url"):
        reranker.pop("base_url", None)

    if overrides:
        data = _deep_merge(data, overrides)

    paths = data.get("paths", {})
    for key in ("prompts_dir", "data_dir", "db_dir"):
        if key in paths and paths[key]:
            paths[key] = str(Path(paths[key]).resolve())

    try:
        return Settings(**data)
    except ValidationError as exc:
        error = _without_auth_inputs(exc)
    # Raised outside the handler so the original, with its inputs, is not chained.
    raise error


def _without_auth_inputs(exc: ValidationError) -> ValidationError:
    """Drop the offending values when an ``auth`` entry fails validation.

    A token typed under ``token:`` or pasted where a ``token_env`` name belongs
    would otherwise reach the boot log as ``input_value``, or the ``input`` of
    :meth:`ValidationError.errors` for a caller that logs those.
    """
    errors = exc.errors(include_url=False)
    if not any(error["loc"][:1] == ("auth",) for error in errors):
        return exc
    scrubbed = [{**error, "input": None} if error["loc"][:1] == ("auth",) else error for error in errors]
    return ValidationError.from_exception_data(exc.title, scrubbed, hide_input=True)
