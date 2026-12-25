---
title: Environment Variable Configuration
---

# Overview
OpenRAG provides a large range of environment variables that allow you to customize and configure various aspects of the application. This page serves as a comprehensive reference for all available environment variables, providing their types, default values, and descriptions. As new variables are introduced, this page will be updated to reflect the growing configuration options.

:::note
This page is up-to-date with OpenRAG v2.0.0. Types and defaults are cross-checked against `conf/config.yaml` and the config loader. Authentication and SSO variables (`AUTH_MODE`, `OIDC_*`) are documented separately in the [OIDC guide](/openrag/documentation/oidc/).
:::

# Secrets

OpenRAG validates its credentials once, at startup, and **refuses to start** on any value
published in this repository — the dev defaults in `.env.example`, the placeholders in the
Helm chart, and the values used in the documentation and the test stacks. The same check
runs at `helm template` time for the chart's `values` secrets provider.

This exists because the common way a deployment ends up with a known credential is not a
weak choice but no choice at all: a template copied verbatim. So the example files ship
`__GENERATE_ME__` where a credential belongs, and one command fills them in:

```bash
python3 scripts/gen_env.py           # writes infra/compose/.env
python3 scripts/gen_env.py --check   # verify nothing is left unset
```

## What must be supplied

| Variable | Required | Notes |
|---|---|---|
| `AUTH_TOKEN` | Yes, unless using SSO | Bootstraps the admin user and guards the API. Minimum 12 characters. Leaving it unset enables the no-auth development mode only when `ALLOW_NO_AUTH=true`. |
| `POSTGRES_PASSWORD` | Yes | Minimum 12 characters. Compose fails closed without it; the chart reads it from `postgresql.auth.password`. |
| `CHAINLIT_AUTH_SECRET` | When the chat interface is enabled | Signs the chat session cookie. Minimum 12 characters; generate with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Rotating it invalidates live sessions. In the Helm chart the chat interface is off by default (`env.WITH_CHAINLIT_UI`). |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` | Compose only | Shared by the MinIO service and Milvus — both sides must match. `MINIO_SECRET_KEY` has a 12-character minimum. The Helm chart uses separate values for bundled MinIO (`minioCredentials.*`) or external S3 (`milvus.externalS3.*`). |
| `GRAFANA_ADMIN_PASSWORD` | When bundled Grafana is enabled | Minimum 12 characters. |
| `OIDC_CLIENT_SECRET`, `OIDC_TOKEN_ENCRYPTION_KEY` | SSO only | The identity provider sets the client-secret format. `OIDC_TOKEN_ENCRYPTION_KEY` must be a valid Fernet key; it has no generic 12-character minimum. See the [OIDC guide](/openrag/documentation/oidc/). |
| `HF_TOKEN` | When pulling gated model weights | |
| `API_KEY`, `VLM_API_KEY`, `EMBEDDER_API_KEY`, `RERANKER_API_KEY`, `TRANSCRIBER_API_KEY`, `WEBSEARCH_API_TOKEN` | Per integration | Set by the provider, so no length floor. Use the literal `EMPTY` for a local OpenAI-compatible server that requires no credential — that is the documented sentinel and is always accepted. |

`UVICORN_FORWARDED_ALLOW_IPS` is not a secret but belongs in the same conversation: it
must list your trusted proxies for session cookies and per-IP rate limits to behave
correctly behind a reverse proxy. See [FastAPI & Access Control](#fastapi--access-control).

## What will be refused

Any value this project publishes, matched case-insensitively — including the
`__GENERATE_ME__` marker itself — and any value shorter than 12 characters for the
variables marked with a minimum above. The canonical list lives in
`openrag/core/secret_policy.py`; the chart carries the same list and a unit test
fails the build if the two disagree.

The startup error names the variables at fault and never prints their values.

## Overriding the check

`ALLOW_INSECURE_SECRETS=true` downgrades secret-policy refusals to warnings during API startup and the Compose service preflights. Required credentials still need a value. The standalone `--check` continues to report policy violations as errors.
It is an opt-out, never an opt-in: an unset value means the check is enforced. Use it for
disposable development and CI stacks — the bundled API test stack sets it — and not in a
deployment that holds real data.

# Backend
## Indexer Pipeline
### Loaders
Openrag loads all files into a pivot markdown file format before proceeding to chunking. Some environment variables can be configured to customized this pipeline

#### General variables

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `IMAGE_CAPTIONING` | `bool` | `true` | If `true`, an LLM is used to describe images and convert them into text using a [specific prompt](https://github.com/linagora/openrag/blob/main/openrag/prompts/templates/image_captioning_tmpl.txt). Images in files are replaced by their descriptions. Remote images referenced by Markdown URLs are not fetched or captioned; their original links are retained. |
| `SAVE_MARKDOWN` | `bool` | `false` | If `true`, the pivot-format markdown produced during parsing (after image captioning) is saved next to the uploaded file as `<file>.md`. Remote Markdown image links are retained without captioning. Useful for debugging and verifying the correctness of the generated markdown. Page changes are marked with `<!-- page N -->`, and uncaptioned, non-remote images with an in-text placeholder are represented by their alt text (or `[Image]`). Only uploads OpenRAG stored itself (under `DATA_DIR`) get a copy, next to the file; a copy of a file made with `/copy` gets none, since it isn't parsed again. The copy is kept whatever `SAVE_UPLOADED_FILES` says. With the default `FILE_FENCES=ray`, nothing deletes it afterwards (deleting the file or its partition doesn't either), so turn the flag off once you're done. With `FILE_FENCES=postgres`, it is deleted with its file: when the file is deleted or replaced, when its partition is deleted, and when its job fails while `SAVE_UPLOADED_FILES` is `true`. |
|`SAVE_UPLOADED_FILES`|`bool`|`true`| When `true`, uploaded files are kept after indexing, under `DATA_DIR/originals/`. When `false`, an upload is stored under `DATA_DIR/uploads/` and deleted once its indexing job ends, failed or not. Chat answers still cite their sources then, but the original can no longer be downloaded: `/static` answers `404`, and since 2.3.8 a chat source carries no `file_url` for it. Chainlit then shows the source's passage, a PDF, image, audio or video source's included. With `FILE_FENCES=postgres`, a kept upload is deleted once no file uses it: when its file is deleted or replaced, when its partition is deleted, and when its job fails. A copy of the file gets its own original, so deleting either keeps the other's, unless the source is deleted just as the copy starts: the copy then names the source's original, which is gone. A copy of a file uploaded while this was `false` gets none and names that file's upload. A copy made before 2.3.8 shares its source's, which stays while either file does.|
| `CONTENT_DEDUPLICATION_ENABLED` | `bool` | `true` | Rejects a file when identical content already exists in the same partition. Set it to `false` when a test intentionally indexes duplicates. |
| `FILE_FENCES` | `str` | `ray` | Where the per-file fences live: `ray` or `postgres`. With `postgres`, one operation changes a file at a time (upload, replace, delete, metadata update, copy into it): an upload, replace, metadata update or copy of a busy file is refused with `409`; a delete of a file being indexed stops the indexing and wins, and a delete of a file being deleted or updated waits for it (up to 60 s, then `409`); an indexing task whose file was deleted meanwhile cannot write it back. See [Concurrent operations on one file](/openrag/documentation/api/#concurrent-operations-on-one-file). With `postgres`, uploaded files are also deleted with their file (see `SAVE_UPLOADED_FILES`). Set the same value on every API replica: a replica on `ray` doesn't take the fences, so a file it deletes can be written back by a task the others started. Not yet meant for production. |
| `INDEXING_BACKEND` | `str` | `ray` | Which runtime indexes files: `ray`, the Ray worker actors, or `queue`, jobs in Postgres run by queue workers. Since 2.3.8, which refuses `queue` at startup; `queue` is available since UNRELEASED. It starts no Ray, and needs a queue worker for each lane in use: see [the upgrade notes](/openrag/documentation/upgrading/#openrag-unreleased-indexing-without-ray). With `queue`, the startup refuses Ray Serve (`ENABLE_RAY_SERVE` on) and any `RAY_ADDRESS`, which belong to the Ray backend, a `FILE_FENCES` other than `postgres`, `LocalWhisperLoader` for any audio format (see `AUDIOLOADER`), and, since UNRELEASED, a missing or invalid `INDEXING_SECRETS_KEY`. `/ready` then checks that the `jobs` table can be read instead of Ray, and `GET /actors/` lists no actors. Read once at startup: changing it means restarting every process. Never run a process on `queue`, a worker or an API replica, next to an API still on `ray`: it fails that API's Ray tasks 5 minutes after their last status change, even while they run if that API has `FILE_FENCES=ray`. No startup check sees the mix. Switching, since UNRELEASED: from `ray` to `queue`, stop uploads and let the Ray tasks finish first; any Ray task whose last status change is over 5 minutes old, that is still unfinished and whose worker no longer renews its file's fence (with `FILE_FENCES=postgres`, up to 2 minutes after it stopped; with `ray` there is no such sign, so a task still running is failed too) is failed by the queue sweeper, which also gives back its fence, slot and content claim (a task that stopped just after saving its file is failed too, as after a restart on `ray`: check whether the file is there before sending it again). Such a task's upload stays in storage, even with `SAVE_UPLOADED_FILES=false`. Since UNRELEASED, the sweeper sends such a task its `"error"` callback (`dependency_unavailable`, retryable), with its token if the API that dispatched it had `INDEXING_SECRETS_KEY` set and the queue runs with that same key (see that variable); a task dispatched by an earlier release has no callback kept, sends none, and its client has to poll. Back from `queue` to `ray`, the API logs an error with the count of jobs still waiting in a lane, and an admin fails them with `POST /queue/fail-unserved`, which needs the `INDEXING_SECRETS_KEY` the queue ran with on the API (another valid key is not detected: the callbacks then go out without their token), and answers how many it failed, how many remain, and whether it looked at all of them (`complete`: when `false`, call it again). The uploads of the jobs it failed are deleted only by an API with `FILE_FENCES=postgres`. A job that already committed its file is left queued: until it ends, that file refuses a replace, a metadata update and a copy into it with `409`, as long as every API replica keeps `FILE_FENCES=postgres`: with `ray` they are accepted. Run a queue worker for its lane, `python -m di.indexing_worker --lane <lane>`, with `FILE_FENCES=postgres`, the queue's `INDEXING_SECRETS_KEY` and `AUDIOLOADER=OpenAIAudioLoader` set for that process (it refuses to start without them, or with the default `LocalWhisperLoader`, even on `ray`), until `remaining` is `0`, stop it with SIGTERM, wait for it to exit (and 90 s more if it was killed), then call the route again to check that `remaining` is still `0`. The worker ends the job, but doesn't remove what a replaced version left. Deleting the file ends the job too. |
| `PDFLOADER` | `str` | `PyMuPDFLoader` | PDF parsing engine. `PyMuPDFLoader` (default) is a lightweight, fast, CPU-friendly backend for searchable PDFs. Switch to `MarkerLoader` for OCR / scanned documents, complex layouts and embedded images (heavier; GPU-friendly). Other options: `DoclingLoader`, `DotsOCRLoader`. Since UNRELEASED, with `INDEXING_BACKEND=queue`, `MarkerLoader` and `DoclingLoader` run in the indexing workers only: `extractText` (`POST /v1/tools/execute`) answers `409` for a PDF, or an email with a PDF attached. |
| `PARSE_TIMEOUT` | `int` | `3600` | Outer wall-clock bound (in seconds) for a single file's parse stage, whichever loader runs it. Marker and Docling self-limit via their own timeouts, but `PyMuPDFLoader` has none — this bound stops a wedged parse from stalling indexing: the file fails and is reported instead. |
| `INDEXING_CALLBACK_ALLOW_PRIVATE_URLS` | `bool` | `false` | Development-only escape hatch for the upload `callback_url`. By default, literal localhost, private, link-local, and reserved addresses are refused. DNS hostnames are not resolved by this check. Set it to `true` only in a dev stack whose callback target is a local instance (e.g. `http://cozy.localhost:8080`). Non-`http(s)` schemes stay rejected either way. |

:::caution
`PyMuPDFLoader` (the default) is a lightweight PDF loader that cannot process non-searchable (image-based) PDFs and does not extract or handle embedded images. Set `PDFLOADER=MarkerLoader` when you need those.
:::

#### Excel workbook ingestion

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `XLSX_BATCH_SIZE` | `int` | `10000` | Positive number of data rows per parser batch for `.xlsx` and `.xlsm` workbooks. The rendered batch byte limit can flush a batch earlier. This is independent of the chunk token budget. |
| `XLSX_CHARTS` | `str` | `full` | Charts in workbooks: `full` indexes every chart with its data, including data plotted from hidden worksheets; `without_hidden_data` indexes every chart but leaves out values, labels, names, titles and text boxes read from hidden worksheets, rows or columns; `off` reads no chart (worksheet text boxes are still indexed). |

Set archive, worksheet, cell, and batch byte limits through `loader.xlsx_limits` in YAML; there are no individual environment-variable overrides for these limits. Unknown limit names, non-integer values, and non-positive values are rejected. Rows waiting for their table's turn in the single worksheet pass use memory first, then a temporary file in the standard `TMPDIR`; a read-only or full `TMPDIR` only makes large worksheets fall back to slower per-table reads, never changes what is indexed. Header selection is automatic per table; the former `XLSX_HEADER_ROW` and per-sheet header settings are no longer supported.

See the [XLSX ingestion guide](/openrag/documentation/xlsx_ingestion/) for table detection, charts, formula handling, hidden content, and default safety limits.

