# OpenRagCatalogDriftDetected

**Severity:** critical · **Fires after:** ~5 min from a single dropped chunk, by default

> **The numbers on this page are defaults; your deployment may differ.** Alert
> thresholds and `for` durations are chart values, because they depend on the SLO,
> the corpus size and the query volume of the deployment they run in — here `for.OpenRagCatalogDriftDetected` (default 5m); the `> 0` test is semantic and not tunable.
> If the behaviour here does not match what you are seeing, read the rule that is
> actually loaded:
>
> ```
> kubectl -n <namespace> get prometheusrule openrag-alerts -o yaml
> ```

```
sum(increase(openrag_retrieval_orphan_chunks_dropped_total[1h])) > 0
```

## What it means

Retrieval is returning chunks from the vector store for files the **catalog does not know
about**, and dropping them. The two stores disagree: Milvus still holds vectors for a
file Postgres no longer lists. This alert reads `openrag_retrieval_orphan_chunks_dropped_total`.

A second counter, `openrag_retrieval_stale_chunks_dropped_total`, counts chunks of a **different
version** of a file the catalog does know. It is not in this alert: a replace that succeeds still
drops chunks of both versions for a moment (the new version's chunks until its catalog commit,
since the catalog doesn't carry their stamp yet; the old version's from that commit until its
cleanup deletes them, when an indexing task marked them), and an hour-long `increase()` would keep
a critical alert up after every replace. A replace commits its catalog write first and deletes the replaced chunks after,
best-effort; when that delete fails, both versions stay in Milvus and search hides the older one if
an indexing task marked it. The hidden chunks can also be the newer ones, left by a replace that did
not commit: its chunks could not be removed (their cleanup is best-effort too, and a worker killed before
the commit runs none), or were kept on purpose because the outcome of the commit was unknown.
The dashboard's "Different version" series is an hourly `increase()`, so it holds drops from replaces that
cleaned up fine too, and replaces less than an hour apart can keep it positive: a positive value is not
proof of a failed cleanup. Confirm with reconciliation (see "Different versions" under Actions) before
touching anything. Only chunks an indexing task marked are compared, so chunks written before that
marker existed are never counted there.

Retrieval still answers, so nothing looks broken from outside — it is quietly returning
fewer results than it should, and the dropped ones may have been the best matches.

The different-version counter also covers direct reads, not only searches: a file's chunk list, one chunk
by id, a partition export, the MCP chunk tools and an embedder swap.

## Read the threshold correctly

Only **non-zero** is meaningful. The counter's own definition notes that repeated
retrievals can count the same chunk again, so the rate is not a document count and a
higher rate does not mean more affected files — it may mean one popular orphan. Never set
a magnitude threshold on it.

## Likely causes

1. **A delete that half-succeeded.** The catalog row went and the vectors stayed, or a
   partition delete did not cascade into Milvus.
2. **An interrupted re-index.** The idempotency delete ran, then the insert failed.
3. **A restore from a backup taken at a different moment for Postgres and Milvus.** These
   are two stores with independent backup timelines; a point-in-time mismatch shows up
   exactly like this.

## How big is it? The metric cannot tell you — the logs can

This is the triage step, because the two shapes need different responses and the counter
looks identical for both:

- **A few stale files, queried repeatedly.** The counter climbs steadily because the same
  orphan is re-retrieved, not because more files are affected.
- **An entire partition orphaned** — a partition deleted in Postgres whose Milvus
  partition was never dropped, or a restore where the two stores came from different
  moments. Every query touching it drops everything.

`_warn_orphans` (`services/storage/catalog_searcher.py`) logs the distinguishing signal:

| Log field | What it tells you |
| --- | --- |
| `dropped_chunks` | Chunks dropped in this retrieval |
| `dropped_files` | **Distinct files** behind them — this is the number that separates the two cases |
| `orphaned_files_sample` | Up to 10 `{partition, file_id}` pairs, truncated to 128 chars |

Two properties of that log line to plan around: it is **rate-limited to once per minute**
process-wide, and the sample is capped at 10 files. So it tells you the shape of the
problem and gives you a foothold, but it is not an inventory — do not try to enumerate
the affected files from the logs. Query the two stores directly once you know which
partition is involved.

A drop of a different version logs its own line, "Dropped chunks of a different version of a
file", with the same `dropped_chunks` and `dropped_files` and a `stale_files_sample` of
`{partition, file_id}` pairs, under the same once-per-minute limit. It does not fire this alert.

With `LOG_FORMAT=json`, filter the collector for `dropped_files`.

## What this alert is not

**Not a catalog outage.** The lookup runs through a plain `asyncpg` pool with no fallback
and no cache — deliberately, so a catalog outage can never expose deleted files. A
connection failure therefore *raises* and the retrieval query fails outright; it does not
silently drop every chunk. If this counter is climbing, the catalog answered successfully
and genuinely does not list those files.

