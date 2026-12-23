"""Metadata-only table definitions for the Postgres catalog.

Defines the same 7 tables that ``components/indexer/vectordb/models.py`` declares
with the SQLAlchemy ORM, but as :class:`sqlalchemy.Table` objects bound to a
single :class:`sqlalchemy.MetaData`. The new persistence layer talks to
Postgres through ``asyncpg`` with raw SQL; this module exists so that Alembic's
autogenerate has a metadata target to diff against.

Column types, defaults, foreign keys, unique constraints, check constraints
and indexes must stay identical to the ORM models — Alembic will treat any
divergence as a pending schema change.
"""

from datetime import datetime

from core.models.catalog import QUEUE_LANES, DocumentStatus, FileFenceKind
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

metadata = MetaData()


model_endpoints = Table(
    "model_endpoints",
    metadata,
    Column("name", String, primary_key=True),
    Column("model_type", String, primary_key=True),
    Column("endpoint", String, nullable=False),
    Column("model_name", String, nullable=True),
    Column("batch_size", Integer, server_default="32", nullable=False),
    Column("timeout", Float, server_default="30.0", nullable=False),
    Column("extra", JSONB, server_default=text("'{}'::jsonb"), nullable=False),
    Column("is_default", Boolean, server_default="false", nullable=False),
    # The dense field an embedder owns; other endpoint types have none.
    Column("vector_field", String, nullable=True),
    Column(
        "created_at",
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    ),
    Column(
        "updated_at",
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    ),
    CheckConstraint(
        "model_type IN ('embedder','reranker','llm','vlm','stt')",
        name="ck_model_endpoint_type",
    ),
    CheckConstraint(
        "model_type <> 'embedder' OR vector_field IS NOT NULL",
        name="ck_embedder_has_vector_field",
    ),
    Index(
        "uq_model_endpoint_vector_field",
        "vector_field",
        unique=True,
        postgresql_where=text("vector_field IS NOT NULL"),
    ),
)


pipeline_presets = Table(
    "pipeline_presets",
    metadata,
    Column("name", String, primary_key=True),
    Column("preset_type", String, primary_key=True),
    Column("config", JSONB, nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    ),
    Column(
        "updated_at",
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    ),
    CheckConstraint(
        "preset_type IN ('indexation','retrieval')",
        name="ck_pipeline_preset_type",
    ),
)


# A single, transaction-ordered revision for the preset cache. A PostgreSQL
# trigger increments it whenever ``pipeline_presets`` changes, including the
# direct cascades made by prompt and endpoint repositories.
preset_configuration_revision = Table(
    "preset_configuration_revision",
    metadata,
    Column("singleton", Boolean, primary_key=True, server_default="true"),
    Column("revision", BigInteger, server_default="0", nullable=False),
    CheckConstraint("singleton", name="ck_preset_configuration_revision_singleton"),
)


# The canonical prompt types — kept in sync with core.models.prompt.PromptType.
# Used by the CHECK constraint on the prompts table so a junk type can never be
# stored. (Mirrors the ck_model_endpoint_type / ck_pipeline_preset_type pattern.)
# The retired types (hyde, multi_query) stay listed so stored rows remain valid.
_PROMPT_TYPE_VALUES = (
    "sys_prompt",
    "query_contextualizer",
    "chunk_contextualizer",
    "image_captioning",
    "hyde",
    "multi_query",
    "spoken_style_answer",
    "topic_tagger",
    "asr_transcription",
)
_PROMPT_TYPE_IN = "prompt_type IN (" + ",".join(f"'{v}'" for v in _PROMPT_TYPE_VALUES) + ")"


