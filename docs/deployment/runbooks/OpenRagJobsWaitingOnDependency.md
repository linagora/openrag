# OpenRagJobsWaitingOnDependency

**Severity:** warning · **Fires after:** a job's tries have found a service down over more than 15 min, held for 2 min

> **The numbers on this page are defaults; your deployment may differ.** Alert
> thresholds and `for` durations are chart values — here `thresholds.dependencyWaitSeconds`
> (default 900, in seconds) and `for.OpenRagJobsWaitingOnDependency` (default 2m).
> If the behaviour here does not match what you are seeing, read the rule that is
> actually loaded:
>
> ```
> kubectl -n <namespace> get prometheusrule openrag-alerts -o yaml
> ```

```
max(max_over_time(openrag_jobs_oldest_waiting_dependency_seconds[15m])) > 900
```

## What it means

With `INDEXING_BACKEND=queue`, a job that finds a service it needs unavailable is not failed. It
goes back to the queue. Its next try is due about 30 seconds later at first, then at most 12 minutes
after the last one failed, and starts once a worker is free. This goes on
until `INDEXING_DEPENDENCY_RETRY_BUDGET` (24 h by default) is spent. Only then does it fail, with
`dependency_unavailable`.

So during an outage nothing fails and `OpenRagIngestFailureRate` stays quiet: this alert is what
tells you. **Nothing is lost while it fires**, and the jobs finish by themselves once the service is
back, unless the outage outlasts the budget.

The age runs from a job's first failure on a service to its last one, so it grows only when a try
fails again. With few jobs waiting, tries are up to 12 minutes apart, and the alert can fire up to
30 minutes into the outage. That holds when a worker is free to take each try and the try fails
quickly: tries that wait for a worker, or parse a long file before they fail, delay it further. With
no worker running nothing is tried, so the age doesn't grow and this alert stays quiet.

The age belongs to the job, not to one service. A job that found the embedder down, then Milvus,
counts from the embedder's failure: the alert can fire soon after Milvus went down. The last error
says which service to look at now, not how long it has been down.

The alert takes the highest value of the last 15 minutes, so a try shorter than that doesn't
resolve it. A longer one can, with the service still down: when Milvus answers but
refuses writes, each try parses the file again. The alert resolves up to 15 minutes after the last
waiting job is tried again with success. After a long outage with a deep queue, that can be a while
after the service came back.

With `INDEXING_BACKEND=ray` nothing is queued and the metric stays at `0`, unless jobs were left in
the queue by a switch back from `queue`. No worker runs those, so the alert can stay up with the
service back, until an admin fails them with `POST /queue/fail-unserved`: see `INDEXING_BACKEND` in
`env_vars.md`.

## First checks

How many jobs, and in which lane:

```promql
max by (lane) (openrag_jobs_waiting_dependency)
```

Which service, from the reason each job recorded:

```sql
SELECT left(error_reason, 120) AS reason, count(*), min(first_failed_at)
  FROM jobs
 WHERE status = 'QUEUED' AND lane IS NOT NULL AND error_code = 'dependency_unavailable'
 GROUP BY 1 ORDER BY 2 DESC;
```

`error_reason` is each job's last error, while `first_failed_at` is its first failure on any service.

## Likely causes

1. **Milvus is down, or refuses writes** (rate limit, no disk space left).
2. **The embedder, or another inference endpoint, is unreachable.** `OpenRagInferenceProviderDown` or
   `OpenRagCircuitBreakerOpen` is usually firing too.
3. **A wrong address after a deployment.** The service is healthy, the workers call another URL.
   Only this case never ends by itself.

## Actions

Bring the service back, or correct its address and restart the workers. Don't delete or resend the
files: their jobs are still queued. If the outage will outlast the budget, raise
`INDEXING_DEPENDENCY_RETRY_BUDGET` before it is spent; jobs that already failed have to be sent
again.

## Verify recovery

`openrag_jobs_waiting_dependency` falls to `0` and stays there. A single `0` proves nothing: a job
leaves the count while it is being retried, and comes back if the service is still down. Each
retry is due at most 12 minutes after the job's last failure, then needs a free worker.
Then check that those jobs complete. A deep queue takes its usual time to drain.
