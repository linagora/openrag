"""Declarative specifications for every OpenRag metric — one source of truth.

**Why specs rather than metric objects.** S3-2's metrics are produced on two
sides of a process boundary. The HTTP and chat-path metrics live in the API
process and use ``prometheus_client``; the per-document ``ingest_*`` metrics
are produced inside a Ray actor (``services/workers/indexer_actor.py``, driven
by ``indexer_pool.py``) and must use ``ray.util.metrics``, because a
``prometheus_client`` counter incremented in a Ray worker is invisible to
``/metrics`` in the API process — there is no shared registry, and under
``ENABLE_RAY_SERVE=true`` (``values-linagora.yaml``) even the API runs as Serve
replicas that HTTP cannot address individually. The exception is
``openrag_ingest_tasks``: a gauge the API process samples from the task state
at scrape time, so it is served on the API's ``/metrics`` like the HTTP metrics.

``openrag_circuit_breaker_state`` (``services/inference/_circuit_breaker.py``)
was the existing instance of that bug: a ``prometheus_client`` Gauge set from
inside workers, so the ``embedder`` and ``vlm`` breakers never reached a scrape.
It now records through the same dual backend. Declaring both backends from one
spec set is what stops the next metric repeating it.

**Why the labels are the important part.** A metric declared with an unbounded
label is not a monitoring bug, it is an availability bug — for the *platform's*
Prometheus, not just ours. ``partition`` is created on write by callers, so it
is bounded by user behaviour rather than by anything we control:
``openrag_ingest_stage_duration_seconds{partition,stage}`` is ~10 500 series at
150 partitions and ~700 000 at 10 000. :data:`FORBIDDEN_LABELS` makes that a
build-time failure (see ``tests/unit/core/observability/test_metric_cardinality.py``)
rather than something discovered when a shared Prometheus runs out of memory.

Questions that genuinely need a tenant breakdown are answered elsewhere by
design: "which partition is failing?" from structured logs (S3-11 binds
``partition`` as a field), "how much has this tenant consumed?" from Postgres
(D2 usage accounting).

**Cardinality of the worker-side set.** Ray injects its own labels —
``WorkerId``, ``SessionName``, ``NodeAddress``, ``Component``, ``Version`` — and
``WorkerId`` changes with every actor process, so each restart mints a fresh
series set. That churn is bounded, not unbounded: Ray's metrics agent drops a
dead worker's series after ``RAY_WORKER_TIMEOUT_S`` (default 120 s, see
``ray/_private/metrics_agent.py``), measured at ~130 s end to end. The worst
case is therefore *restart rate × timeout window*, which at 10 indexer actors is
~2 400 series steady-state and a few hundred more per crash-looping actor.

Two consequences for anyone querying these (S3-4 alert rules, S3-5 dashboards):

* Aggregate with ``sum without(WorkerId, SessionName, NodeAddress, Component,
  Version) (...)``. Recording rules are the right place to write that once.
* Always ``sum(rate(x[5m]))``, never ``rate(sum(x))`` — per-worker counters
  reset when an actor dies, and ``rate()`` only detects a reset within a series.
* Never drop ``WorkerId`` via ``metric_relabel_configs``. It is what keeps
  concurrent workers' series distinct; collapsing them makes one scrape contain
  duplicate samples, which Prometheus rejects wholesale. The saving is not worth
  losing the entire scrape.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# ---------------------------------------------------------------------------
# The cardinality rule
# ---------------------------------------------------------------------------

#: Labels no metric may declare, on either backend. Each is bounded by user or
#: request behaviour rather than by configuration, so the series count follows
#: traffic instead of deployment size. ``D2`` already made this call for
#: ``user_id``; the rest follow the same reasoning.
FORBIDDEN_LABELS: frozenset[str] = frozenset(
    {
        "partition",  # created on write by callers — the headline case
        "user_id",
        "file_id",
        "task_id",
        "request_id",
        "filename",
    }
)


class ForbiddenLabelError(ValueError):
    """A metric declared a label from :data:`FORBIDDEN_LABELS`.

    Raised at instantiation as well as asserted in the unit test: the test is
    the build-time gate, this is the backstop for a metric created dynamically
    or outside the spec set.
    """


MetricKind = Literal["counter", "gauge", "histogram"]


@dataclass(frozen=True, slots=True)
class MetricSpec:
    """Backend-agnostic description of one metric.

    Instantiated against ``prometheus_client`` in the API process and against
    ``ray.util.metrics`` in workers. Holding the definition as data is what lets
    one test assert the cardinality rule across both.
    """

    name: str
    description: str
    kind: MetricKind
    labels: tuple[str, ...] = ()
    #: Upper bounds, excluding the implicit ``+Inf``. Histograms only.
    buckets: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        offenders = sorted(set(self.labels) & FORBIDDEN_LABELS)
        if offenders:
            raise ForbiddenLabelError(
                f"metric {self.name!r} declares forbidden label(s) {offenders}; "
                f"these are unbounded by design — see FORBIDDEN_LABELS in "
                f"core/observability/metric_specs.py for where such questions are answered instead"
            )
        if self.kind == "histogram" and not self.buckets:
            raise ValueError(f"histogram {self.name!r} must declare explicit buckets")
        if self.kind != "histogram" and self.buckets:
            raise ValueError(f"{self.kind} {self.name!r} must not declare buckets")
        if self.buckets and list(self.buckets) != sorted(self.buckets):
            raise ValueError(f"histogram {self.name!r} buckets must be ascending")


# ---------------------------------------------------------------------------
# Bucket sets — chosen per metric, because one set cannot serve all of them
# ---------------------------------------------------------------------------

#: Stage durations span four orders of magnitude: ``chunk`` completes in
#: milliseconds while a Marker ``parse`` of a large PDF runs for minutes. A
#: single geometric set covering both keeps the p95 of each readable; the
#: 300/600 s tail exists because a wedged parse is the failure S1's incident
#: review is about, and it must land in a bucket rather than in ``+Inf``.
INGEST_STAGE_BUCKETS: tuple[float, ...] = (0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0)

#: Queue wait is a backlog signal, not a latency one: seconds when idle, but
#: tens of minutes during a backfill. Buckets are coarse and reach two hours so
#: "the backlog is growing" stays visible instead of saturating ``+Inf``.
INGEST_QUEUE_WAIT_BUCKETS: tuple[float, ...] = (1.0, 5.0, 15.0, 60.0, 300.0, 900.0, 1800.0, 3600.0, 7200.0)
INGEST_STAGE_EVENT_WRITE_BUCKETS: tuple[float, ...] = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.2, 0.5, 1.0)
INGEST_STAGE_EVENT_DROP_REASONS: tuple[str, ...] = (
    "queue_full",
    "summary_overflow",
    "write_failed",
    "missing_parent",
    "shutdown",
    "live_snapshot_overflow",
    "live_snapshot_failed",
)
INGEST_STAGE_EVENT_WRITE_RESULTS: tuple[str, ...] = ("success", "retry", "failure")

#: Inference calls: an embed is tens of milliseconds, a long-context chat
#: completion is tens of seconds. The 120 s tail sits above the client timeouts
#: so a call that times out is distinguishable from one that merely ran long.
INFERENCE_DURATION_BUCKETS: tuple[float, ...] = (
    0.01,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
)


# ---------------------------------------------------------------------------
# Bounded label value sets
# ---------------------------------------------------------------------------
# Declared here so dashboards, alert rules and tests share one enumeration
# rather than three copies of the same string literals. Each mirrors a value set
# that already exists in the code — the reference is given so a drift shows up
# as a failing test rather than as an empty dashboard panel.

#: ``services/workers/stages/`` module names, in pipeline order.
STAGE_VALUES: tuple[str, ...] = ("parse", "caption", "chunk", "contextualize", "topic_tag", "embed", "store")

#: Terminal values of ``core/models/catalog.DocumentStatus``. ``QUEUED`` and
#: ``SERIALIZING`` are deliberately absent: they are in-flight states, counted
#: by the ``openrag_ingest_tasks`` gauge rather than by a terminal counter.
INGEST_STATUS_VALUES: tuple[str, ...] = ("completed", "failed", "cancelled")

#: ``services/workers/task_state.ACTIVE_INDEXING_STATES``.
INGEST_TASK_STATE_VALUES: tuple[str, ...] = ("QUEUED", "SERIALIZING")

#: Parser backend names from ``parsers/parser_dispatcher._PDF_BACKENDS`` and
#: ``_AUDIO_BACKENDS``. Configuration-bounded, not traffic-bounded. Every other
#: format is stamped under its ``DocumentType`` value (``text``, ``docx``, ...),
#: which is bounded by the enum.
PARSER_POOL_VALUES: tuple[str, ...] = (
    "marker",
    "docling",
    "pymupdf",
    "pdf_client",
    "local_whisper",
    "audio_client",
)

#: What kind of call was made, not which model served it. ``provider`` carries
#: the registry *name*, which is admin-created and therefore bounded — the same
#: reasoning S3-1 applies to its per-endpoint readiness metric.
INFERENCE_OPERATION_VALUES: tuple[str, ...] = ("embed", "chat", "completion", "rerank", "vlm")

#: Bounded outcome enum. Never an exception message: that is the one place this
#: design could blow up cardinality from the value side rather than the key side.
#: ``cancelled`` is the caller giving up — a client closing a stream, a caller's
#: own deadline (``asyncio.wait_for``), sibling batches cancelled after one
#: failed. The provider did nothing wrong, so it must stay out of the error
#: ratio the provider alerts threshold on.
INFERENCE_OUTCOME_VALUES: tuple[str, ...] = ("success", "error", "timeout", "circuit_open", "cancelled", "rejected")

#: Token direction.
TOKEN_KIND_VALUES: tuple[str, ...] = ("prompt", "completion")

#: The operation that met a busy file (#1430): an upload or replace, a delete,
#: a metadata update, or a copy (into the file, or of it).
FILE_OPERATION_VALUES: tuple[str, ...] = ("index", "delete", "metadata", "copy")

#: What held the file: ``FileFenceKind``'s values, one per operation that takes a fence,
#: and ``copy`` for a copy into the file, which holds it as an ``index`` fence.
FILE_FENCE_HOLDER_KIND_VALUES: tuple[str, ...] = ("index", "delete", "metadata", "copy")

#: The store that holds uploaded files: ``fs`` (``data_dir``) or ``s3``.
OBJECT_STORE_VALUES: tuple[str, ...] = ("fs", "s3")

#: The ``ObjectStore`` port's methods that reach the store.
OBJECT_STORE_METHOD_VALUES: tuple[str, ...] = (
    "put_stream",
    "open_stream",
    "local_copy",
    "stat",
    "exists",
    "delete",
    "delete_many",
    "copy",
    "presign_get",
    "list_objects",
)

#: ``aborted``: the caller's stream raised (a client that went away, the size
#: cap), not the store. ``invalid``: a key, range or argument the port refuses.
#: ``unavailable``: an outage the call may get through once it is over.
OBJECT_STORE_OUTCOME_VALUES: tuple[str, ...] = (
    "success",
    "not_found",
    "invalid",
    "aborted",
    "unavailable",
    "error",
    "cancelled",
)

#: ``in``: written to the store; ``out``: read from it.
OBJECT_STORE_DIRECTION_VALUES: tuple[str, ...] = ("in", "out")

OBJECT_STORE_DURATION_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
)


# ---------------------------------------------------------------------------
# Tier 1 — produced in Ray workers (exported via ray.util.metrics)
# ---------------------------------------------------------------------------

INGEST_DOCUMENTS_TOTAL = MetricSpec(
    name="openrag_ingest_documents_total",
    description="Documents that reached a terminal indexing state, by outcome",
    kind="counter",
    labels=("status",),
)

INGEST_STAGE_DURATION_SECONDS = MetricSpec(
    name="openrag_ingest_stage_duration_seconds",
    description="Wall-clock duration of each indexing pipeline stage",
    kind="histogram",
    labels=("stage",),
    buckets=INGEST_STAGE_BUCKETS,
)

INGEST_QUEUE_WAIT_SECONDS = MetricSpec(
    name="openrag_ingest_queue_wait_seconds",
    description="Time from task admission to the start of processing",
    kind="histogram",
    labels=(),
    buckets=INGEST_QUEUE_WAIT_BUCKETS,
)

#: A *timestamp* gauge, not a "seconds since" one. A seconds-since gauge has to
#: be rewritten continuously to stay truthful and reads as 0 whenever nothing
#: updates it — which is precisely the wedged-pool condition it exists to
#: detect. Exporting the completion time instead lets the alert compute the age
#: at evaluation, gated on queued work (``metrics_reference.md`` has the query).
INGEST_LAST_PARSE_TIMESTAMP = MetricSpec(
    name="openrag_ingest_last_parse_completion_timestamp_seconds",
    description="Unix timestamp of the most recent completed parse, or of the pool's first use in the process, per parser pool",
    kind="gauge",
    labels=("pool",),
)

#: Clock skew guard. ``queue_wait`` is the difference between a timestamp set in
#: the API process (``dispatcher.py``) and one read in a worker process, which
#: on Kubernetes is a different node. A negative result is clamped to zero and
#: counted here, so a skewed fleet shows up as a named condition instead of
#: quietly flattening the queue-wait histogram's low bucket.
INGEST_CLOCK_SKEW_TOTAL = MetricSpec(
    name="openrag_ingest_clock_skew_events_total",
    description="Queue-wait measurements that came out negative, indicating clock skew between API and worker nodes",
    kind="counter",
    labels=(),
)

INGEST_STAGE_EVENT_QUEUE_SIZE = MetricSpec(
    name="openrag_ingest_stage_event_queue_size",
    description="Current number of unsent indexing stage transition events per worker actor",
    kind="gauge",
    labels=(),
)

INGEST_STAGE_EVENT_DROPPED_TOTAL = MetricSpec(
    name="openrag_ingest_stage_event_dropped_total",
    description="Indexing stage history observations dropped by bounded writer reason",
    kind="counter",
    labels=("reason",),
)

INGEST_STAGE_EVENT_WRITE_TOTAL = MetricSpec(
    name="openrag_ingest_stage_event_write_total",
    description="Stage history persistence attempts by outcome",
    kind="counter",
    labels=("result",),
)

INGEST_STAGE_EVENT_WRITE_SECONDS = MetricSpec(
    name="openrag_ingest_stage_event_write_seconds",
    description="Time spent in one bounded stage history persistence attempt",
    kind="histogram",
    labels=(),
    buckets=INGEST_STAGE_EVENT_WRITE_BUCKETS,
)

INGEST_STAGE_HISTORY_PENDING = MetricSpec(
    name="openrag_ingest_stage_history_pending",
    description="Task histories with a live summary awaiting delivery or acknowledgement per worker actor",
    kind="gauge",
    labels=(),
)

INGEST_STAGE_HISTORY_INCOMPLETE = MetricSpec(
    name="openrag_ingest_stage_history_incomplete",
    description="Surviving task histories known to have lost or conflicting stage observations per worker actor",
    kind="gauge",
    labels=(),
)


# ---------------------------------------------------------------------------
# Tier 1 — produced in the API process (exported via prometheus_client)
# ---------------------------------------------------------------------------

#: Sampled at scrape time from ``job_service.get_active_task_counts()`` rather
#: than incremented on transitions: a counter maintained by hand would drift on
#: every restart, cancellation or fenced task. The count is durable-first — the
#: ``jobs`` table is authoritative, reconciled with the live TaskStateManager —
#: so tasks a restarted actor has forgotten still count; the actor alone is
#: used only while Postgres cannot answer.
INGEST_TASKS = MetricSpec(
    name="openrag_ingest_tasks",
    description="Tasks currently in flight, by state",
    kind="gauge",
    labels=("state",),
)


#: The queue's lanes, one series each. Bounded by the code (``QUEUE_LANES``),
#: never by configuration or traffic.
JOBS_QUEUED = MetricSpec(
    name="openrag_jobs_queued",
    description="Indexing jobs waiting in the queue, by lane",
    kind="gauge",
    labels=("lane",),
)

#: What KEDA scales a lane's workers on, and what the backlog alert reads. Age
#: reacts to a lane that has stopped draining, depth to a burst. Zero when no job
#: of the lane is waiting for a worker (a job in its retry delay, a cancelled one,
#: one of a deleted partition and a replace behind another job's fence are not).
#: Counted from ``available_at``: a replace released from a fence counts that wait.
JOBS_OLDEST_QUEUED_SECONDS = MetricSpec(
    name="openrag_jobs_oldest_queued_seconds",
    description="Seconds since available_at of the oldest job of a lane a worker could claim now",
    kind="gauge",
    labels=("lane",),
)

#: Sampled with the two above, from the same table. An expired lease is taken
#: back by the next sweeper round, within seconds, so this stays near zero; it
#: grows when no process sweeps.
JOBS_EXPIRED_LEASES = MetricSpec(
    name="openrag_jobs_expired_leases",
    description="Running jobs whose lease expired and that no sweeper round has taken back yet, by lane",
    kind="gauge",
    labels=("lane",),
)

#: A worker renews its leases every 30 s and one lasts 90 s: a lag above 30 s is
#: a missed heartbeat, and one near 90 s a worker about to lose its jobs. Zero when the lane runs nothing.
JOB_HEARTBEAT_LAG_SECONDS = MetricSpec(
    name="openrag_job_heartbeat_lag_seconds",
    description="Longest time since the last heartbeat of a running job, by lane",
    kind="gauge",
    labels=("lane",),
)

#: A job waiting for a service that is down is retried for a day before it
#: fails, so the outage has to be told by these, not by failures.
JOBS_WAITING_DEPENDENCY = MetricSpec(
    name="openrag_jobs_waiting_dependency",
    description="Queued jobs whose last run found a service they need unavailable, by lane",
    kind="gauge",
    labels=("lane",),
)
JOBS_OLDEST_WAITING_DEPENDENCY_SECONDS = MetricSpec(
    name="openrag_jobs_oldest_waiting_dependency_seconds",
    description="Longest time between the first and the last try of a queued job that found a service unavailable, by lane",
    kind="gauge",
    labels=("lane",),
)

#: A committed job is retried with no limit and never failed, so a step after
#: the commit that never succeeds shows up here and nowhere else.
JOBS_COMMITTED_UNFINISHED = MetricSpec(
    name="openrag_jobs_committed_unfinished",
    description="Jobs whose file is in the catalog but that have not completed yet, by lane",
    kind="gauge",
    labels=("lane",),
)
JOBS_OLDEST_COMMITTED_UNFINISHED_SECONDS = MetricSpec(
    name="openrag_jobs_oldest_committed_unfinished_seconds",
    description="Longest time since a job that committed its file but has not completed began writing it, by lane",
    kind="gauge",
    labels=("lane",),
)

# Counted by the process whose transaction made the change, once it commits: a
# claim by the queue worker, a replace's supersession by the API, an expired
# lease by whichever process won the sweeper's round, API or worker. The queue
# has no Ray process, so these have one backend.

JOBS_CLAIMED_TOTAL = MetricSpec(
    name="openrag_jobs_claimed_total",
    description="Jobs taken from the queue by a worker, every attempt counted, by lane",
    kind="counter",
    labels=("lane",),
)

#: A worker that died, or lost its connection for a full lease. Zero in a
#: healthy deployment: a worker that shuts down gives its jobs back itself.
JOBS_RECLAIMED_TOTAL = MetricSpec(
    name="openrag_jobs_reclaimed_total",
    description="Jobs put back in the queue by the sweeper because their lease expired, by lane",
    kind="counter",
    labels=("lane",),
)

JOBS_POISON_TOTAL = MetricSpec(
    name="openrag_jobs_poison_total",
    description="Jobs failed for good after using up their attempts, by lane",
    kind="counter",
    labels=("lane",),
)

JOBS_SUPERSEDED_TOTAL = MetricSpec(
    name="openrag_jobs_superseded_total",
    description="Queued jobs cancelled because a newer replace of the same file was queued",
    kind="counter",
    labels=(),
)

JOB_LEASE_LOST_TOTAL = MetricSpec(
    name="openrag_job_lease_lost_total",
    description="Runs a worker stopped because the job's lease was lost, or no longer renewed, by lane",
    kind="counter",
    labels=("lane",),
)


# ---------------------------------------------------------------------------
# Tier 1 — produced on BOTH sides
# ---------------------------------------------------------------------------
# Every operation can happen on either side: the API process embeds queries and
# calls the LLM and reranker, and the indexing workers embed, caption,
# contextualize and topic-tag. The same spec is instantiated against each
# backend; once the Ray target's ``ray_`` prefix is renamed away at scrape time,
# one query covers both targets.

INFERENCE_REQUESTS_TOTAL = MetricSpec(
    name="openrag_inference_requests_total",
    description="Calls to an external inference endpoint, by outcome",
    kind="counter",
    labels=("provider", "operation", "outcome"),
)

INFERENCE_DURATION_SECONDS = MetricSpec(
    name="openrag_inference_duration_seconds",
    description="Latency of calls to external inference endpoints",
    kind="histogram",
    labels=("provider", "operation"),
    buckets=INFERENCE_DURATION_BUCKETS,
)

#: Breaker state per configured breaker. ``name`` is one of the four breaker
#: names declared in ``services/inference`` (``llm``, ``embedder``, ``vlm``,
#: ``reranker``) — code-defined, so bounded by the source rather than by
#: configuration or traffic.
CIRCUIT_BREAKER_STATE = MetricSpec(
    name="openrag_circuit_breaker_state",
    description="Circuit breaker state (0=closed, 1=open, 2=half-open, -1=unknown)",
    kind="gauge",
    labels=("name",),
)

#: Aggregate token burn. Deliberately not per-tenant: "how much has this tenant
#: consumed?" is a billing question answered from Postgres by D2, and answering
#: it here would reintroduce ``partition`` through the back door.
LLM_TOKENS_TOTAL = MetricSpec(
    name="openrag_llm_tokens_total",
    description="Tokens consumed by LLM calls, by direction",
    kind="counter",
    labels=("operation", "kind"),
)


#: Each refusal of an operation because another one held the file (#1430).
#: Recorded where the refusal is decided, in the API process; with
#: ``FILE_FENCES=ray`` nothing is recorded.
FILE_FENCE_CONFLICTS_TOTAL = MetricSpec(
    name="openrag_file_fence_conflicts_total",
    description="Operations refused because another operation held the file, by operation and holder",
    kind="counter",
    labels=("file_operation", "holder_kind"),
)

#: A catalog write refused because its operation had lost the file's fence:
#: most often an indexing task whose file was deleted meanwhile. Expected now
#: and then; a steady rate means fences lapse (see the renewal failures).
FILE_FENCE_COMMITS_REFUSED_TOTAL = MetricSpec(
    name="openrag_file_fence_commits_refused_total",
    description="Catalog writes refused because their operation no longer held the file's fence",
    kind="counter",
    labels=(),
)

#: A renewal that failed: a database error, retried at the next round, or a
#: renewal that failed or didn't answer on the last round before the lease ends,
#: which stops the operation. The lease outlasts three missed rounds, so a burst
#: is harmless; a sustained rate means fences are about to lapse.
FILE_FENCE_RENEWAL_FAILURES_TOTAL = MetricSpec(
    name="openrag_file_fence_renewal_failures_total",
    description="File fence renewals that failed, retried or ending the operation, by the kind of holder",
    kind="counter",
    labels=("holder_kind",),
)


#: The store of uploaded files (#1429): the API writes uploads and serves
#: ``/static``, the indexing workers read uploads and delete originals.
OBJECT_STORE_REQUESTS_TOTAL = MetricSpec(
    name="openrag_object_store_requests_total",
    description="Calls to the store of uploaded files, by method and outcome",
    kind="counter",
    labels=("store", "method", "outcome"),
)

OBJECT_STORE_REQUEST_DURATION_SECONDS = MetricSpec(
    name="openrag_object_store_request_duration_seconds",
    description="Latency of calls to the store of uploaded files: to open a read, to download a local copy",
    kind="histogram",
    labels=("store", "method", "outcome"),
    buckets=OBJECT_STORE_DURATION_BUCKETS,
)

OBJECT_STORE_BYTES_TOTAL = MetricSpec(
    name="openrag_object_store_bytes_total",
    description="Bytes written to the store of uploaded files, and read from it: streamed, or the size of a local copy handed out",
    kind="counter",
    labels=("store", "direction"),
)

OBJECT_STORE_TEMP_BYTES = MetricSpec(
    name="openrag_object_store_temp_bytes",
    description="Bytes of finished local copies in this process's temporary directory",
    kind="gauge",
    labels=("store",),
)


#: Every spec declared above. The cardinality test walks this; the backends
#: instantiate from it. A metric that is not here is not covered by either.
ALL_SPECS: tuple[MetricSpec, ...] = (
    CIRCUIT_BREAKER_STATE,
    INGEST_DOCUMENTS_TOTAL,
    INGEST_STAGE_DURATION_SECONDS,
    INGEST_QUEUE_WAIT_SECONDS,
    INGEST_LAST_PARSE_TIMESTAMP,
    INGEST_CLOCK_SKEW_TOTAL,
    INGEST_STAGE_EVENT_QUEUE_SIZE,
    INGEST_STAGE_EVENT_DROPPED_TOTAL,
    INGEST_STAGE_EVENT_WRITE_TOTAL,
    INGEST_STAGE_EVENT_WRITE_SECONDS,
    INGEST_STAGE_HISTORY_PENDING,
    INGEST_STAGE_HISTORY_INCOMPLETE,
    INGEST_TASKS,
    JOBS_QUEUED,
    JOBS_OLDEST_QUEUED_SECONDS,
    JOBS_EXPIRED_LEASES,
    JOB_HEARTBEAT_LAG_SECONDS,
    JOBS_WAITING_DEPENDENCY,
    JOBS_OLDEST_WAITING_DEPENDENCY_SECONDS,
    JOBS_COMMITTED_UNFINISHED,
    JOBS_OLDEST_COMMITTED_UNFINISHED_SECONDS,
    JOBS_CLAIMED_TOTAL,
    JOBS_RECLAIMED_TOTAL,
    JOBS_POISON_TOTAL,
    JOBS_SUPERSEDED_TOTAL,
    JOB_LEASE_LOST_TOTAL,
    INFERENCE_REQUESTS_TOTAL,
    INFERENCE_DURATION_SECONDS,
    LLM_TOKENS_TOTAL,
    FILE_FENCE_CONFLICTS_TOTAL,
    FILE_FENCE_COMMITS_REFUSED_TOTAL,
    FILE_FENCE_RENEWAL_FAILURES_TOTAL,
    OBJECT_STORE_REQUESTS_TOTAL,
    OBJECT_STORE_REQUEST_DURATION_SECONDS,
    OBJECT_STORE_BYTES_TOTAL,
    OBJECT_STORE_TEMP_BYTES,
)


__all__ = [
    "ALL_SPECS",
    "CIRCUIT_BREAKER_STATE",
    "FILE_FENCE_COMMITS_REFUSED_TOTAL",
    "FILE_FENCE_CONFLICTS_TOTAL",
    "FILE_FENCE_HOLDER_KIND_VALUES",
    "FILE_FENCE_RENEWAL_FAILURES_TOTAL",
    "FILE_OPERATION_VALUES",
    "FORBIDDEN_LABELS",
    "INFERENCE_DURATION_SECONDS",
    "INFERENCE_OPERATION_VALUES",
    "INFERENCE_OUTCOME_VALUES",
    "INFERENCE_REQUESTS_TOTAL",
    "INGEST_CLOCK_SKEW_TOTAL",
    "INGEST_DOCUMENTS_TOTAL",
    "INGEST_LAST_PARSE_TIMESTAMP",
    "INGEST_QUEUE_WAIT_SECONDS",
    "INGEST_STAGE_DURATION_SECONDS",
    "INGEST_STAGE_EVENT_DROP_REASONS",
    "INGEST_STAGE_EVENT_DROPPED_TOTAL",
    "INGEST_STAGE_EVENT_QUEUE_SIZE",
    "INGEST_STAGE_EVENT_WRITE_RESULTS",
    "INGEST_STAGE_EVENT_WRITE_SECONDS",
    "INGEST_STAGE_EVENT_WRITE_TOTAL",
    "INGEST_STAGE_EVENT_WRITE_BUCKETS",
    "INGEST_STAGE_HISTORY_INCOMPLETE",
    "INGEST_STAGE_HISTORY_PENDING",
    "OBJECT_STORE_BYTES_TOTAL",
    "OBJECT_STORE_DIRECTION_VALUES",
    "OBJECT_STORE_DURATION_BUCKETS",
    "OBJECT_STORE_METHOD_VALUES",
    "OBJECT_STORE_OUTCOME_VALUES",
    "OBJECT_STORE_REQUESTS_TOTAL",
    "OBJECT_STORE_REQUEST_DURATION_SECONDS",
    "OBJECT_STORE_TEMP_BYTES",
    "OBJECT_STORE_VALUES",
    "INGEST_STATUS_VALUES",
    "INGEST_TASKS",
    "INGEST_TASK_STATE_VALUES",
    "JOBS_CLAIMED_TOTAL",
    "JOBS_COMMITTED_UNFINISHED",
    "JOBS_EXPIRED_LEASES",
    "JOBS_OLDEST_COMMITTED_UNFINISHED_SECONDS",
    "JOBS_OLDEST_QUEUED_SECONDS",
    "JOBS_OLDEST_WAITING_DEPENDENCY_SECONDS",
    "JOBS_POISON_TOTAL",
    "JOBS_QUEUED",
    "JOBS_RECLAIMED_TOTAL",
    "JOBS_SUPERSEDED_TOTAL",
    "JOBS_WAITING_DEPENDENCY",
    "JOB_HEARTBEAT_LAG_SECONDS",
    "JOB_LEASE_LOST_TOTAL",
    "LLM_TOKENS_TOTAL",
    "PARSER_POOL_VALUES",
    "STAGE_VALUES",
    "TOKEN_KIND_VALUES",
    "ForbiddenLabelError",
    "MetricKind",
    "MetricSpec",
]