## Actions

Delete the orphaned chunks with `scripts/reconcile_catalog.py --repair`, writers paused (see
`catalog_reconciliation.md`), so the vector store matches the catalog. The API can't do it: it answers
`404` to the delete of a file the catalog doesn't know. `--repair` skips chunks indexed within the last
hour: right after a restore, add `--grace-seconds 0`, still with writers paused. It never deletes orphans
with no readable indexing time, reported as `unknown_chunk_age`: step 4 below does.

If the cause was a restore, expect drift proportional to the gap between the two backups, and reconcile
rather than chasing individual files.

### Different versions

When the stale series is positive and you want to know whether chunks remain: run
`scripts/reconcile_catalog.py` (documented in `catalog_reconciliation.md`) for the partition. It reports
chunks whose time differs from their file's catalog time, older or newer, as
`indexing_timestamp_mismatch`. No mismatch is not enough to call the drops transient:
a file none of whose chunks carry its catalog time is reported as `unverified_catalog_timestamp`
instead, and search may be hiding all of it. The scan also skips chunks younger than the grace period,
and every chunk of a file whose catalog time is younger than that, such as one just replaced.
Check the unverified findings and run the scan again once the grace period has passed before
concluding there is nothing to do. Check the `unknown_chunk_age` findings too: those chunks have no
readable indexing time, so search doesn't hide them and the stale series doesn't count them, but they can
be left from an older version. If their file is in the catalog, step 5 below replaces them. If it isn't,
search drops them as orphans and this alert counts them, but the scan never reports them as `orphan_chunks`
and `--repair` never deletes them: step 4 does.
The findings are diagnostic: `--repair` removes only aged orphans, so nothing deletes reported chunks
for you. Search hides only the chunks an indexing task marked (`_openrag_indexing_task_id`); an
unmarked chunk, from an older file, may be reported while search still serves it.

To delete reported chunks by hand, keep writers out of the partition from before the scan until after
the delete. A marker and a different time don't prove a replace has finished: one that is running, or
that starts after you checked, can commit after the scan and point the catalog at the chunks you are
about to delete, which removes the file's current content.

1. Pause new indexing, copy, replace, delete and metadata update operations on the partition, as for
   `--repair`.
2. Wait until it has no unfinished indexing jobs, and until any copy, delete or metadata update under
   way has finished: those have no indexing job. A metadata update reads all of a file's chunks and
   writes them back, so one still running can bring back the chunks you delete.
3. Scan again with `--grace-seconds 0`, with writers still paused. Ignore the results of earlier scans.
   The default would skip a file replaced within the last hour, such as by the replaces step 2 waited for,
   and miss what their cleanup left. Zero is only safe while nothing is writing. The scan compares its own
   machine's clock with times the workers wrote: if a worker's clock runs ahead, a file it just replaced
   is skipped, so check that the clocks agree.
4. The scan reports mismatched chunks by id only: query them in Milvus for `_openrag_indexing_task_id` (the
   marker) and `file_id`. Of the chunks reported as `indexing_timestamp_mismatch`, delete only those with
   a non-empty marker, and note the files of the others for step 5. Query the `unknown_chunk_age` chunks for
   `file_id` too, and delete those whose file has no row in the partition
   (`SELECT 1 FROM files WHERE partition_name = '…' AND file_id = '…'`).
5. With writers still paused, index these files again with a `PUT`, if the catalog has them:
   - the files noted in step 4: search may still serve their unmarked chunks;
   - the files of the `unknown_chunk_age` chunks, marked or not: search doesn't hide those either;
   - the `unverified_catalog_timestamp` files whose chunks carry the marker: search hides those chunks,
     which may be all the file has. They may be current, with a wrong catalog time, or obsolete, left by
     a re-index that produced no chunks. A `PUT` of the current content settles both, unless it fails because
     the file has no indexable content: it then deletes nothing. Delete the file's marked chunks by hand:
     query Milvus by `file_id` for a non-empty `_openrag_indexing_task_id`, since the finding lists only
     file ids, and leave out the `unknown_chunk_age` ones, which search serves.
     Search also serves the unmarked chunks of such a file. They need nothing if their content is current;
     if the file has nothing left to index, deleting it may be better.

   Send the file's current content, from the system it came from: with `SAVE_UPLOADED_FILES=false` the server
   no longer has it. A `PUT` doesn't check which version it replaces, so older bytes, or a user's replace in
   between, would lose the newer content. Send its `mimetype`, `language` and `source_url` again too: a `PUT`
   keeps the rest of the metadata, but not those. Upload it under its current name, the `original_filename`
   in its metadata: `filename` and `original_filename` are both set from the upload's name, so another one
   renames the file. A replace that succeeds deletes every chunk the file had before, marked or not.

   A `PUT` answered `409 DOCUMENT_CONTENT_EXISTS` replaced nothing: see "When a replace is refused as a
   duplicate" below.
