"""Infrastructure configuration — VectorDB, Postgres, Ray, paths, server."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from .base import ConfigMixin

# ---------------------------------------------------------------------------
# VectorDB (Milvus)
# ---------------------------------------------------------------------------


class VectorDBConfig(ConfigMixin):
    host: str = "milvus"
    port: int = 19530
    connector_name: str = "milvus"
    collection_name: str = "vdb_test"
    hybrid_search: bool = True
    enable: bool = True
    # Per-request timeout (s) applied to the Milvus sync and async clients.
    timeout: float = Field(default=120.0, gt=0)
    # Match the server's common.JSONMaxLength; reserve headroom when fitting.
    json_max_length: int = Field(default=65_536, ge=3, strict=True)
    json_safety_margin_bytes: int = Field(default=1_024, gt=0, strict=True)
    # Rows are written in requests of at most this estimated size and row count.
    # Milvus refuses a request over its proxy.grpc.serverMaxRecvSize (128 MiB),
    # and on 3.0.5 one of 56 MiB already held the next write for about a
    # minute (the WAL rate limiter, streaming.walRateLimit.recoveryStorage).
    insert_batch_max_bytes: int = Field(default=16 * 1024 * 1024, gt=0, strict=True)
    insert_batch_max_rows: int = Field(default=10_000, gt=0, strict=True)
    schema_version: int = 3

    @model_validator(mode="after")
    def _validate_json_budget(self) -> Self:
        if self.json_max_length - self.json_safety_margin_bytes < 2:
            raise ValueError("json_safety_margin_bytes must leave at least 2 bytes beneath json_max_length")
        return self


# ---------------------------------------------------------------------------
# RDB (Postgres)
# ---------------------------------------------------------------------------


class RDBConfig(ConfigMixin):
    host: str = "rdb"
    port: int = 5432
    user: str = "root"
    password: str = Field(default="", repr=False)
    default_file_quota: int = -1
    indexing_max_unfinished_jobs_per_partition: int | None = Field(default=None, ge=1)
    indexing_max_unfinished_jobs_per_user: int | None = Field(default=None, ge=1)
    # How long a queue job waits, uncharged, on a service that is down before
    # it fails as dependency_unavailable (IDX_03B_SPEC sections 6 and 7).
    # Seconds; read once, when the queue adapter is built.
    indexing_dependency_retry_budget: int = Field(default=24 * 60 * 60, ge=1)
    # `database` is intentionally optional — historically the database name is
    # derived from the Milvus collection name (`partitions_for_collection_{collection}`)
    # by the caller wiring the catalog store. The connection manager raises if
    # this is still None at initialize() time.
    database: str | None = None
    auto_create_database: bool = True
    run_migrations: bool = True
    pool_min_size: int = 5
    pool_max_size: int = 20
    command_timeout: int = 30


# ---------------------------------------------------------------------------
# Ray — worker pool, serve config
# ---------------------------------------------------------------------------


class RayIndexerConfig(ConfigMixin):
    # Indexing capacity = pool_size (worker actors) × max_tasks_per_worker (files per worker).
    pool_size: int = Field(default=1, ge=1)
    max_tasks_per_worker: int = Field(default=50, ge=1)


class RayServeConfig(ConfigMixin):
    enable: bool = False
    num_replicas: int = 1
    host: str = "0.0.0.0"
    port: int = 8080
    chainlit_port: int = 8090


class RayConfig(ConfigMixin):
    indexer: RayIndexerConfig = Field(default_factory=RayIndexerConfig)
    serve: RayServeConfig = Field(default_factory=RayServeConfig)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


# Bundled prompt templates: openrag/prompts/templates/ (this file is at
# openrag/core/config/infrastructure.py, three levels under the package root).
_DEFAULT_PROMPTS_DIR = Path(__file__).resolve().parent.parent.parent / "prompts" / "templates"


class PathsConfig(ConfigMixin):
    prompts_dir: Path = _DEFAULT_PROMPTS_DIR
    data_dir: Path = Path("../data")
    db_dir: Path = Path("/app/db")

    model_config = {**ConfigMixin.model_config, "arbitrary_types_allowed": True}


# ---------------------------------------------------------------------------
# Upload store
# ---------------------------------------------------------------------------


class S3StoreConfig(ConfigMixin):
    """The bucket of an S3-compatible store. Credentials come from the environment only
    (``AWS_ACCESS_KEY_ID`` and ``AWS_SECRET_ACCESS_KEY``, or the role of the node), never from here."""

    # Operator configuration, never taken from a request.
    endpoint_url: str | None = None
    bucket: str = ""
    region: str | None = None
    addressing_style: Literal["auto", "path", "virtual"] = "auto"
    max_pool_connections: int = Field(default=10, ge=1)
    connect_timeout: float = Field(default=5.0, gt=0)
    read_timeout: float = Field(default=60.0, gt=0)
    max_attempts: int = Field(default=5, ge=1)
    # S3's smallest part is 5 MiB.
    part_size_mb: int = Field(default=8, ge=5)
    # Local copies; the system's temporary directory by default.
    temp_dir: Path | None = None
    # ``/static`` answers with a redirect to a signed URL of the bucket instead
    # of streaming the file: browsers must reach ``presign_endpoint_url`` (else
    # ``endpoint_url``), and the bucket's CORS must allow the app's origin.
    presign_downloads: bool = False
    # SigV4 signs for 7 days at most.
    presign_ttl_seconds: int = Field(default=900, ge=1, le=604800)
    presign_endpoint_url: str | None = None

    model_config = {**ConfigMixin.model_config, "arbitrary_types_allowed": True}

    @field_validator("endpoint_url", "region", "presign_endpoint_url", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("bucket", mode="before")
    @classmethod
    def _bucket_is_stripped(cls, value: object) -> object:
        # ``S3_BUCKET= uploads`` names the bucket ``uploads``: a space can't be in one.
        return value.strip() if isinstance(value, str) else value


class UploadStoreConfig(ConfigMixin):
    """Where uploaded files are kept: ``fs`` (``paths.data_dir``) or ``s3`` (a bucket)."""

    type: Literal["fs", "s3"] = "fs"
    s3: S3StoreConfig = Field(default_factory=S3StoreConfig)

    @model_validator(mode="after")
    def _s3_needs_a_bucket(self) -> Self:
        if self.type == "s3" and not self.s3.bucket.strip():
            raise ValueError("UPLOAD_STORE=s3 needs S3_BUCKET.")
        return self


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class ServerConfig(ConfigMixin):
    preferred_url_scheme: str | None = None
    assistant_name: str = ""
    # Access to ``GET /metrics``. Fails closed: with neither field set the
    # route answers 403 to every scrape. ``metrics_token`` (METRICS_TOKEN) is
    # the bearer a Prometheus scraper must present; ``metrics_allow_unauthenticated``
    # (METRICS_ALLOW_UNAUTHENTICATED=true) opens the endpoint to anyone who can
    # reach the API port — a deliberate opt-in for deployments that block the
    # path at the edge and scrape in-cluster. When both are set, the token wins.
    metrics_token: str | None = Field(default=None, repr=False)
    metrics_allow_unauthenticated: bool = False

    @field_validator("metrics_token", mode="before")
    @classmethod
    def _blank_metrics_token_is_unset(cls, value: object) -> object:
        # ``METRICS_TOKEN=`` in a .env (or whitespace) must disable the check,
        # not install a token equal to "" that would 403 every scrape.
        if isinstance(value, str) and not value.strip():
            return None
        return value.strip() if isinstance(value, str) else value


# ---------------------------------------------------------------------------
# Verbose / logging
# ---------------------------------------------------------------------------


class VerboseConfig(ConfigMixin):
    # INFO, like conf/config.yaml: DEBUG logs user queries and LLM prompts.
    level: str = "INFO"
    # ``text``: colorized human format on stderr. ``json``: one flat JSON
    # object per line, no ANSI, for log collectors (Loki). Env: LOG_FORMAT.
    format: Literal["text", "json"] = "text"
    # Off: logs keep personal data out where operations don't need it; today,
    # uvicorn's request lines keep only the client's /24 (IPv4) or /48 (IPv6)
    # network. On: full client addresses, for troubleshooting or security
    # investigations. Query strings are never logged. Env: LOG_PERSONAL_DATA.
    personal_data: bool = False

    @field_validator("format", mode="before")
    @classmethod
    def _lowercase_format(cls, value: object) -> object:
        # ``LOG_FORMAT=JSON`` in a .env must not fail validation at import.
        return value.strip().lower() if isinstance(value, str) else value


# ---------------------------------------------------------------------------
# Prompts (file name mapping)
# ---------------------------------------------------------------------------


class PromptsConfig(ConfigMixin):
    refresh_defaults: bool = True
    sys_prompt: str = "sys_prompt_tmpl.txt"
    query_contextualizer: str = "query_contextualizer_tmpl.txt"
    chunk_contextualizer: str = "chunk_contextualizer_tmpl.txt"
    image_describer: str = "image_captioning_tmpl.txt"
    spoken_style_answer: str = "spoken_style_answer_tmpl.txt"
    topic_tagger: str = "topic_tagger_tmpl.txt"
    asr_transcription: str = "asr_transcription_tmpl.txt"
    agent: str = "agent_tmpl.txt"
