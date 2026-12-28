"""Catalog domain models — document records, indexation jobs, status tracking."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field


class DocumentStatus(str, Enum):
    QUEUED = "QUEUED"
    SERIALIZING = "SERIALIZING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class QueueTaskDetails(dict[str, Any]):
    """Carry the authorized row's state without adding a key to public details."""

    def __init__(self, details: dict[str, Any], state: str) -> None:
        super().__init__(details)
        self.state = state


# States a task/document cannot leave once reached. Single source of truth for
# the cancellation guard shared by the indexing route, dispatcher, and
# TaskStateManager — keep those in sync via this constant rather than
# re-declaring the set.
TERMINAL_TASK_STATES = frozenset({DocumentStatus.COMPLETED, DocumentStatus.FAILED, DocumentStatus.CANCELLED})
_ACTIVE_TASK_STATE_ORDER = {"QUEUED": 0, "CHUNKING": 1, "INSERTING": 1, "SERIALIZING": 1}


def reconcile_task_state(actor_state: str | None, durable_state: str | None) -> str | None:
    """Choose the newest observable state without hiding a live terminal result.

    Durable rows survive actor eviction and restart, but their best-effort writes
    can trail the actor. A terminal actor state therefore beats a stale active
    row; when both sources are active, the later lifecycle state wins.
    """
    if actor_state is None:
        return durable_state
    if durable_state is None:
        return actor_state
    if actor_state in TERMINAL_TASK_STATES and durable_state not in TERMINAL_TASK_STATES:
        return actor_state
    if durable_state in TERMINAL_TASK_STATES:
        return durable_state

    if _ACTIVE_TASK_STATE_ORDER.get(actor_state, 0) >= _ACTIVE_TASK_STATE_ORDER.get(durable_state, 0):
        return actor_state
    return durable_state


# Detached pre-#721 actors may still emit these internal states during a
# rolling deployment. Keep the compatibility set shared without importing Ray.
LEGACY_ACTIVE_INDEXING_STATES = frozenset({"CHUNKING", "INSERTING"})

# Enrichment can fail without making the base-content index unusable. Keep the
# names bounded and stable because they are persisted and exposed through APIs.
DEGRADABLE_ENRICHMENT_STAGES = frozenset({"caption", "contextualize", "topic_tag"})


def normalize_degraded_stages(value: Any) -> list[str]:
    """Return a stable, bounded stage-name list from pipeline or API data."""
    if isinstance(value, dict):
        candidates = value.keys()
    elif isinstance(value, list | tuple | set | frozenset):
        candidates = value
    else:
        return []
    return sorted({stage for stage in candidates if isinstance(stage, str) and stage in DEGRADABLE_ENRICHMENT_STAGES})


# Kept inside TaskInfo.details.metadata (a free-form dict) rather than as
# first-class TaskInfo fields, so lifecycle timing stays readable even against a
# TaskStateManager still running the old schema. This only matters in cluster
# mode (external RayCluster), where a detached actor can outlive an API redeploy;
# embedded Ray always recreates it on restart. A deploy is expected to cycle all
# actors, which makes this moot — it is only a defensive fallback if it doesn't.
TASK_CREATED_AT_METADATA_KEY = "_openrag_job_created_at"
TASK_FINISHED_AT_METADATA_KEY = "_openrag_job_finished_at"
INDEXING_TASK_ID_METADATA_KEY = "_openrag_indexing_task_id"
CONTENT_CLAIM_TOKEN_METADATA_KEY = "_openrag_content_claim_token"
INDEXING_CONTENT_CLAIM_TOKEN_PREFIX = "task:"
# A queue job's content claim names the job (IDX_03B_SPEC section 5): it lives
# as long as the job is not terminal, and the settle releases it.
QUEUE_CONTENT_CLAIM_TOKEN_PREFIX = "job:"
COPY_CONTENT_CLAIM_TOKEN_PREFIX = "copy:"
# The lease of a file fence (#1430). Short, because nothing else reliably frees
# the fence of a holder that crashed. A lapsed lease never fails its holder by
# itself: the catalog commit checks the holder, not the expiry.
FILE_FENCE_TTL_SECONDS = 120.0
# Four renewals per lease. An indexing worker survives three missed rounds in a
# row (its catalog commit is checked); a delete, a metadata update or a copy
# stops at the third, one round before the lease ends (FileFences.run_holding).
FILE_FENCE_RENEW_INTERVAL_SECONDS = FILE_FENCE_TTL_SECONDS / 4


class FileFenceKind(str, Enum):
    """What holds a file's fence (#1430).

    ``INDEX`` covers indexing a new file and replacing it, the holder being the
    indexing task, and a copy into the file, held under the copy's claim token.
    ``DELETE`` is held by one delete request (a file delete or a workspace
    delete) for as long as it runs, ``METADATA`` by one metadata update. A
    copy holds nothing on its source.
    """

    INDEX = "index"
    DELETE = "delete"
    METADATA = "metadata"


class FileFence(BaseModel):
    """The one operation allowed to change ``(partition, file_id)`` right now."""

    partition: str
    file_id: str
    kind: FileFenceKind
    holder_id: str
    acquired_at: datetime
    expires_at: datetime


class DocumentRecord(BaseModel):
    """A document entry in the catalog (PostgreSQL)."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    file_id: str = ""
    filename: str = ""
    partition: str = "default"
    metadata: dict[str, Any] = Field(default_factory=dict)
    indexation_config: dict[str, Any] | None = None
    status: DocumentStatus = DocumentStatus.QUEUED
    error_message: str | None = None
    created_by: int | None = None
    relationship_id: str | None = None
    parent_id: str | None = None
    content_sha256: str | None = None
    chunk_count: int | None = Field(default=None, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


QueueLane = Literal["cpu", "gpu-marker", "gpu-docling", "remote"]
QUEUE_LANES: tuple[str, ...] = get_args(QueueLane)


class IndexationJob(BaseModel):
    """The durable record of one indexing task.

    The Postgres row is what remains of a task after the ``TaskStateManager``
    actor evicts it, so job state survives a restart and stays visible to
    operators. ``status`` reuses :class:`DocumentStatus`, the state machine the
    indexing path already writes.

    ``started_at`` is stamped when the task leaves the queue and ``completed_at``
    when it settles, so queue wait and service time are separable rather than
    collapsed into one settle timestamp.
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    status: DocumentStatus = DocumentStatus.QUEUED
    partition: str = "default"
    file_id: str | None = None
    filename: str | None = None
    user_id: int | None = None
    error: str | None = None
    error_reason: str | None = None
    degraded_stages: list[str] = Field(default_factory=list)
    stage_tracking_version: int | None = Field(default=None, ge=0, le=1)
    # Ray jobs have no lane and continue to use the same status model.
    lane: str | None = None
    object_key: str | None = None
    payload: dict[str, Any] | None = Field(default=None, exclude=True)
    attempt: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=3, ge=1)
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    heartbeat_at: datetime | None = None
    cancel_requested: bool = False
    available_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    priority: int = Field(default=0, ge=-32768, le=32767)
    superseded_by: str | None = None
    failures: int = Field(default=0, ge=0)
    first_failed_at: datetime | None = None
    run_alone: bool = False
    error_code: str | None = None
    claimed_at: datetime | None = None
    vector_removal_pending: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
