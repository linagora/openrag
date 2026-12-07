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

## D9. A failed job's upload is deleted where the job settles, unless a row references it

**#1428**, `indexer_pool` (#1472). Status: taken.

- **Decision:** at settle, with `SAVE_UPLOADED_FILES=true` and an unsuccessful task, the pool deletes the upload and its `.md` unless a catalog row references it.
- **Why:**
  - pre-flight failures and a lost worker lease never enter `process_file`'s failure path;
  - a job that fails after its catalog commit leaves an indexed file, whose original must stay;
  - no row references a failed upload, so deleting it after the fence is released is safe.
- **Rejected:** deleting it in `process_file`'s failure path, which misses those failures.
- **Impact:** a task cancelled while still queued never reaches the pool, so its upload stays until the orphan script removes it.

## D10. Originals are deleted only under `data_dir`, after a reference check

**#1428**, `services/storage/originals.py` (#1472). Status: taken.

- **Decision:** `OriginalsCleaner` deletes a path, with its `.md`, only if it resolves under `data_dir` (symlinks followed) and `referenced_sources` no longer names it. The `.md` is checked too, and a `.md` stays while its upload is referenced. If the check fails, the whole batch stays.
- **Why:** a copy keeps its source's `source`, possibly in another partition. The resolve keeps a bad path from reaching outside the data directory.
- **Impact:** since #1474 (closing #1003), an MCP `index_url` download is stored in `data_dir` like an upload, and deleted like one. A URL indexed before that kept its download in the node's temp directory, which is left alone.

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

## D13. The orphan script considers only uploads, and deletes nothing where the catalog knows none

**#1428**, `scripts/find_orphan_originals.py`, `services/storage/orphan_originals.py` (#1472). Status: taken.

- **Decision:**
  - it lists only files directly under `data_dir` named like an upload (`make_unique_filename`), with their `.md` copies, older than `--min-age-hours` (24 by default, at least 1);
  - `--delete` fails, deleting nothing, when no upload there is referenced, or while an indexing job created before the cutoff hasn't settled: a job's record doesn't name its file, and its upload has no row yet;
  - it deletes exactly the files it lists: a `.md` younger than the cutoff stays, even when its upload goes;
  - it isn't gated by `FILE_FENCES` (D11): an operator runs it on purpose, and listing is the default.
- **Why:** `data_dir` holds more than uploads, and the catalog stores paths as the API sees them. Run on the host, or against another database, every upload would look unreferenced.
- **Rejected:** a `--force` past that refusal. A catalog that really references no upload is rare, and the list shows what to remove by hand.

## D14. Partition fairness and the claim-latency gate

**#1431**, `claim_jobs` (#1540, 3b-2). Status: confirmed by Hedi, 2026-12-04.

- **Decision:** claim order is fair per `(lane, partition)`, not per uploader. Running jobs and the least-recently-served turn are counted within that key; a batch spreads its jobs across partitions before taking a second job from one partition. Require one-claimer p95 below 20 ms at 10k and 100k queued jobs, and 50 claimers with no duplicate claims or deadlocks and p95 below 250 ms, for limits 1 and 4.
- **Why:** a single account can submit many partitions, so user fairness does not protect the actual workload boundary. The `claimed_at` turn and partition indexes are supplied by the additive 3b-2 migration. Measurements are only meaningful at the final 3b head and must record corpus size, claim limit, concurrency, think time, PostgreSQL version, and window sizes.
- **Rejected:** restoring per-user claim order, making the 50-claimer result an unconditional 20 ms gate, or retaining stale measurements from the pre-partition algorithm.
- **Impact:** the benchmark remains a required follow-up at the final 3b head; this PR records the conditions and does not claim unobserved results.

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

## D15. A superseded replacement's staged upload is deleted by a sweep in each API process, only with `FILE_FENCES=postgres`

**#1431** (step 3b), `queue_superseded_uploads` (migration `ab304ea03541`), `services/workers/superseded_upload_cleanup.py` (#1521). Status: taken.

- **Decision:**
  - when a replace cancels older `QUEUED` replacements of the file (T11), the same transaction records each one's `object_key` in `queue_superseded_uploads`, unless the new job reuses that key. The migration backfills the supersessions already committed, keyed on `superseded_by`;
  - each API process runs a sweep every 30 s that leases up to 10 records (2 min lease, `SKIP LOCKED`), deletes each `originals/` or `uploads/` object, and drops the record; a failed delete retries once the lease expires. Other keys (`legacy/`, a `.md` sidecar) are dropped without deleting anything;
  - a record isn't leased while its object is in use: an unfinished queue job has the same key, a catalog row was indexed by a job with that key (`indexed_by_job`), or a catalog row's `source` is the path an `originals/` or `uploads/` key names under the resolved `data_dir`. A `legacy/` record isn't held back by its path: nothing deletes its object, and a record kept would refuse later jobs of that key;
  - the sweep starts only with `FILE_FENCES=postgres`, like every other deletion of originals (D11). Otherwise the records accumulate and the objects stay, as every original does then.
- **Why:** the superseded job never runs, so no settle deletes its upload (D9), and its key exists nowhere else once job history is purged. Deleting inside the enqueue transaction would run before it commits, or lose the key if the delete fails.
- **Rejected:** leaving the object to the orphan script (D13), which only knows `data_dir` uploads named like `make_unique_filename`, not object keys.
- **Impact:** with `FILE_FENCES=ray`, superseded uploads stay on disk until the setting changes; the sweep then deletes the backlog.
