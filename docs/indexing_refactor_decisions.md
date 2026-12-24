# Indexing refactor: decisions

Choices made in the indexing refactor (#1428, #1429, #1430, #1431 and the issues that follow) that the issues leave open, or that depart from them. One file for the whole refactor.

**Adding one:** append `D<n>` and never renumber. Name the issue or PR it belongs to. Keep it to a few lines: decision, why, what was rejected, impact.

**Status:**

- `taken`: done, not yet confirmed;
- `confirmed`: say by whom;
- `reversed`: link the decision that replaces it.

---

## D1. The parse suffix is part of the key

**#1429**, `object_keys.py` (#1470). Status: taken.

- **Decision:** keys end with `{upload_id}{suffix}` (`…/0123…cdef.pdf`). The suffix is checked as a dot plus 1 to 16 letters or digits. The filename stays out of the key.
- **Why:** on the filesystem, `local_copy` must yield the stored file itself, not a copy, *and* keep the suffix the file is parsed as. Both hold only if the stored path ends with the suffix.
- **Rejected:** symlinking or copying to a suffixed path on every parse.
- **Also (#1429, writers on the store):** a suffix no key can end with (`minutes.cozy-note`, which MCP `index_url` can fetch) is left out of the key rather than refused: the file is stored without one, and a parser that needs it gets a copy under it.

## D2. A partition or file id over 191 bytes is refused (400)

**#1429**, `object_keys.py` (#1470). Takes effect once uploads go through the port. Status: taken.

- **Decision:** 191 bytes encode to 255, the limit for one filesystem path component.
- **Why:** the key stays reversible and simple.
- **Rejected:**
  - hashing a component that is too long (the key no longer gives the id back);
  - splitting it over several segments (harder to parse).
- **Impact:** a new refusal, since nothing limits these ids today; it goes in the v2.4.0 notes. Twake isn't affected: it sends the instance domain and a 32-hex CouchDB id (cozy-stack fe2912c6f, `model/rag/index.go`).

## D3. With `fs`, new uploads use the key layout and older files stay in place

**#1429**, `legacy_key` and the filesystem adapter (#1470); shapes how uploads move onto the port. Status: taken, to confirm.

- **Decision:**
  - new files go to `data_dir/<key>`;
  - files uploaded before stay where they are, and the adapter maps `legacy/<path>` to `data_dir/<path>` with nothing copied;
  - `originals`, `uploads`, `tmp` and `legacy` are reserved at the top of `data_dir`.
- **Why:** #1429 keeps `fs` as it is today, with no behavior change. We read that as the same volume, not the same layout. It also means no migration on `fs`.
- **Impact (checked on develop c7643617a):** nothing breaks. Parsers, sidecars, cleanup and type detection use the path or its suffix. Displayed names, Chainlit and Twake read `filename`, never `source`. No existing upload uses a reserved name. **The change that moves uploads onto the port must** send the catalog `filename` as the `/static` "Save as" name, in the same PR that writes the new layout: `download.py:95` uses the path's name, which would become `<uuid>.pdf`. Rolling back past that change is safe, because a new `source` is still a valid path under `data_dir`.
- **To confirm:** the new layout is live under the defaults once uploads go through the port, while the refactor's other changes are inactive with the defaults. Users see no change, but operators see files in new places.

## D4. The port has `stat`, `put_bytes` and metadata rules

**#1429**, `core/ports/object_store.py` (#1470). Status: taken.

- **Decision:**
  - **Added:**
    - `stat(key) -> ObjectInfo` (size, SHA-256 or `None`, metadata);
    - `put_bytes`, a helper over `put_stream`;
    - `open_stream` as an async context manager.
  - **Metadata rules:** keys are 1 to 64 characters of `[a-z0-9-]` starting with a letter or digit, values any text, at most 640 UTF-8 bytes in all; `openrag-` is kept for the adapters' own entries.
  - **Writes:** a failed `put_stream` leaves the key as it was.
  - **Not added yet:** `list`.
- **Why:**
  - S3 streaming without presigning needs the total size for `Content-Range`, and the conformance case "metadata" needs a way to read metadata back.
  - 640 bytes, tripled by the percent-encoding S3's ASCII headers need, plus the adapter's SHA entry, still fits S3's 2 KiB.
- **Rejected:**
  - write-only metadata: it can't be tested the same way on both adapters;
  - `list` now: nothing calls it before the orphan script runs on S3, so it gets added then.

## D5. An in-memory ObjectStore fake, held to the conformance suite

**#1429**, `tests/unit/conftest.py` (#1470). Status: taken.

- **Decision:** `InMemoryObjectStore` (fixture `memory_object_store`) runs the same conformance suite as the real adapters.
- **Why:**
  - it checks the suite itself before any adapter exists: seven deliberately broken fakes each failed it;
  - it gives the unit tests of the code moved onto the port a fake that behaves like a real store.
- **Rejected:** a `MagicMock` of the port, which doesn't behave like a store.

## D6. The filesystem keeps metadata in a hidden sidecar, under a per-key lock

**#1429**, `services/storage/fs_object_store.py` (#1470). Status: taken.

- **Decision:**
  - next to each object, a `.{name}.meta` JSON holds its SHA-256 and metadata;
  - the content and the sidecar are renamed in place under a per-key lock, within one process;
  - a legacy path can't have a hidden (`.name`) part, so no key reaches a sidecar or a `.part-` temporary file.
- **Why:**
  - it works on any volume, NFS included;
  - without the lock, 3 of 30 runs of the same-key race paired one write's content with the other's metadata.
- **Rejected:**
  - extended attributes: missing on EFS, Azure Files and older NFS, the shared volumes `fs` runs on in Kubernetes;
  - a lock across processes: `flock` is unreliable on NFS, and OpenRag writes each key once, one upload id per revision.
- **Also:** a put cancelled after its stream was read still completes, and the port's docstring now says so. Undoing the rename at that point would lose the previous object.

## D7. The port's PR wires the store but injects it nowhere, and adds no setting

**#1429**, `di/object_stores.py`, `ServiceContainer.upload_store` (#1470). Status: taken.

- **Decision:**
  - `create_upload_store(settings)` builds `FsObjectStore(paths.data_dir)`, and the container exposes it as `upload_store`, built once;
  - nothing reads it yet;
  - no `UPLOAD_STORE` setting.
- **Why:**
  - #1429 lists the port as a change with no behavior change. Injecting it where `data_dir` is used means changing those callers, which is its next change (upload routes, worker and `/static` through the port);
  - a setting with one possible value is dead configuration; `UPLOAD_STORE=fs|s3` comes with the S3 adapter.
- **Rejected:** a container field that is rebuilt on each read. One store per process keeps one set of per-key locks (D6).

## D8. A replace reads the previous `source` before its commit, under the fence

**#1428**, `indexer_actor.process_file` (#1472). Status: taken.

- **Decision:** the worker reads the row's `source` with `get_file_metadata` before `update_file_in_partition`, and deletes it once the commit succeeds, before it releases the fence.
- **Why:** `update_file_in_partition` returns a bool that five tests assert on. Under Postgres fences (the v2.4.0 default) replaces are serialized, so the read is exact.
- **Rejected:** `UPDATE … RETURNING`, which changes that return type for no gain under Postgres fences.
- **Impact:** under Ray fences nothing is deleted (D11), so the leak two concurrent replaces could cause there never happens. A delete checks references first, so it never takes an original a row references at that moment; a copy still running is the exception (D12).

## D9. Upload retention depends on the key prefix and whether indexing succeeded

**#1428**, `indexer_pool` (#1472). Status: taken.

- **Decision:** at settle the worker reads the upload's key, not its own `SAVE_UPLOADED_FILES` (a worker reused by name keeps the value it was created with, and a `helm upgrade` doesn't restart it), and applies the rule the prefix carries:
  - an `uploads/` key is deleted, whatever the outcome;
  - an `originals/` key is kept after a successful job; after a failed one it is deleted only when no catalog row references it — the job may have written its row before it failed;
  - a `legacy/` upload is deleted when `SAVE_UPLOADED_FILES=false`. When saving is enabled, successful jobs keep it. After a failure, the originals cleaner (`FILE_FENCES=postgres`) deletes it only if no catalog row references it.
- **Why:**
  - pre-flight failures and a lost worker lease never enter `process_file`'s failure path;
  - a job that fails after its catalog commit leaves an indexed file, whose original must stay;
  - no row references a failed upload, so deleting it after the fence is released is safe.
- **Rejected:** deleting it in `process_file`'s failure path, which misses those failures.
- **Impact:** a task cancelled while still queued never reaches the pool. With `FILE_FENCES=postgres` (the v2.4.0 default), the queue records its staged upload in `queue_superseded_uploads` and the API's superseded-upload cleanup watcher deletes it (D20, #1640); without that watcher, it stays until the orphan script removes it.

## D10. Originals are deleted only under `data_dir`, after a reference check

**#1428**, `services/storage/originals.py` (#1472). Status: taken.

- **Decision:** `OriginalsCleaner` deletes a path, with its `.md`, only if it resolves under `data_dir` (symlinks followed) and `referenced_sources` no longer names it. The `.md` is checked too, and a `.md` stays while its upload is referenced. If the check fails, the whole batch stays.
- **Why:** a copy keeps its source's `source`, possibly in another partition. The resolve keeps a bad path from reaching outside the data directory.
- **Impact:** since #1474 (closing #1003), an MCP `index_url` download is stored in `data_dir` like an upload, and deleted like one. A URL indexed before that kept its download in the node's temp directory, which is left alone.
- **Since #1429:** the delete goes through the upload store. A row naming no key the store keeps (D14) is left alone, and the filesystem store refuses a key whose path leaves `data_dir` through a symlink, so the rule holds without the cleaner resolving paths itself.

## D11. Originals are deleted only with `FILE_FENCES=postgres`

**#1428**, `originals_cleaner_for`, used by the API container and each indexer worker (#1472). Status: taken.

- **Decision:** a process builds the cleaner only with `FILE_FENCES=postgres`, the v2.4.0 default. Otherwise there is none: every delete, replace and failed job keeps the upload it saved, as today. With `SAVE_UPLOADED_FILES=false`, nothing is saved: a job's upload is deleted once it settles, failed or not, whatever the fences, as before this change.
- **Why:** #1428 is a bug users have today, which could ship in a 2.3.x release, but the refactor keeps its behavior changes off until v2.4.0, and 2.3.x is cut from `develop`. A deleted file can't be brought back, so this lands with the release that announces it. Tying it to the fences adds no setting.
- **Rejected:**
  - shipping it in 2.3.x as a plain fix: `SAVE_UPLOADED_FILES` defaults to `true`, so every deployment would start deleting at once;
  - a setting of its own, dead once v2.4.0 makes it the default.
- **Impact:** 2.3.x keeps #1428. An operator who wants the fix sooner sets `FILE_FENCES=postgres`, and gets its 409s with it.

## D12. A copy running while its source is deleted can lose its original

**#1428**, `WorkerDispatcher.copy_file` (#1472). Status: taken.

- **Decision:** the copy keeps running without the source file's fence, and the gap is accepted.
- **Why:**
  - the copy reads the source row, then writes its own row with the same `source` seconds later, or minutes when it re-embeds. A delete of the source in between finds no row left and deletes the original;
  - the copy stays searchable: only its download and a re-index fail;
  - a move (a copy, then a delete) is safe, since the route answers 201 only once the copy's row is written.
- **Rejected:** holding the source's fence for the whole copy. A delete or replace of the source would then wait on the copy, a change to #1459's code for a rare case.
- **Impact:** the orphan script can't bring that file back. If it happens in practice, the fence above is the fix.
- **Since #1429:** a copy stores its own object of the original right after it reads the source's row (none for an upload stored with `SAVE_UPLOADED_FILES=false`, deleted once indexed: the copy names it, as before), so the gap is that moment only: a delete in it leaves the copy on the source's `source`, which no longer names an object. A copy that fails or is cancelled deletes its object and its chunks unless its row is in: after the failure it reads the row back and compares its `indexed_at`, as #1464's copies do for their chunks. A row it can't read counts as in, and keeps both: if no row names them, retrieval skips the chunks and the orphan tools remove them and the object.

## D13. The orphan script considers only uploads, and deletes nothing where the catalog knows none

**#1428**, `scripts/find_orphan_originals.py`, `services/storage/orphan_originals.py` (#1472). Status: taken.

- **Decision:**
  - it lists only files directly under `data_dir` named like an upload (`make_unique_filename`), with their `.md` copies, older than `--min-age-hours` (24 by default, at least 1);
  - `--delete` fails, deleting nothing, when no upload there is referenced, or while an indexing job created before the cutoff hasn't settled: a job's record doesn't name its file, and its upload has no row yet;
  - it deletes exactly the files it lists: a `.md` younger than the cutoff stays, even when its upload goes;
  - it isn't gated by `FILE_FENCES` (D11): an operator runs it on purpose, and listing is the default.
- **Why:** `data_dir` holds more than uploads, and the catalog stores paths as the API sees them. Run on the host, or against another database, every upload would look unreferenced.
- **Rejected:** a `--force` past that refusal. A catalog that really references no upload is rare, and the list shows what to remove by hand.
- **Since #1429:** it also lists every object the upload store wrote under `originals/`, `uploads/` and `tmp/` (a path whose key reads back; never the store's hidden metadata or temporary files, nor a symlinked directory), by the same rules. A `tmp/` object is never referenced, so an old one is always listed.

## D14. A row names its object by `object_key`; `source` stays for older rows and rollbacks

**#1429**, `ObjectStore.key_of`, migration `28e0fe341729`. Status: taken.

- **Decision:** an upload, an `index_url` download and a copy record the key the store wrote them under as `object_key`, in the row's metadata and on its chunks. The task carries it to the worker (`process_file(object_key=…)`). Every reader (worker, `/static`, the originals cleaner, the markdown copy, the orphan script) acts on `object_key`, through `ObjectStore.key_of`. Only a row without one reads its `source` as a key. A migration sets `object_key` on every row from its `source`, replacing or removing any value already there (the previous release let a caller set it); a `source` outside `data_dir` gets none. `source` keeps its value, so a rollback still finds every file (D3). `object_key` is protected like `source` (`PROTECTED_METADATA_KEYS`, `UPLOAD_METADATA_SERVER_KEYS`), indexed for the reference check (`ix_files_object_key`), and dropped from the `chunk` of a chat source. `/static` and a file's delete read its key with the row's partition and file id: an `originals/` key built for another file names nothing there, whoever set it.
- **Why:** a key is the file's identity under any store and any mount; a path is one deployment's location. Moving the volume, restoring elsewhere or moving to S3 would otherwise mean rewriting every row, and a worker whose `data_dir` resolves differently already found no key. With one form, a store needs no mapping of several `source` forms onto one key, and the catalog names a file the way the job queue does (`jobs.object_key`).
- **Rejected:** `source` alone, read back as a key by each process (this PR's first version): a path ties the catalog to a mount, and every store would have to keep reading old forms for good.
- **Impact:** the migration's downgrade removes `object_key` from every row: the previous release doesn't protect it, and a value set there through a metadata update must not be acted on after an upgrade. The reference check matches a row by `object_key`, or by `source` for a row without one, so a row a previous release wrote still keeps its original.

## D15. A superseded replacement's staged upload is deleted by a sweep in the API process, only with `FILE_FENCES=postgres`

**#1431** (step 3b), `queue_superseded_uploads` (migration `ab304ea03541`), `services/workers/superseded_upload_cleanup.py` (#1521). Status: taken.

- **Decision:**
  - when a replace cancels older `QUEUED` replacements of the file (T11), the same transaction records each one's `object_key` in `queue_superseded_uploads`, unless the new job reuses that key, and drops each one's callback token, marking it `callback_done`: a superseded job never calls back. A retry of a superseded job still gets its record, whatever token it carries. A queue enqueue whose key still has a record is refused (409 `INDEXING_UPLOAD_CLEANUP_PENDING`), since the sweep may delete that object under it;
  - the migration backfills the supersessions already written, keyed on `superseded_by`. Only a database that ran this branch's earlier revisions has any: nothing on `develop` writes `superseded_by`. A job whose successor staged the same key is left out;
  - the API process runs a sweep every 30 s that leases up to 10 records (2 min lease, `SKIP LOCKED`), deletes each `originals/` or `uploads/` object (30 s per delete), and drops the record; a failed or timed-out delete retries once the lease expires. Other keys (`tmp/`, `legacy/`, a `.md` sidecar, a key that doesn't parse) are dropped without deleting anything. Ray workers build the container too, without `seed_users`, and start no sweep;
  - a record isn't leased while its object is in use: an unfinished queue job has the same key, a catalog row was indexed by a queue job with that key (`indexed_by_job`, which only a queue commit writes), a catalog row names the key as its `object_key` (D14), or a catalog row's `source` is the path an `originals/` or `uploads/` key names under the resolved `data_dir`. A `legacy/` record isn't held back by its path: nothing deletes its object, and a record kept would refuse later jobs of that key;
  - `ix_queue_superseded_uploads_object_key` serves the enqueue check, and `ix_jobs_object_key` (partial, `lane IS NOT NULL`) the sweep's two job lookups, which both filter on the lane. Without them every enqueue scans the records and every sweep round scans `jobs`;
  - the sweep starts only with `FILE_FENCES=postgres`, like every other deletion of originals (D11). Otherwise the records accumulate and the objects stay, as every original does then.
- **Why:** the superseded job never runs, so no settle deletes its upload (D9), and its key exists nowhere else once job history is purged. Deleting inside the enqueue transaction would run before it commits, or lose the key if the delete fails.
- **Rejected:** leaving the object to the orphan script (D13), which only knows `data_dir` uploads named like `make_unique_filename`, not object keys.
- **Impact:** with `FILE_FENCES=ray`, superseded uploads stay on disk until the setting changes; the sweep then deletes the backlog.

## D16. `/static` streams through the store, with its own range handling

**#1429**, `api/routers/user/download.py`. Status: taken.

- **Decision:** the route reads the file's catalog row (never the chunk), takes its object's key from it (`ObjectStore.key_of`, D14) and streams the object with `open_stream`, one byte range when asked, for every store. The type is guessed from the stored suffix, the one the file was parsed as; "Save as" takes the catalog filename, with that suffix added when the name lacks it (`report` sent as `application/pdf` is saved as `report.pdf`). The ETag is the SHA-256 when known (none for a file stored before the store).
- **Why:** one code path for the filesystem and for an S3 store that can't presign, through the port. Starlette's `FileResponse` needs a path, which another store doesn't have.
- **Rejected:** `FileResponse` on the filesystem only: two paths to test, and the route would build the path itself.
- **Impact:** like `FileResponse`, a malformed `Range` is 400 and one past the end 416. Several ranges now get the whole file instead of a multipart body, which `FileResponse` sent cut short (HTTP allows it; media players ask for one range), and there is no `Last-Modified`. An `If-Range` gets the range only with the strong ETag served: a weak tag, a date (no `Last-Modified` to match) or a file without an ETag gets the whole file, as RFC 9110 requires. So a download paused before the upgrade, resumed with the `Last-Modified` date the previous release sent, starts over once; one paused after it resumes on its ETag, when the file has one. A release from before this route serves a file uploaded after it under its stored name (`<upload id>.pdf`).

## D17. No filename on the stored object

**#1429**, `store_upload` (`api/dependencies/files.py`). Status: taken.

- **Decision:** an upload is stored with no object metadata. Its filename stays in the catalog row, where the download reads the "Save as" name.
- **Why:** the download looks the row up by partition and file id anyway, and with S3 a signed URL carries the name as a response parameter. Object metadata is capped at 640 bytes (D4): a long name, a non-ASCII one above all, would fail the upload with a 400 it doesn't get today. A rename through a metadata update would leave the object's copy stale.
- **Rejected:** the filename as object metadata.
- **Impact:** a bucket listing alone shows no names: the key holds the partition and file id (base64), the catalog the rest.

## D18. Partition fairness, and the claim-latency gate measured at the final 3b head

**#1431**, `claim_jobs` (#1539, then #1540, 3b-2). Status: the gate taken in the review of #1539 (2026-12-03), replacing that PR's first gate (confirmed by Hedi on 2026-12-02); the partition fairness confirmed by Hedi, 2026-12-04.

- **Decision:** claim order is fair per `(lane, partition)`, not per uploader. Running jobs and the least-recently-served turn are counted within that key; a batch spreads its jobs across partitions before taking a second job from one partition. The gate: one claimer, p95 under 20 ms with 10k and with 100k queued jobs. 50 claimers starting together: no job claimed twice, no deadlock, and p95 under 250 ms as a regression bound. Both measured with claims of 1 and of 4, at the final head of 3b (after #1540), whose claim is fair per partition instead of #1539's per user.
- **Why:** a single account can submit many partitions, so user fairness does not protect the actual workload boundary. The `claimed_at` turn and partition indexes are supplied by the additive 3b-2 migration. Measurements are only meaningful at the final 3b head and must record corpus size, claim limit, concurrency, think time, PostgreSQL version, and window sizes. 50 claimers spend their time skipping jobs another claimer has just locked, the same at 10k as at 100k queued, and each claim hands out a file whose parse takes seconds or minutes, so that time costs no throughput. A measurement of #1539's per-user claim says nothing about the claim 3b ships.
- **Rejected:** restoring per-user claim order and retaining stale measurements from the pre-partition algorithm; p95 under 20 ms for 50 claimers, #1539's first gate. With 100k queued jobs, 200 users and 300 running, the best back-to-back run of the per-user claim measured 177.7 ms at p95, and an instrumented run 16.5 ms with 0–2 s of think time, with no duplicate claims. Also rejected: keeping the per-user claim's measurements.
- **Impact:** #1539 isn't gated on latency; #1540 runs the benchmark at the final 3b head and records it below.

**Measured 2026-12-07, at the final integrated 3b head** (`4528bc727`, the adapter audit on #1560 on #1540; the claim's code is #1540's), with `tests/load/claim_benchmark.py`: PostgreSQL 15.19, 200 partitions, 300 running jobs, 2000 settled claims (so partitions have turns), 300 timed claims for one claimer after 20 warm-up claims, 20 claims per claimer process for 50 processes starting together. Every claimed job is put back in the queue after its claim, outside the timed call.

| Queued | Claim of | Claimers | Think time | p50 | p95 | p99 | Duplicates | Errors | Target | Met |
|---|---|---|---|---|---|---|---|---|---|---|
| 10k | 1 | 1 | none | 12.34 ms | 14.61 ms | 20.91 ms | 0 | 0 | < 20 ms | yes |
| 10k | 1 | 50 | none | 44.58 ms | 141.11 ms | 213.96 ms | 0 | 0 | < 250 ms | yes |
| 10k | 1 | 50 | 0-2 s | 29.37 ms | 53.19 ms | 190.99 ms | 0 | 0 | < 250 ms | yes |
| 10k | 4 | 1 | none | 17.94 ms | 28.41 ms | 37.95 ms | 0 | 0 | < 20 ms | **no** |
| 10k | 4 | 50 | none | 181.18 ms | 366.36 ms | 480.97 ms | 0 | 0 | < 250 ms | **no** |
| 10k | 4 | 50 | 0-2 s | 42.73 ms | 112.87 ms | 449.49 ms | 0 | 0 | < 250 ms | yes |
| 100k | 1 | 1 | none | 11.39 ms | 21.47 ms | 25.33 ms | 0 | 0 | < 20 ms | **no** |
| 100k | 1 | 50 | none | 40.0 ms | 139.98 ms | 233.91 ms | 0 | 0 | < 250 ms | yes |
| 100k | 1 | 50 | 0-2 s | 26.24 ms | 48.54 ms | 177.49 ms | 0 | 0 | < 250 ms | yes |
| 100k | 4 | 1 | none | 17.84 ms | 28.63 ms | 34.18 ms | 0 | 0 | < 20 ms | **no** |
| 100k | 4 | 50 | none | 187.24 ms | 387.2 ms | 462.09 ms | 0 | 0 | < 250 ms | **no** |
| 100k | 4 | 50 | 0-2 s | 36.2 ms | 89.28 ms | 400.79 ms | 0 | 0 | < 250 ms | yes |

- **No job was claimed twice and no claim failed** in any run: the correctness half of the gate holds.
- **Claims of 1 meet the latency targets**, except one claimer at 100k: 21.5 ms at p95, 18.4 ms in the previous full run at the same commit. That is borderline, not a clear pass.
- **Claims of 4 miss the latency targets** back to back: about 28 ms at p95 for one claimer, about 370 ms for 50. Each claimed job costs about five round trips (its fence's creation, the claim statement, the partition's lock), so a claim of 4 costs about four times a claim of 1. With a 0-2 s think time, 50 claimers of 4 stay under 250 ms.
- **Open, required for 3b's completion:** bring claims of 4 under the targets, or confirm that claims of 4 are judged with think time, as a worker fills its free slots. The likely fix is claiming the chosen candidates in one statement instead of one per job.

**Measured 2026-12-09, after two changes to the claim** (#1540), same benchmark and conditions as above unless said:

- **What changed in the claim:** the partitions of a read's candidates are locked in one statement (the same `FOR KEY SHARE SKIP LOCKED`), not one per candidate tried; and a refill reads 64 candidates instead of 16 (the first read stays at 16). The claim statement, the fence's creation and the order are unchanged. In a burst of 50 claimers of 4, with fences as enqueue leaves them, a claim went from about 127 statements to about 70 (partition locks from 53 to 2, candidate reads from 4.3 to 2.2); without fences, from about 219 to about 157. They all chase the same first candidates, so most of what is left, about 60 claim attempts per claim, is jobs another claimer has just taken.
- **What changed in the benchmark, which makes the one-claimer rows above not comparable:** each queued job now holds its fence, as enqueue leaves it (`--fences enqueue`, the default). The runs above seeded none, so every claim created its fence first, the path of a replacement whose fence was released; `--fences none` keeps that measure. The seed ends with `VACUUM ANALYZE`: its deletes left the previous seed's 100k rows dead, and claims read past them until autovacuum ran (p50 22 ms before, 14 ms after, at 100k). Claimed jobs get their fence back by its key, not by `holder_id`, which has no index: a scan of 100k fences after every claim loaded the database being measured.

| Queued | Claim of | Claimers | Think time | p50 | p95 | p99 | Duplicates | Errors | Target | Met |
|---|---|---|---|---|---|---|---|---|---|---|
| 10k | 1 | 1 | none | 8.79 ms | 19.04 ms | 22.49 ms | 0 | 0 | < 20 ms | yes |
| 10k | 1 | 50 | none | 29.32 ms | 92.51 ms | 176.11 ms | 0 | 0 | < 250 ms | yes |
| 10k | 1 | 50 | 0-2 s | 24.01 ms | 40.17 ms | 179.13 ms | 0 | 0 | < 250 ms | yes |
| 10k | 4 | 1 | none | 12.22 ms | 20.62 ms | 25.46 ms | 0 | 0 | < 20 ms | **no** |
| 10k | 4 | 50 | none | 79.32 ms | 177.58 ms | 274.93 ms | 0 | 0 | < 250 ms | yes |
| 10k | 4 | 50 | 0-2 s | 32.44 ms | 78.97 ms | 267.22 ms | 0 | 0 | < 250 ms | yes |
| 100k | 1 | 1 | none | 11.24 ms | 18.04 ms | 26.46 ms | 0 | 0 | < 20 ms | yes |
| 100k | 1 | 50 | none | 31.4 ms | 103.4 ms | 175.65 ms | 0 | 0 | < 250 ms | yes |
| 100k | 1 | 50 | 0-2 s | 28.29 ms | 52.55 ms | 165.54 ms | 0 | 0 | < 250 ms | yes |
| 100k | 4 | 1 | none | 13.76 ms | 14.77 ms | 19.57 ms | 0 | 0 | < 20 ms | yes |
| 100k | 4 | 50 | none | 81.43 ms | 175.7 ms | 278.03 ms | 0 | 0 | < 250 ms | yes |
| 100k | 4 | 50 | 0-2 s | 33.68 ms | 68.37 ms | 271.48 ms | 0 | 0 | < 250 ms | yes |

- **50 claimers meet the target** for claims of 1 and of 4, at both sizes: 176-178 ms at p95 for claims of 4, against 366-387 ms before. No job was claimed twice and no claim failed, here and in 20 consecutive runs of the 20-worker claim tests (R1).
- **One claimer meets it except claims of 4 at 10k**, 20.62 ms at p95 for a p50 of 12.22 ms. These runs were on a shared host (load average 3 to 6): the candidate read, with the same plan, took from 7 to 19 ms across runs. **Open:** confirm the one-claimer rows on a dedicated machine (`CLAIM_BENCH_DSN=... pytest tests/load/test_claim_benchmark.py`).
- **Without fences** (`--fences none`, every claim creates its fence): one claimer meets the target in every row (p95 17.4 to 19.95 ms), 50 claimers of 1 too (117-119 ms); 50 claimers of 4 are just over, 257-263 ms at p95.
- **The cost grows with the partitions that have queued jobs**, not with the queued jobs: the candidate read visits each such partition (its next jobs, running count and turn). One claimer, claims of 4, 100k queued: the read takes about 7 ms at 50 or 200 partitions, 33 ms at 1000, 94 ms at 3000. Past a few thousand partitions with queued jobs at once, the claim needs a per-partition queue state it can read in order instead; not in 3b.
- **A refill works from one read.** Its running counts are those of that read; jobs other claimers take meanwhile count from the next read, the next claim at the latest. This can't claim a job twice (the claim statement locks the row and checks it is still queued), but in a burst it can add a job to a partition that just got busier, for the rest of one claim. It was the same with 16 rows; 64 lets a claim go a few more candidates on the same read.

## D19. `file_url` only for an original `/static` serves

**#1429**, `original_is_served` (`api/routers/user/source_links.py`), `_source_preparer` (`api/routers/user/chat.py`). Status: taken.

- **Decision:** a chat source gets a `file_url` only when `/static` would serve its file's original, read as it reads it (D16): the key the file's catalog row names (`ObjectStore.key_of` with the row's partition and file id, D14), never the chunk's, and an object the store holds under it. No link for a key under `uploads/` (a `SAVE_UPLOADED_FILES=false` upload, deleted once indexed, even before it is) or `tmp/` (a file read once), for a row naming no key, or for a key the store no longer holds. Checked once per file and per request, at most 8 at once, for the answer's sources and `all_retrieved_sources` alike. A check that fails, one still running after 1 s (the answer then goes on without it), and every one while the container is unavailable, keeps the link, and isn't run again in that request.
- **Why:** a chunk can name another key than its row (an `object_key` a client set before this release, which the migration corrected in the catalog only): read from the chunk, chat hid a download that works, or offered one that answers 404. A copy made once its source's original was gone names that original in its row, which `/static` refuses for another file. Without the existence check, an upload stored before this release and deleted once indexed (a path directly under `DATA_DIR`) kept a link that answers 404.
- **Rejected:** the key the chunk names, without I/O (both cases above); a link only for an `originals/` or `legacy/` key (older spreadsheets would lose theirs, and a kept key can still be gone).
- **Impact:** one catalog read and one existence check per distinct file of an answer, which can hold its first token back by at most 1 s per source list. `PrepareSources` is async. Chainlit shows the passage of a source without a link, through `chunk_url`, instead of leaving it out.

## D20. A delete of a committed job's file ends the job `CANCELLED`

**#1431**, `fail_job`, `give_back_job`, `settle_job` and the sweeper's reclaim (#1540 and its review, #1560). Status: taken.

- **Decision:** a job whose catalog commit happened ends `COMPLETED` whatever fails after it, except when a delete holds its file's fence. Then each path that would put it back in the queue (a failure, a shutdown's give-back, an expired lease), a worker's cancelled settle and its completion (`settle_job(COMPLETED)`, also once the delete removed the catalog row) end it `CANCELLED` with `deleted` instead, with no callback, and record its vector removal, as the delete does for a committed job still waiting in the queue (#1560). Without a delete, a cancel after the commit stays a no-op, and `settle_job` answers the worker `committed`, not `stale`: it still owns the job and finishes it.
- **Why:** only a delete flags a committed job: a cancel leaves one alone, and the catalog commit refuses a flagged job. Put back in the queue with the flag cleared, the job would be claimed once the delete removed the catalog row, no longer find its commit, and index the deleted file again from scratch.
- **Rejected:** keeping the flag on the requeued job (no claim takes a flagged job, so it would stay `QUEUED` for good), and letting it complete (the file is gone, and a `success` callback would announce it).
- **Impact:** a committed job can now end `CANCELLED`, never `FAILED`. The delete removes the file's chunks; the job's own go through its recorded removal too.
- **A delete that fails:** the job's end can't wait for the delete's outcome. A delete that took the fence over and then fails (its fence released, the file not removed) leaves a job that ended meanwhile `CANCELLED` with `deleted` and no callback, while the file stays in the catalog: its row still names the job, so the job's recorded removal doesn't run, and whatever chunks the delete didn't remove before failing stay searchable. The delete's own request fails, so its client retries it; the uploader's client, sent no callback, learns the file's state by reading it. A later delete or replace of the file settles it.

## D21. An S3 write streams its parts; the object keeps no SHA-256

**#1429**, `S3ObjectStore.put_stream` (`services/storage/s3_object_store.py`). Status: taken.

- **Decision:** up to one part (8 MiB by default) the bytes go in one `PutObject`. Above that, a multipart upload: each part goes out as the stream fills it, at most one part in memory and nothing on disk, and the upload is aborted if the stream fails or the call is cancelled before the stream ends. S3 takes at most 10,000 parts, so a part grows by the part size every 1,000 parts: the 10,000 hold about 430 GiB with 8 MiB parts, and a larger stream fails before sending part 10,001. The SHA-256 is computed on the way and returned by `put_stream`, but not stored on the object: `stat` and `copy` give `sha256=None` on S3, as the port allows.
- **Why:** S3 fixes an object's metadata when its upload starts, before the stream is read, so storing the hash meant holding the whole object back until it was known. Nothing reads it from the object: upload deduplication uses the hash `put_stream` returns, the dispatcher ignores `copy`'s, and `/static`'s `ETag` is the only reader of `stat`'s, while a signed-URL download gets S3's own `ETag`.
- **Rejected:** holding the bytes (in memory up to one part, then in a spool file of the process's temporary directory) until the hash is known, then sending them with the hash in the object's metadata: the first design, so that `stat` gave the hash as on the filesystem. A large upload took its size twice on the API's temporary disk (the request body the server spools, and the spool) and reached the bucket only once received whole. Parts sent while streaming, then the hash added by copying the object onto itself: a second write of every large object. Parts sent to a temporary key, then copied: the same second write, and temporary objects left by a crash.
- **Impact:** `/static` streaming an S3 object sends no `ETag`, so an `If-Range` resume starts over; a single `Range` is served as before. A refused abort leaves the parts sent in the bucket until its lifecycle rule for incomplete multipart uploads removes them. Past its first 1,000 parts (about 7.8 GiB with 8 MiB parts), a write holds a larger part in memory, up to ten times the part size.

## D22. On S3, `/static` redirects to a signed URL only when asked

**#1429**, `api/routers/user/download.py`. Status: taken.

- **Decision:** with `S3_PRESIGN_DOWNLOADS=true`, the route checks access and that the object exists as before, then answers 302 to a URL signed for `S3_PRESIGN_TTL_SECONDS` (900 by default) with the type and `Content-Disposition` it would have sent, and `Cache-Control: private, no-store`. Off by default: the route streams as in D16. A store that signs no URL (the filesystem), or a signing error, is streamed too. URLs are signed for `S3_PRESIGN_ENDPOINT_URL` when set.
- **Why:** the endpoint the API reaches the store by is often one no browser reaches (`http://silo:9000`), and Chainlit's PDF viewer fetches with script, which needs CORS on the bucket. Neither is true of a default install, so the redirect is an opt-in. SigV4 signs the host, so the public endpoint has to be the one signed, not swapped in afterwards.
- **Rejected:** on by default; rewriting the host of a signed URL; a 307 (the request is a GET either way).
- **Impact:** the store's answer has no `X-Content-Type-Options: nosniff`. It comes from the store's origin, so an HTML file can't run script in the app's, and it stays an attachment. A deployment that proxies the bucket under the app's own origin sets the header at the proxy. Access is checked when the URL is signed: a membership removed later still reads the file until the URL expires.

## D23. A parser pool reads the upload by its key, on its own node

**#1429**, `services/workers/parsers/pooled_input.py`. Status: taken.

- **Decision:** the Marker, Docling and Whisper pools are handed a `PooledFile`: the upload's key with the dispatcher's local path. Every actor that reads the file takes its own local copy from the store (on the filesystem, the stored file itself): `MarkerPool` to count the pages, `DoclingPool` to check the PDF opens, each `MarkerWorker` for its pages, `DoclingWorker`, `WhisperActor` for a transcription or a language detection. The key goes along when the path holds the upload's bytes: its local copy, or the file they are written to under the suffix the parser needs (a `legacy/` upload stored as `…_scan.PDF` or `.blob`), whose suffix goes along too so the actor's copy takes it. A document derived from it (a converted `.doc`, an attachment) is still handed its path. The pools' names carry a protocol version (`MarkerPool-v2`, ...).
- **Why:** with S3 the dispatcher's copy is on its own node, and a pool may run on another. A named, detached pool of the previous release takes only a path, so a new name keeps a rolling deploy from handing it a key.
- **Rejected:** one copy shared by the actors of a parse (needs a disk every node sees, which is what the store removes); keeping a path when the store is the filesystem (two protocols for the pools).
- **Impact:** with S3, a PDF split in page chunks is downloaded by the pool, to count its pages, and once by each worker process that parses some of its chunks: the reads of an object that overlap in a process share one copy (`local_path`), which goes when the last of them ends. A worker parsing 7 chunks of a 38 MB PDF at once held 7 copies before that. An audio or video file is downloaded by the `WhisperActor` for each transcription (again when it falls back to the CPU) and for each language detection, which reads the upload, not the WAV converted from it. Each copy is in the actor's temporary directory (`S3_TEMP_DIR`). A shared Ray cluster keeps the old pools until they are killed (upgrade notes). The loader no longer falls back to an older `MarkerPool` without `convert_pdf`: none is reached under the new name.

## D24. The orphan script lists the store, and an object counts under each of its sources

**#1429**, `ObjectStore.list_objects` / `sources_for`, `services/storage/orphan_originals.py`. Status: taken.

- **Decision:** the port lists the objects under one key prefix (`originals`, `uploads`, `tmp`, `legacy`), with size and modification time, and names every `source` a row may record for an object: its own, and on S3 the `data_dir` path it was copied from. The orphan scan lists the configured store and counts an object as referenced when a row names any of them; `OriginalsCleaner` checks all of them again before deleting. On the filesystem an object has one source, so nothing changes there.
- **Why:** with `UPLOAD_STORE=s3` the scan walked `DATA_DIR`, which no longer holds the uploads, and a row written before `object_key` was recorded names a file copied into the bucket by its old path (D14): a check on the key alone would take it for an orphan.
- **Rejected:** a listing of any prefix, not only the four key prefixes (the filesystem would have to tell objects from whatever else `DATA_DIR` holds); rewriting old rows' `source` to the key (a migration over every chunk, which D14 avoids).
- **Impact:** the summary names the store (`store`: the directory or `s3://bucket`) instead of `data_dir`, and each orphan line carries its `key`. A listing reads the bucket one page of 1,000 keys at a time. On the filesystem, listing `legacy` walks every directory of `DATA_DIR` outside the four prefixes, though the scan keeps only the files directly under it; a `DATA_DIR` that doesn't exist fails the scan instead of finding nothing.

## D25. The bucket's lifecycle rules expire `tmp/`, never `uploads/`

**#1429**, `docs/content/docs/documentation/env_vars.md`. Status: taken.

- **Decision:** the documented lifecycle rules abort incomplete multipart uploads after a day and expire `tmp/` after a few days. `uploads/` is not expired: the orphan script lists the uploads no file references.
- **Why:** with `SAVE_UPLOADED_FILES=false` a queued job reads its upload under `uploads/` until it settles, however long the workers are down. An expiry would delete the upload of a job still waiting, which then fails. A `tmp/` object is read once, by the request that wrote it.
- **Rejected:** expiring `uploads/` after a few days as a safety net (it races the queue); no rule for `tmp/` (an `extractText` stopped midway leaves its object).
- **Impact:** an upload whose job settled without deleting it (a process stopped before the delete) stays. If the job indexed the file, the file's row names the upload, which the orphan script counts as referenced until the file is deleted. If the job failed, the script lists it, but `--delete` refuses when no upload in the store is referenced, the usual state of a store with `SAVE_UPLOADED_FILES=false`: it can't tell that store from another than the API's. Once the listing comes from the API's store and database and no job is queued or running, the keys it lists are deleted by hand.

## D26. With `s3`, the Ray pods leave the data volume out; the openrag pods keep it until told

**#1429**, chart `uploadStore`, `templates/openrag.yaml`, `templates/raycluster.yaml`, `templates/pvc.yaml`. Status: taken.

- **Decision:** `uploadStore.type` (`fs` or `s3`) and the bucket's settings are rendered into the env ConfigMap the openrag and Ray pods read, and refused in `env.config`, `env.secrets` and `openrag.extraEnv`. The bucket's settings and credentials are rendered with `s3`, and with `fs` as soon as `uploadStore.s3.bucket` is set: the migration script then runs in an openrag pod before the switch, with nothing typed on its command line. With `s3` the Ray head and workers no longer mount the data volume; the openrag pods keep it while `uploadStore.s3.mountDataVolume` is `true`, the default. The access key pair comes from `uploadStore.s3.existingSecret`, as container env on both, else from the env Secret or the pods' workload identity; in `openrag.extraEnv` it is refused with `ray.enabled`, since the Ray workers wouldn't get it. Each of the three shared volumes takes its own `accessMode`, and `persistence.accessMode` stays the default of all three.
- **Why:** with `s3`, nothing in a pod reads `DATA_DIR` but the upload store, and the S3 store only uses the path to map old rows' `source` to keys, without reading the disk. The files still on the volume are read by the migration script and, after a rollback to `fs`, by the API: both run in the openrag pod.
- **Rejected:** dropping the mount from the openrag pods too as soon as `s3` is set (the migration would have nothing to read, and a rollback no files); not rendering the data claim with `s3` (a release whose claims the resource policy doesn't keep would delete the files); a key pair written in the chart's values (it would end up in the ConfigMap or in a Secret built from plain values, as the env Secret already is).
- **Impact:** with `s3` the data volume needs `ReadWriteOnce` only, while one openrag pod mounts it; several openrag replicas on different nodes keep needing `ReadWriteMany` until `mountDataVolume: false`, and the chart refuses another mode for them. With such a mode the openrag Deployment rolls with `maxSurge: 0`: a new pod started first on another node would wait for the volume the old one holds. `UPLOAD_STORE`, `S3_BUCKET`, `S3_ENDPOINT_URL`, `S3_REGION`, `S3_ADDRESSING_STYLE`, `S3_PRESIGN_DOWNLOADS` and `S3_PRESIGN_ENDPOINT_URL` can no longer be set through `env.config`; the tuning keys (pool, timeouts, part size) still go there. The chart can't read `env.existingSecret`, and a key there wins over the ConfigMap: `UPLOAD_STORE=fs` in it would leave the Ray pods on the filesystem without its volume, so the operator removes these keys from that Secret before setting `uploadStore` (`kubernetes.md` says so). A bound claim's access mode can't change: setting one on an existing release means recreating that claim.

## D27. On Docker Compose, S3 is an overlay whose default bucket is on the stack's own SILO

**#1429**, `infra/compose/s3.docker-compose.yaml`. Status: taken.

- **Decision:** `UPLOAD_STORE=s3` comes with `s3.docker-compose.yaml`, layered like the other overlays; the base file never sets it, so the stack keeps `fs`. `UPLOAD_STORE=fs` in `.env` keeps the filesystem with the overlay on, which is how the migration script runs in the API container before the switch. By default the bucket is `openrag-uploads` on the SILO the stack already runs for Milvus, reached with the `MINIO_*` credentials; `S3_ENDPOINT_URL`, `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` in `.env` point it at another store. A one-shot `s3-bucket` service, which the API waits for, checks that the bucket answers (trying for a minute, since a Milvus without the stack's SILO rules out a `depends_on`) and creates it when the store says it is missing, with a rule expiring `tmp/` after three days; it changes nothing on a bucket that existed before. The API keeps `DATA_VOLUME`.
- **Why:** the overlay then works on a fresh stack with nothing to set, and its `mc` comes with the SILO image already pinned. Keeping the volume lets the migration read the files and a rollback (dropping the file) serve them.
- **Rejected:** a Compose profile (profiles add services, they don't change the API's environment); a second SILO for uploads (another container and volume for what the first one already serves); expiring `uploads/` too (a queued job reads its upload there until it settles).
- **Impact:** with the defaults, OpenRAG reaches the bucket with SILO's root credentials, like Milvus does; a dedicated user with the permissions listed in `env_vars.md` is what a production store should get.

## D28. The migration copies what the catalog names, under the key the S3 store reads, and never overwrites

**#1429**, `services/storage/upload_migration.py`, `scripts/migrate_uploads_to_s3.py`, `DocumentRepository.list_file_locators`. Status: taken.

- **Decision:** the script pages through every file row (`list_file_locators`, by file id and partition), asks the S3 store for the row's key (`key_of`, with its partition and file id, the store built as `UPLOAD_STORE=s3` builds it over the same `DATA_DIR`), and copies the object of that key from the filesystem store, with its metadata and its markdown copy (`{key}.md`) when there is one. A key in the bucket with the file's size is skipped, so a second run completes the first; one with another size is reported (`differs`) and left as it is. A row with no key is reported (`no_object`: outside `DATA_DIR`, an invalid `object_key`, no source), and so is a key with neither a file nor an object in the bucket (`missing`), except the uploads `SAVE_UPLOADED_FILES=false` deletes once indexed, which are only counted (`not_kept`): under `uploads/` and `tmp/`, and directly under `DATA_DIR` while the setting is off. A file reached through a symlink that leaves `DATA_DIR` is a row with no object, as `/static` already answers `404` for it. Objects are copied one at a time; an outage stops the run. The bytes read from disk are checked against the file's size, and against the SHA-256 stored with it, before the object is created, so a file that changed leaves nothing in the bucket; a file stored before the object store has no SHA-256, so only its size is compared. The object is created with `If-None-Match: *`, so a store that implements the condition refuses to replace one written since the check. One that answers that it doesn't (501) gets a plain write, with a warning; one that ignores the header replaces the object without a word, so there only the check protects it.
- **Why:** the key is then the one the store will read for that row by construction, for the new layout (the same key) and for files directly under `DATA_DIR` (`legacy/<path>`), with no second mapping to keep in step. After the switch the workers write to the bucket (a parse's markdown copy, for one), so a rerun must never replace what they wrote.
- **Rejected:** walking `DATA_DIR` and copying every file (orphans and anything else stored there would be copied too, and a file the catalog names by an `object_key` of another layout would land under the wrong key); overwriting an object of another size; copying in parallel (two `legacy/` keys, one under the other, can't be written at once); sending S3 checksums (`ChecksumSHA256`): each request is already signed with the SHA-256 of its body, which the store checks on receipt.
- **Impact:** files no row names stay on the volume. `scripts/find_orphan_originals.py`, run with `UPLOAD_STORE=fs`, lists the ones it takes for uploads: every file under `originals/`, `uploads/` and `tmp/`, whoever put it there (`--delete` removes it like the others), and those directly under `DATA_DIR` whose name starts with the upload's timestamp prefix. Nothing is deleted from the bucket either: a file deleted after a run copied it keeps its copy there, which `scripts/find_orphan_originals.py` removes after the switch (`upgrading.md` asks for it). Nothing is read back from the bucket, and a second run checks sizes only. The size check can't tell two files of one size apart; keys are written once per upload, so only a `legacy/` markdown copy rewritten after the switch could match it.

## D29. A queue attempt that finds its job's commit redoes only the workspace attachment

**#1431**, the path of `QueueWorker._run_attempt` for an attempt that finds its job's earlier commit (#1614 and its review). Status: taken.

- **Decision:** an attempt that finds `files.indexed_by_job` naming its job (an earlier attempt committed, then stopped before settling: its worker died or lost its lease, or a shutdown gave the job back) first renews its lease, and stops there if it no longer holds the job. Otherwise it redoes the workspace attachment, for a new file sent with workspace ids (a replace has none to redo), and settles `COMPLETED` with the degraded stages that commit recorded on the job (#1613), without parsing the file again — except when a delete holds the file's fence: the settle then ends the job `CANCELLED` with reason `deleted` instead (D20), the expected result of a delete racing the recovery, to be told apart from a failed one. It doesn't redo the rest of what follows a commit, for a replace: removing the replaced chunks and deleting the replaced original. The topic tags don't follow the commit: a queue attempt writes them in the commit's own transaction, so a committed file has them whatever happens next (#1635).
- **Why:** each needs what the dead run held in memory: the replaced chunks' ids, the old original's key. Finding the old chunks again takes a filter on the file's chunks not tagged with this job; the original would have to be recorded at the commit. The tags are known before the commit, so they go in it: writing them after it, guarded by the job's token or by `files.indexed_by_job`, still loses them when the worker dies in between.
- **Left for later:** the old chunks go with the orphan sweep, still to come, which removes the chunks a settled replace should have removed; the old original, which no row references any more, with `scripts/find_orphan_originals.py`.
- **Impact:** only an attempt stopped between its commit and its settle: its worker died or lost its lease, or a shutdown gave the job back. A replace then has, until the orphan sweep runs, its old chunks returned by a search next to its new ones.

## D30. A concurrency limiter is built with every budget named, and refuses any other name

**#1588**, `core/ports/concurrency_limiter.py`, `services/inference/local_concurrency_limiter.py`. Status: taken.

- **Decision:** `ConcurrencyLimiter` is an ABC, like the other ports. Its `permit(name)` refuses any name but the `LimiterName` literal's (`llm_indexing`, `llm_chat`, `vlm`, `embed_indexing`, `stt`) with `ValueError` when it is called, before waiting, then asks the implementation's `_permit` for a new permit: an async context manager for one `async with` block, entered once. A limiter is built from a mapping that names every budget, `None` for no limit, and refuses a missing or an extra name, or a budget that isn't a whole number of at least 1; the conformance suite checks both for every implementation. `LocalConcurrencyLimiter`'s permits take a slot of an `asyncio.BoundedSemaphore`, one per budget, for one event loop, refuse a second entry, and give back only the slot they hold.
- **Why:** a budget left out of the configuration then fails at startup instead of running unbounded, and a misspelt name fails at the call instead of creating a limit of its own. A budget of 0 would make every call wait forever. A permit for one block is what a limiter shared by pods gives, so a caller that keeps one permit and enters it on every call (as `ChunkContextualizer` and `TopicTagger` keep their semaphore today) fails in process too, not only once deployed: such a caller takes a factory, as `Summarizer` does. A permit given back twice, or never entered, raises instead of growing the budget; the bounded semaphore alone would catch that only while every other slot is free. The suite checks that an error or a cancellation leaves exactly the budget free, no less and no more.
- **Rejected:** a `Protocol` (the ports here are ABCs, and an implementation then states the contract it meets); a missing name read as no limit; names as free strings; reusable permits.
- **Impact:** nothing builds a limiter yet. The runtime without Ray (`create_indexing_runtime`, #1613) bounds its calls with `use_process_local_semaphores` (`services/inference/runtime.py`): one semaphore per process under the Ray semaphores' names (`llmSemaphore`, `vlmSemaphore`, `audioSemaphore`), with no budget for embedding. The wiring (#1588) replaces it with a limiter built from the settings, with each pod's share, into the queue worker and chat's map-reduce. A limiter shared by every pod, on Postgres, would implement the same port, with two exceptions to state when it lands: it takes back the permits of a pod that stops renewing them, so a pod cut off from Postgres overruns the budget by its calls still in flight, and a lowered budget applies as permits come back. Its conformance fixture then also builds two limiters sharing one budget.

## D31. Ray is imported only by a listed set of modules, and the list only shrinks

**#1602**, `scripts/check_layer_imports.py` `RAY_MODULES`. Status: taken.

- **Decision:** the layer guard confines the `ray` imports (`import ray`, `from ray… import`, inside functions too) to the 22 modules that import it on `develop`, grouped by what they are: Ray's startup, which the backend switch gates (the API's, the MCP server's and the Ray Serve launcher's, #1631); readiness and the admin actor routes, which reach Ray with either backend until #1600; the metrics, imported with either backend; and the Ray backend (its actors, their clients and its bootstrap), each module with what loads it. Most of the backend's modules are loaded with either backend today: by the inference package, the queue worker's `IndexingRuntime`, the partition and embedder swap services, the container's service builders (until #1599) and the parser dispatcher's Marker, Docling and local Whisper builders. Any other module of `openrag/` importing `ray` fails CI, and so does a listed module that no longer imports it, or no longer exists. A test keeps the list to `.py` files, without duplicates, and equal to its copy in the test: an entry leaving, coming back, added or swapped changes the test too, so every change is seen in review, where the list is kept shrinking. CI can't tell a removal from an addition without reading the target branch. `tests/` and `scripts/` are not confined.
- **Why:** with `INDEXING_BACKEND=queue` no process may start or call Ray, and a Ray call in a path no test reaches would only show in production (#1598). A module that imports `ray` now has to be added to the list in review, where it is seen; the list shrinking with each step shows what is left.
- **Rejected:** a grep for `ray.` calls (misses `from ray ... import`, and matches names that merely contain it); checking only the module-level imports (most Ray imports in `services/workers/` are inside functions); a separate script and CI job (the layer guard already confines third-party packages).
- **Impact:** a PR that adds a Ray import to a new module fails the layer guard until the module is listed with a reason; a PR that removes the last Ray import of a listed module removes its entry, from the list and from the test's copy. `services/workers/indexer_pool.py` stays listed although the queue worker builds `IndexingRuntime` from it: importing Ray is not starting it, and the no-Ray acceptance test (#1602) covers the call. The same holds for a module that imports a listed one: the guard confines the imports, not what they load. It sees `import` statements, not calls: `services/orchestrators/job_service.py`, `services/workers/ray_task_state.py` and `services/workers/failure_reporting.py` reach Ray through actor handles (`.remote()`) without importing it, which the acceptance test has to catch. An import by name (`importlib.import_module("ray")`) is not seen; none exists.

## D32. `INDEXING_BACKEND` gates Ray at startup

**#1599**, `core/config/indexing_backend.py`, `api/main.py` `lifespan`, `api/mcp/server.py` `_startup`. Status: taken.

- **Decision:** `loader.indexing_backend` (`INDEXING_BACKEND`), `ray` or `queue`, default `ray`, is read once into the settings. `uses_ray(settings)` is the only test of it: the API's lifespan and the MCP server's startup start Ray and the worker bootstrap only when it is true. Both first run `check_indexing_backend`, which with `queue` stops the startup with a `ConfigError` when Ray Serve is on (`ENABLE_RAY_SERVE`) or `RAY_ADDRESS` is set, `FILE_FENCES` isn't `postgres` (a queue job holds its file's fence there), `INDEXING_SECRETS_KEY` is missing or malformed (it encrypts the callback tokens, which the API's sweeper may have to decrypt; the MCP server doesn't use it, but is refused alike), or an audio format is on `LocalWhisperLoader` (it transcribes on Ray), naming the setting to change; the Ray Serve launcher runs it too, before Ray Serve starts Ray. `queue` itself was refused the same way until the API ran without Ray; the no-Ray acceptance test (#1602, `tests/integration/repos/test_without_ray.py`) removed that refusal, and the `api-tests-queue-backend` job runs the API suite on `queue`. The container, readiness and the admin actor routes choose by backend (#1682, #1600); so do the inference permits (#1588, D38) and `extractText`, which refuses a PDF that Marker or Docling would read (D41). A request that reached a Ray actor would start a default Ray through the actor handle, without the startup's loopback and dashboard settings: that is what the test looks for.
- **Why:** one switch for the processes that start Ray (the API, the MCP server, the Ray Serve launcher), so there is no second flag to keep in step; a deployment half-migrated stops at startup with the setting to fix, instead of joining a cluster it shouldn't or failing at the first request. An API on `queue` with no worker for a lane accepts uploads that stay `QUEUED`, with `/ready` green (#1736 is the alert).
- **Rejected:** accepting `ray` only until the dispatcher lands (the startup paths of `queue` couldn't be tested before then); ignoring `RAY_ADDRESS` with `queue` (it would hide a deployment half-migrated); a check per caller (two spellings of one condition drift apart); setting `FILE_FENCES=postgres` automatically with `queue` (it would silently override an explicit `FILE_FENCES=ray`, and every process would have to apply the same override for them to agree on where fences are).
- **Impact:** with the default nothing changes. The two defaults go together: `INDEXING_BACKEND` can only default to `queue` once `FILE_FENCES` defaults to `postgres` (#1581), or a default install refuses to start. With `queue` the container builds the queue dispatcher and a job service that reads `jobs` only (#1682). The queue worker (#1614) runs without Ray whatever the value. It reads the switch for one thing only: its sweeper fails the Ray tasks a switch left behind only with `queue`. It refuses the wrong fences, a missing key and local Whisper itself, in its own words, since changing `INDEXING_BACKEND` wouldn't let it start. The Helm chart, whose checks assume Ray (`ray.enabled` needs `RAY_ADDRESS` or Ray Serve, and more than one replica needs a Ray cluster), has yet to take the backend as an input.

## D33. A parser reads its queue job through a binding around the parse

**#1594**, `core/indexing/parsers/parse_job.py`. Status: taken.

- **Decision:** a `ParseJob` (job id, attempt, the stored `RemoteRef`, `save_remote_ref`, `cancel_requested`) is bound around the parse with `bind_parse_job` and read with `current_parse_job`, as parser progress is (`core/indexing/parsers/progress.py`). The remote-parsing engine refuses to run without one.
- **Why:** `DocumentParser.parse` takes the document only; a remote parse needs the job to resume a remote job after a crash and to see a cancel while it waits, which the worker today checks only between stages.
- **Rejected:** a `parse(document, job)` signature (every parser changes for one); job fields on `Document` (it is document data, handed to parser pools).
- **Impact:** the queue worker binds one around the parse stage. Remote parsing is not available on the Ray path or outside indexing.

## D34. Remote parsing's errors and codes

**#1594**, `core/utils/exceptions.py`, `core/utils/failure_kind.py`. Status: taken.

- **Decision:** `RemoteParseTimeoutError` (`remote_timeout`, retryable, charged), `RemoteInvalidResultError` (`remote_invalid_result`), `RemoteParseFailedError` (the provider's `retryable`: `dependency_unavailable`, else `unexpected`, its code kept in `error_reason`), `RemoteProviderBusyError` (a `429`, waited out), `RemoteParseCancelledError` (`cancelled`). Classified before the status rule, since their statuses are 5xx.
- **Why:** `RemoteTimeoutError` already names Ray's re-raised timeout (`services/workers/ray_utils.py`), and a remote wait is no `TimeoutError` of this process. A timeout is charged: a file that never finishes in time would otherwise retry for the whole dependency budget.
- **Rejected:** a public code for a provider's own non-retryable failure, until a client needs to tell it apart.
- **Impact:** the two new codes are documented with the callback codes when remote parsing is.

## D35. Which remote job a later attempt sees

**#1594**, `services/inference/parsers/remote/engine.py`. Status: taken.

- **Decision:** a remote job that failed or timed out is cleared from the row, so the next attempt submits anew; one whose parse was cancelled as a task (lease lost, shutdown) is kept and resumed; one that succeeded is kept, so an attempt retried for a later stage fetches its result again. After `gone`, the file is submitted again once per attempt, under `<job id>:<attempt>:<n>`. The wait's deadline counts from the first submission, across attempts. A ref of another provider is cleared.
- **Why:** a failed remote job read back would fail every attempt; an idempotent provider answering the first key could hand back the job it lost.
- **Impact:** a crash between `submit` and storing its id costs one more submission, never two parses indexed.

## D36. Remote parsing's bounds before the shared limiter

**#1594**, `services/inference/parsers/remote/engine.py`. Status: taken.

- **Decision:** at most `max_in_flight` remote jobs per process (a semaphore held from the submission to the fetched result). `submit` and `fetch_result` take `max_bytes`, so an adapter stops reading past it rather than after. Images are downloaded only from the hosts listed in settings, none by default, and not at all when nothing will caption them.
- **Why:** the shared limiter is not merged; a result read whole before its size is checked is the memory the cap is for.
- **Impact:** moving to the shared limiter needs a budget name for remote parsing there.

## D37. The orphan sweep judges a chunk by `indexed_at` and by what may still write its file

**#1431**, `services/storage/orphan_sweep.py`, `DocumentRepository.get_sweep_states`, `JobRepository.list_deleted_partitions`, `scripts/reconcile_catalog.py --sweep`. Status: taken.

- **Decision:** once older than an hour, a chunk is removed when its file has no catalog row, or when it is older than the file's catalog `indexed_at`, that time is over an hour old too (a replace may still be removing its old chunks), and the file has chunks at that time. For each page, one statement reads each file's row, unfinished jobs and fence rows; a file with a job or a fence is left alone. A fence expired for over an hour, on a file with no unfinished job, is deleted first; the report-only run counts it as deleted but writes nothing, and reports the chunks judged that way apart, as provisional: the removal would wait for a commit its holder has in flight. Chunks are deleted by the ids read. Deleted partitions that job rows still name are swept too. For now the sweep only reports.
- **Why:** task ids are random and only a queue commit writes `files.indexed_by_job`, so after a rollback a Ray replace leaves the old id and the current chunks would look stale; every commit writes `indexed_at` to both stores. The catalog commit checks a fence's holder, not its expiry. Two reads could see a job settled but not its row. Milvus gives every insert a new id, so the sweep needs no fence of its own and never makes an upload fail with a 409.
- **Rejected:** comparing task ids; holding the file's fence while deleting; scanning the whole collection for deleted partitions (every chunk, every pass); leaving the chunks older than the file's `indexed_at` out of a metadata update's write-back, which would update none of the chunks of a file with no chunk at its catalog time.
- **Impact:** files with no chunk at their catalog time (a backfilled `indexed_at`, older copies) and chunks newer than their row are only reported. A metadata update writes back every chunk it read: one that read the file's chunks before the deletion brings a removed chunk back, with the new metadata, until the next round removes it again. A sweep remembers its last 10,000 files, so its memory doesn't grow with the partition: Milvus returns the chunks of one write together. A deleted partition only ever copied into, or past job retention, is left to `reconcile_catalog.py --repair`. Still to come: calling the round, on an interval of its own and in one process at a time (`QueueSweeper` runs too often, and its lock covers only its own transaction), the setting that turns removal on, off by default, and the metrics.

## D38. Without Ray, each process takes its permits from its own limiter, with its share of each budget

**#1588** (5a-3), `services/inference/runtime.py`, `services/inference/concurrency_budgets.py`, `core/embeddings/embedder.py` `embedding_permits`. Status: taken.

- **Decision:** a process that runs without Ray (the queue worker, and the API and MCP server with `INDEXING_BACKEND=queue`) installs one `LocalConcurrencyLimiter` at startup (`use_concurrency_limiter`), before its container, and the calls listed below take their permits from it; with no limiter installed, they take them from the Ray actors as before. Chat's answer and its other LLM calls (contextualizing the question) take none, on either backend, so the limiter doesn't bound them. Each budget is `max(1, total // CONCURRENCY_LIMITER_PODS)`, the totals keeping their meaning across pods; a total below 1 stops the process at startup, before the division, so the minimum of one never makes such a setting usable: `llm_indexing` from `LLM_INDEXING_CONCURRENCY` (unset: `LLM_SEMAPHORE`), `llm_chat` from `LLM_SEMAPHORE`, `vlm` from `VLM_SEMAPHORE`, `embed_indexing` from `EMBEDDER_GLOBAL_CONCURRENCY` (unset: no limit); `stt` has none, so each speech-to-text endpoint keeps only its own bound (its Concurrency per worker, or `loader.transcriber.max_concurrent_chunks`), as with Ray. One setting per Deployment, not a per-budget share: an API pod mostly takes `llm_chat`, a worker pod the indexing budgets, so one divisor says it. The exception is `vlm`, which the API's `extractText` takes as well (it captions): each Deployment divides its own `VLM_SEMAPHORE`, so the two values add up at the endpoint, and the operator gives each Deployment its part. Contextualization and topic tags take a permit factory (`llm_permit=`, as `Summarizer` does) and a new permit for each call. Captions take `vlm` per image, inside the per-file bound; chat's map-reduce `llm_chat` per map call. Indexing's embedding requests take `embed_indexing` through a context variable that `embed_stage` sets around its call, and so does the embedder check a worker runs before each file's parse (`check_embedder`), which reaches the same endpoint: the embedders take a permit per batch request from it, and a query embedding, which never sets it, takes none. The embedding permits are looked up at each call, so an embedder built before the limiter still takes them.
- **Why:** the totals stay what an operator already sets: each budget bounds the pods that divide it, at full scale (the goal of IDX_05). The LLM budgets differ by backend: on Ray, indexing and chat's map-reduce share `LLM_SEMAPHORE`; on the queue, `llm_indexing` and `llm_chat` are separate, so with `LLM_INDEXING_CONCURRENCY` unset the endpoint can see up to twice `LLM_SEMAPHORE`, and the operator sets `LLM_INDEXING_CONCURRENCY` to lower the sum. The split is deliberate: an indexing batch must never hold the permits chat waits for. The chart and compose then set one number per Deployment. The single-use permits of the port rule out the reused semaphore objects the enrichers kept. The embedder splits its input itself, and the same client embeds queries: a context variable reaches each batch without a second embedder or a parameter on every `embed()`.
- **Rejected:** a share setting per budget (five numbers per Deployment to keep in step); passing the limiter through every stage (the caption stage and the parser dispatcher reach the runtime from deep inside; the Postgres limiter replaces the local one behind the same seam); an `embed(texts, permit=...)` parameter on the `Embedder` ABC (every implementation and fake changes, for a concern only indexing has); a wrapper embedder for indexing (it would bound the whole file's embed, not each batch); one `stt` budget from `loader.transcriber.max_concurrent_chunks` for every speech-to-text endpoint (two separately provisioned servers would throttle each other, and an endpoint's own Concurrency per worker above the pod's share would be cut without a word: a budget per endpoint needs the shared limiter, 5a-2).
- **Impact:** a Ray deployment changes nothing. The re-embedding of a copy across embedders (`file_operations.py`) and the embedder swap take no `embed_indexing` permit yet. With fewer pods running than `CONCURRENCY_LIMITER_PODS`, less of each budget is used (IDX_05 open question 5), until the shared limiter on Postgres (5a-2). The total holds only while no more pods run than the divisor counts: a share is fixed at startup, not a lease a new pod waits for, so in a rolling update the new pods take their shares while the old ones finish their calls. The divisor must therefore count the extra pods (`maxSurge`, and pods still stopping), or the overshoot lasts until the old pods have drained. The same goes for the `max(1, ...)` with more pods than permits (warned at startup). The shared limiter (5a-2) removes all three, since every pod then takes from one budget. The chart and compose don't set `CONCURRENCY_LIMITER_PODS` yet (5b).

## D41. Without Ray, `extractText` refuses a PDF that Marker or Docling would read

**#1720**, `services/workers/parsers/file_serializer.py`, `services/workers/parsers/parser_dispatcher.py` `PdfEngines`. Status: taken.

- **Decision:** `extractText` parses in the API process. With `INDEXING_BACKEND=queue` its dispatcher is built with `pdf_engines="none"`: a PDF whose loader is Marker or Docling is refused with 409 `PDF_LOADER_NEEDS_RAY`, before any conversion. An email with such a PDF attached is refused too, instead of coming back without the PDF's text. Every other file, and a PDF on another loader, is read as before; so is indexing, where a queue worker converts.
- **Why:** nothing that only Ray provides may be dropped without a word or fail with a Ray error (the rule of #1598). The refusal is per request, not at startup, because Marker and Docling are supported loaders on the queue: refusing them at startup would take them from indexing too. Local Whisper is refused at startup since no queue worker can run it either.
- **Rejected:** converting in the API process (each replica would load the models, on the GPU or on the CPU that answers chat); falling back to PyMuPDF (a scanned PDF would come back empty, with a 200); a queue job for `extractText` (it writes no file, so it has no catalog row, fence or `jobs` semantics, and the caller waits for the answer: a feature of its own if someone needs it).
- **Impact:** nothing changes with `ray`. A deployment on `queue` that needs `extractText` on PDFs sets `PDFLOADER` to `PyMuPDFLoader`, `DotsOCRLoader` or `OpenAILoader`, which also changes how PDFs are indexed.