6. The cleanup of each `PUT` in step 5 is best-effort: wait for their jobs to finish, then scan again with
   `--grace-seconds 0` to check that the chunks are gone. If some remain for a file whose `PUT` completed,
   delete them by hand: every chunk of that file whose time differs from its new catalog time, or that has no
   readable time, is obsolete, marked or not.
7. Resume the operations you paused.

### When a replace is refused as a duplicate

Content deduplication, on by default, answers `409 DOCUMENT_CONTENT_EXISTS` when the partition already has
the bytes you send, or when another operation has reserved them. `extra.existing_file_id` names the file, which
can be the one you are replacing. Writers are paused and every job has finished (step 2), so a reservation
still there is a leftover: look for one first.

1. **Look for a leftover reservation,** with the SHA-256 of the bytes you send (`sha256sum`):

   ```sql
   SELECT file_id, claim_token, expires_at FROM file_content_claims
   WHERE partition_name = '…' AND content_sha256 = '…';
   ```

   If there is a row, wait a minute and send the `PUT` again: the API drops most reservations whose task has
   ended. It keeps the others, such as a copy's, until `expires_at`, up to 24 hours. Wait until then, or
   delete that row while writers are still paused, and send the `PUT` again.
2. **No row: another file has these bytes.** Check that they are the right ones for the file you are replacing:

   ```sql
   SELECT content_sha256 FROM files WHERE partition_name = '…' AND file_id = '…';
   ```

   A different digest means they are not what was last indexed for it: find out which content is current. An
   empty one proves nothing. The file may have been indexed with deduplication off or before digests were
   stored, restored from a backup, or copied from a file without one.
3. **The bytes are right:** the `PUT` needs deduplication off, as below.

Then continue with step 6 above.

#### Turning deduplication off for a replace

The setting is the whole API's, so this reaches every partition. While it is off, no upload or copy is
checked, in any of them. The file you replace, and every file indexed from an upload or copy accepted
meanwhile, has no digest: it takes no part in deduplication, and turning the setting back on doesn't change
that. A later `PUT` of the same bytes to the replaced file gets the same `409`.

1. Wait for the unfinished jobs of **every** partition. When Ray runs inside the API, the default with
   `INDEXING_BACKEND=ray` on Compose and Kubernetes, each restart also kills the indexing under way
   everywhere, and a worker killed before its commit leaves the very chunks you are cleaning up.
2. Set `CONTENT_DEDUPLICATION_ENABLED=false` and restart every API replica:
   - **Compose:** set it in `.env`, then run the exact command the stack was started with, every `-f` and
     `--profile` included, with the API service at the end: `… up -d openrag`, or `… up -d openrag-cpu` with the
     `cpu` profile. `docker compose restart` doesn't read `.env` again. Leaving out an overlay drops its
     settings: without `s3.docker-compose.yaml`, uploads go to the local disk.
   - **Kubernetes:** `helm upgrade` with the release's own values and
     `--set-string env.config.CONTENT_DEDUPLICATION_ENABLED=false`, which rolls the API pods. With Ray Serve the
     API runs in the Ray pods, which `helm upgrade` doesn't restart: restart the head and the workers by hand.
     That kills the indexing in them too.
3. Send the `PUT`, and wait until its job has finished.
4. Wait for the other partitions' jobs again, then put the setting back the same way.

## Expect it to keep firing while you work

The threshold is `> 0`, and the condition persists until the two stores are reconciled —
so unlike a rate or a saturation alert, this one does not clear on its own and cannot be
made to stop quickly. At `critical` that means it will keep paging.

That is deliberate: the alert exists because the damage is otherwise invisible, and
silencing it is a decision someone should have to make explicitly. Silence it for a
bounded window while reconciling, rather than downgrading it.

## Resolving is not the same as fixed

**This alert clearing tells you nothing about whether the drift is gone.**

The counter only moves when a query happens to touch an orphaned file. The rule therefore
sees drops, never the underlying disagreement between the stores — so it resolves when
*no drop has been observed for an hour*, which happens both when you have reconciled the
data and when nobody has queried the affected files lately. The orphans are still there in
the second case, waiting for the next query that touches them.

The hour-long window exists to make that mistake less likely: a shorter one resolved
fifteen minutes after the last query and re-fired the next time someone searched, which
reads as a flapping alert rather than an unfixed problem. It does not eliminate the
mistake.

Treat this as resolved only once you have confirmed the two stores agree for the affected
files. Reconcile first, then let it clear — never the other way round.

## Verify recovery

No further drops are observed for a full hour. See the caveat above: that is
evidence of absence only if you have already reconciled the stores.