prompts = Table(
    "prompts",
    metadata,
    # String (not native UUID) so the column round-trips 1:1 with the
    # ``Prompt.id: str`` domain model without asyncpg UUID<->str coercion.
    Column("id", String, primary_key=True),
    Column("prompt_type", String, nullable=False),
    Column("name", String, server_default=text("''"), nullable=False),
    Column("content", String, nullable=False),
    Column("is_default", Boolean, server_default="false", nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    ),
    Column(
        "updated_at",
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    ),
    CheckConstraint(_PROMPT_TYPE_IN, name="ck_prompt_type"),
    Index("ix_prompts_type", "prompt_type"),
    # Name is the selection key: presets and partitions reference a prompt by
    # (type, name), so it must be unique per type for get_by_name to be
    # deterministic.
    Index("uix_prompts_type_name", "prompt_type", "name", unique=True),
    # At most one global default per type — the DB-level guardrail behind
    # PromptService.set_default's clear-then-set (same shape as the model
    # endpoint default invariant, enforced there in application code).
    Index(
        "uix_prompts_default_per_type",
        "prompt_type",
        unique=True,
        postgresql_where=text("is_default = true"),
    ),
)


partitions = Table(
    "partitions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("partition", String, unique=True, nullable=False, index=True),
    Column("created_at", DateTime, default=datetime.now, nullable=False, index=True),
    Column("description", String, server_default=text("''"), nullable=False),
    Column("embedder", String, server_default=text("'default'"), nullable=False),
    Column("indexation_preset", String, server_default=text("'default'"), nullable=False),
    Column("retrieval_preset", String, server_default=text("'default'"), nullable=False),
    Column("dimension", Integer, server_default="1024", nullable=False),
    Column("collection_name", String, nullable=True),
    Column("chat_history_depth", Integer, server_default="0", nullable=False),
    Column("chat_llm", String, nullable=True),
    # {prompt_type: library_prompt_name} for final-answer prompts selected on a
    # partition (sys_prompt, spoken_style_answer). Parsing, indexation, and
    # retrieval prompts are named on their respective presets instead.
    Column(
        "generation_prompt_names",
        JSONB,
        server_default=text("'{}'::jsonb"),
        nullable=False,
    ),
    Column(
        "updated_at",
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    ),
)


