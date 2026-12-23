# Adapter audit of the indexing path

`classify_failure` (`core/utils/failure_kind.py`) decides whether a failed indexing
job waits for a service (`dependency`), is tried again (`retryable`) or fails
(`fatal`). It reads only our exceptions, never a driver's: every adapter on the
indexing path must wrap its transport errors, and one that doesn't is fixed in the
adapter, not matched in the classifier. This is the list of those adapters, as of the
head of the queue stack (#1540, #1560 and #1574).

A raw driver error that reaches the classifier is `unexpected`, and fails the job for
good. A transport error must therefore leave its adapter as one of ours, with the
driver's error as `__cause__`.

| Adapter | Transport | Before | After | Test |
|---|---|---|---|---|
| Postgres repositories on the indexing path: jobs, documents (the catalog commit), file fences, users (quota slots), topic tags, workspaces | asyncpg | Every driver error raw. A dropped session, a server restarting, too many connections: `unexpected`. A deadlock or serialization failure: `unexpected` | `services/persistence/errors.py` translates at each public method, and at the entry and exit of each public `@asynccontextmanager` one (`cleanup_session`, `task_list_snapshot`); an error the caller's `async with` body raises goes through as it is. A server that can't be reached or dropped the session is `PostgresUnavailableError` (503, `dependency_unavailable`), including the closed-connection `InterfaceError` a transaction's exit raises. A transaction rolled back for a conflict (40001, 40P01, 55P03, 57014) is `PostgresError` (`transient`, retryable). Every other error passes through unchanged: constraint and data errors, and the ones callers catch | `tests/unit/services/persistence/test_postgres_error_translation.py`; `tests/integration/repos/test_postgres_error_translation.py` (a session killed under `settle_job`) |
| Postgres pool start (`ConnectionManager.initialize`: the API's start, and a worker opening its catalog before its first file) | asyncpg | After five attempts, `RuntimeError` from the last driver error, whatever it was: Postgres starting up, too many connections or every address refused was `unexpected` | When the last attempt failed for an outage the repositories translate, `PostgresUnavailableError` (503, `dependency_unavailable`), naming only the error's class; `RuntimeError` otherwise (a wrong password, a missing role), which needs a fix | `test_connection.py::test_initialize_raises_an_outage_when_postgres_stays_unreachable`, `test_initialize_keeps_a_runtime_error_for_a_failure_waiting_cannot_fix` |
| Milvus writes (`_write_in_batches`, the partial upsert, the flush) | pymilvus, gRPC | `MilvusException` translated by #1551 (`_is_transient`). A raw `grpc.RpcError`, which pymilvus re-raises for a call's own deadline among others, was `UnexpectedVDBError`: `unexpected` | A refusal for Milvus's rate limit or its write quota (`RATE_LIMIT`, and `FORCE_DENY`: its memory or disk protection, or writes turned off) is `VDBUnavailableError` (`dependency_unavailable`), as are `UNAVAILABLE`, `DEADLINE_EXCEEDED` and `RESOURCE_EXHAUSTED`, except a message over gRPC's size limit (`RESOURCE_EXHAUSTED` with gRPC's own "message larger than max" text), which waiting can't fix; any other gRPC code is `VDBInsertError`. The flush and its search probe carry `VDB_TIMEOUT` | `test_milvus_store.py::test_a_write_refused_or_out_of_time_is_unavailable`, `test_a_write_whose_raw_grpc_call_times_out_is_unavailable`, `test_a_refused_flush_is_classified_like_a_write`, `test_a_message_over_grpcs_size_limit_is_not_transient` |
| Milvus filter reads (`query_ids_by_filter`: a replace's old chunks; `query_chunks_by_filter`: a copy's or a metadata update's) | pymilvus, gRPC | Every error raw: a Milvus outage or a call's deadline was `unexpected` | The errors a write is retried on (`_is_transient`, the transient gRPC codes) are `VDBConnectionError` (503, `dependency_unavailable`); any other error goes through as it is | `test_milvus_store.py::test_a_filter_read_milvus_cannot_answer_now_is_a_dependency` (an input Milvus refuses, code 1100, stays as it is) |
| Milvus deletes (`delete`, `delete_by_filter`: an attempt's cleanup, the sweeper's chunk removal) | pymilvus, gRPC | `VDBDeleteError` for every failure, so `unexpected`: a Milvus outage at an attempt's start failed the job. No timeout on the call. And a delete Milvus refused returned as a success: pymilvus's async `delete` doesn't check Milvus's answer, so the rows stayed while the caller went on | Sent on the async client's connection, with Milvus's answer checked here: a refusal raises, and a cancel still stops the call. `VDBDeleteUnavailableError` (503, `dependency_unavailable`) for the rate limit, a write quota's refusal (`FORCE_DENY`), pymilvus's own deadline and the transient gRPC codes; `VDBDeleteError` otherwise. Both calls carry `VDB_TIMEOUT`; pymilvus doesn't retry them, so a rate-limited one raises at once | `test_milvus_store.py::test_a_delete_refused_or_out_of_time_is_unavailable`, `test_a_delete_milvus_answers_with_a_refusal_raises`, `test_a_cancel_stops_a_delete_in_flight`, `test_a_refused_delete_raises_only_through_pymilvuss_sync_client` |
| LLM and VLM (`VLLMClient.chat`, `generate`, `caption_image`; `OllamaClient.chat`, `generate`) | httpx | Connect errors and timeouts translated; any other transport error raw (`RemoteProtocolError`, `ReadError`: a server closing the connection mid-response while it restarts): `unexpected` | A network error or a server's protocol error (`httpx.NetworkError`, `httpx.RemoteProtocolError`) is `InferenceConnectionError` (`dependency_unavailable`). An unsupported URL scheme or a local protocol error stays raw (`unexpected`): it needs a fix, not a wait | `test_vllm_client.py::test_a_connection_dropped_mid_response_is_a_connection_error`, `test_a_request_that_cannot_be_sent_is_not_an_outage` |
| Embedders (`VLLMClient.embed_*`, `OllamaClient.embed_*`) | httpx | Already translated, every transport error included | Unchanged | Existing tests |
| Reranker (retrieval, not indexing: Infinity, TEI, OpenAI) | httpx | As the LLM client | As the LLM client, for consistency | `test_reranker_clients.py::test_a_connection_dropped_mid_response_is_a_connection_error` |
| Speech to text (`OpenAIAudioClient`) | OpenAI SDK | `APIConnectionError`, `APITimeoutError` and `APIStatusError` raw: an STT server down or answering 503 was `unexpected` | `InferenceConnectionError`, `InferenceTimeoutError` (`dependency_unavailable`), and `InferenceError` carrying the HTTP status, which the 429/502/503/504 rule reads | `test_openai_audio.py::test_sdk_transport_errors_are_translated` |
| Object store, filesystem (`FsObjectStore`) | local disk | `ObjectNotFoundError` for a missing key (`not_found`); any other `OSError` is `ObjectStoreError` (`unexpected`) | Unchanged: a local disk's error does not heal by waiting | Existing tests |
| Object store, S3 (#1606, not merged) | botocore | — | `ObjectStoreUnavailableError` belongs to #1606, and is checked there against a real S3 | With #1606 |
| Ray parser actors (Marker, Docling) | Ray | Translated by `call_ray_actor_with_timeout`: the remote error as `__cause__`, a dead actor as `WorkerUnavailableError` (`unexpected`) | Unchanged | Existing tests |

## Found, not changed here

- **Streamed chat** (`stream_chat`, both clients) is not on the indexing path and keeps
  a dropped connection raw: a chat client then gets the generic error event, with no
  endpoint URL in it (#1330, `test_a_dropped_stream_raises_the_transport_error_as_it_is`).
- **Postgres errors left raw** (`unexpected`), since none is shown transient yet (a class
  becomes transient only once it is shown to be): a `TimeoutError` asyncpg's protocol did not raise (a
  connect timeout, a pool acquire). Two are translated, each told apart by where it was
  raised rather than by its message: the client's `command_timeout`, as `PostgresError`
  (`transient`), since it is the server's `statement_timeout` seen from the client (except
  while a queue attempt asks to write its vectors, `vector_write_guard`: there it is
  `PostgresUnavailableError`, so the job waits uncharged); and the
  `OSError("Multiple exceptions: ...")` asyncio raises, with no `errno`, when every address
  of a host refuses asyncpg's connection, as `PostgresUnavailableError`.
- **A session dropped while idle** between two commands raises asyncpg's
  `InterfaceError("... connection is closed")` with nothing behind it. It is
  `PostgresUnavailableError`, told apart from the `InterfaceError`s that are bugs (`pool is
  closed`) by asyncpg's fixed text, the class being the same.
- **Milvus writes fail fast on request.** `MilvusVectorStore(retry_on_rate_limit=False)`
  sends every batch write with pymilvus's rate-limit retry off, so a refused write raises
  `VDBUnavailableError` at once instead of after `VDB_TIMEOUT`. Deletes have no such retry:
  a rate-limited delete raises at once on either path. Nothing turns it off in this
  change: the Ray path keeps the retry, and the queue worker's store (#1614) is the one
  meant to turn it off.
- **Milvus deletes now have the store's timeout** (`VDB_TIMEOUT`, 120 s by default): a
  `delete_by_filter` over a very large partition that Milvus takes longer than that to
  apply ends `VDBDeleteUnavailableError` (503) while Milvus may still finish it. The delete
  is idempotent, so a retry completes it.
- **VLM OCR parsers** (`services/inference/parsers/_base_openai_parser.py`) catch every
  error of a page's VLM call and leave the page empty: a VLM outage during OCR gives
  a degraded file, not a failed or retried job. Changing that changes what a file
  indexes as, so it is left for a decision of its own.
- **`classify_failure` now returns `transient`** for a `PostgresError` that is not a
  lost connection, on the Ray path too: its callback sends `error_code: "transient"`,
  `retryable: true` (listed in `API.mdx`).
