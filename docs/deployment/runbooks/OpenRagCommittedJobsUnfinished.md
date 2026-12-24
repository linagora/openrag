# OpenRagCommittedJobsUnfinished

**Severity:** warning · **Fires after:** a job whose file is indexed is still unfinished 15 min after it began writing the file, held for 2 min

> **The numbers on this page are defaults; your deployment may differ.** Alert
> thresholds and `for` durations are chart values — here `thresholds.committedUnfinishedSeconds`
> (default 900, in seconds) and `for.OpenRagCommittedJobsUnfinished` (default 2m).
> If the behaviour here does not match what you are seeing, read the rule that is
> actually loaded:
>
> ```
> kubectl -n <namespace> get prometheusrule openrag-alerts -o yaml
> ```

```
max(openrag_jobs_oldest_committed_unfinished_seconds) > 900
```

## What it means

With `INDEXING_BACKEND=queue`, a job writes its file to the catalog (the commit), then finishes a few
steps: removing the chunks of the version it replaced, attaching the file to its workspaces, ending
the job. Once committed, a job can only end `COMPLETED`: a failure in those steps is retried with no
limit, and never fails the job.

This alert says one of those steps has kept failing. **The file is indexed and can be searched.**
What is missing is the rest: the client still sees the task running and got no callback, a replaced
version's chunks may still be stored, a workspace may not list the file, and a new replace of the
file waits for this job.

The age counts from `files.indexed_at`, set when the job began writing the file's chunks, so for a
large file it includes that writing. Only a job that has committed is counted.

With `INDEXING_BACKEND=ray` the metric stays at `0` and this alert cannot fire.

## First checks

```sql
SELECT j.id, j.lane, j.status, j.attempt, j.error_code, left(j.error_reason, 200) AS reason,
       f.indexed_at, j.available_at AS next_try
  FROM jobs j
  JOIN files f ON f.partition_name = j.partition AND f.file_id = j.file_id AND f.indexed_by_job = j.id
 WHERE j.lane IS NOT NULL AND j.status IN ('QUEUED', 'SERIALIZING')
 ORDER BY f.indexed_at;
```

The worker's logs for that `task_id` have the full error of each attempt.

## Likely causes

1. **Milvus refuses deletes**, so the replaced version's chunks can't be removed.
2. **No worker takes the lane any more.** The job is due and nothing claims it:
   `openrag_jobs_oldest_queued_seconds` grows for the same lane.
3. **A bug in a step after the commit.** Every attempt fails with the same error.

## Actions

Fix what the reason names; the job finishes on its next try. That try is due at most 12 minutes after
the last one failed, then needs a free worker. Cancelling the job does nothing, since a committed job can't be cancelled. If no try can succeed, delete the file and send
it again: the delete ends the job.

## Verify recovery

`max(openrag_jobs_committed_unfinished)` returns to `0`, or to the few jobs finishing at that moment.
