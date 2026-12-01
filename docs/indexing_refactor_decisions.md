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
- **Since #1429:** the delete goes through the upload store. A `source` the store doesn't keep names no key (D14) and is left alone, and the filesystem store refuses a key whose path leaves `data_dir` through a symlink, so the rule holds without the cleaner resolving paths itself.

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
- **Since #1429:** a copy stores its own object of the original right after it reads the source's row, so the gap is that moment only: a delete in it leaves the copy on the source's `source`, which no longer names an object. A copy that fails before its row is written, or whose row the catalog refuses (a 4xx refusal raised before the COMMIT: quota, fence lost, embedder changed), deletes its object. One whose row write fails otherwise (a connection lost during the COMMIT, even one a layer wraps as a 5xx `OpenRAGError`) keeps it, since the row may be written: the orphan script removes it if no row names it.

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

## D14. A row's `source` names its object: no `object_key` field

**#1429**, `ObjectStore.source_for` / `key_for_source`, `object_keys.key_for_path`. Status: taken.

- **Decision:** the store maps a row's `source` to its key and back. With `fs`, `source` stays the file's path: `data_dir/originals/…` for a new upload, the old path for an older one, read as its `legacy/` key. Every reader (worker, `/static`, the originals cleaner, the markdown copy) goes from `source` to the key.
- **Why:** `source` is already protected (#713) and indexed for the reference check (#1472), and one value can't disagree with another. Older rows need no backfill, and a rollback still finds every file (D3).
- **Rejected:** an `object_key` stored next to `source`: a second key to protect in metadata, PATCH and copy, a new field on every Milvus chunk, and two values that must agree.
- **Impact:** with S3, a new upload's `source` is its key; the adapter maps older paths under `data_dir` to the keys they were copied to.

## D15. No filename on the stored object

**#1429**, `store_upload` (`api/dependencies/files.py`). Status: taken.

- **Decision:** an upload is stored with no object metadata. Its filename stays in the catalog row, where the download reads the "Save as" name.
- **Why:** the download looks the row up by partition and file id anyway, and with S3 a signed URL carries the name as a response parameter. Object metadata is capped at 640 bytes (D4): a long name, a non-ASCII one above all, would fail the upload with a 400 it doesn't get today. A rename through a metadata update would leave the object's copy stale.
- **Rejected:** the filename as object metadata.
- **Impact:** a bucket listing alone shows no names: the key holds the partition and file id (base64), the catalog the rest.

## D16. `/static` streams through the store, with its own range handling

**#1429**, `api/routers/user/download.py`. Status: taken.

- **Decision:** the route reads the file's catalog row (never the chunk), maps its `source` to a key and streams the object with `open_stream`, one byte range when asked, for every store. The type is guessed from the stored suffix, the one the file was parsed as; "Save as" takes the catalog filename, with that suffix added when the name lacks it (`report` sent as `application/pdf` is saved as `report.pdf`). The ETag is the SHA-256 when known (none for a file stored before the store).
- **Why:** one code path for the filesystem and for an S3 store that can't presign, through the port. Starlette's `FileResponse` needs a path, which another store doesn't have.
- **Rejected:** `FileResponse` on the filesystem only: two paths to test, and the route would build the path itself.
- **Impact:** like `FileResponse`, a malformed `Range` is 400 and one past the end 416. Several ranges now get the whole file instead of a multipart body, which `FileResponse` sent cut short (HTTP allows it; media players ask for one range), and there is no `Last-Modified`. An `If-Range` gets the range only with the strong ETag served: a weak tag, a date (no `Last-Modified` to match) or a file without an ETag gets the whole file, as RFC 9110 requires. A release from before this route serves a file uploaded after it under its stored name (`<upload id>.pdf`).

## D17. An S3 write is held until its SHA-256 is known, then sent

**#1429**, `S3ObjectStore.put_stream` (`services/storage/s3_object_store.py`). Status: taken.

- **Decision:** up to one part (8 MiB by default) the bytes stay in memory and go in one `PutObject`. Above that, they are spooled to the process's temporary directory while hashed, then uploaded in parts, with the SHA-256 in the object's metadata. The spool is deleted once sent, when the stream fails, or when the call is cancelled before the stream ends.
- **Why:** S3 fixes an object's metadata when its upload starts, and the SHA-256 `stat` returns is known only at the end of the stream. A reader then sees the object whole with its metadata, as on the filesystem.
- **Rejected:** parts sent while streaming, then the SHA-256 added by copying the object onto itself: a second write of every large object, and a moment without its SHA-256. Parts sent to a temporary key, then copied: the same second write, and temporary objects left by a crash.
- **Impact:** a large upload reaches the bucket only once received whole, and takes its size on the node's temporary disk, next to the request body the API already spools.

## D18. On S3, `/static` redirects to a signed URL only when asked

**#1429**, `api/routers/user/download.py`. Status: taken.

- **Decision:** with `S3_PRESIGN_DOWNLOADS=true`, the route checks access and that the object exists as before, then answers 302 to a URL signed for `S3_PRESIGN_TTL_SECONDS` (900 by default) with the type and `Content-Disposition` it would have sent, and `Cache-Control: private, no-store`. Off by default: the route streams as in D16. A store that signs no URL (the filesystem), or a signing error, is streamed too. URLs are signed for `S3_PRESIGN_ENDPOINT_URL` when set.
- **Why:** the endpoint the API reaches the store by is often one no browser reaches (`http://silo:9000`), and Chainlit's PDF viewer fetches with script, which needs CORS on the bucket. Neither is true of a default install, so the redirect is an opt-in. SigV4 signs the host, so the public endpoint has to be the one signed, not swapped in afterwards.
- **Rejected:** on by default; rewriting the host of a signed URL; a 307 (the request is a GET either way).
- **Impact:** the store's answer has no `X-Content-Type-Options: nosniff`. It comes from the store's origin, so an HTML file can't run script in the app's, and it stays an attachment. A deployment that proxies the bucket under the app's own origin sets the header at the proxy. Access is checked when the URL is signed: a membership removed later still reads the file until the URL expires.

## D19. A parser pool reads the upload by its key, on its own node

**#1429**, `services/workers/parsers/pooled_input.py`. Status: taken.

- **Decision:** the Marker, Docling and Whisper pools are handed a `PooledFile`: the upload's key with the dispatcher's local path. Every actor that reads the file takes its own local copy from the store (on the filesystem, the stored file itself): `MarkerPool` to count the pages, `DoclingPool` to check the PDF opens, each `MarkerWorker` for its pages, `DoclingWorker`, `WhisperActor` for a transcription or a language detection. The key goes along only when the path is the upload's local copy; a document derived from it (a converted `.doc`, an attachment) is still handed its path. The pools' names carry a protocol version (`MarkerPool-v2`, ...).
- **Why:** with S3 the dispatcher's copy is on its own node, and a pool may run on another. A named, detached pool of the previous release takes only a path, so a new name keeps a rolling deploy from handing it a key.
- **Rejected:** one copy shared by the actors of a parse (needs a disk every node sees, which is what the store removes); keeping a path when the store is the filesystem (two protocols for the pools).
- **Impact:** with S3, a PDF split in page chunks is downloaded by the pool, to count its pages, and once by each worker process that parses some of its chunks: the reads of an object that overlap in a process share one copy (`local_path`), which goes when the last of them ends. A worker parsing 7 chunks of a 38 MB PDF at once held 7 copies before that. Each copy is in the actor's temporary directory (`S3_TEMP_DIR`). A shared Ray cluster keeps the old pools until they are killed (upgrade notes).

## D20. The orphan script lists the store, and an object counts under each of its sources

**#1429**, `ObjectStore.list_objects` / `sources_for`, `services/storage/orphan_originals.py`. Status: taken.

- **Decision:** the port lists the objects under one key prefix (`originals`, `uploads`, `tmp`, `legacy`), with size and modification time, and names every `source` a row may record for an object: its own, and on S3 the `data_dir` path it was copied from. The orphan scan lists the configured store and counts an object as referenced when a row names any of them; `OriginalsCleaner` checks all of them again before deleting. On the filesystem an object has one source, so nothing changes there.
- **Why:** with `UPLOAD_STORE=s3` the scan walked `DATA_DIR`, which no longer holds the uploads, and a file copied into the bucket is named by its old path in the rows written before the switch (D14): a check on the key alone would take it for an orphan.
- **Rejected:** a listing of any key prefix (the filesystem would have to walk the whole `DATA_DIR`); rewriting old rows' `source` to the key (a migration over every chunk, which D14 avoids).
- **Impact:** the summary names the store (`store`: the directory or `s3://bucket`) instead of `data_dir`, and each orphan line carries its `key`. A listing reads the bucket one page of 1,000 keys at a time.

## D21. `file_url` is left out only for an upload known to be deleted

**#1429**, `original_may_be_kept` (`api/routers/user/source_links.py`). Status: taken.

- **Decision:** a chat source gets no `file_url` when its chunk's `source` maps to an `uploads/` or `tmp/` key: the upload of a `SAVE_UPLOADED_FILES=false` file, deleted once indexed, or a file read once. Any other `source` keeps its link, one the store can't map included.
- **Why:** the key tells it without I/O while the answer is built. A spreadsheet's chunks name only the file name, which maps to no key, yet `/static` serves them from the catalog row (D16): dropping the link for every unmapped `source` would take it from them.
- **Rejected:** a `stat` or a catalog read per source (one more round trip per answer); an `originals/` or `legacy/` key as the only kept case (the spreadsheets above).
- **Impact:** a file stored before this release with `SAVE_UPLOADED_FILES=false` (a path directly under `DATA_DIR`) still gets a link, which answers 404 once its upload is gone, as before. So does a spreadsheet uploaded with `SAVE_UPLOADED_FILES=false`.
