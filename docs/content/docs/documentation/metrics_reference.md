---
title: Metrics reference
description: The Tier-1 OpenRAG metrics, which endpoint exports each one, and how to query them correctly.
---

# Metrics reference

OpenRAG exports its metrics from **more than one endpoint**. Which endpoint a
metric appears on is decided by the process that produces it, and a deployment
that scrapes only one of them will see a partial picture with no error to
indicate it.

## The scrape targets

| Target | Produced by | How to scrape |
|---|---|---|
| The API's `/metrics` | The API process | `ServiceMonitor` on the API Service; the `openrag` job on Compose |
| Ray's metrics agent, on every Ray node | Every Ray actor — indexing workers, and the API itself under `ENABLE_RAY_SERVE=true` | `PodMonitor` on the Ray pods; the `openrag-ray` job on Compose, which has a target with `INDEXING_BACKEND=ray` only |
| A queue worker's `/metrics`, on port `9464` | The queue workers (`INDEXING_BACKEND=queue`, the default) | `PodMonitor` on the worker pods (`indexing.workers.metrics.podMonitor`, off by default; `monitoring.bundled` turns it on); the `openrag-indexing-worker` job on Compose, which finds every worker by DNS |

Without Ray, indexing runs in queue workers, plain processes that record the
same metrics, under the same names and labels, through `prometheus_client`. A
worker serves them on its own port, behind the same `METRICS_TOKEN` as the API.
The queries on this page cover them unchanged. A queue job is counted where it
ends: by the worker that runs it, by the sweeper for the jobs it fails or
cancels (the Ray tasks a switch to `queue` left unfinished included), and by the
API for a queued job a user cancels or `POST /queue/fail-unserved` fails. A queued job cancelled
by a file or partition delete, or superseded by a replacement upload, is not
counted yet.

Indexing runs in Ray actors, which are separate processes and often separate
nodes; a `prometheus_client` counter incremented there is written to a registry
that nothing ever reads. Under Ray Serve the API is itself an actor, and Serve
replicas are not individually addressable over HTTP — a scrape reaches whichever
replica the proxy picks, so per-replica counters in the API process are
unreliable too.

