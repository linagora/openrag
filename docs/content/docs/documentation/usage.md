---
title: Usage accounting
description: What OpenRAG records of what each user's calls consume, and how a quota service reads it
---

OpenRAG calls models on behalf of its users: it rewrites a question, embeds it, reranks the candidates, answers; it reads the pages of a document, contextualizes its chunks, embeds them, transcribes its audio. Usage accounting adds up what those calls consume, per user, partition and end user, and serves the sums on [`GET /usage/records`](/openrag/documentation/api/#list-usage-records).

A deployment shares one OpenRAG between its applications, so its own gateway never sees these calls. The quota service of the deployment reads this API about once a minute and counts the rows against its budgets. **OpenRAG refuses nothing**: admission stays in the deployment, in front of OpenRAG.

---

## What is recorded

| Quantity | Recorded where | Row |
|----------|----------------|-----|
| Tokens | Every call to a chat, completion, vision, embedding or reranking model made through OpenRAG's model clients, from the `usage` that the response reports | `input_tokens` and `output_tokens`, under the model that served the call |
| Pages | Right after Marker or Docling has parsed a document, from its page count | `unit` is `page`, `model` is `marker` or `docling` |
| Seconds of audio | After a transcription succeeded, measured by OpenRAG on the file it sent | `unit` is `second`, `model` is the transcription model |

- A streamed answer records the last `usage` that the stream reports, once. OpenRAG asks the provider for it (`stream_options.include_usage`).
- Embeddings count their input tokens only. A reranker that reports one total counts it as input.
- Cached and reasoning tokens are kept in the ledger when the response gives them, and are included in the input and output counts. The API does not serve them separately.
- Audio is measured, because providers seldom report a duration and most formats are sent as they are: a WAV is read from its header, anything else is probed with `ffprobe`, which comes with the `ffmpeg` that the API and Ray images install. A duration that cannot be measured is not recorded: it is not zero seconds.
- The pages of the other PDF parsers are not recorded as pages: PyMuPDF reads text that is already in the file, and DotsOCR sends each page to a vision model, whose tokens are recorded.

---

## For whom

Every call is recorded for the identity that its entry point bound, and the model clients read it back: they take no argument for it.

| | A question | Indexing |
|---|---|---|
| Entry points | The chat and completion endpoints; the search routes and the retrieval diagnostics; the `extractText` tool, which reads a file for its text | An indexer worker processing a file; the re-embedding of a file that is copied to a partition on another embedder |
| `user` | The OpenRAG user whose key made the request | The OpenRAG user who submitted the file, or asked for the copy |
| `partition` | The partition searched, when it is exactly one; none otherwise | The partition the file is indexed in |
| `end_user` | The `user` field of a chat request, when it is `email:`, `instance:` or `partition:` followed by an identifier | `partition:` and the partition's name |

Any other `user` value (a free-form one, as OpenAI clients send) is not an end user: the row has `end_user` `null`. The same goes for a search and for `extractText`, which carry no `user` field. A deployment counts such rows as its own usage.

A key reads only the rows of its own user, whatever its role. Rows of other users are never served.

---

## What is not recorded

- A call that failed. A stream that ended, or was cancelled, before its final `usage`. A provider that reports no `usage` (a TEI reranker answers with scores only): nothing is estimated.
- A call to an endpoint that the client supplied in its request (`metadata.llm_override.base_url`): the endpoint is the client's own, not one of the deployment's.
- A call made outside an entry point, or for no user: a script, an indexing task with no user behind it.
- A search made through the [MCP server](/openrag/documentation/env_vars/#mcp-server-model-context-protocol), which is a process of its own and records nothing.
- The re-embedding of a partition by an embedder swap: the job does not know who started it.
- What a process added in the few seconds before it was killed, since a process writes every 5 seconds. Retiring an indexer generation with `retire_indexer_generation` writes what its workers hold first. A write whose outcome is unknown (the connection broke while committing) is sent again and can be counted twice: OpenRAG prefers that to losing a call.

---

## How it is kept and served

Each process (the API, every indexer worker) adds up what it records in memory and writes it to the `usage_ledger` table every 5 seconds, so the database stays out of the path of a call. Several processes add to the same row. See the [data model](/openrag/documentation/data_model/#usage_ledger).

A row sums one minute and must never change once it has been served, so three rules run on the database's clock, whatever the clock of the process that wrote:

- a minute is served 30 seconds after it ended;
- a write that arrives more than 20 seconds after a minute ended is added to the earliest minute that is still open: its quantity is kept, under a later minute than it earned;
- a write for a minute that has not begun yet (the process's clock runs ahead) is added to the current minute.

A row therefore reaches the API at most 90 seconds after its minute began. `closed_before` in each answer says up to when the minutes are closed, and `next_cursor` is always present: a caller that keeps it reads each row once and skips none. The cursor is opaque. Rows are kept for `USAGE_RETENTION_DAYS` days (30 by default).

---

## Configuration

| Variable | Default | |
|----------|---------|---|
| `USAGE_TRACKING_ENABLED` | `true` | Record usage. Read when a process starts. |
| `USAGE_RETENTION_DAYS` | `30` | Days a row is kept, at least `14`. A consumer that was down catches up from what is kept. |

The `usage_ledger` table is created by the migration that ships with the release, like the rest of the PostgreSQL schema. See [Environment variables](/openrag/documentation/env_vars/#usage-accounting).