# At most one row per partition: the running swap, or the outcome of the last
# one. Deleted with its partition.
partition_embedder_swaps = Table(
    "partition_embedder_swaps",
    metadata,
    Column(
        "partition",
        String,
        ForeignKey("partitions.partition", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("source_embedder", String, nullable=False),
    Column("target_embedder", String, nullable=False, index=True),
    Column("status", String, nullable=False, index=True),
    Column("files_total", Integer, server_default="0", nullable=False),
    Column("files_done", Integer, server_default="0", nullable=False),
    # Chunks longer than the target embedder's window, cut before embedding.
    Column("chunks_over_window", Integer, server_default="0", nullable=False),
    Column("error", String, nullable=True),
    # Set anew by each start. A runner writes only to the run it was started
    # for, so one left behind by a newer swap can neither advance nor complete it.
    Column("run_id", String, nullable=False),
    Column("started_at", DateTime(timezone=True), server_default=text("now()"), nullable=False),
    Column("updated_at", DateTime(timezone=True), server_default=text("now()"), nullable=False),
    Column("finished_at", DateTime(timezone=True), nullable=True),
)


# Rows naming their file by a relative ``source`` and no ``object_key``: see
# ``ix_files_keyless_relative_source``. The lookup must use this exact text for
# the planner to pick the index.
KEYLESS_RELATIVE_SOURCE = "file_metadata ->> 'object_key' IS NULL AND left(file_metadata ->> 'source', 1) <> '/'"

files = Table(
    "files",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("file_id", String, nullable=False, index=True),
    Column("independently_indexed", Boolean, server_default="true", nullable=False),
    Column("workspace_cleanup_claimed", Boolean, server_default="false", nullable=False),
    Column("workspace_cleanup_claimed_at", DateTime(timezone=True), nullable=True),
    Column("workspace_cleanup_started", Boolean, server_default="false", nullable=False),
    Column("workspace_cleanup_failed", Boolean, server_default="false", nullable=False),
    Column("workspace_cleanup_state", String, server_default="NONE", nullable=False),
    Column(
        "partition_name",
        String,
        ForeignKey("partitions.partition"),
        nullable=False,
        index=True,
    ),
    Column("file_metadata", JSON, nullable=True, default=dict),
    Column("indexation_config", JSONB, nullable=True),
    Column(
        "created_by",
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    ),
    Column("relationship_id", String, nullable=True, index=True),
    Column("parent_id", String, nullable=True, index=True),
    Column("content_sha256", String(64), nullable=True),
    # A retry can recognize the catalog row committed by its own job.
    Column("indexed_by_job", Text, nullable=True),
    Column("chunk_count", Integer, nullable=True),
    Column(
        "indexed_at",
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    ),
    UniqueConstraint("file_id", "partition_name", name="uix_file_id_partition"),
    CheckConstraint("chunk_count >= 0", name="ck_files_chunk_count_non_negative"),
    Index("ix_partition_file", "partition_name", "file_id"),
    Index("ix_relationship_partition", "relationship_id", "partition_name"),
    Index("ix_parent_partition", "parent_id", "partition_name"),
    # Before an uploaded original is deleted, a lookup by its key checks that
    # no other row still names it (a copy made before copies got their own
    # object names its source's): by ``object_key``, or by ``source`` for a row
    # written before the key was recorded.
    Index("ix_files_object_key", text("(file_metadata ->> 'object_key')")),
    Index("ix_files_source", text("(file_metadata ->> 'source')")),
    # A row written by 1.1.7 or earlier may record its source relative to the
    # working directory; without a key, the lookup normalizes those rows'
    # sources, as a download does. The migration gives them a key, so this
    # index is normally empty.
    Index(
        "ix_files_keyless_relative_source",
        text("(file_metadata ->> 'source')"),
        postgresql_where=text(KEYLESS_RELATIVE_SOURCE),
    ),
    Index(
        "uix_files_partition_content_sha256",
        "partition_name",
        "content_sha256",
        unique=True,
        postgresql_where=text("content_sha256 IS NOT NULL"),
    ),
    Index(
        "ix_files_embedder_vector_field",
        text("(indexation_config->>'embedder_vector_field')"),
        postgresql_where=text("indexation_config->>'embedder_vector_field' IS NOT NULL"),
    ),
)


file_content_claims = Table(
    "file_content_claims",
    metadata,
    Column(
        "partition_name",
        String,
        ForeignKey("partitions.partition", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("content_sha256", String(64), primary_key=True),
    Column("file_id", String, nullable=False),
    Column(
        "claim_token",
        String,
        server_default=text("md5(random()::text || clock_timestamp()::text)"),
        nullable=False,
    ),
    Column(
        "expires_at",
        DateTime(timezone=True),
        server_default=text("now() + interval '24 hours'"),
        nullable=False,
    ),
)


_FILE_FENCE_KIND_CHECK = "holder_kind IN ({})".format(",".join(f"'{kind.value}'" for kind in FileFenceKind))


# One row per file an operation is changing right now (#1430): indexing (a new
# file, a replace or a copy into it), a delete or a metadata update. The
# primary key is what makes it exclusive. ``holder_id`` is the fencing token:
# the indexing task id, or a fresh id for a request. A row rather than an
# advisory lock, because the process that takes an indexing fence (the API at
# admission) is not the one that releases it (whatever settles the task).
#
# ``expires_at`` is the last resort for a holder that died. An unfinished
# Postgres queue job keeps its indexing fence beyond expiry until the job is
# settled, while Ray holders still rely on expiry. A terminal indexing job is
# free before expiry. The catalog write checks the fence in its own transaction
# (``PgDocumentRepository``), so an operation that lost it never makes a file
# visible. Deleting the partition drops its fences, as it does its content claims.
file_fences = Table(
    "file_fences",
    metadata,
    Column(
        "partition_name",
        String,
        ForeignKey("partitions.partition", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("file_id", String, primary_key=True),
    Column("holder_kind", String, nullable=False),
    Column("holder_id", String, nullable=False),
    Column("acquired_at", DateTime(timezone=True), server_default=text("now()"), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(_FILE_FENCE_KIND_CHECK, name="ck_file_fences_holder_kind"),
)


queue_superseded_uploads = Table(
    "queue_superseded_uploads",
    metadata,
    # The cleanup survives job history retention.
    Column("job_id", Text, primary_key=True),
    Column("object_key", Text, nullable=False),
    Column("retry_at", DateTime(timezone=True), nullable=False, server_default=text("now()")),
    Index("ix_queue_superseded_uploads_due", "retry_at", "job_id"),
    # Every queue enqueue checks its key here.
    Index("ix_queue_superseded_uploads_object_key", "object_key"),
)


_JOB_STATUS_CHECK = "status IN ({})".format(",".join(f"'{status.value}'" for status in DocumentStatus))


# One row per dispatched indexing task, keyed by the dispatcher's ``task_id``.
#
# ``partition`` deliberately carries no FK to ``partitions.partition``: a job row
# is a historical record and must outlive the partition it targeted, and a
# terminal job must not block a partition delete. ``user_id`` does carry one, so
# deleting a user cannot leave a row pointing at an id that no longer resolves;
# it is nulled rather than cascaded for the same must-outlive reason.
#
# Rows are bounded by retention, not by the table: see
# ``PgJobRepository.purge_terminal_jobs``.
jobs = Table(
    "jobs",
    metadata,
    Column("id", String, primary_key=True),
    Column("partition", String, nullable=False),
    Column("file_id", String, nullable=True),
    Column("filename", String, nullable=True),
    # ``users.id`` is Integer, so the FK target fixes this type.
    Column("user_id", Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    Column("status", String, nullable=False),
    Column("error", String, nullable=True),
    Column("error_reason", String, nullable=True),
    Column(
        "degraded_stages",
        ARRAY(String),
        server_default=text("ARRAY[]::text[]"),
        nullable=False,
    ),
    Column("stage_tracking_version", Integer, nullable=True),
    # Orphan reconciliation can fail a job without proving its worker stopped.
    # This records the attempt whose settlement was confirmed before marking
    # an open stage as interrupted.
    Column("stage_interruption_confirmed_attempt", Integer, nullable=True),
    # A null lane identifies a Ray job, including rows from before the queue.
    Column("lane", Text),
    Column("payload", JSONB),
    Column("object_key", Text),
    Column("attempt", Integer, server_default=text("0"), nullable=False),
    Column("max_attempts", Integer, server_default=text("3"), nullable=False),
    Column("lease_owner", Text),
    Column("lease_expires_at", DateTime(timezone=True)),
    Column("heartbeat_at", DateTime(timezone=True)),
    Column("cancel_requested", Boolean, server_default=text("false"), nullable=False),
    # The code a requested cancel ends the job with (``cancelled``, or
    # ``deleted`` for a delete's): a delete removes the catalog row that would
    # otherwise tell the job's end it was deleted.
    Column("cancel_reason", Text),
    # No foreign key: orphan recovery must see the original ID after deletion.
    Column("partition_id", Integer),
    # A queue job's workspace attachment, recorded by its commit (#1645): each
    # requested workspace id with the workspace row it named then (``pk``, null
    # when none did) and whether this job attached the file to it (``done``).
    # A later attempt finishes what isn't done, against the same rows.
    Column("workspace_attachment", JSONB),
    Column("available_at", DateTime(timezone=True), server_default=text("now()"), nullable=False),
    Column("priority", SmallInteger, server_default=text("0"), nullable=False),
    Column("superseded_by", Text),
    # IDX_03B_SPEC 3b-2: charged runs (``failures``; ``attempt`` never goes
    # down), a dependency outage's start, a solo run, the public failure code
    # and the last claim (a partition's turn).
    Column("failures", Integer, server_default=text("0"), nullable=False),
    Column("first_failed_at", DateTime(timezone=True)),
    Column("run_alone", Boolean, server_default=text("false"), nullable=False),
    Column("error_code", Text),
    Column("claimed_at", DateTime(timezone=True)),
    # A job ended with no later run to clean up after it: its chunks are still
    # to remove, outside the settle's transaction (section 4).
    Column("vector_removal_pending", Boolean, server_default=text("false"), nullable=False),
    Column("created_at", DateTime(timezone=True), server_default=text("now()"), nullable=False),
    Column("updated_at", DateTime(timezone=True), server_default=text("now()"), nullable=False),
    # Queue wait is ``started_at - created_at`` and service time is
    # ``completed_at - started_at``; a single settle timestamp cannot separate
    # the two, and the queue-wait series is what tells a slow parser apart from
    # a starved pool.
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    # The state machine is DocumentStatus, and the constraint is generated from
    # it so the two cannot drift. It is what makes hydration total: a status the
    # enum does not know would raise in ``PgJobRepository._row_to_job``, so the
    # database has to refuse it on the way in. Note that this deliberately
    # excludes the legacy CHUNKING/INSERTING states, which #721 removed from the
    # public state machine and which no write path can produce.
    CheckConstraint(_JOB_STATUS_CHECK, name="ck_jobs_status"),
    CheckConstraint(
        f"lane IS NULL OR lane IN ({', '.join(repr(lane) for lane in QUEUE_LANES)})",
        name="ck_jobs_lane",
    ),
    CheckConstraint("attempt >= 0", name="ck_jobs_attempt"),
    CheckConstraint("max_attempts >= 1", name="ck_jobs_max_attempts"),
    # Queue views filter by status and order by recency.
    Index("ix_jobs_status_created_at", "status", "created_at"),
    # Per-user task listing, which filters on user_id and often on status too.
    Index("ix_jobs_user_status", "user_id", "status"),
    Index(
        "ix_jobs_queue_claim",
        "lane",
        text("priority DESC"),
        "available_at",
        postgresql_where=text("status = 'QUEUED' AND lane IS NOT NULL"),
    ),
    # The claim walks partitions, not users (IDX_03B_SPEC P7): the queued jobs
    # of each partition in a lane, its turn (last claim) and its running count.
    Index(
        "ix_jobs_queue_partition_claim",
        "lane",
        "partition",
        text("priority DESC"),
        "created_at",
        "id",
        postgresql_where=text("status = 'QUEUED'"),
    ),
    Index(
        "ix_jobs_queue_partition_turn",
        "lane",
        "partition",
        text("claimed_at DESC"),
        postgresql_where=text("claimed_at IS NOT NULL"),
    ),
    Index(
        "ix_jobs_queue_running_partition",
        "lane",
        "partition",
        postgresql_where=text("status = 'SERIALIZING' AND lane IS NOT NULL"),
    ),
    # Callback tokens a dead sender left on a settled queue row (section 3).
    Index(
        "ix_jobs_queue_callback_token",
        "completed_at",
        postgresql_where=text("lane IS NOT NULL AND payload ? 'callback_token_encrypted'"),
    ),
    Index("ix_jobs_queue_vector_removal", "id", postgresql_where=text("vector_removal_pending")),
    # A partition's unfinished queue jobs, for P7's per-partition limit.
    Index(
        "ix_jobs_queue_unfinished_partition",
        "partition",
        postgresql_where=text("lane IS NOT NULL AND status IN ('QUEUED', 'SERIALIZING')"),
    ),
    Index(
        "ix_jobs_queue_running_user",
        "user_id",
        postgresql_where=text("status = 'SERIALIZING' AND lane IS NOT NULL"),
    ),
    # Retention sweeps terminal rows by settle time, which is
    # ``COALESCE(completed_at, created_at)``: a row whose terminal write raced a
    # failure has no completed_at and ages out on created_at instead. The index
    # has to match that expression, because a plain b-tree on bare completed_at
    # serves neither the filter nor the ordering the sweep uses.
    Index("ix_jobs_settled_at", text("COALESCE(completed_at, created_at)")),
    # Incident lookups start from a file, not a task id.
    Index("ix_jobs_partition_file_id", "partition", "file_id"),
    # The superseded-upload sweep looks up queue jobs by their staged upload.
    # Ray rows are left out: most have no key, the rest a legacy one.
    Index(
        "ix_jobs_object_key",
        "object_key",
        postgresql_where=text("lane IS NOT NULL"),
    ),
    CheckConstraint(
        "stage_tracking_version IS NULL OR stage_tracking_version IN (0, 1)",
        name="ck_jobs_stage_tracking_version",
    ),
)


job_stage_events = Table(
    "job_stage_events",
    metadata,
    Column("event_id", UUID(as_uuid=True), primary_key=True),
    Column("task_id", String, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("sequence", BigInteger, nullable=False),
    Column("invocation_id", UUID(as_uuid=True), nullable=False),
    Column("stage_id", String(64), nullable=False),
    Column("stage_rank", Integer, nullable=True),
    Column("status", String(16), nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("duration_ms", BigInteger, nullable=True),
    Column("failure_effect", String(32), nullable=True),
    UniqueConstraint("task_id", "attempt", "sequence", name="uq_job_stage_events_task_attempt_sequence"),
    CheckConstraint("attempt > 0", name="ck_job_stage_events_attempt_positive"),
    CheckConstraint("sequence > 0", name="ck_job_stage_events_sequence_positive"),
    CheckConstraint(
        "status IN ('started', 'completed', 'failed', 'cancelled')",
        name="ck_job_stage_events_status",
    ),
    CheckConstraint("stage_rank IS NULL OR stage_rank >= 0", name="ck_job_stage_events_rank_nonnegative"),
    CheckConstraint("duration_ms IS NULL OR duration_ms >= 0", name="ck_job_stage_events_duration_nonnegative"),
    CheckConstraint(
        "status <> 'started' OR duration_ms IS NULL",
        name="ck_job_stage_events_started_duration_null",
    ),
    CheckConstraint(
        "failure_effect IS NULL OR failure_effect IN ('continued_degraded', 'task_failed')",
        name="ck_job_stage_events_failure_effect",
    ),
    CheckConstraint("failure_effect IS NULL OR status = 'failed'", name="ck_job_stage_events_failure_status"),
    Index(
        "uq_job_stage_events_one_start",
        "task_id",
        "attempt",
        "invocation_id",
        unique=True,
        postgresql_where=text("status = 'started'"),
    ),
    Index(
        "uq_job_stage_events_one_terminal",
        "task_id",
        "attempt",
        "invocation_id",
        unique=True,
        postgresql_where=text("status IN ('completed', 'failed', 'cancelled')"),
    ),
)


job_stage_state = Table(
    "job_stage_state",
    metadata,
    Column("task_id", String, ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
    Column("attempt", Integer, nullable=False, server_default="1"),
    Column("latest_sequence", BigInteger, nullable=False, server_default="0"),
    Column("snapshot_revision", BigInteger, nullable=False, server_default="0"),
    Column("tracking_version", Integer, nullable=True),
    Column("phase", String(24), nullable=False, server_default="preparing"),
    Column("current_stage_id", String(64), nullable=True),
    Column("current_stage_rank", Integer, nullable=True),
    Column("current_substage_id", String(64), nullable=True),
    Column("current_substage_label", String(160), nullable=True),
    Column("current_substage_progress", BigInteger, nullable=True),
    Column("current_substage_total", BigInteger, nullable=True),
    Column("position_score", Integer, nullable=False, server_default="0"),
    Column("stage_started_at", DateTime(timezone=True), nullable=True),
    Column("current_invocation_id", UUID(as_uuid=True), nullable=True),
    Column("interrupted_invocation_id", UUID(as_uuid=True), nullable=True),
    Column("persisted_through_sequence", BigInteger, nullable=False, server_default="0"),
    Column("expected_final_sequence", BigInteger, nullable=True),
    Column("known_loss", Boolean, nullable=False, server_default="false"),
    Column("known_conflict", Boolean, nullable=False, server_default="false"),
    Column("has_open_invocation", Boolean, nullable=False, server_default="false"),
    Column("history_truncated", Boolean, nullable=False, server_default="false"),
    Column("has_summary", Boolean, nullable=False, server_default="true"),
    Column("updated_at", DateTime(timezone=True), server_default=text("now()"), nullable=False),
    CheckConstraint("attempt > 0", name="ck_job_stage_state_attempt_positive"),
    CheckConstraint("latest_sequence >= 0", name="ck_job_stage_state_sequence_nonnegative"),
    CheckConstraint("snapshot_revision >= 0", name="ck_job_stage_state_revision_nonnegative"),
    CheckConstraint(
        "tracking_version IS NULL OR tracking_version = 1",
        name="ck_job_stage_state_tracking_version",
    ),
    CheckConstraint(
        "phase IN ('queued', 'preparing', 'stage', 'between_stages', 'finalizing')",
        name="ck_job_stage_state_phase",
    ),
    CheckConstraint(
        "persisted_through_sequence >= 0",
        name="ck_job_stage_state_persisted_sequence_nonnegative",
    ),
    CheckConstraint(
        "expected_final_sequence IS NULL OR expected_final_sequence >= 0",
        name="ck_job_stage_state_expected_final_nonnegative",
    ),
)


topic_tags = Table(
    "topic_tags",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("document_id", String, nullable=False),
    Column("partition", String, nullable=False, index=True),
    Column("tag", String, nullable=False),
    Column("normalized_tag", String, nullable=False),
    Column(
        "created_at",
        DateTime(timezone=True),
        server_default=text("now()"),
        nullable=False,
    ),
    ForeignKeyConstraint(
        ["document_id", "partition"],
        ["files.file_id", "files.partition_name"],
        ondelete="CASCADE",
        name="fk_topic_tags_file",
    ),
    UniqueConstraint("document_id", "partition", "normalized_tag", name="uix_topic_tags_document_partition_tag"),
    Index("ix_topic_tags_document_id", "document_id"),
    Index("ix_topic_tags_partition_tag", "partition", "normalized_tag"),
)


users = Table(
    "users",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("external_user_id", String, unique=True, nullable=True, index=True),
    Column("display_name", String, nullable=True),
    Column("email", String, unique=True, nullable=True, index=True),
    Column("token", String, unique=True, nullable=True, index=True),
    Column("is_admin", Boolean, default=False, nullable=False),
    Column("created_at", DateTime, default=datetime.now, nullable=False),
    Column("file_quota", Integer, nullable=True, default=None),
    Column("unfinished_jobs_limit", Integer, nullable=True),
    Column("file_count", Integer, nullable=False, default=0),
    # Provisioned from ``auth.seed_users``: only these rows are updated or
    # revoked by startup seeding (see ``PgUserRepository.ensure_seed_users``).
    Column("managed_by_config", Boolean, server_default="false", nullable=False),
)

Index(
    "ix_users_lower_display_name_pattern",
    func.lower(users.c.display_name).label("display_name_lower"),
    postgresql_ops={"display_name_lower": "text_pattern_ops"},
)


# The hash of each admin token (``users.id = 1``) that a new ``AUTH_TOKEN``
# replaced at a startup: the stored one, and the previous ``AUTH_TOKEN`` if a
# regenerated token had taken its place (``last_auth_token``). A process that
# starts later with one of these values still holds a rotated-away secret (an
# old pod in a rolling update), so it leaves the stored token alone instead of
# putting the old one back. See ``PgUserRepository.ensure_admin_user``.
retired_admin_tokens = Table(
    "retired_admin_tokens",
    metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("retired_at", DateTime(timezone=True), server_default=text("now()"), nullable=False),
)


# One row: the hash of the last ``AUTH_TOKEN`` a startup wrote as the admin
# token. ``regenerate_token`` replaces ``users.token`` and leaves this alone, so
# the next rotation still knows which ``AUTH_TOKEN`` old processes hold.
last_auth_token = Table(
    "last_auth_token",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("token_hash", String(64), nullable=False),
    CheckConstraint("id = 1", name="ck_last_auth_token_one_row"),
)


# One row per file slot a quota-capped upload holds before its file exists
# (#664). Admission bumps ``users.file_count`` and inserts the row in one
# transaction; the catalog insert deletes it instead of bumping the count, and
# every path that gives the slot back deletes it and decrements the count in one
# statement. So ``file_count`` is always the uploader's files plus their rows
# here, and a release that finds no row is a no-op rather than a double count.
#
# ``id`` is the indexing task id for an upload, and a fresh id for a copy.
# Deleting the user deletes their reservations, as it does their counter.
file_quota_reservations = Table(
    "file_quota_reservations",
    metadata,
    Column("id", String, primary_key=True),
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    # ``clock_timestamp()``, not ``now()``: the reservation is inserted after the
    # quota UPDATE, which can wait on the user's row lock, and ``now()`` is the
    # transaction start, so a long wait would stamp a row already past the
    # sweep's grace window.
    Column("created_at", DateTime(timezone=True), server_default=text("clock_timestamp()"), nullable=False),
    Index("ix_file_quota_reservations_user_id", "user_id"),
)


oidc_sessions = Table(
    "oidc_sessions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "session_token_hash",
        String(64),
        unique=True,
        nullable=False,
        index=True,
    ),
    Column(
        "user_id",
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("sid", String, nullable=True, index=True),
    Column("sub", String, nullable=False),
    Column("id_token_encrypted", LargeBinary, nullable=True),
    Column("access_token_encrypted", LargeBinary, nullable=True),
    Column("refresh_token_encrypted", LargeBinary, nullable=True),
    Column("access_token_expires_at", DateTime, nullable=False),
    Column("session_expires_at", DateTime, nullable=False),
    Column("created_at", DateTime, default=datetime.now, nullable=False),
    Column("last_refresh_at", DateTime, nullable=True),
    Column("revoked_at", DateTime, nullable=True),
    Index("ix_oidc_sessions_user_sub", "user_id", "sub"),
)


partition_memberships = Table(
    "partition_memberships",
    metadata,
    Column("id", Integer, primary_key=True),
    Column(
        "partition_name",
        String,
        ForeignKey("partitions.partition", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "user_id",
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("role", String, nullable=False),
    Column("added_at", DateTime, default=datetime.now, nullable=False),
    UniqueConstraint("partition_name", "user_id", name="uix_partition_user"),
    CheckConstraint(
        "role IN ('owner','editor','viewer')",
        name="ck_membership_role",
    ),
    Index("ix_user_partition", "user_id", "partition_name"),
)


# ``workspace_id`` is the client-facing identifier and is unique *per partition*
# only: two partitions may each own a workspace called ``default``. Every lookup
# therefore takes the partition as well; the join table below references the
# integer ``id`` so that non-uniqueness never leaks into ``workspace_files``.
workspaces = Table(
    "workspaces",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("workspace_id", String, nullable=False, index=True),
    Column(
        "partition_name",
        String,
        ForeignKey("partitions.partition", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "created_by",
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    ),
    Column("display_name", String, nullable=True),
    Column("created_at", DateTime, default=datetime.now),
    UniqueConstraint("partition_name", "workspace_id", name="uix_workspace_partition_id"),
)


workspace_files = Table(
    "workspace_files",
    metadata,
    Column("id", Integer, primary_key=True),
    # Both columns hold the *integer* PK of the referenced row, not the
    # client-facing string ids (``workspaces.workspace_id`` / ``files.file_id``),
    # neither of which is unique across partitions.
    Column(
        "workspace_id",
        Integer,
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "file_id",
        Integer,
        ForeignKey("files.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    UniqueConstraint("workspace_id", "file_id", name="uix_workspace_file"),
)


__all__ = [
    "metadata",
    "model_endpoints",
    "pipeline_presets",
    "prompts",
    "topic_tags",
    "partitions",
    "partition_embedder_swaps",
    "files",
    "users",
    "oidc_sessions",
    "partition_memberships",
    "workspaces",
    "workspace_files",
]