#### PDF Loader
##### PyMuPDF Loader Configuration
These settings apply wherever PyMuPDF parses a PDF during indexing — the default `PyMuPDFLoader`, and a preset whose parsing strategy is `pymupdf` whatever `PDFLOADER` says — and during indexing only: the API's direct-extract path always parses on a single thread. With nothing set, parsing runs one PDF at a time on a single thread per indexer worker, as before.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `PYMUPDF_POOL_SIZE` | int | 1 | PDFs one indexer worker parses at once; minimum `1`. PyMuPDF is not thread-safe, so above `1` each parse runs in its own child process (about 60 MiB of `VmData` before it parses anything, about 80 MiB inside a Ray worker). A child uses more while it parses: up to what the largest single parse needs, which a JPEG 2000 image can dominate, since it is decoded whole (a child peaked at about 775 MiB RSS on one 8000×6000 image). After each parse it succeeds at, or fails at for another reason than memory or, under `PYMUPDF_PARSE_MEMORY_LIMIT_MB`, an unreadable JPEG 2000 image, a child empties MuPDF's cache and, on glibc, returns freed memory to the system. That brings its RSS back near its baseline, but not always its `VmData`, which is what `PYMUPDF_PARSE_MEMORY_LIMIT_MB` counts: measured after a 60-page PDF of large images, RSS fell from 349 MiB to 84, but `VmData` only from 333 to between 224 and 282, varying from run to run; after one large JPEG 2000 image, `VmData` was back at 75. Measured on a 300-page PDF, 4 parses ran about 3.5x faster with `4` than with `1`. Each indexer worker runs its own pool, so a node runs up to `RAY_POOL_SIZE` × this many children. |
| `PYMUPDF_PARSE_MEMORY_LIMIT_MB` | int | 0 | Ceiling on what one PyMuPDF child may allocate (`RLIMIT_DATA`), so an oversized PDF fails on its own instead of OOM-killing the worker and every file sharing it. That file fails at once with a `MemoryError` naming this setting, and its child is replaced before the next parse. A JPEG 2000 image that fails under the ceiling is reported the same way when OpenJPEG logs that it ran out of memory, and the error adds that the image is damaged if a higher limit does not help: a damaged image whose header declares more than the ceiling runs out of memory before decoding reaches the damage. When OpenJPEG logs nothing about memory, the error says the image is either over the ceiling or damaged (if the file still fails with the ceiling off, it is damaged), and its child is replaced as well. A damaged image under the ceiling therefore gets that hedged error, and costs a child. `0` disables it; setting it moves parsing into a child process even at `PYMUPDF_POOL_SIZE=1`. It bounds the child's **whole** memory, imports included: each child logs that baseline when it starts (at its slot's first parse, and again whenever it is replaced), refuses a value at or below it, and warns when less than 128 MiB is left above it. The child opens the PDF from disk rather than receiving a copy of it, so the file is not held in memory up front; what MuPDF builds while parsing still counts, and so does the cleaned copy a retry on a malformed PDF writes out. Parsing can then use up to `RAY_POOL_SIZE` × `PYMUPDF_POOL_SIZE` × this value. |
| `PYMUPDF_MAX_TASKS_PER_CHILD` | int | 20 | Parses a PyMuPDF child handles before it is replaced, releasing memory it does not hand back. `0` keeps each child for the worker's lifetime. Used only when parsing runs in child processes. |

##### Marker Loader Configuration
These settings apply when `MarkerLoader` is selected (`PDFLOADER=MarkerLoader`; the default is `PyMuPDFLoader`). It can be configured using the following environment variables:

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `MARKER_POOL_SIZE` | int | 1 | Number of workers (typically 1 worker per cluster node) |
| `MARKER_MAX_PROCESSES` | int | 2 | Number of subprocesses <-> Number of concurrent PDFs per worker (to increase depending on your available GPU resources)|
| `MARKER_MAX_TASKS_PER_CHILD` | int | 20 | Number of tasks a child (PDF worker) has to process before it gets restarted to clean up memory leaks |
| `MARKER_TIMEOUT` | int | 3600 | Timeout in seconds for marker processes |
| `MARKER_PDFTEXT_WORKERS` | int | 1 | Deprecated and ignored since OpenRAG 2.3.2: Marker runs pdftext with one worker, inside the Marker child, and logs a warning when this is set above 1. Remove it. |
| `MARKER_PARSE_MEMORY_LIMIT_MB` | int | 0 | Ceiling on what one Marker child may allocate (`RLIMIT_DATA`), so a single oversized parse raises `MemoryError` in that child instead of OOM-killing the pod. The file then fails at once, without retries, with a `MemoryError` that names this setting. `0` disables it. Bounds the child's **whole** memory — torch and Marker's startup included — so it must sit well above the child's baseline; each child logs that baseline at startup (with or without a limit), and warns when the headroom is too small. Each chunk then logs `Marker chunk memory` with the child's `vmdata_before_mb`, `vmdata_peak_mb` (sampled every 0.2 s) and `vmdata_after_mb`: run the deployment's own files without a limit and set it well above the highest `vmdata_peak_mb`. With page chunking on, each chunk runs under the same per-child bound; the limit is set once per child and persists across chunks until that child is restarted (`MARKER_MAX_TASKS_PER_CHILD`). The ceiling is per process: Marker runs pdftext inside the child, so it bounds a chunk's whole parse. Measure per deployment before enabling. |
| `MARKER_MAX_PAGE_MEGAPIXELS` | float | 16 | Largest page, in megapixels, a Marker child renders at its usual 192 dpi. Marker renders every page of a chunk twice before parsing it, at 96 and 192 dpi, at the size the PDF's page box declares, so a scan whose box says one point per pixel renders at about 180 MB a page. A chunk whose largest page would go over this is rendered at a lower dpi, both renders keeping their ratio, so that page renders at this size; the other pages of the chunk get the same dpi. The dpi never goes below 72 (one pixel per point): a page larger than this many megapixels even at 72 dpi renders above it, with a warning in the logs. At 16, a chunk whose pages are all A2 or smaller is untouched. `0` disables it. |
| `MARKER_MAX_IMAGE_MB_PER_DOCUMENT` | int | 512 | 2.3.8: Image MiB one PDF parsed with Marker keeps for captioning. A split PDF's page ranges each send back their images, which wait in memory until the last range completes. Ranges are counted as they complete: once the next range's images would go over this, that range's images are dropped at once, with their references in its text, not captioned, and the file is marked degraded at `caption`; its whole text is still indexed, in page order. An image Marker could not encode counts at 4 bytes a pixel. The file logs one warning with the images dropped and the bytes kept. This bounds the image bytes one PDF keeps, not Marker's memory: the page ranges being converted use more, and each PDF converted at the same time has its own budget. `0` keeps every image. |
| `MARKER_CHUNK_SIZE` | int | 10 | Split large PDFs into chunks of this many pages for parallel processing across workers. Use <= 0 to deactivate chunking. |

:::note[Page chunking with `MARKER_CHUNK_SIZE`]
Enabling page chunking allows processing large PDFs **significantly faster** by dispatching page ranges to all available workers in parallel rather than sending the entire file to a single worker. The main benefit is the ability to safely scale `MARKER_MAX_PROCESSES` without risking OOM.

It also **reduces per-worker GPU memory spikes** on large files. With a reasonable chunk size (around 10 pages), spikes are shorter and lower, making it safer to run more concurrent workers. See `tests/load/marker/marker_page_chunking.md` for measured results.

**NB:** Consider increasing `MARKER_MAX_TASKS_PER_CHILD` when using page chunking, as worker utilization increases significantly and you may observe frequent subprocess restarts with the default value.
:::



##### Docling Loader Configuration
These settings apply when `DoclingLoader` is selected (`PDFLOADER=DoclingLoader`):

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DOCLING_POOL_SIZE` | `int` | 1 | Number of Docling worker actors in the Ray pool |
| `DOCLING_MAX_TASKS_PER_WORKER` | `int` | 2 | Maximum number of PDFs processed concurrently per Docling worker |
| `DOCLING_NUM_GPUS` | `float` | 0.01 | Fraction of a GPU reserved per Docling worker in Ray's resource accounting |
| `DOCLING_DOCUMENT_TIMEOUT_RATIO` | `float` | 0.9 | Share of the shorter of `docling_timeout` and `parse_timeout` after which Docling stops a conversion itself. The rest is headroom, so that it normally stops, and frees its GPU, before those two timeouts give up on the file. Docling checks the limit only between batches of pages: a conversion can run one batch past it, and a page stuck in a model call is not interrupted. The file then fails with a timeout error rather than being indexed from the pages done so far. Must be above 0 and below 1. |

##### OpenAI-Compatible OCR Loader Configuration

Modern OCR pipelines increasingly rely on VLM-based OCR models (such as *DeepSeek OCR*, *DotsOCR*, or *LightOn OCR*) that convert PDF pages into images and feed them into vision-language models with specialized prompts.  
This loader integrates that workflow by exposing an OpenAI-compatible API that accepts PDF image pages and returns structured text produced by the OCR-VLM model in Markdown.

The parameters below configure how the OCR loader communicates with the model server, handles retries, manages concurrency, and controls model sampling behavior.

| Variable | Type | Default | Description |
|----------|--------|---------|-------------|
| `OPENAI_LOADER_BASE_URL` | `string` | `http://openai:8000/v1` | Base URL of the OCR loader (OpenAI-compatible endpoint). |
| `OPENAI_LOADER_API_KEY` | `string` | `EMPTY` | API key used to authenticate with the OCR service. |
| `OPENAI_LOADER_MODEL` | `string` | `dotsocr-model` | OCR VLM model to use (e.g., DotsOCR, DeepSeek OCR, LightOn OCR). |
| `OPENAI_LOADER_TEMPERATURE` | `float` | `0.2` | Sampling temperature. Lower values produce more deterministic OCR results. |
| `OPENAI_LOADER_TIMEOUT` | `int` | `180` | Maximum request duration (in seconds) before timing out. |
| `OPENAI_LOADER_MAX_RETRIES` | `int` | `2` | Number of retry attempts for failed OCR requests. |
| `OPENAI_LOADER_TOP_P` | `float` | `0.9` | Nucleus sampling parameter that limits generation to the top-p probability mass. |
| `OPENAI_LOADER_CONCURRENCY_LIMIT` | `int` | `20` | Maximum number of OCR requests processed concurrently. Useful for multi-page PDF workloads. |
| `OPENAI_LOADER_ENABLE_THINKING` | `bool` | unset | Optional chat-template control for OCR VLM models that support `enable_thinking`; leave unset for Mistral tokenizers, set `false` to suppress Qwen-style reasoning traces. |