The Helm chart scrapes the Ray target with a `PodMonitor` on port `8090`,
off by default (`ray.metrics.podMonitor.enabled`, for the RayCluster or the Ray embedded in the `openrag` pod; `monitoring.bundled` turns it on; see
[Monitoring Ray, Postgres and Milvus](/openrag/documentation/kubernetes/#monitoring-ray-postgres-and-milvus)).
The Compose monitoring overlay scrapes it as the `openrag-ray` job, on the port
it pins for the embedded Ray with `RAY_METRICS_EXPORT_PORT` (`8091`).

Ray prefixes every metric it exports with `ray_`: on the wire,
`openrag_ingest_documents_total` is `ray_openrag_ingest_documents_total`. The
chart's `PodMonitor` and the Compose `openrag-ray` job rename OpenRAG's series
back, so that both targets store one name and one query covers the API and the
workers. A scrape job written by hand needs the same rule:

```yaml
metric_relabel_configs:   # metricRelabelings on a PodMonitor
  - source_labels: [__name__]
    regex: ray_(openrag_.+)
    target_label: __name__
    replacement: $1
```

Ray's own `ray_*` metrics keep their names. The queries on this page assume the
rename; without it, prefix the Ray-produced names with `ray_`.

## Querying the Ray-exported metrics

Ray attaches `WorkerId`, `SessionName`, `NodeAddress`, `Component` and
`Version` to everything it exports. Two of those churn: `WorkerId` changes with
every actor process, and `SessionName` embeds a timestamp, so it changes on
every cluster restart.

**Always aggregate them away, and always rate before summing:**

```promql
sum without(WorkerId, SessionName, NodeAddress, Component, Version) (
  rate(openrag_ingest_documents_total[5m])
)
```

`rate()` detects a counter reset only *within* a series. Because each worker is
its own series and workers die, `rate(sum(...))` silently loses every reset —
`sum(rate(...))` is the only correct order. Encode this once in recording rules
rather than in every dashboard panel.

Rename only the metric name (above); **never drop `WorkerId` with
`metric_relabel_configs`.** It is what keeps
concurrent workers' series distinct; collapsing them puts duplicate samples in a
single scrape, which Prometheus rejects wholesale. Losing the entire scrape is a
far worse outcome than the cardinality it would save.

That cardinality is bounded, not unbounded: Ray's metrics agent drops a dead
worker's series after `RAY_WORKER_TIMEOUT_S` (default 120 s). The worst case is
restart-rate × timeout-window, which at ten indexer actors is roughly 2 400
series in steady state.

## Tier 1

The Target column names the endpoint, by the backend that runs indexing:

- `Ray or queue worker` — Ray's metrics agent under `INDEXING_BACKEND=ray`, the queue workers'
  own `/metrics` (port `9464`) under `queue`.
- `Ray, or queue worker and /metrics` — the same, but under `queue` the API's `/metrics` also counts
  the jobs that end in an API process: a queued job a user cancels, and those its sweeper fails or
  cancels. Sum over both targets, or these are missing.
- `queue worker and /metrics`, `queue worker` — the queue's own counters, recorded where the event
  happens. Sum over both targets when both are named.
- `/metrics` — the API's only.
- `both` — every process that makes the calls: the API, and the Ray actors or the queue workers.

| Metric | Type | Labels | Target | Answers |
|---|---|---|---|---|
| `openrag_ingest_documents_total` | counter | `status` | Ray, or queue worker and `/metrics` | Indexing throughput and failure rate |
| `openrag_ingest_stage_duration_seconds` | histogram | `stage` | Ray or queue worker | Where indexing time goes |
| `openrag_ingest_tasks` | gauge | `state` | `/metrics` | Queue depth / backlog |
| `openrag_jobs_queued` | gauge | `lane` | `/metrics` | Jobs waiting in the indexing queue, per lane |
| `openrag_jobs_oldest_queued_seconds` | gauge | `lane` | `/metrics` | Is a lane draining: what KEDA scales its workers on |
| `openrag_inference_requests_total` | counter | `provider`, `operation`, `outcome` | both | Are the endpoints healthy |
| `openrag_inference_duration_seconds` | histogram | `provider`, `operation` | both | Are they slow |
| `openrag_llm_tokens_total` | counter | `operation`, `kind` | both | Aggregate token burn |

Supporting metrics:

| Metric | Type | Labels | Target | Answers |
|---|---|---|---|---|
| `openrag_jobs_claimed_total` | counter | `lane` | queue worker | Are workers taking jobs. Every attempt counts, so a job retried twice counts three times |
| `openrag_jobs_reclaimed_total` | counter | `lane` | queue worker and `/metrics` | Jobs put back in the queue because their worker died or lost its connection |
| `openrag_jobs_poison_total` | counter | `lane` | queue worker and `/metrics` | Jobs failed for good with `poison`: their attempts are used up |
| `openrag_jobs_superseded_total` | counter | — | `/metrics` | Queued jobs cancelled by a newer replace of the same file |
| `openrag_job_lease_lost_total` | counter | `lane` | queue worker | Runs a worker stopped because the job was no longer its own, or because its heartbeat failed and nothing renewed the lease any more |
| `openrag_jobs_expired_leases` | gauge | `lane` | `/metrics` | Is the sweeper running. Expired leases not taken back yet: near `0` |
| `openrag_job_heartbeat_lag_seconds` | gauge | `lane` | `/metrics` | Are workers alive. Longest time since a running job's last heartbeat: up to 30 s in a healthy lane, the job is lost at 90 s |
| `openrag_jobs_waiting_dependency` | gauge | `lane` | `/metrics` | Jobs waiting to be tried again because a service they need was down |
| `openrag_jobs_oldest_waiting_dependency_seconds` | gauge | `lane` | `/metrics` | The longest time between one's first such failure and its last. A job that only waits for a free worker, the service being back, adds nothing to it |
| `openrag_jobs_committed_unfinished` | gauge | `lane` | `/metrics` | Jobs whose file is in the catalog but that haven't completed |
| `openrag_jobs_oldest_committed_unfinished_seconds` | gauge | `lane` | `/metrics` | How long ago the oldest of them began writing its file's chunks (`files.indexed_at`) |
| `openrag_ingest_queue_wait_seconds` | histogram | — | Ray or queue worker | Admission-to-processing latency |
| `openrag_ingest_last_parse_completion_timestamp_seconds` | gauge | `pool` | Ray or queue worker | Progress watchdog — is a parser pool wedged. Last completed parse, or the pool's first use in the process |
| `openrag_ingest_clock_skew_events_total` | counter | — | Ray or queue worker | Queue-wait measurements that came out negative |
| `openrag_ingest_stage_event_queue_size` | gauge | — | Ray or queue worker | Stage transitions waiting for durable write |
| `openrag_ingest_stage_event_dropped_total` | counter | `reason` | Ray or queue worker | Stage history events or live summaries lost to bounded limits |
| `openrag_ingest_stage_event_write_total` | counter | `result` | Ray or queue worker | Stage history write successes, retries, and failures |
| `openrag_ingest_stage_event_write_seconds` | histogram | — | Ray or queue worker | Latency of each bounded database write attempt |
| `openrag_ingest_stage_history_pending` | gauge | — | Ray or queue worker | Task histories waiting for a durable acknowledgement |
| `openrag_ingest_stage_history_incomplete` | gauge | — | Ray or queue worker | Surviving histories known to have lost or conflicting stage observations |
| `openrag_circuit_breaker_state` | gauge | `name` | both | 0 closed, 1 open, 2 half-open, -1 unknown |
| `openrag_file_fence_conflicts_total` | counter | `file_operation`, `holder_kind` | both | Operations refused because another operation held the file |
| `openrag_file_fence_commits_refused_total` | counter | — | both | Catalog writes refused because their operation lost the file's fence, most often an indexing task whose file was deleted meanwhile |
| `openrag_file_fence_renewal_failures_total` | counter | `holder_kind` | both | Fence renewals that failed. Most are retried; a delete, metadata update or copy whose renewals keep failing stops before its lease ends (`503 FILE_FENCE_UNAVAILABLE`). A sustained rate means the catalog database is not answering |
| `openrag_object_store_requests_total` | counter | `store`, `method`, `outcome` | both | Is the store of uploaded files healthy |
| `openrag_object_store_request_duration_seconds` | histogram | `store`, `method`, `outcome` | both | Is it slow: a write or a delete, opening a read, downloading a local copy; a timeout apart from a success |
| `openrag_object_store_bytes_total` | counter | `store`, `direction` | both | How much is written to and read from it |
| `openrag_object_store_temp_bytes` | gauge | `store` | both | Local copies on the process's temporary disk (S3 only); a local copy counts once downloaded |

The three `openrag_file_fence_*` metrics exist only with `FILE_FENCES=postgres`,
the default; with `ray`, none of them is created.

The four `openrag_object_store_*` metrics come from the store of uploaded
files, whichever `UPLOAD_STORE` picks (`store` is `fs` or `s3`), in every process
that reads or writes uploads: the API, the indexing workers and the parser pools.

`both` means each process exports its own calls, under the same name once the
Ray series are renamed. Neither side is limited to one kind of call: the API
process embeds every query and calls the LLM and reranker to answer it, while
the indexing workers embed, caption, contextualize and topic-tag documents with
the same clients. Every breaker name can therefore appear on either target, so
aggregate across both — `max by (name) (openrag_circuit_breaker_state)`,
`sum by (provider) (rate(openrag_inference_requests_total[5m]))`. Under
`ENABLE_RAY_SERVE=true` the API is itself a Ray actor, and all of these move to
the Ray target.

Label values:

- `status` — `completed`, `failed`, `cancelled`
- `reason` — `queue_full`, `summary_overflow`, `write_failed`, `missing_parent`, `shutdown`, `live_snapshot_overflow`, `live_snapshot_failed`
- `result` — `success`, `retry`, `failure`
- `stage` — `parse`, `caption`, `chunk`, `contextualize`, `topic_tag`, `embed`, `store`
- `state` — `QUEUED`, `SERIALIZING`
- `lane` — `cpu`, `gpu-marker`, `gpu-docling`, `remote`
- `operation` — `embed`, `chat`, `completion` (text completions), `rerank`, `vlm`
- `outcome` — `success`, `error`, `timeout`, `circuit_open`, `cancelled` (the caller gave
  up: a closed stream, its own deadline, or siblings cancelled after one failed; not a
  provider failure, so keep it out of error ratios), `rejected` (a 4xx the request caused,
  such as an unknown model or an over-long prompt; 408 and 429 stay `error`, and so
  does 401 except on LLM calls, whose request the caller shapes)
- `kind` — `prompt`, `completion`
- `pool` — `marker`, `docling`, `pymupdf`, `pdf_client`, `local_whisper`, `audio_client` for PDF and audio; any other format is labelled by its document type (`text`, `docx`, `eml`, `image`, ...)
- `name` — `llm`, `embedder`, `vlm`, `reranker`
- `file_operation` — `index` (an upload or a replace), `delete`, `metadata`, `copy` (into the file, or of it)
- `holder_kind` — `index` (an upload or a replace), `delete`, `metadata`, `copy` (a copy into the file)
- `store` — `fs`, `s3`
- `method` — `put_stream`, `open_stream`, `local_copy`, `stat`, `exists`, `delete`, `delete_many`, `copy`, `presign_get`, `list_objects`
- `outcome` on `openrag_object_store_requests_total` and `openrag_object_store_request_duration_seconds` — `success`, `not_found`, `invalid` (a
  key, range or argument the store refuses), `aborted` (the caller's stream failed: a client
  that went away, the upload size cap; not the store), `unavailable` (the store can't be
  reached, timed out, or answered 5xx or throttled: a job is retried on it), `error`, `cancelled`
- `direction` — `in` (written to the store), `out` (read from it: the bytes a stream handed out, and the size of each local copy, which on the filesystem is the stored file itself, read or not)

## No metric carries `partition`

Partitions are created on write by callers, so the label is bounded by user
behaviour rather than by anything the deployment controls. At 10 000 partitions
`openrag_ingest_stage_duration_seconds{partition,stage}` would be ~700 000
series, and in the integrated deployment that lands on the collaborative
platform's shared Prometheus.

The same reasoning excludes `user_id`, `file_id`, `task_id`, `request_id` and
`filename`. A unit test fails the build if any metric declares one of them.

Per-tenant questions are answered elsewhere by design:

| Question | Where |
|---|---|
| Is ingestion failing? | Prometheus, aggregate, by `status` |
| Which partition is failing? | Logs — `partition` is a structured log field |
| How much has this tenant consumed? | Postgres — usage accounting |

If one tenant ever needs its own alerting, the pattern is an allowlist: label
the few partitions that matter and bucket the rest as `other`, so the series
count is fixed at allowlist size + 1 however many partitions exist.

## Two metrics that need care

**The parse watchdog exports a timestamp, not an age.** Compute the age at
evaluation time, and only while work is waiting:

```promql
(max(openrag_ingest_tasks{state="QUEUED"}) > 0)
and on()
(time() - max(openrag_ingest_last_parse_completion_timestamp_seconds) > 720)
```

The stamp is the last completed parse, or the pool's first use in the worker
process: a pool that fails from its very first parse would otherwise never
produce the series, and a stall starting at boot would have nothing to age. A
worker that restarts more often than the threshold re-seeds each time and so
never ages past it; for a crash-looping worker, pod restarts are the signal.

A "seconds since" gauge would have to be rewritten continuously to stay
truthful, and would freeze at its last value exactly when a pool wedges — the
condition it exists to detect. A timestamp climbs on its own — which is also
why the age alone is not an alert:

- After a pool's first use it is stamped only when a parse succeeds, so an idle
  system ages exactly like a wedged one. Gate it on queued work.
- Take `max()` across pools and nodes, not the age per pool: rarely used
  formats go hours without a parse, and a node that simply got no work is not
  stalled while another makes progress.
- It is absent until some pool is first used, and again after every worker
  restart until a pool is used again (Ray drops a dead worker's series after
  `RAY_WORKER_TIMEOUT_S`), so it cannot fire then. Pair it with an alert on a
  growing backlog.
- Set the threshold above your slowest normal parse; large scanned PDFs take
  minutes.

**`openrag_ingest_tasks` is the same number on every API replica.** Each
replica samples the cluster-wide backlog, so aggregate with `max`, never `sum`
— `sum` multiplies the backlog by the replica count:

```promql
max by (state) (openrag_ingest_tasks)
```

**`provider` is the configured endpoint name, not the model.** A request that
overrides the endpoint through `metadata.llm_override` is counted under the
fixed value `client_override`, so a third-party endpoint's failures never
corrupt the error rate of an endpoint the operator runs.

## `openrag_jobs_queued` and `openrag_jobs_oldest_queued_seconds`

The indexing queue's lanes (`cpu`, `gpu-marker`, `gpu-docling`, `remote`), one series each, sampled
during the scrape from the `jobs` table in one query, whose cost doesn't grow with the size of the
queued jobs. They are served by the API, which is always up,
because a worker pool scaled to zero has nothing to export them.

- **`openrag_jobs_queued`** counts every `QUEUED` job of the lane, including one waiting out a retry
  delay. It reacts to a burst.
- **`openrag_jobs_oldest_queued_seconds`** is the age, counted from its `available_at`, of the oldest
  job a worker could claim now. It reacts to a lane that has stopped draining, however small. A job in its
  retry delay, such as one waiting for a service that is down, or with a cancel requested, is not
  waiting for a worker and does not count, so an outage does not read as a stuck lane. Neither does a
  replace queued while another job still holds its file, such as the first upload of a long PDF: no
  worker can take it until that job ends, so scaling out would not help. Nor does a job whose
  partition was deleted, which the sweeper cancels. A lane with nothing claimable reports `0`.
- The age's clock is `available_at`, not the moment the job became claimable. A replace keeps its
  enqueue time there, so once the job it waited behind ends, it reports its whole wait, the fenced
  part included, until a worker claims it: expect a step up at that moment, not a slow climb. A job
  of a partition a delete is holding is still counted, for the few seconds the delete takes.
- Both are the same number on every API replica: aggregate with `max`, never `sum`.
- Every lane is published, with `0` when empty, whatever the backend. Under `INDEXING_BACKEND=ray` no
  job is queued in a lane, so they stay at `0`, unless a switch back from `queue` left jobs there.
- If the `jobs` table cannot be read within two seconds, or the API booted degraded, both gauges are
  withdrawn. They are sampled at the same time as `openrag_ingest_tasks`, so the queue read adds no
  wait of its own to a scrape and the rest of `/metrics` is served. Absence means "could not be read", never "the queue
  is empty". A KEDA Prometheus trigger holds its replicas on absence only if it sets
  `ignoreNullValues: "false"`, so the lane workers' scalers (#1589) set it: with the default `true`,
  an empty result counts as `0` and the lane can scale in. With `"false"` an empty
  result is an error, and KEDA keeps the current replicas, or moves to `fallback.replicas` when one is
  set.

```promql
max by (lane) (openrag_jobs_oldest_queued_seconds)
```

## The queue's other metrics

Since UNRELEASED. They describe `INDEXING_BACKEND=queue`; with `ray` they stay at `0`, unless jobs
were left in the queue by a switch back from `queue`.

- **The six other gauges** are sampled from the `jobs` table as the two above are: the same number on
  every API replica, so aggregate with `max`, every lane published, and withdrawn when the table can't
  be read within two seconds. They have a query of their own, so a slow one never withdraws the two
  gauges KEDA scales on.
- **The five counters** are counted by the process that made the change, once its transaction has
  committed: aggregate with `sum(rate(...))` over the API and the queue workers. Claims and lost
  leases come from the workers' own `/metrics` (port `9464`) only. Reclaimed jobs come from
  whichever process ran the sweeper's round, and poisoned ones from that process or the worker that
  ran the job, so without the workers' target part of them is missing. A deployment that doesn't scrape the workers can still tell a dead one from the gauges.
- `openrag_jobs_reclaimed_total` doesn't count a worker that shuts down: it gives its jobs back itself.
  A job reclaimed after its worker died runs once more alone, so one bad file can't take others down
  with it again.
- A job waiting for a service that is down, or committed and unfinished, never shows up as a failure.
  `OpenRagJobsWaitingOnDependency` and `OpenRagCommittedJobsUnfinished` alert on them once that age has
  been over 15 minutes for 2 minutes. The first one looks at the highest age of the last 15 minutes,
  so it stays up while a job is retried, and resolves up to 15 minutes late.

## `openrag_ingest_tasks` may be absent

It is sampled during the scrape from the durable `jobs` table, reconciled with the
live TaskStateManager one task at a time, so tasks still queued when the actor
restarted keep counting. If the durable rows cannot be read — Postgres is down,
or the deployment has no job store — it falls back to the actor alone. If the
actor is unreachable, or the API booted degraded, the gauge is withdrawn and the rest of
`/metrics` is served normally. Absence means "could not be read", never "the
queue is empty" — an idle queue publishes an explicit `0`.
