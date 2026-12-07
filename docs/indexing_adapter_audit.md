# Adapter audit of the indexing path (IDX_03B_SPEC section 6)

Section 6 makes `classify_failure` (`core/utils/failure_kind.py`) decide whether a
failed indexing job waits for a service (`dependency`), is tried again (`retryable`)
or fails (`fatal`). It reads only our exceptions, never a driver's: "3b lists every
adapter on the indexing path and checks that it wraps its transport errors; one that
doesn't is fixed there, not matched in the classifier." This is that list, as of the
3b head of the queue stack (#1540, #1560 and this PR).

A raw driver error that reaches the classifier is `unexpected`, and fails the job for
good. A transport error must therefore leave its adapter as one of ours, with the
driver's error as `__cause__`.

| Adapter | Transport | Before | After | Test |
|---|---|---|---|---|
| Postgres repositories on the indexing path: jobs, documents (the catalog commit), file fences, users (quota slots), topic tags, workspaces | asyncpg | Every driver error raw. A dropped session, a server restarting, too many connections: `unexpected`. A deadlock or serialization failure: `unexpected` | `services/persistence/errors.py` translates at each public method. A server that can't be reached or dropped the session is `PostgresUnavailableError` (503, `dependency_unavailable`), including the closed-connection `InterfaceError` a transaction's exit raises. A transaction rolled back for a conflict (40001, 40P01, 55P03, 57014) is `PostgresError` (`transient`, retryable). Every other error passes through unchanged: constraint and data errors, and the ones callers catch | `tests/unit/services/persistence/test_postgres_error_translation.py`; `tests/integration/repos/test_postgres_error_translation.py` (a session killed under `settle_job`) |
| Milvus writes (`_write_in_batches`, the partial upsert, the flush) | pymilvus, gRPC | `MilvusException` translated by #1551 (`_is_transient`). A raw `grpc.RpcError`, which pymilvus re-raises for a call's own deadline among others, was `UnexpectedVDBError`: `unexpected` | `UNAVAILABLE`, `DEADLINE_EXCEEDED` and `RESOURCE_EXHAUSTED` are `VDBUnavailableError` (`dependency_unavailable`); any other gRPC code is `VDBInsertError` | `test_milvus_store.py::test_a_write_whose_raw_grpc_call_times_out_is_unavailable` |
| Milvus deletes (`delete`, `delete_by_filter`: an attempt's cleanup, the sweeper's chunk removal) | pymilvus, gRPC | `VDBDeleteError` for every failure, so `unexpected`: a Milvus outage at an attempt's start failed the job. No timeout on the call | `VDBDeleteUnavailableError` (503, `dependency_unavailable`) for the rate limit, pymilvus's own deadline and the transient gRPC codes; `VDBDeleteError` otherwise. Both calls carry `VDB_TIMEOUT` | `test_milvus_store.py::test_a_delete_refused_or_out_of_time_is_unavailable` |
| LLM and VLM (`VLLMClient.chat`, `generate`, `stream_chat`, `caption_image`; `OllamaClient.chat`, `generate`, `stream_chat`) | httpx | Connect errors and timeouts translated; any other transport error raw (`RemoteProtocolError`, `ReadError`: a server closing the connection mid-response while it restarts): `unexpected` | Any other `httpx.TransportError` is `InferenceConnectionError` (`dependency_unavailable`) | `test_vllm_client.py::test_a_connection_dropped_mid_response_is_a_connection_error` |
| Embedders (`VLLMClient.embed_*`, `OllamaClient.embed_*`) | httpx | Already translated, every transport error included | Unchanged | Existing tests |
| Reranker (retrieval, not indexing) | httpx | As the LLM client | As the LLM client, for consistency | Existing tests |
| Speech to text (`OpenAIAudioClient`) | OpenAI SDK | `APIConnectionError`, `APITimeoutError` and `APIStatusError` raw: an STT server down or answering 503 was `unexpected` | `InferenceConnectionError`, `InferenceTimeoutError` (`dependency_unavailable`), and `InferenceError` carrying the HTTP status, which the 429/502/503/504 rule reads | `test_openai_audio.py::test_sdk_transport_errors_are_translated` |
| Object store, filesystem (`FsObjectStore`) | local disk | `ObjectNotFoundError` for a missing key (`not_found`); any other `OSError` is `ObjectStoreError` (`unexpected`) | Unchanged: a local disk's error does not heal by waiting (section 6) | Existing tests |
| Object store, S3 (1D, #1558, not merged) | botocore | — | `ObjectStoreUnavailableError` (P8) belongs to #1558; its real verification is R19a, tracked against #1558 | R19a, with #1558 |
| Ray parser actors (Marker, Docling) | Ray | Translated by `call_ray_actor_with_timeout`: the remote error as `__cause__`, a dead actor as `WorkerUnavailableError` (`unexpected`, as section 6 says) | Unchanged | Existing tests |

## Found, not changed here

- **VLM OCR parsers** (`services/inference/parsers/_base_openai_parser.py`) catch every
  error of a page's VLM call and leave the page empty: a VLM outage during OCR gives
  a degraded file, not a failed or retried job. Changing that changes what a file
  indexes as, so it is left for a decision of its own.
- **`classify_failure` now returns `transient`** for a `PostgresError` that is not a
  lost connection, on the Ray path too: its callback sends `error_code: "transient"`,
  `retryable: true` (listed in `API.mdx`), as the spec's error-code table says from this
  audit on.