:::note[Information]
This feature is currently experimental. Docker server configurations are available in [extern/ocr_vlm_servers](https://github.com/linagora/openrag/tree/main/extern/ocr_vlm_servers) and can be deployed using standard Docker Compose commands.
:::

#### Audio Loader
OpenRAG provides two deployment options for audio transcription, configurable via the `AUDIOLOADER` environment variable:

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `AUDIOLOADER` | `str` | `LocalWhisperLoader` | Specifies the audio loader implementation. Options: `LocalWhisperLoader` (bundled Whisper service) or `OpenAIAudioLoader` (external OpenAI API). `LocalWhisperLoader` transcribes on Ray, so `INDEXING_BACKEND=queue` and the queue workers refuse to start with it: they need `OpenAIAudioLoader`. |

##### Local Whisper Loader ( `LocalWhisperLoader` )
For local whisper loader, here are the options to use

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `WHISPER_MODEL` | `str` | `base` | The whisper multilingual model to use depending on [available resources](https://github.com/openai/whisper?tab=readme-ov-file#available-models-and-languages). Other options: `base`, `small`, `large`, `large-v3`, etc. |
|`WHISPER_N_WORKERS`| `int` | 2 | Number of whisper workers|
| `WHISPER_CONCURRENCY_PER_WORKER` | `int` | 2 | Maximum number of audio transcription tasks processed concurrently by each Whisper worker. |
| `WHISPER_NUM_GPUS` | `float` | 0.01 | Fraction of a GPU reserved per Whisper worker in Ray's resource accounting. |

##### OpenAI-compatible audio Loader ( `OpenAIAudioLoader` )
The `OpenAIAudioLoader` option can use any OpenAI-compatible transcription service. Configure its URL, credentials, and model with **`TRANSCRIBER_BASE_URL`**, **`TRANSCRIBER_API_KEY`**, and **`TRANSCRIBER_MODEL`**.

On first startup, these values seed the default **STT** endpoint in the Admin UI's **Model Endpoints** page. Once an STT endpoint is saved, it is the editable source for `OpenAIAudioLoader`: use it to change the OpenAI-compatible `/v1` URL, model, API key, timeout, concurrency, optional language hint, and non-secret provider request options for MOSS, Whisper, or another compatible provider. No OpenRAG restart is required: direct extraction reloads the endpoint before each audio request, and indexer workers refresh it within one minute. The transcription endpoint must implement `/audio/transcriptions`.

The audio is automatically segmented into chunks using silence detection, then transcribes these chunks in parallel for optimal speed and accuracy.

:::tip[Whisper deployment as vLLM server]

Using this option, one can also deploy whisper locally as an openai-compatible service using **`vLLM`**. For that, set the `TRANSCRIBER_COMPOSE` variable as follows.

```bash
# .env

## To deploy whisper as an external openai-compatible service
TRANSCRIBER_COMPOSE=extern/transcriber.yaml
```
:::

Here are some other variables related to openai-compatible endpoint.

<div style="overflow-x: auto; max-height: 500px; overflow-y: auto;">

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `TRANSCRIBER_BASE_URL` | `str` | `http://transcriber:8000/v1` | Base URL for the transcriber API (OpenAI-compatible endpoint). |
| `TRANSCRIBER_API_KEY` | `str` | `EMPTY` | Authentication key for transcriber service requests. |
| `TRANSCRIBER_MODEL` | `str` | `openai/whisper-large-v3-turbo` | Model identifier exposed by the transcription endpoint. |
| `TRANSCRIBER_MAX_CONCURRENT_CHUNKS` | `int` | `20` | Per-worker concurrency for the initial STT endpoint seed and the fallback when no saved STT endpoint is available. For a saved endpoint, set **Concurrency per worker** in **Admin UI → Model Endpoints**. |
| `TRANSCRIBER_TIMEOUT` | `int` | `3600` | Maximum duration in seconds allowed for a single transcription request. |
| `TRANSCRIBER_DIRECT_UPLOAD_SUFFIXES` | `str` | `.wav\|.flac\|.ogg\|.mp3\|.mp4\|.m4a\|.webm\|.mpeg\|.mpga` | Pipe-delimited list of audio file suffixes uploaded to the transcriber as-is (no WAV conversion). Other formats are re-encoded to WAV before upload. Trim this list when your transcriber backend (e.g. vLLM/libsndfile) only accepts a subset. |
| `USE_WHISPER_LANG_DETECTOR` | `bool` | `true` | When enabled, uses a local Whisper-based language detector to identify the source audio language before transcription. It runs on Ray, so `INDEXING_BACKEND=queue` and the queue workers ignore it: the language is the one set on the STT endpoint in **Admin UI → Model Endpoints**, or the endpoint detects it. |
| `TRANSCRIBER_PORT` | `int` | `8002` | Host port the **bundled** vLLM Whisper service (`TRANSCRIBER_COMPOSE=extern/transcriber.yaml`) is published on (maps to container port 8000). Only read once you uncomment the `ports:` mapping in that compose include — by default the service is reachable over the Docker network only. |

</div>

:::tip[MOSS-Transcribe-Diarize with vLLM]

`OpenMOSS-Team/MOSS-Transcribe-Diarize` uses this same endpoint and produces timestamped, speaker-labelled text, so no new OpenRAG loader is needed. Set `AUDIOLOADER=OpenAIAudioLoader`, point the STT endpoint at the vLLM server, and use the model name advertised by `/v1/models`. For example, when vLLM is started with `--served-model-name moss-transcribe-diarize`, enter `moss-transcribe-diarize` rather than the Hugging Face repository ID. Set `USE_WHISPER_LANG_DETECTOR=false` when you do not need the local Whisper language detector.

For a MOSS server bound to `127.0.0.1:8001`, use `http://127.0.0.1:8001/v1` only when OpenRAG runs on that host. A containerized OpenRAG needs a host-reachable address such as `http://host.docker.internal:8001/v1` (plus Docker's host-gateway mapping on Linux). Match each OpenRAG worker's saved **Concurrency per worker** to the vLLM capacity. An endpoint configured with `--max-num-seqs 1` must be used by exactly one OpenRAG worker; increase `--max-num-seqs` before sharing that endpoint across multiple workers. `TRANSCRIBER_MAX_CONCURRENT_CHUNKS` only controls the initial seed and fallback.

The bundled transcriber image is pinned for Whisper and predates MOSS support. Serve MOSS with the vLLM build specified by the model authors, then use it as the external transcription endpoint. Its advanced STT request options are sent unchanged to vLLM, so configure an appropriate output-token budget and deterministic JSON output on the endpoint. Manage instructions in **Admin UI → Prompt Library → Transcription**, then select the STT endpoint and instruction in **Admin UI → Presets → Indexation → Parsing**. Each partition uses its assigned indexation preset; leaving either selection at its default follows the global endpoint or ASR prompt. Direct extraction (`/extract`) has no partition and always uses the global endpoint and default ASR prompt. Changes apply to the next transcription without a restart. OpenRAG leaves the default ASR prompt empty so Whisper, MOSS, and other providers keep their native behavior.

On a deployment dedicated to MOSS, you can paste an instruction like this into the Prompt Library:

```text
Transcribe the audio exactly in the original spoken language.

Output text only. Never output timestamps, timecodes, or durations.
When multiple speakers are clearly present, prefix each speech segment with
[S01], [S02], [S03], and keep the same ID for the same speaker.

Preserve the original language and wording. Do not translate, summarize,
paraphrase, correct, or invent missing words.
```

For a MOSS model, **Admin UI → Model Endpoints** offers an optional **Speaker-aware MOSS transcript** setting. It removes boundary timecodes when the response is unambiguously recognized as a supported MOSS transcript and keeps labels only when more than one speaker is present. Ambiguous responses are preserved unchanged to prevent content loss. This also works with served-model aliases and is never sent to the provider.

Add hotwords only when they are relevant to your own deployment. They bias recognition vocabulary and should not be part of OpenRAG's global default. When adding hotwords or a format instruction, include the desired timestamp and speaker-label format in the prompt as well.
:::

:::note[About whisper with vLLM and language detection]
As noted in [this PR](https://github.com/linagora/openrag/pull/134), vLLM's Whisper implementation could mis-detect the language and output English regardless of the source audio. For details, see [this vLLM issue](https://github.com/vllm-project/vllm/issues/14174).

This bug was fixed in **vLLM v0.17.0** ([PR #34342](https://github.com/vllm-project/vllm/pull/34342)). If you are running a vLLM version **older than v0.17.0**, set `USE_WHISPER_LANG_DETECTOR=true` to work around the issue: OpenRAG will use a local Whisper-based language detector to identify the source language and pass it explicitly to the transcription endpoint.

If your deployment already uses vLLM ≥ v0.17.0, you can safely set `USE_WHISPER_LANG_DETECTOR=false` to skip the local detection step.

The default OpenRAG transcriber stack now ships with **vLLM v0.19.1**, which includes the fix.
:::

### Chunking

| Variable               | Type | Default              | Description |
|------------------------|------|----------------------|-------------|
| `CHUNKER`              | `str`  | structured_section   | Defines the chunking strategy: `structured_section` or `recursive_splitter`. |
| `CONTEXTUAL_RETRIEVAL` | `bool` | true                 | Enables contextual retrieval to chunk context, a technique introduced by Anthropic to improve retrieval performance ([Contextual Retrieval](https://www.anthropic.com/news/contextual-retrieval)) |
| `CHUNK_SIZE`           | `int`  | 512                  | Target size of each chunk, in **tokens** — counted with the LLM tokenizer (`tiktoken` `cl100k_base` when the LLM is unreachable), not in characters. |
| `CHUNK_OVERLAP_RATE`   | `float`| 0.2                  | Fraction of `CHUNK_SIZE` replayed between consecutive chunks. Applies to `recursive_splitter` only — `structured_section` forces overlap to 0. |
| `CONTEXTUALIZATION_TIMEOUT` | `int` | 120 | Timeout in seconds for individual chunk contextualization LLM calls. Prevents long-running contextualization tasks from blocking the system. |
| `MAX_CONCURRENT_CONTEXTUALIZATION` | `int` | 10 | Maximum number of concurrent chunk contextualization tasks. Limits parallel LLM requests to prevent CPU exhaustion during batch indexing. |

After files are converted to Markdown, only the **text content** is chunked.
**Image descriptions and Markdown tables are not chunked.**

**Chunker strategies:**

* **`structured_section`** *(default)*: Cuts on the document's own structure instead of on character separators. It detects headings (Markdown `#`, plus keyword headings such as `Titre` / `Chapitre` / `Section`) and leaf units (e.g. `Article L110-1`) by matching line content, keeps each leaf atomic, greedily packs consecutive short leaves up to `CHUNK_SIZE`, and prepends the heading path so every chunk is self-describing at retrieval time. A numbered figure or table caption (`Table 2. …`, `Figure 1.1: …`) sitting directly above or below a table or image description is moved to the head of that block, and repeated on every piece of a split table. Overlap is always 0 — leaves are atomic, so replaying a tail would only duplicate whole sections, and `CHUNK_OVERLAP_RATE` is therefore ignored by this strategy. Best for structured documents (legal codes, standards, reports, technical manuals).
* **`recursive_splitter`**: Uses hierarchical text structure (sections, paragraphs, sentences). Based on [RecursiveCharacterTextSplitter](https://docs.langchain.com/oss/python/integrations/splitters/index#text-structure-based), it preserves natural boundaries whenever possible while keeping chunks within `CHUNK_SIZE`, and replays `CHUNK_OVERLAP_RATE` of each chunk into the next. A single table row or image caption is never split, so it can go over. Standalone tables and oversized image descriptions are emitted in the document's reading order, as their own chunks, without welding the prose around them. Every chunk of a named file contains a `[Source: <filename>]` line, counted in `CHUNK_SIZE` (a name is shortened to take at most half of it), so a question that names a file can find it; files indexed before this was added can get it from [a script](/openrag/documentation/milvus_migration/#add-the-filename-to-chunks-already-indexed), without re-indexing. Set `CHUNKER=recursive_splitter` for unstructured prose.

### Embedding
Our embedder is **OpenAI-compatible** and runs on a **VLLM** instance configured with the following variables:

| Variable | Type | Default | Description  |
|----------|------|---------|--------------|
| `EMBEDDER_MODEL_NAME` | `str` | Qwen/Qwen3-Embedding-0.6B | HuggingFace Embedding model served by VLLM .i.e `Qwen/Qwen3-Embedding-0.6B` or `jinaai/jina-embeddings-v3`. **Upgrading from 2.2.x under Docker Compose:** the default was `jinaai/jina-embeddings-v3`. If your `.env` does not set this variable, set it to the model your data was indexed with **before** upgrading, since changing the model needs a reindex. Without it the vLLM container serves Qwen while the saved endpoint still asks for jina: every embedding call fails and `/ready` reports `checks.embedder: unavailable`. `MODEL_ENDPOINT_SYNC_ON_BOOT=true` does not get around this: the sync refuses to move an endpoint that holds indexed files to another model and logs a warning. The legacy `EMBEDDING_MODEL`, when set, takes precedence over this variable. The Helm chart has defaulted to Qwen since before 2.2.x; there the embedder's model is `vllm.embedderModelName` together with the embedder entry of `vllm.servingEngineSpec.modelSpec`, which an override must restate in full.|
| `EMBEDDER_BASE_URL` | `str` | http://vllm:8000/v1 | Base URL of the embedder (OpenAI-style).|
| `EMBEDDER_PROVIDER` | `str` | vllm | Client for the embedder: `vllm` for any OpenAI-compatible server with a `GET /models` route, `ollama`, or `tei` for Hugging Face text-embeddings-inference, which has none (its readiness probe then checks `/health` rather than the model name). It sets the env-seeded endpoint's vendor (`extra.implementation`). With `MODEL_ENDPOINT_SYNC_ON_BOOT=true`, a set value can update an env-managed vendor, subject to the indexed-data and swap checks. When unset, the saved vendor is kept. |
| `EMBEDDER_API_KEY`  | `str` | EMPTY | API key for authenticating embedder calls.|
| `EMBEDDER_EXTRA_ARGS` | `str` | (empty) | Extra `vllm serve` flags appended to the **bundled** vLLM embedder's command (`vllm-gpu` / `vllm-cpu` in `infra/compose/docker-compose.yaml`). They come after the built-in flags, so repeating one overrides it, e.g. `--gpu_memory_utilization 0.1`. |
| `MAX_MODEL_LEN` | `int` | 2047 | Maximum context length (in tokens) supported by the embedding model. Chunks exceeding this limit are truncated (`truncate_prompt_tokens` = this value − 1). Keep it below the model's real context boundary. |
| `EMBEDDER_TIMEOUT` | `float` | 120.0 | Per-request HTTP timeout (in seconds) for embedding calls. Raise it for slow remote endpoints. |
| `EMBEDDER_BATCH_SIZE` | `int` | 32 | Number of chunks sent per embedding request; large documents are split into batches of this size. |
| `EMBEDDER_CONCURRENCY` | `int` | 4 | Maximum number of embedding requests one `embed()` call keeps in flight, when its texts span several batches of `EMBEDDER_BATCH_SIZE`. It is not a limit for the whole process: N files embedding at once send up to N times this many requests. |

If you prefer to use an **external embedding service**, simply comment out the embedder service in the [docker-compose.yaml](https://github.com/linagora/openrag/blob/dev/docker-compose.yaml#L117-L153) and provide the variables above in your environment.


### Model Endpoint Registry
Model endpoints (embedder, LLM, VLM, reranker) are stored in a **database-backed registry** and can be edited at runtime from the admin UI. On first boot, one default endpoint per type is **seeded** from the `*_BASE_URL` / `*_MODEL` / `*_API_KEY` env vars documented above, so existing env-only deployments keep working with no admin action. After that first seed, **the database is the source of truth** — changing an env var no longer overwrites an endpoint an operator may have edited.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `MODEL_ENDPOINT_SYNC_ON_BOOT` | `bool` | `false` | Set to `true` to refresh env-managed endpoints on boot. Endpoints created by hand keep their saved settings. For an embedder with indexed files, OpenRAG holds changes to the URL, model or provider that could affect those files and logs a warning. A running swap also holds vector configuration changes. Safe tunables can still sync. OpenRAG rotates a supplied API key only for the same saved URL and provider when vector changes are held. To change an embedder that has indexed files, use the admin API with `acknowledge_indexed_data=true`. Restarting after a swap retries the sync. |
| `READINESS_REQUIRE_EMBEDDER` | `bool` | `false` | When `true`, `/ready` returns 503 while the default embedder is `unavailable` or `unresolvable` (not on a probe timeout, nor when model discovery itself fails). Off by default because every replica shares the embedder: under Kubernetes its outage, or a restart while the model loads, takes every replica out of the Service at once, admin API and admin UI included. `checks.embedder` in the `/ready` body reports the embedder either way. Before enabling it, check that `/ready` reports `checks.embedder: ok` on your deployment: the probe looks the configured model name up in the endpoint's `GET /models` list, so an embedder that works can still read `unavailable`, for example behind a gateway that lists the model under another name, or on another endpoint that has no `/models` route. A text-embeddings-inference (TEI) embedder has no such route: set `EMBEDDER_PROVIDER=tei` (or the `tei` vendor in the admin UI) and its `/health` is probed instead, without checking the model name. On Ollama, recognized by its `GET /api/version`, an untagged name also matches its `:latest` tag, as Ollama resolves it. |

:::note[How the synced endpoint is identified]
The seeder stamps the endpoint it creates as env-managed (a `managed_by` marker in the endpoint's `extra`), and boot-time sync finds it by that marker rather than by name. Changing the model in env therefore re-points that same endpoint instead of stranding it, unless it is an embedder holding indexed files (see above).

The endpoint's **name never changes** — partitions (`chat_llm`) and presets store endpoint names by value and nothing cascades a rename, so a renamed row would leave those references dangling. After a model change the endpoint keeps its original name while serving the new model.

Sync writes environment-owned endpoint and model values when the safety checks allow them. For embedders with indexed files or an active swap, it holds vector-affecting changes. Safe tunables can still sync. It updates `batch_size` and `timeout` only when their environment variables are set, and the embedder vendor only when `EMBEDDER_PROVIDER` is set. An unset API key or an `EMPTY` value leaves the saved key in place. If an embedder change is held, startup can rotate a supplied key only when the saved URL and provider still match.

An endpoint created by hand is never modified or deleted. An endpoint seeded before the marker existed is adopted on the first sync **only if it still matches the environment exactly** — if you have edited it, it is left alone rather than silently taken over.
:::

### Database Configuration

Our system uses two databases that work together:

* **`Vector Database (VDB)`**

The vector database stores embeddings and is configured using the following environment variables:

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `VDB_HOST` | str | milvus | Hostname of the vector database service |
| `VDB_PORT` | int | 19530 | Port on which the vector database listens |
| `VDB_CONNECTOR_NAME` | str | milvus | Connector/driver to use for the vector DB. Currently only `milvus` is implemented |
| `VDB_COLLECTION_NAME` | str | vdb_test | Name of the collection storing embeddings |
|`VDB_HYBRID_SEARCH`| `bool` | true |To activate hybrid search (semantic similarity + Keyword search)|
| `VDB_ENABLE_INSERTION` | bool | true | Enable or disable vector database insertion. When disabled, documents are processed but not inserted into Milvus. Useful for testing. |
| `VDB_TIMEOUT` | float | 120.0 | Per-request timeout (seconds) applied to the Milvus sync and async clients |
| `VDB_JSON_MAX_LENGTH` | int | 65536 | Maximum JSON metadata size in bytes per row. Must match the Milvus server's `common.JSONMaxLength` |
| `VDB_JSON_SAFETY_MARGIN_BYTES` | int | 1024 | Bytes reserved below the limit when shortening oversized rows. Must be positive and leave at least two bytes |
| `VDB_INSERT_BATCH_MAX_BYTES` | int | 16777216 | Estimated size in bytes above which a file's chunks are written to Milvus in several requests. Milvus refuses a request over its proxy's `proxy.grpc.serverMaxRecvSize` (128 MiB by default), and on Milvus 3.0.5 a request of 56 MiB already made the next write wait about a minute (WAL rate limit) |
| `VDB_INSERT_BATCH_MAX_ROWS` | int | 10000 | Most chunks written to Milvus in one request |

These variables can be overridden when using an external vector database service.

* **`Relational Database (RDB)`**

The vector database implementation relies on an underlying PostgreSQL database that stores metadata about partitions and their owners (users). For more information about the data structure, see the [data model](/openrag/documentation/data_model).

The PostgreSQL database is configured using the following environment variables:

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `POSTGRES_HOST` | str | rdb | Hostname of the PostgreSQL database service |
| `POSTGRES_PORT` | int | 5432 | Port on which the PostgreSQL database listens |
| `POSTGRES_USER` | str | root | Username for database authentication |
| `POSTGRES_PASSWORD` | str | root_password | Password for database authentication |
| `POSTGRES_DATABASE` | str | `partitions_for_collection_<VDB_COLLECTION_NAME>` | Database used for OpenRAG relational metadata. If unset, OpenRAG derives the historical name from the vector collection. |
| `POSTGRES_AUTO_CREATE_DB` | bool | true | Creates the database automatically when it is missing. Keep this for local compose; set it to `false` for managed Postgres where the app role has no `CREATEDB`. With the Helm chart, set `postgresProvisioning.autoCreateDatabase` instead: the chart sets this variable from it, and refuses a `POSTGRES_AUTO_CREATE_DB` in `env.config` or `env.secrets` that disagrees. It cannot check one in `env.existingSecret` or a secret from an external secrets operator, which replaces `autoCreateDatabase` unchecked: see [Managed PostgreSQL](/openrag/documentation/kubernetes/#managed-postgresql). |
| `POSTGRES_RUN_MIGRATIONS` | bool | true | Runs Alembic migrations during app startup. Set it to `false` when migrations are applied by a deployment Job or init step. With the Helm chart, set `postgresProvisioning.runMigrationsInApp` instead: the chart sets this variable from it, and refuses a `POSTGRES_RUN_MIGRATIONS` in `env.config` or `env.secrets` that disagrees. |
| `POSTGRES_POOL_MIN_SIZE` | int | 5 | Minimum size of the async PostgreSQL connection pool. |
| `POSTGRES_POOL_MAX_SIZE` | int | 20 | Maximum size of the async PostgreSQL connection pool. A queue worker refuses to start below 2: each vector write holds a connection until Milvus answers, and its claims and reports need another. |
| `POSTGRES_COMMAND_TIMEOUT` | int | 30 | Timeout in seconds for PostgreSQL commands issued through the async pool. |

* **`Object Storage (MinIO)`**

Milvus stores its data in an S3-compatible object store, [SILO](/openrag/documentation/minio_silo_upgrade/) (the maintained MinIO fork; the service is still called `minio`), whose credentials are **required (no default)** — the compose stack refuses to start if they are unset. Generate strong random values (e.g. `openssl rand -hex 16`). The same values are shared between the `minio` service and Milvus, so both sides must match. On Helm, set them as `minioCredentials.accessKey` / `minioCredentials.secretKey` instead.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `MINIO_ACCESS_KEY` | str | _(required)_ | MinIO access key, shared by the `minio` service and Milvus. No default. |
| `MINIO_SECRET_KEY` | str | _(required)_ | MinIO secret key, shared by the `minio` service and Milvus. No default. |

:::note
The separate getting-started stack under `infra/quick_start/` names these credentials `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD` instead (also required, no default).
:::

### Upload Store

Where uploaded files are kept: on the filesystem under `DATA_DIR` (the default), or in a bucket of any S3-compatible store (AWS S3, SILO/MinIO, Ceph, Garage, …). The API, the indexing workers and the MCP server must use the same store. The S3 credentials come from the environment only, `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (or the node's role): never from these variables or a request.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `UPLOAD_STORE` | `str` | `fs` | `fs`: files under `DATA_DIR`. `s3`: files in the bucket `S3_BUCKET`, under the same keys (`originals/…`, `uploads/…`, `tmp/…`), and a new upload's catalog `source` is its key. A row recorded under `DATA_DIR` before still names its file, under `legacy/<its path under DATA_DIR>` or, for a file in the 2.4.0 layout, the same key: an install that already holds files copies them to the bucket under those keys before it switches. |
| `S3_BUCKET` | `str` | — | The bucket. Required with `UPLOAD_STORE=s3`; OpenRAG doesn't create it. |
| `S3_ENDPOINT_URL` | `str` | AWS | The store's endpoint, e.g. `http://silo:9000`. Unset for AWS S3. |
| `S3_REGION` | `str` | — | The bucket's region, when the store needs one. |
| `S3_ADDRESSING_STYLE` | `str` | `auto` | `path` for a store that serves no bucket subdomains, `virtual`, or `auto` to let the client choose. |
| `S3_MAX_POOL_CONNECTIONS` | `int` | `10` | Connections per process, and the threads its calls run in. |
| `S3_CONNECT_TIMEOUT` / `S3_READ_TIMEOUT` | `float` | `5` / `60` | Seconds, per request. Failed requests are retried with the client's adaptive mode, `S3_MAX_ATTEMPTS` attempts in all (default `5`). |
| `S3_PART_SIZE_MB` | `int` | `8` | Multipart part size, at least 5. An upload up to this size is sent in one request; a larger one is sent in parts as it arrives, one part held in memory at a time (parts grow past the first 1,000, to fit S3's 10,000). |
| `S3_TEMP_DIR` | `str` | system | Where local copies of files being parsed wait. Size it for the largest accepted upload times the files parsed at once in a process, for the indexing workers and the parser pools, and for the API, which takes a copy to check that an uploaded PDF opens, for `extractText` and for MCP's `index_url`. The API also spools request bodies, before they reach the store, to the system's temporary directory (`TMPDIR`), not to this one. A directory a crashed process left behind is removed by the next process that starts. |
| `S3_PRESIGN_DOWNLOADS` | `bool` | `false` | `true`: a source download (`/static/…`, the chat sources' `file_url`) answers with a redirect to a signed URL of the object, so the bytes don't go through the API and the store answers the range requests. The browser must reach the store's endpoint, and the bucket's CORS must allow the app's origin (`GET` with a `Range` header, exposing `Content-Range`, `Content-Length` and `Accept-Ranges`): Chainlit's PDF viewer fetches the file from script. `false`: the API streams the file, as with `UPLOAD_STORE=fs`. |
| `S3_PRESIGN_TTL_SECONDS` | `int` | `900` | How long a signed URL reads the file, at most 7 days. A media player seeking after that gets a 403 from the store until the source is reopened. |
| `S3_PRESIGN_ENDPOINT_URL` | `str` | `S3_ENDPOINT_URL` | The endpoint signed URLs name, when browsers reach the store at another address than the API (`https://files.example.com` for `http://silo:9000`). |

The credentials need `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`, `s3:ListBucket` (the orphan script lists the bucket, and a missing object is told apart from a forbidden one), `s3:AbortMultipartUpload` (a failed upload removes its parts) and, for a copy, `s3:GetObject` on the source. Set two lifecycle rules on the bucket: abort incomplete multipart uploads after a day (an upload whose process died before it could abort leaves parts that are billed and never listed), and expire `tmp/` after a few days as a safety net. Don't expire `uploads/`: with `SAVE_UPLOADED_FILES=false` a queued job reads its upload there until it settles, however long the workers are down; `scripts/find_orphan_originals.py` lists the ones no file references.

On Docker Compose, `infra/compose/s3.docker-compose.yaml` sets these, with a bucket on the stack's own SILO by default; on Kubernetes, the chart's `uploadStore` values set `UPLOAD_STORE`, the bucket, the endpoint, the region, the addressing style and the signed URLs ([Uploaded files in a bucket](/openrag/documentation/kubernetes/#uploaded-files-in-a-bucket)), and the other `S3_*` variables of the table (pool, timeouts, attempts, part size, `S3_TEMP_DIR`, `S3_PRESIGN_TTL_SECONDS`) go in `env.config`. An install that already holds files copies them into the bucket with `scripts/migrate_uploads_to_s3.py` before it switches ([upgrade notes](/openrag/documentation/upgrading/#moving-uploaded-files-to-a-bucket)). Back up the bucket with the store's own tools (versioning, replication, `mc mirror`).

### Compose Storage Volumes

The main Docker Compose stack keeps the historical host-path defaults. Set these variables when you want to move state elsewhere, including Docker named volumes.

When using host paths with the non-root API image, make sure the mounted directories are writable by the container user. If that is not practical for your deployment, use the named-volume profile instead.

For an opt-in named-volume profile, copy the values from `infra/compose/.env.named-volumes.example` into your `.env`.

| Variable | Default | Description |
|----------|---------|-------------|
| `DATA_VOLUME` | `../../data` | OpenRAG uploaded files and app data mounted at `/app/data`. |
| `MODEL_WEIGHTS_VOLUME` | `~/.cache/huggingface` | Model cache mounted at `/app/model_weights`. |
| `VLLM_CACHE` | `/root/.cache/huggingface` | Hugging Face cache used by vLLM, reranker, and transcriber services. |
| `DB_VOLUME` | `../../db` | PostgreSQL data mounted at `/var/lib/postgresql/data`. |
| `MILVUS_VOLUME_DIRECTORY` | `./volumes` | Parent directory for Milvus, etcd, and MinIO host-path storage. |
| `MILVUS_MQ_TYPE` | `default` | Milvus message queue. Keep the existing value during a version upgrade; fresh installations can use the default. |
| `MILVUS_COMPOSE` | `milvus/milvus.yaml` | Milvus compose include. Use `milvus/milvus.named-volumes.yaml` for the named-volume profile. |
| `ETCD_VOLUME` | `etcd` | Milvus etcd named volume, used only with `MILVUS_COMPOSE=milvus/milvus.named-volumes.yaml`. |
| `MINIO_VOLUME` | `minio` | Milvus object storage named volume, used only with `MILVUS_COMPOSE=milvus/milvus.named-volumes.yaml`. |
| `MILVUS_VOLUME` | `milvus` | Milvus named volume, used only with `MILVUS_COMPOSE=milvus/milvus.named-volumes.yaml`. |
| `OPENRAG_ENV_FILE` | `.env` | Absolute Compose environment file path. The default resolves to `infra/compose/.env`. For a custom `gen_env.py -o` output, use the same absolute path for `OPENRAG_ENV_FILE` and Docker Compose's `--env-file`; Compose interpolation (including database and storage credentials) and service `env_file` must read the same file. |
| `OPENRAG_PREFLIGHT_UID` | `1000` | User ID used by Compose secret preflights to read the private shared env file. `gen_env.py` writes the file owner's ID; set it manually only when needed. |
| `OPENRAG_PREFLIGHT_GID` | `1000` | Group ID paired with `OPENRAG_PREFLIGHT_UID`; `gen_env.py` writes the file owner's group ID. |

The generator writes the file owner's IDs into the private `.env` file (`0600`). When a credential fails policy, the preflight uses the file to look up `ALLOW_INSECURE_SECRETS` if Compose did not supply an explicit value. If the preflight cannot read the file and no explicit override was supplied, it rejects the credential.

## Chat Pipeline
### LLM & VLM Configuration
The system uses two types of language models:

- **LLM (Large Language Model)**: The primary model for text generation and chat interactions
- **VLM (Vision Language Model)**: Used for describing images (see **`IMAGE_CAPTIONING`**) and, to reduce load on the primary LLM, also handles contextualization tasks (see **`CONTEXTUAL_RETRIEVAL`**)

These are external services to provide !!!

#### LLM Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `BASE_URL` | str | _(required)_ | Base URL of the LLM API endpoint |
| `MODEL` | str | _(required)_ | Model identifier for the LLM |
| `API_KEY` | str | _(unset)_ | API key for authenticating with the LLM service |
| `LLM_ENABLE_THINKING` | bool | _(unset)_ | Optional chat-template control for models that support `enable_thinking`; leave unset for Mistral tokenizers, set `false` to suppress Qwen-style reasoning traces |
| `LLM_SEMAPHORE` | int | 10 | Maximum number of concurrent requests to allow for the LLM service. With `INDEXING_BACKEND=ray`, indexing (contextualization, topic tags) and chat's map-reduce share it. With `queue`, it bounds chat's map-reduce only, and indexing has `LLM_INDEXING_CONCURRENCY`: those two calls together reach up to the sum of the two. On either backend, chat's answers and the rewriting of the question take no permit: leave the endpoint room for them. |
| `LLM_INDEXING_CONCURRENCY` | int | _(unset: `LLM_SEMAPHORE`)_ | `INDEXING_BACKEND=queue` only. Indexing's LLM calls in flight (contextualization, topic tags), on a budget of their own, so an indexing batch never holds the permits chat's map-reduce waits for. Since UNRELEASED. |
| `EMBEDDER_GLOBAL_CONCURRENCY` | int | _(unset: no limit)_ | `INDEXING_BACKEND=queue` only. Indexing's embedding requests in flight across every file, under each file's `EMBEDDER_CONCURRENCY`, the embedder check a worker runs before each file included. Chat and search query embeddings never wait for it, nor, for now, re-embedding a file copied to a partition with another embedder, or an embedder swap. Set it when the embedder is small and shared with chat, so a batch can't saturate it. Since UNRELEASED. |
| `CONCURRENCY_LIMITER_PODS` | int | 1 | `INDEXING_BACKEND=queue` only. How many pods share each concurrency budget (`LLM_SEMAPHORE`, `LLM_INDEXING_CONCURRENCY`, `VLM_SEMAPHORE`, `EMBEDDER_GLOBAL_CONCURRENCY`) at full scale: each process takes `max(1, budget // CONCURRENCY_LIMITER_PODS)`. Set it per deployment: the API's maximum replicas on the API, the sum of the worker lanes' maximum replicas on the workers, counting the extra pods a rolling update runs at once (`maxSurge`), and pods still finishing their calls while they stop. Each deployment divides its own values, so a budget both use reaches the endpoint twice: `VLM_SEMAPHORE`, since `extractText` on the API captions images. Give the API and the workers values that add up to the endpoint's limit. Speech to text has no shared budget: each STT endpoint keeps its own limit, as with `ray`. With fewer pods running, less of the budget is used; with more pods than permits, each still takes 1 (a warning at startup). A budget below 1 stops the process at startup. Since UNRELEASED. |
| `LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT` | bool | `false` | Honor a client-supplied `base_url`/`api_key` in `metadata.llm_override`. Off by default; read the trade-off below before enabling. |
| `MAX_LLM_CONTEXT_SIZE` | `int` | `8192` | Fallback context window of the LLM answering a request. An LLM endpoint's own **Max context size** (Model Endpoints) wins; without one, the `max_model_len` the endpoint reports on `/v1/models` is used (vLLM reports it, most gateways and hosted APIs don't), and this value only when neither is known. The admin UI shows which one applies to each endpoint. Requests whose prompt (with the `tools` definitions and tool-call history a client sends) + `max_tokens` exceed the window are rejected with a **413** error, as are those the answer instructions push over it (`CONTEXT_WINDOW_EXCEEDED`, sent as an error event on a streaming request). The documents and web results given to the LLM are cut to fit what the window leaves, so a value smaller than the model's real window means the LLM gets fewer chunks than the retrieval preset's `top_n`. |
| `MAX_OUTPUT_TOKENS` | `int` | `1024` | Default output-token budget (`max_tokens`) applied to chat completions when the request doesn't set one explicitly. |


#### Client-supplied LLM endpoints

A client can always override the **model name** for a single request via
`metadata.llm_override` (see the [API reference](/openrag/documentation/api/#extra-arguments)).
`LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT=true` additionally honors `base_url` and
`api_key` from that object, so the request is served by a provider of the
client's choosing rather than the configured one.

It exists for deployments whose clients already send the full object and would
otherwise break. Prefer registering a named endpoint under `/model-endpoints`
and binding it to the partition (`chat_llm`) — same outcome, none of the
trade-off below.

**What enabling it means.** Any caller who can reach `/v1/chat/completions` can
make the server issue https POSTs from inside your network. The request shape is
pinned, which is what bounds the exposure:

- `https` only — plaintext internal services are unreachable.
- The path is always `{base_url}/chat/completions` (`{base_url}/completions` for
  the legacy `/v1/completions` route); a query string, fragment or `..` segment
  — percent-encoded or not — is rejected with a **400**, so the override cannot
  be aimed at an arbitrary internal path.
- Redirects are not followed, so a target cannot bounce the server elsewhere.
- The server's own API key is never forwarded; an override without `api_key`
  sends no `Authorization` header at all.

What remains reachable is therefore essentially *other https LLM gateways* —
including an internal one that trusts its network rather than a credential, which
such a caller could then use without holding its key.

**What it does not change.** It grants no read access a caller does not already
have: `/search` returns the same partition content directly. What changes is the
way data leaves — as outbound LLM traffic from the server's egress rather than as
a user read. That matters against a DLP or approved-subprocessor constraint, not
against a caller who was never authorized in the first place.

Enable only where every API caller is already trusted with both.

#### VLM Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `VLM_BASE_URL` | str | _(required)_ | Base URL of the VLM API endpoint |
| `VLM_MODEL` | str | _(required)_ | Model identifier for the VLM |
| `VLM_API_KEY` | str | _(unset)_ | API key for authenticating with the VLM service |
| `VLM_ENABLE_THINKING` | bool | _(unset)_ | Optional chat-template control for models that support `enable_thinking`; leave unset for Mistral tokenizers, set `false` to suppress Qwen-style reasoning traces |
| `VLM_SEMAPHORE` | int | 10 | Maximum number of concurrent requests to allow for the VLM service |

#### Language Detection

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `LANGDETECT_MODEL` | str | `lite` | Language detection model for queries and indexed documents. `lite` ships with fast-langdetect and needs no network access, but is slightly less accurate than `full` on very short text, such as a query of a few words. `full` downloads the larger model to `/app/model_weights` on first use and needs access to `dl.fbaipublicfiles.com`. `auto` does the same and falls back to `lite` only when loading the model runs out of memory. When the model cannot be loaded (for example the download fails), a warning is logged once and the process uses `lite` from then on. |

### RAG Pipeline Mode

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `RAG_MODE` | `str` | `ChatBotRag` | How the pipeline turns the conversation into search queries. `ChatBotRag` (default) uses the LLM and the chat history to generate contextualized search queries; `SimpleRag` skips query generation and searches directly on the raw last user message. |

### Retriever Configuration

The retriever fetches relevant documents from the vector database based on query similarity. Retrieved documents are then [optionally reranked](/openrag/documentation/env_vars/#reranker-configuration) to improve relevance.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `RETRIEVER_TOP_K` | int | 50 | Number of documents to retrieve before reranking.|
| `SIMILARITY_THRESHOLD` | float | 0.2 | Minimum similarity score (0.0-1.0) applied to the dense (semantic) search only, before it is merged with the keyword (BM25) results. Its scale depends on the embedding model; with the default embedder relevant passages score about 0.2-0.7. Read only when no partition is loaded. Chat uses the `similarity_threshold` of the partition's retrieval preset, `GET /search` its own `similarity_threshold` parameter (default 0.2), and the MCP search tool `OPENRAG_MCP_SIMILARITY_THRESHOLD` |
| `WITH_SURROUNDING_CHUNKS` | `bool` | false | When enabled, retrieves adjacent chunks (preceding and following) for each matched document to provide additional context.|
| `INCLUDE_RELATED` | `bool` | true | Expand results with chunks from files sharing the matched file's `relationship_id` (see [Linked files](/openrag/documentation/linked_files/)). |
| `INCLUDE_ANCESTORS` | `bool` | true | Expand results with chunks from ancestor files in the parent/child file hierarchy (see [Linked files](/openrag/documentation/linked_files/)). |
| `RELATED_LIMIT` | `int` | 10 | Maximum number of related/ancestor chunks fetched per matched result when expansion is enabled. |
| `MAX_DEPTH` | `int` | 10 | Maximum ancestor depth traversed when `INCLUDE_ANCESTORS` is enabled. |
| `RETRIEVER_ALLOW_FILTERLESS_FALLBACK` | `bool` | true | When a temporally-filtered retrieval returns no documents, re-run the query without the filter. Set to `false` for strict temporal retrieval. |
| `RETRIEVER_MAX_PARTITION_CONCURRENCY` | `int` | 16 | Upper bound on how many partition-group retrievals run concurrently **per retrieval call**. Partitions sharing an embedder (and, for chat, a retrieval preset) are retrieved together, so a multi-partition / `openrag-all` search fans out one retrieval per group; small fan-outs stay fully parallel. Note: a chat request whose question the contextualizer splits into N sub-queries issues one such call per sub-query, so peak concurrency can reach `N × this value`, not a flat per-request cap. |

### Reranker Configuration

The reranker enhances search quality by re-scoring and reordering retrieved documents according to their relevance to the user's query. Three providers are supported: **Infinity** (default), **OpenAI-compatible** endpoints, and **Hugging Face Text Embeddings Inference (TEI)**.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `RERANKER_ENABLED` | `bool` | true | Enable or disable the reranking mechanism |
| `RERANKER_PROVIDER` | `str` | `infinity` | Reranker backend to use. Accepted values: `infinity`, `openai`, `tei` |
| `RERANKER_MODEL` | `str` | Alibaba-NLP/gte-multilingual-reranker-base | Model used for reranking documents. Ignored by the `tei` provider (a TEI instance serves a single fixed model) |
| `RERANKER_TOP_K` | `int` | 10 | Number of chunks kept after reranking and given to the LLM, for every retrieval preset that leaves `top_n` empty (a preset's own `top_n` overrides it), as many of them as fit in the answering LLM's context window (see `MAX_LLM_CONTEXT_SIZE`). Must be greater than 0. The retrieval presets an earlier release seeded store `top_n: 10` and keep it on upgrade: clear the field in the admin UI for them to follow this value. Increase for better results if your LLM has a wider context window |
| `RERANKER_BASE_URL` | `str` | `http://reranker:7997` | Base URL of the reranker service |
| `RERANKER_API_KEY` | `str` | `EMPTY` | API key for the reranker service, sent as a `Bearer` token when set. Whether a key is required depends on your endpoint |
| `RERANKER_TIMEOUT` | `float` | 60.0 | HTTP timeout in seconds for reranker requests |
| `RERANKER_SEMAPHORE` | `int` | 5 | Maximum number of concurrent reranking requests. Adjust based on your server capacity |
| `RERANKER_REVISION` | `str` | (empty) | Docker Compose only. Hub revision (branch, tag or commit) the **bundled** Infinity reranker loads `RERANKER_MODEL` at (`extern/reranker/infinity.yaml`). Left empty, `Alibaba-NLP/gte-multilingual-reranker-base` is pinned to commit `8215cf04918ba6f7b6a62bb44238ce2953d8831c`: its later config needs a newer Transformers than Infinity 0.0.77 ships. Any other model loads its default branch. The Helm chart does not read it and pins no revision: on Kubernetes, pass `--revision` in `reranker.extraArgs` (see the [upgrade guide](/openrag/documentation/upgrading/#openrag-237-the-reranker-model-revision)). |
| `RERANKER_EXTRA_ARGS` | `str` | (empty) | Extra `vllm serve` flags appended to the **bundled** vLLM reranker's command (`extern/reranker/openai.yaml`, `RERANKER_PROVIDER=openai`). `Alibaba-NLP/gte-multilingual-reranker-base` needs `--hf-overrides '{"architectures": ["GteNewForSequenceClassification"]}'`: vLLM doesn't recognise its `NewForSequenceClassification` architecture on its own. |
| `RERANKER_PORT` | `int` | `7997` (infinity) / `8000` (openai) | Host port the **bundled** reranker service is published on. Only read by the compose includes (`extern/reranker/*.yaml`), and only once you uncomment their `ports:` mapping — by default the service is reachable over the Docker network only, so publishing it is just for host-side debugging or direct calls. |

#### Reranker Providers

| Provider | `RERANKER_PROVIDER` value | Description |
|----------|--------------------------|-------------|
| **Infinity** | `infinity` | Uses the [Infinity server](https://github.com/michaelfeil/infinity) via its native client. Default port: `7997` |
| **OpenAI-compatible** | `openai` | Uses any reranker endpoint implementing the `{model, query, documents, top_n}` → `{results: [...]}` rerank contract (e.g. vLLM, LiteLLM). Default port: `8000` |
| **TEI** | `tei` | Uses a [Hugging Face Text Embeddings Inference](https://github.com/huggingface/text-embeddings-inference) server via its native `/rerank` API (which is **not** OpenAI-compatible: `texts` instead of `documents`, no `model`/`top_n` fields, bare-array response). Default port: `8080`. Requests are batched to 32 texts to fit TEI's default `--max-client-batch-size` |

## Extra
### Prompts

The RAG pipeline ships with preconfigured prompts bundled inside the package at **`openrag/prompts/templates`**. Here are the available Prompt Templates in that folder.

| Template File | Purpose |
|---------------|---------|
| `sys_prompt_tmpl.txt` | System prompt that defines the assistant's behavior and role |
| `spoken_style_answer_tmpl.txt` | Template for converting responses to a more natural, conversational spoken style (oral / audio type of answer)|
| `query_contextualizer_tmpl.txt` | Template for adding context to user queries |
| `chunk_contextualizer_tmpl.txt` | Template for contextualizing document chunks during indexing |
| `image_captioning_tmpl.txt` | Template for generating image descriptions using the VLM |
| `asr_transcription_tmpl.txt` | Empty by default so external transcription keeps the provider's native behavior. Configure it in Prompt Library and select it on an indexation preset when `AUDIOLOADER=OpenAIAudioLoader`. |

To customize prompt:
1. **Copy the bundled templates**: Copy `openrag/prompts/templates` to a folder of your choice
2. **Create your custom folder**: Rename it to something meaningful, e.g., `my_prompt`
3. **Modify the prompts**: Edit any prompt templates within your new folder
4. **Update configuration**: Point `PROMPTS_DIR` at your custom prompts directory
  ```bash
  //.env
  # Use custom prompts
  export PROMPTS_DIR=/path/to/my_prompt
  ```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `PROMPTS_DIR` | str | (bundled `openrag/prompts/templates`) | Path to a directory of prompt templates. Unset uses the templates bundled in the package; set it only to override with a custom directory. |
| `PROMPTS_REFRESH_DEFAULTS` | bool | `true` | Refresh a saved default only when it still matches an older bundled version. Set `false` during a staged rollout if old instances must keep using their existing prompt; re-enable after they stop. Stale defaults remain visible in startup warnings. |

Refreshing a default changes the saved database value. Turning the switch off or rolling back the image does not restore its earlier text; restore that text from the earlier release if you need the old behavior. Presets and partitions that fall back to the global default use the refreshed text; prompts they select by name keep their own text.

### Logging
OpenRAG logs with Loguru on the process **stderr**, and nowhere else. Docker
and Kubernetes capture that stream; a collector ships it to Loki (see
[Loki logs](/openrag/documentation/loki_logs/)). "stderr" is the
conventional diagnostic channel, not an error level: an `INFO` line goes
there too.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `LOG_LEVEL` | `str` | `INFO` | Minimum level emitted. `DEBUG` logs user queries and other request data; keep it for short-lived troubleshooting. |
| `LOG_FORMAT` | `text` \| `json` | `text` | `text` is the colorized human format below. `json` writes one flat JSON object per line, no colour, for log collectors; it also routes every library's stdlib logs through the same sink (the five named ones — `asyncio`, `httpcore`, `httpx`, `urllib3` and `openai` — capped at WARNING), so with a collector attached `LOG_LEVEL=DEBUG` is a troubleshooting setting, not a production one. |
| `LOG_PERSONAL_DATA` | `bool` | `false` | Personal data in logs. Off, uvicorn's request lines (`uvicorn.access`, and WebSocket handshakes on `uvicorn.error`) keep only the client's network — `/24` for IPv4, `/48` for IPv6, no port. `true` keeps full client addresses, for troubleshooting or security investigations. Query strings are replaced with `?[REDACTED]` either way, since they can carry a user's search text or an OIDC authorization code. This covers the API's own logs; the admin-ui proxy (nginx) keeps its own access log. |
| `TQDM_DISABLE` | `str` | (unset) | Turns off tqdm progress bars, Marker's included. Any non-empty value disables them, `0` too. The logging overlay sets it to `1`, and the Helm chart does whenever `LOG_FORMAT=json` and `env.config.TQDM_DISABLE` is not set: in JSON mode every bar refresh becomes a non-JSON log line. Marker's bars are off with `LOG_FORMAT=json` whatever this is set to. |

#### Text format
```bash title="Logging message in the terminal..."
LEVEL    | module:function:line - message [context_key=value]
```

Since this release every request-scoped line ends with
`[request_id=req_…]` in text mode too — the same correlation id the
response carries in its `X-Request-ID` header.

#### JSON format
```json
{"ts":"2026-09-07T14:03:12.481000+00:00","level":"INFO","logger":"api.routers.user.chat","function":"chat_completions","line":212,"msg":"Retrieved 8 documents","request_id":"req_7f3c…","partition":"docs"}
```
Reserved keys: `ts`, `level`, `logger`, `function`, `line`, `msg`, `exception` (only when a traceback is attached). Every field bound with `logger.bind()` is emitted at the top level; a bound field named like a reserved key is prefixed `extra_`.

#### Logging levels
| Level | What You'll See in Logs |
|-------|-------------------------|
| **WARNING** | Potential issues that don't stop execution: approaching rate limits, deprecated features used, retryable failures, configuration concerns. Review these periodically. |
| **DEBUG** | Detailed diagnostic information including variable states, intermediate processing steps, and function entry/exit points. Useful during development and troubleshooting. |
| **INFO** | Standard operational messages showing normal application behavior: server startup, request handling, major workflow stages. This is the typical production level. |

### RAY
Ray is used for distributed task processing and parallel execution in the RAG pipeline. This configuration controls **`resource allocation`**, **`concurrency limits`**, and **`serving options`**.

#### General Ray Settings

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `RAY_POOL_SIZE` | `int` | 1 | Number of indexer worker actors in the pool. Total indexing capacity = `RAY_POOL_SIZE` × `RAY_MAX_TASKS_PER_WORKER`. |
| `RAY_MAX_TASKS_PER_WORKER` | `int` | 50 | Maximum number of files processed concurrently per indexer worker actor |
| `RAY_DASHBOARD_PORT` | `int` | 8265 | Host port the Compose overlay `ray-dashboard.docker-compose.yaml` publishes the embedded Ray dashboard on, on `127.0.0.1`; inside the container the dashboard listens on Ray's default, 8265. In a [Ray cluster](/openrag/documentation/deploy_ray_cluster/), it is also the head node's `--dashboard-port`. The base Compose file does not publish the dashboard. See [Ray dashboard](/openrag/installation/docker/#ray-dashboard). |
| `RAY_DASHBOARD_HOST` | `str` | `127.0.0.1` | Interface the **embedded** Ray dashboard binds to. Defaults to loopback because the Ray dashboard/job-submission API is **unauthenticated** ([CVE-2023-48022](https://nvd.nist.gov/vuln/detail/CVE-2023-48022)). Set to `0.0.0.0` only when the dashboard port is firewalled or sits behind an authenticating proxy. The Compose overlay `ray-dashboard.docker-compose.yaml` sets it to `0.0.0.0`, since a published port does not reach the container's loopback. Ignored when `RAY_ADDRESS` is set. |
| `RAY_METRICS_EXPORT_PORT` | `int` | (unset) | Port the **embedded** Ray's metrics agent listens on. Unset, Ray picks a random port, so the metrics recorded in Ray actors (indexing, and the inference calls the indexing workers make) are exported but no scrape config can reach them. The Compose monitoring overlay sets it to `8091` and scrapes it; the Helm chart sets it to `8090` on the `openrag` pod when `ray.enabled=false`. Applies under `ENABLE_RAY_SERVE=true` too. Under embedded Ray Serve with `WITH_CHAINLIT_UI`, Chainlit listens on `CHAINLIT_PORT` (default `8090`), so keep the two different. Unauthenticated and bound to every interface: never publish it on the host. Unset, the embedded Ray listens on loopback only, all its ports included; set, Ray keeps every interface for its ports, since it puts the metrics port on the node's address and the scraper is in another container or pod. Ignored when `RAY_ADDRESS` is set. |
| `RAY_ADDRESS` | `str` | (unset) | When set, attach to an **external** Ray cluster at this address (e.g. `ray://HEAD_IP:10001`) instead of starting an embedded cluster in-process. In this mode the app does not start a local dashboard — the head node owns it. See [Ray Cluster deployment](/openrag/documentation/deploy_ray_cluster/). |

:::danger[Attention]
The following environment variables control Ray's logging behavior, task retry settings. These are not set by default and must be supplied [as suggested in the .env](/openrag/getting_started/quickstart#2-create-a-env-file)
:::

| Variable | Type | value | Description |
|----------|------|---------|-------------|
| `RAY_DEDUP_LOGS` | `number` | `0` | Turns off Ray log deduplication that appears across multiple processes. Set to `0` to see all logs from each process. Required (`0`) with `LOG_FORMAT=json`: the deduplicated survivor is rewritten as `{…} [repeated 2x across cluster]`, which is no longer JSON. The logging overlay and the Helm chart set it. |
| `RAY_COLOR_PREFIX` | `number` | `0` | Turns off the ANSI colorization of Ray's `(Actor pid=N)` relay prefix, which is applied even when the output is a pipe. Required (`0`) with `LOG_FORMAT=json`, or every relayed worker line reaches the collector prefixed with escape sequences and fails to parse as JSON. |
| `RAY_ENABLE_RECORD_ACTOR_TASK_LOGGING` | `number` | `1` | Enables logs at task level in the Ray dashboard for better debugging and monitoring. |
| `RAY_task_retry_delay_ms` | `number` | `3000` | Delay (in milliseconds) before retrying a failed task. Controls the wait time between retry attempts. |
| `RAY_ENABLE_UV_RUN_RUNTIME_ENV` | `number` | `0` | Controls UV runtime environment integration. **Critical**: Must be set to `0` when using the newest version of UV to avoid compatibility issues. |
|`RAY_memory_monitor_refresh_ms`| `number` | 250 ms | To control the frequency of memory usage checks and task or actor termination if needed. If you set this value to 0, task killing is disabled. |

#### Ray Serve Configuration

Ray Serve enables deployment of the FastAPI app as a horizontally scalable service.

By default (`ENABLE_RAY_SERVE=false`) OpenRAG runs under **uvicorn with a single worker**. This is intentional: the app initializes Ray and its named actors (`Indexer`, `Vectordb`, `TaskStateManager`, …) at import time, so a second uvicorn worker would start its **own isolated Ray cluster** with duplicate actors, fragmenting task state and vector-DB access. Concurrency within the single worker comes from the async app and from Ray itself — **not** from multiple uvicorn workers (there is intentionally no `API_NUM_WORKERS` knob).

**To scale the HTTP layer, enable Ray Serve** — it runs `RAY_SERVE_NUM_REPLICAS` replicas inside one shared Ray cluster:

```bash
ENABLE_RAY_SERVE=true
RAY_SERVE_NUM_REPLICAS=4
```

For multi-node distributed deployments, see [Distributed Deployment in a Ray Cluster](/openrag/documentation/deploy_ray_cluster/).

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `ENABLE_RAY_SERVE` | bool | false | Enable Ray Serve deployment mode |
| `RAY_SERVE_NUM_REPLICAS` | int | 1 | Number of service replicas for load balancing |
| `RAY_SERVE_HOST` | str | 0.0.0.0 | Host address for the Ray Serve deployment |
| `RAY_SERVE_PORT` | int | 8080 | Port for the Ray Serve FastAPI endpoint |
| `CHAINLIT_PORT` | int | 8090 | Port for the Chainlit UI interface if ray serve is enable `ENABLE_RAY_SERVE`. If not chainlit UI is simply a subroute (`/chainlit` [see this](/openrag/getting_started/quickstart/#default-ports)) of the FastAPI **`base_url`**|


### Web Search Configuration

Web search allows the LLM to augment RAG document context with live web results. It is disabled by default — set `WEBSEARCH_API_TOKEN` to enable it.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `WEBSEARCH_PROVIDER` | `str` | `staan` | Web search provider to use. Currently supported: `staan`. |
| `WEBSEARCH_API_TOKEN` | `str` | `""` | API token for the web search provider. If empty, web search is disabled. |
| `WEBSEARCH_BASE_URL` | `str` | (provider default) | Base URL of the web search provider API. |
| `WEBSEARCH_TOP_K` | `int` | `5` | Number of web search results to return. |
| `WEBSEARCH_LANG` | `str` | `fr-FR` | Language/market code for web search queries. |
| `WEBSEARCH_MAX_TOKENS` | `int` | `2000` | Maximum token budget for all web sources combined in the LLM context. This budget is reserved from the global context window when web results are present. |
| `WEBSEARCH_FETCH_CONTENT` | `bool` | `true` | When enabled, fetches actual page content from the top URLs instead of relying on short search snippets. |
| `WEBSEARCH_FETCH_MAX_RESULTS` | `int` | `3` | Number of top URLs to fetch content from (the remaining results use their search snippet). |
| `WEBSEARCH_FETCH_TIMEOUT` | `float` | `1.0` | Per-URL timeout in seconds for content fetching. URLs that don't respond within this time fall back to their snippet. |
| `WEBSEARCH_FETCH_MAX_TOKENS` | `int` | `500` | Maximum approximate tokens of content to extract per page. Content is truncated at word boundaries. |
| `WEBSEARCH_FETCH_VERIFY_SSL` | `bool` | `true` | Whether to verify SSL certificates when fetching page content. Set to `false` only for internal CAs — fetched pages are injected into the LLM context as cited sources. |

:::tip[How to Enable Web Search?]
When chatting, you can enable web search through the OpenAI-compatible API by setting `"websearch": true` in the `metadata` field of the request body. See the [API documentation](/openrag/documentation/api/#extra-arguments) for examples.
:::

### Map & Reduce Configuration
The map & reduce mechanism processes documents by fetching chunks (map phase), filtering out irrelevant ones and summarizing relevant content (reduce phase) with respect to the user's query. The algorithm works as follows:

1. Initially fetches a batch of documents for processing
2. Evaluates relevance and continues expanding the search if needed
3. Stops expansion when the last `MAP_REDUCE_EXPANSION_BATCH_SIZE` chunks are all irrelevant
4. Otherwise, continues fetching additional documents up to `MAP_REDUCE_MAX_TOTAL_DOCUMENTS`

When `MAP_REDUCE_DEBUG` is enabled, the mechanism logs detailed information to `./logs/map_reduce.md`.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `MAP_REDUCE_INITIAL_BATCH_SIZE` | `int` | 10 | Number of documents to process in the initial mapping phase |
| `MAP_REDUCE_EXPANSION_BATCH_SIZE` | `int` | 5 | Number of additional documents to fetch when expanding the search (also used as the threshold for stopping) |
| `MAP_REDUCE_MAX_TOTAL_DOCUMENTS` | `int` | 20 | Maximum total number of documents (chunks) to process across all iterations |
| `MAP_REDUCE_DEBUG` | `bool` | false | Enable debug logging for map & reduce operations. Logs are written to `./logs/map_reduce.md` |

:::danger[Caution]
While the map & reduce mechanism enables processing more documents for LLMs with limited context lengths (by summarizing relevant documents to free up context space), it comes with trade-offs:

- **Time-consuming**: The intermediate summarization steps significantly increase response time
- **User experience**: Due to performance considerations, this is not the default mechanism
Use this feature when thoroughness is more important than response speed.
:::

:::tip[How to Enable Map & Reduce?]
When chatting with a partition, you can enable the map & reduce mechanism through the OpenAI-compatible API by setting the `use_map_reduce` metadata variable (disabled by default).

```bash frame="none" title="Enabling map & reduce via OpenAI chat completions endpoint"
curl -X 'POST' 'http://localhost:8080/v1/chat/completions' \
  -H 'accept: application/json' \
  -H 'Authorization: Bearer YOUR_AUTH_TOKEN' \
  -H 'Content-Type: application/json' \
  -d '{
  "model": "openrag-{partition_name}",
  "messages": [
    {
      "role": "user",
      "content": "your_query"
    }
  ],
  "temperature": 0.3,
  "stream": false,
  "metadata": {
    "use_map_reduce": true
  }
}'
```
:::

### FastAPI & Access Control
:::info
By default, our API (FastAPI) uses **`uvicorn`** for deployment. One can opt in to use `Ray Serve` for scalability (see the [ray serve configuration](/openrag/documentation/env_vars/#ray-serve-configuration))
:::

The following environment variables configure the FastAPI server and control access permissions:

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `APP_PORT` | `number` | `8000` | Port number on which the FastAPI application listens for incoming requests. |
| `AUTH_TOKEN` | `string` | `EMPTY` | Authentication token used to bootstrap the admin user and access protected API endpoints. If it is empty, the API fails closed unless `ALLOW_NO_AUTH=true` is explicitly set for local development. |
| `ALLOW_NO_AUTH` | `boolean` | `false` | Enables the no-auth local development bypass when `AUTH_MODE=token` and `AUTH_TOKEN` is unset. Never enable this in production. |
| `SEED_USERS` | `string` | _(unset)_ | JSON (or YAML) list of operator-managed accounts, replacing `auth.seed_users` from `conf/config.yaml`. Each entry names the env var holding its token (`token_env`), never the token itself, for example `[{"external_user_id": "svc-cozy-stack", "token_env": "COZY_STACK_TOKEN", "partitions": [{"name": "twake", "role": "editor"}]}]`. The env var each entry names (here `COZY_STACK_TOKEN`) carries the token and is rewritten into the account at every startup. See [Operator-managed accounts](/openrag/documentation/user_auth/#operator-managed-accounts-authseed_users). |
| `SUPER_ADMIN_MODE` | `boolean` | `false` | Enables super admin privileges when set to `true`, [granting unrestricted access](/openrag/documentation/data_model/#access-control) to all operations and bypassing standard access controls. This is for debugging |
| `DEFAULT_FILE_QUOTA` | `int` | `-1` | Default per-user file quota. `<0` disables quotas globally; `>=0` sets the default limit when a user has no explicit quota. |
| `INDEXING_MAX_UNFINISHED_JOBS_PER_PARTITION` | `int` | _(unset)_ | 2.3.8: Limits queued and running jobs in one partition across all uploaders. Useful when many people share a service account. |
| `INDEXING_MAX_UNFINISHED_JOBS_PER_USER` | `int` | _(unset)_ | 2.3.8: Limits queued and running jobs across a user’s partitions, including admins. Set `unfinished_jobs_limit` through the admin users API to override it. A positive value sets a cap, a negative value removes the user cap, and `null` restores the default. The partition cap still applies. Replacements must fit both caps after superseded jobs are removed from the counts. |
| `INDEXING_DEPENDENCY_RETRY_BUDGET` | `int` | `86400` | 2.3.8: Seconds a Postgres queue job keeps waiting, uncharged, on a service that is down (Milvus refusing writes, the embedder restarting) before it fails with `dependency_unavailable`. Read when the queue adapter is built. |
| `INDEXING_SECRETS_KEY` | `string` | _(unset)_ | 2.3.8: Required by the queue workers, which refuse to start without it: it encrypts the callback tokens of queued uploads. Since UNRELEASED, the API and the MCP server refuse to start without it too with `INDEXING_BACKEND=queue`: set the same value on all of them. Supply comma-separated Fernet keys with the current key first. The queue encrypts with the first key and can decrypt with older dedicated keys. Since UNRELEASED, with `INDEXING_BACKEND=ray` too, it is optional: the API keeps each task's `callback_url` and `callback_token` in its `jobs` row, so that a task a restart interrupts, or one no worker ever picked up (except one failed by a delete, which sends nothing), still gets its `"error"` callback: `error_code` `interrupted` (retryable) when the task was still queued (as far as OpenRAG knows, no worker had started it), else `unexpected` (not retryable: the file may be what killed the worker). The token is kept, encrypted, only when the key is set on the API, and sent only when the process that sends that callback can decrypt it: the Ray completion tracker (the `TaskCompletionTracker` actor, which reads the environment of the Ray node it runs on), or, after a switch to the queue, every process running the queue sweeper (the API replicas and the queue workers). When the key is not set or is invalid, each API process logs a warning the first time an upload passes a `callback_token` and the callback goes without its token. The URL and the token leave the row when the task settles with its worker's own report, when its worker is about to send its callback, or when the callback the row owes is claimed for sending. One owed for more than an hour is dropped unsent, as is one whose file was uploaded again since, and a URL and a token a settle left behind (an earlier release's, after a rollback) go once the task is an hour settled. Rarely a task gets two callbacks (an error then a success, two errors, or a success then an error), and a task cancelled just before a restart can get an error. |
| `PREFERRED_URL_SCHEME` | `string` | `null` | URL scheme (`http` or `https`) used when generating URLs in API responses (e.g., `task_status_url`). When running behind a reverse proxy that terminates SSL, set this to `https` to ensure generated URLs use the correct scheme. If unset, the scheme from the incoming request is used. |
| `METRICS_TOKEN` | `string` | unset | Bearer a Prometheus scraper must send on `GET /metrics`. The route bypasses the auth middleware and admin tokens are not accepted there. It fails closed: with the token unset and `METRICS_ALLOW_UNAUTHENTICATED` off, every scrape gets `403`. The compose monitoring overlay forwards this value to its Prometheus. See [Prometheus metrics](/openrag/documentation/prometheus_metrics/). |
| `METRICS_ALLOW_UNAUTHENTICATED` | `boolean` | `false` | Serve `GET /metrics` to anyone who can reach the API port when `METRICS_TOKEN` is unset. Only for deployments that block `/metrics` at the edge and scrape from inside the network; a configured token always wins. |
| `ASSISTANT_NAME` | `string` | empty | Name used in the assistant's greeting. Leave unset for a neutral introduction; set it for a white-label deployment. |
| `CORS_EXTRA_ORIGINS` | `string` | _(unset)_ | Semicolon-separated list of additional origins allowed by CORS (e.g. `https://app.example.com;https://other.example.com`). Extends the default list without replacing it. |
| `UVICORN_FORWARDED_ALLOW_IPS` | `string` | Loopback and the exact admin UI proxy address in Compose. Loopback elsewhere. | Comma-separated addresses allowed to supply `X-Forwarded-*` headers. Set this explicitly for Helm and other additional reverse proxies. See [Rate Limiting](#rate-limiting). |
| `MAX_UPLOAD_SIZE_MB` | `int` | `1024` | Maximum accepted upload size, in MB. `0` or a negative value means unlimited. |
| `MAX_PARTITIONS_PER_USER` | `int` | `100` | Maximum number of partitions a non-admin user may own. `-1` disables the cap (unlimited). Admin users always bypass it. |
| `APP_UID` | `int` | `1000` | UID the API container drops to before running the app. Override when your host user is not UID 1000 and bind-mounted folders (`data/`, `logs/`) would otherwise not be writable by the container user. |
| `WITH_OPENAI_API` | `bool` | `true` | Mount the OpenAI-compatible routers (`/v1/*`). Note: they stay mounted while `WITH_CHAINLIT_UI=true`, since Chainlit consumes them. |
| `WITH_CHAINLIT_UI` | `bool` | `true` | Mount the bundled Chainlit chat UI under `/chainlit` (plus its root assets, e.g. the pdf.js worker for source previews). |


:::caution[Security Notice]
Always set a strong **`AUTH_TOKEN`** in production environments. Never leave it empty or use default values in production deployments.
:::

### Rate Limiting

Per-identity request rate limiting, tiered by path prefix. Requests are keyed on the authenticated user id, falling back to the client IP for unauthenticated paths (`/auth/*`). Admin users bypass the general tiers, but retrieval diagnostics have their own administrator limit. Limits use a moving window and are enforced **per worker/replica** — front OpenRAG with shared storage (e.g. Redis) if you scale out and need a global budget. Exceeding a limit returns **429** with a `Retry-After` header.

Limit values use the `<count>/<period>` format from the [`limits`](https://limits.readthedocs.io/) library (e.g. `120/minute`, `10/second`).

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `RATE_LIMIT_ENABLED` | `bool` | `true` | Master switch for the general path-based limits. When `false`, those limits are not applied and malformed `RATE_LIMIT_*` values are ignored. The separate administrator retrieval-diagnostics limit remains active. |
| `RATE_LIMIT_DEFAULT` | `str` | `600/minute` | Limit applied to every path except the tiers below. |
| `RATE_LIMIT_AUTH` | `str` | `60/minute` | Limit for `/auth/*` (login/callback/logout). Keyed on client IP because callers are unauthenticated there — keep it high enough that a shared corporate/NAT egress IP does not throttle a legitimate login rush. |
| `RATE_LIMIT_CHAT` | `str` | `120/minute` | Limit for `/v1/*` (chat completions, tools). |
| `RETRIEVAL_DIAGNOSTICS_RATE_LIMIT` | `str` | `120/minute` | Separate per-administrator limit for retrieval traces, original-query comparisons, and retrieval snapshots. This limit applies even though administrators bypass the general tiers. It is enforced per API process, so the deployment-wide capacity scales with the number of replicas. |
| `RATE_LIMIT_AUTH_FAILURE` | `str` | `RATE_LIMIT_AUTH`, else `20/minute` | Separate, stricter budget for **failed** authentication attempts, keyed by client IP. After exhaustion, the address is locked out until the window passes, but the credentials OpenRAG generates are still checked: user tokens (`or-` plus 32 lowercase hex digits, including an `AUTH_TOKEN` generated by `scripts/gen_env.py`) and OIDC session tokens (43 URL-safe characters). Guessing one is hopeless, so a valid one keeps working and an invalid one gets `429`; in OIDC mode, a browser page that carries one, or no credential at all, asks for a login instead. To generate a token by hand, run `printf 'or-%s\n' "$(openssl rand -hex 16)"` in a shell and save its output as `AUTH_TOKEN`. Any other credential, such as a hand-chosen `AUTH_TOKEN` or a seed-user value, is not checked during the lockout: a request that carries one gets `429`, unless a generated credential that comes before it (a session cookie before a Bearer token) authenticates it, or fails on an OIDC page, which then asks for a login. A session value that failed before a generated credential, in a request that credential authenticated, doesn't keep the credentials after it from being checked, for as long as that credential is remembered: a generated one is still checked first until the extra checks below are spent, and stops the request if it can't be settled; after that, it is passed over. Only the shape is checked: a hand-chosen value with the shape of a user token or a session token is treated as generated, whatever it is sent as, so it gets up to six times the limit in guesses per window during a lockout (51 times through the loopback address): give such a value as much randomness as a generated one. Credentials that failed together from an address, or a request with none, are not checked or counted again within the window, lockout or not: a client retrying one stale or mistyped token counts one failure per window, and with a limit above 1 cannot lock its address out on its own. Only the whole set is remembered: a credential that failed, sent with a different one, is checked again and can count again. A credential refused for a passing reason, such as an identity provider outage during a session refresh, isn't checked again until the window passes either, unless the session couldn't be revoked: that one is checked again, and during the lockout no credential after it is. That memory of failures is kept per API process and holds at most 65,536 of them: past that, the oldest are checked and counted once more. Requests sent at once from an address check a credential other than a generated one no more at a time than there are failures left in the window when they start: the others wait, in order of arrival, for one of those checks to finish or for a failure to leave the window, and past 64 waiting are answered as during the lockout (a `429` then says `Retry-After: 1`); a request whose credentials are all generated doesn't wait. Chat calls the API from the loopback address for every user, so Chat users signed in with a hand-chosen credential share those checks. An API request with a credential the lockout left unchecked gets `429` rather than `401` or `403`, even if the window reopened while the others were checked: a client that drops its token on a `401`, as the Admin UI does, would lose one that may be valid. Failures of different credentials during the lockout count, up to five times the limit. Past that, only generated credentials that authenticated from the address in the last two windows are still checked, the leading ones of a request in order, so the users active there carry on; a new sign-in, or a user idle for longer, gets `429`, on pages too. An OIDC page with no credential, or with credentials that failed within the window, still asks for a login. The memory of those credentials is kept per API process, like the lockout itself, and holds at most 16,384, counted once per address they were used from, each with up to four that failed before it; failures add nothing to it. Past that, expired ones go first, then the address whose last success is oldest. The lockout budget rolls over a moving window: the failure window reopening doesn't reset it, so a lockout that starts again soon after can begin with fewer checks left. The loopback address gets fifty times the limit instead: Chat calls the API from it for every user, and any client can drive those calls through Chat's login. In OIDC mode, a page whose credentials fail counts the failure as an API route does, an expired session cookie included. Falls back to `RATE_LIMIT_AUTH` when unset, then to `20/minute`. Disabled together with `RATE_LIMIT_ENABLED=false`. |
| `RATE_LIMIT_EXEMPT_PATHS` | `str` | `/chainlit/,/assets/` | Comma-separated path prefixes the limiter skips, matched with `startswith`. These are auth-bypassed (Chainlit does its own header auth), so requests there carry no user and can only be keyed by IP. Chainlit's Socket.IO transport also issues one HTTP request per packet when it long-polls. Keep the trailing slash so a sibling like `/chainlithack` stays rate-limited rather than being swept into the `/chainlit` exemption. Set-but-empty (`RATE_LIMIT_EXEMPT_PATHS=`) removes all exemptions; `/auth/*` is never exempt. |

:::caution[Behind a reverse proxy, trust the right client IP]
The `/auth/*` limits and failed-login budget use the client IP. If the API cannot
trust a proxy's forwarding headers, requests share the proxy's IP and failure
budget: one client's failures lock out every client behind that proxy. A client
retrying one stale credential counts a single failure per window. Generated tokens
and OIDC sessions keep working through the lockout until failures of different
credentials reach five times the limit, a rolling budget the shared clients spend
together, which the failure window reopening doesn't reset. Past that, those that
authenticated from the address in the last two windows keep working: a spray stops
new sign-ins and users idle for longer, not the users active there. Many clients whose
sessions end at once, such as after a mass revocation, can spend that budget on their
own: each expired cookie counts once on a page load, and new sign-ins from the address
then get `429` until the budget rolls over. Hand-chosen token values
that do not match a generated format get `429` until the lockout ends. Chat's own
calls to the API come from the loopback address for every user, so they share one
budget too, which any client can spend through Chat's login: that address keeps
checking generated credentials up to fifty times the limit, and hand-chosen tokens
used for Chat get `429` while it is locked out. This applies to
Helm's default loopback trust setting and traffic through an untrusted proxy
such as NPM. The OIDC cookie's `Secure` flag reads `X-Forwarded-Proto` directly
(or `PREFERRED_URL_SCHEME`); this check is independent of Uvicorn's
forwarded-IP trust list.

- **Compose** trusts loopback and the exact admin UI proxy address by default. The admin UI proxy appends its peer address to `X-Forwarded-For`, allowing Uvicorn to select the actual client address. Do not add NPM’s address while it accepts client-supplied `X-Real-IP` from private networks.
- **Helm** leaves trust at loopback until an administrator sets `env.config.UVICORN_FORWARDED_ALLOW_IPS` in the chart values. Use your proxy's stable addresses and update the allowlist if the addresses change.

Keep the allowlist limited to proxies you control. A wildcard or a shared container or pod subnet gives unrelated clients the ability to supply forwarding headers. Configure the edge proxy to supply the actual client address and only accept forwarded addresses from trusted upstreams.

Compose uses a fixed bridge subnet so it can reserve the admin UI address. For an overlapping network or another stack on the same host, set `OPENRAG_COMPOSE_SUBNET`, `OPENRAG_COMPOSE_DYNAMIC_RANGE`, and `OPENRAG_ADMIN_UI_PROXY_IP` in the Compose environment. If you use the TLS overlay, also set `OPENRAG_NPM_PROXY_IP`. Keep the proxy addresses distinct, inside the subnet, and outside the dynamic range.

Keep loopback and the exact admin UI proxy address in explicit Compose allowlists. Do not use a broad range such as `172.16.0.0/12` with the TLS overlay because it includes NPM’s address. Add other proxy addresses only after hardening and verifying their forwarded-IP handling. When the Compose subnet changes, recreate the project network before starting the updated stack.
:::

### Admin UI

The admin UI is a React SPA (the document ingestion, indexing & management interface) served by the `admin-ui` (nginx) container. Every `VITE_*` setting is **baked into the bundle at build time** — Vite inlines them when the image is built, so they are *not* read at container runtime. After changing one, rebuild the image: `docker compose build admin-ui`.

**How the UI reaches the API (same-origin).** The browser only ever talks to a single origin — `http://<host>:ADMIN_UI_PORT`. nginx inside the `admin-ui` container serves the static SPA under `/app/` and reverse-proxies every other path (`/v1`, `/auth`, `/chainlit`, `/indexer`, …) to the API at `openrag:8080` over the Docker network. Because the bundle is built with `VITE_API_BASE_URL=""`, its API calls are **relative**, so they land back on that same origin — there is **no CORS**, and the OIDC `openrag_session` cookie is first-party. You don't even need to publish the API's own `APP_PORT` to the host; the UI reaches the backend internally over the compose network. Set `VITE_API_BASE_URL` only for a *browser-direct* build, where the SPA calls the API on a different origin — then also add that origin to `CORS_EXTRA_ORIGINS`.

```mermaid
flowchart TD
    B["Browser — single origin<br/>http://HOST:ADMIN_UI_PORT"]
    subgraph AUC["admin-ui container"]
        N{"nginx :8080<br/>route by path"}
        SPA["Static SPA files<br/>(/app/*)"]
    end
    API["openrag:8080<br/>API service · Docker network"]

    B -->|"GET /app/ (page load)"| N
    B -->|"fetch /v1, /auth, /users, /indexer …<br/>relative → same origin, no CORS"| N
    N -->|"/app/*"| SPA
    N -->|"everything else"| API
```

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `ADMIN_UI_PORT` | `number` | `8081` | Host port the admin UI (nginx) is published on. Serves `/app/` and reverse-proxies `/auth`, `/v1`, `/chainlit`, … to the backend, so it is the OIDC front door (`OIDC_REDIRECT_URI` targets this port). Deploy-time (not a `VITE_*` build arg). |
| `GRAFANA_URL` | `string` | `""` | Runtime, browser-reachable URL for the Grafana dashboard opened from **System → Metrics**. Restart the API after changing it. When this is empty or invalid, the action explains how to configure the dashboard instead of opening it. |
| `VITE_API_BASE_URL` | `string` | `""` (same-origin) | API base baked into the SPA. **Empty (default) = same-origin**: nginx reverse-proxies the API over the Docker network, so the UI works on any host/IP with no CORS. Set to an absolute URL only for a browser-direct build — then list the UI's origin in `CORS_EXTRA_ORIGINS`. |
| `VITE_BASE_PATH` | `string` | `/app/` | Sub-path the SPA is served under; must match the nginx `location`. |
| `VITE_GRAFANA_URL` | `string` | `""` | Build-time fallback for deployments whose API does not expose `GRAFANA_URL`. New deployments should use the runtime setting instead. |
| `VITE_APP_NAME` | `string` | `OpenRAG` | Application display name used in the UI branding. |
| `VITE_MOCK_API` | `boolean` | `false` | Development only — serves in-browser MSW API mocks when `true`. Ignored in production builds. |

### Chainlit
[See this](/openrag/documentation/setup_chainlit_ui_auth/) for chainlit authentification

[See this](/openrag/documentation/chainlit_data_persistency/) for chainlit data persistency


| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DEFAULT_LANGUAGE` | `str` | `` | UI language for Chainlit and the Admin UI (e.g. `en-US`, `fr`). When unset, the browser language is used, with `en-US` as the final fallback. |

### MCP Server (Model Context Protocol)

OpenRAG ships a standalone [Model Context Protocol](https://modelcontextprotocol.io/) server (`openrag/api/mcp/server.py`) that exposes retrieval to MCP clients. It runs as its own process (not part of the default compose stack). These variables configure the FastMCP transport binding and the search-tool defaults/bounds applied before a request reaches the retrieval service.

The `index_url` tool stores what it downloads in `DATA_DIR`, as an upload of the file is stored, and it is kept or deleted by the same `SAVE_UPLOADED_FILES` rule. Run the MCP server with the same `DATA_DIR` and data volume as the API.

A Bearer token sent to the MCP server is checked as the API checks one, with failed attempts counted per client IP under `RATE_LIMIT_AUTH_FAILURE` (see above), in a count of the MCP server's own, per process; the loopback address gets the same larger budget as on the API. It takes a user token in either `AUTH_MODE`, never a session. Behind a proxy, set `UVICORN_FORWARDED_ALLOW_IPS` for the MCP server too, or all its clients count as one address.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `OPENRAG_MCP_SERVER_NAME` | `str` | `OpenRAG MCP` | Display name advertised by the MCP server. |
| `OPENRAG_MCP_HOST` | `str` | `0.0.0.0` | Interface the MCP server binds to. |
| `OPENRAG_MCP_PORT` | `int` | `8081` | Port the MCP server listens on. |
| `OPENRAG_MCP_PATH` | `str` | `/mcp` | HTTP path the MCP endpoint is served under. |
| `OPENRAG_MCP_DEFAULT_TOP_K` | `int` | `5` | Number of chunks the search tool returns when the caller doesn't specify `top_k`. |
| `OPENRAG_MCP_MAX_TOP_K` | `int` | `50` | Upper bound clamped on a caller-supplied `top_k`. |
| `OPENRAG_MCP_SIMILARITY_THRESHOLD` | `float` | `0.2` | Minimum similarity score applied to the dense (semantic) side of the search only, before the merge with keyword (BM25) results. Its scale depends on the embedder. |
| `OPENRAG_MCP_DOWNLOAD_TIMEOUT` | `float` | `30.0` | Timeout (seconds) for the server-side `index_url` fetch (SSRF/DoS hardening). |
| `OPENRAG_MCP_MAX_DOWNLOAD_BYTES` | `int` | `104857600` | Maximum bytes downloaded by an `index_url` fetch. Default is 100 MiB. |

### Advanced & Legacy Variables

#### Model-endpoint seed overrides (legacy aliases)

On first startup, OpenRAG seeds its model-endpoint catalog from the canonical variables documented above. The following **legacy aliases** are still read at seed time for backward compatibility and, when set, take precedence over their canonical counterpart, at that initial seeding and, with `MODEL_ENDPOINT_SYNC_ON_BOOT=true`, at every boot's sync. Prefer the canonical variables in new deployments — do not set both.

| Legacy alias | Falls back to (canonical) |
|--------------|---------------------------|
| `LLM_ENDPOINT` | `BASE_URL` |
| `LLM_MODEL` | `MODEL` |
| `VLM_ENDPOINT` | `VLM_BASE_URL` |
| `EMBEDDER_ENDPOINT` | `EMBEDDER_BASE_URL` |
| `EMBEDDING_MODEL` | `EMBEDDER_MODEL_NAME` |
| `RERANKER_ENDPOINT` | `RERANKER_BASE_URL` |

(`VLM_MODEL` and `RERANKER_MODEL` are already the canonical names and are also used at seed time.)

#### Operational variables

Deployment-level knobs; most deployments never need to touch these — the compose stack drives the path variables through the [storage volume variables](#compose-storage-volumes) instead.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `OPENRAG_CONF_DIR` | `str` | bundled `conf/` | Directory containing `config.yaml`. Override to run against a custom configuration tree. |
| `DATA_DIR` | `str` | `/app/data` (container) | Where uploaded files and app data are stored. In compose, relocate it via `DATA_VOLUME` rather than this variable. Since 2.3.8, uploads go under `originals/<partition>/<file id>/<upload id>.<ext>` (partition and file id base64-encoded), `uploads/` with `SAVE_UPLOADED_FILES=false`, and `tmp/` for `extractText`; files uploaded before stay where they are. OpenRAG reserves `originals`, `uploads`, `tmp` and `legacy` at the top of this directory. |
| `DB_DIR` | `str` | `/app/db` | Local database directory. |
| `OPENRAG_CONTAINER_STARTUP_TIMEOUT` | `float` | `max(60, 4 × POSTGRES_COMMAND_TIMEOUT)` (= 120 with defaults) | Seconds the API's service container (DB pools, Ray actors, …) is allowed to initialize at startup before the app fails fast. |
| `OPENRAG_BANNER` | `bool` | `true` | Set to `false` to suppress the ASCII startup banner. Its colors also auto-disable under the standard `NO_COLOR` / `TERM=dumb` conventions. |
| `UVICORN_RELOAD` | `bool` | `false` | Development only — starts uvicorn with `--reload` (auto-restart on code changes). Also forces a single worker. Never enable in production. |

#### TLS proxy overlay (opt-in)

Read only by the opt-in proxy compose file (`infra/compose/proxy.docker-compose.yaml`). Relative paths resolve against `infra/compose/`:

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `PROXY_DATA_DIR` | `str` | `../../nginx_data` | Host directory for Nginx Proxy Manager's state (config and `database.sqlite`). |
| `PROXY_LETSENCRYPT_DIR` | `str` | `../../letsencrypt` | Host directory for the Let's Encrypt certificates NPM issues. |

#### Monitoring profile (opt-in)

Read only by the opt-in monitoring compose file (`infra/compose/monitoring.docker-compose.yaml`):

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `GRAFANA_ADMIN_USER` | `str` | `admin` | Grafana admin username. |
| `GRAFANA_ADMIN_PASSWORD` | `str` | _(required)_ | Grafana admin password — compose refuses to start the monitoring profile if unset. |
| `GF_SERVER_ROOT_URL` | `str` | `http://localhost:3000` | Browser-facing Grafana root URL. Set this to the admin UI's `/grafana/` URL when using its proxy. |
| `GF_SERVER_SERVE_FROM_SUB_PATH` | `bool` | `false` | Set to `true` when `GF_SERVER_ROOT_URL` includes the `/grafana/` subpath. |
