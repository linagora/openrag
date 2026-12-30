from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NoReturn

from core.chunking.chunking_strategy import ChunkingStrategy
from core.config.indexation_pipeline import IndexationPipelineConfig
from core.embeddings.embedder import Embedder
from core.indexing.contextualize import ChunkContextualizer
from core.indexing.parsers.document_parser import DocumentParser
from core.indexing.parsers.progress import bind_parser_progress
from core.indexing.parsers.tabular.base import TabularBatchParser
from core.indexing.topic_tags import TopicTagger
from core.models.document import Document, DocumentType, ProcessedDocument
from core.observability.metric_specs import STAGE_VALUES
from core.observability.ray_metrics import observe_stage_duration
from core.ports.object_store import ObjectStore
from core.utils.exceptions import (
    ConfigError,
    IndexingCancelledError,
    InvalidObjectKeyError,
    NoIndexableContentError,
    PipelineError,
)
from core.utils.logging import get_logger
from core.utils.object_keys import markdown_sidecar_key
from core.vector_stores.vector_store import VectorStore
from core.vlm.vlm import VLM
from services.workers.embedder_provenance import embedder_provenance
from services.workers.stages._common import raise_if_stop_requested, run_with_optional_timeout
from services.workers.stages.caption import caption_stage, drop_uncaptioned_image_refs
from services.workers.stages.chunk import chunk_stage
from services.workers.stages.contextualize import contextualize_stage
from services.workers.stages.embed import embed_stage, indexing_embedding_permits
from services.workers.stages.parse import parse_stage
from services.workers.stages.store import store_stage
from services.workers.stages.topic_tag import topic_tag_stage
from services.workers.tabular_pipeline import run_tabular_batches

logger = get_logger()

#: Tokens a later stage may prepend to a chunk before it is embedded — the
#: ``[CONTEXT]`` block plus the ``[CHUNK_START]`` envelope, measured at
#: ~56 tokens on the marker corpus. Generously over-estimated: it only decides
#: how close to the limit a chunk must be to be worth re-tokenising.
_ENVELOPE_HEADROOM_TOKENS = 512

REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY = "_replace_old_chunk_collection"
REPLACE_OLD_CHUNK_IDS_ROW_KEY = "_replace_old_chunk_ids"


@dataclass(slots=True, frozen=True)
class PipelineTimeouts:
    """Per-stage timeout configuration for an indexing pipeline row."""

    parse: float | None = None
    caption: float | None = None
    caption_per_image: float = 0.0
    chunk: float | None = None
    contextualize: float | None = None
    contextualize_per_chunk: float = 0.0
    embed: float | None = None
    embed_per_chunk: float = 0.0
    store: float | None = None
    store_per_chunk: float = 0.0
    topic_tag: float | None = None


@dataclass(slots=True, frozen=True)
class BatchIndexingContext:
    """Resolved per-file dependencies reused by every parsed tabular batch."""

    config: IndexationPipelineConfig | None
    parser: DocumentParser
    embedder_name: str
    embedder: Embedder
    embedder_window: int | None
    chunker: ChunkingStrategy
    vector_field: str | None
    contextualizer: ChunkContextualizer | None
    contextualization_llm: str | None
    topic_tagger: TopicTagger | None
    topic_tagging_llm: str | None


def _accepts_embedder_window(factory: Callable[..., Any]) -> bool:
    """Whether ``factory`` takes the embedder-window second positional argument.

    Signature inspection rather than call-and-catch: catching ``TypeError`` from
    the two-argument call cannot tell an arity mismatch from a ``TypeError``
    raised inside a perfectly compatible factory, and retrying the latter would
    build the chunker twice and swallow the real error.

    Unintrospectable callables (C builtins, some partials) are assumed modern —
    the two-argument form is the current contract, and the fallback exists only
    for factories written before it.
    """
    try:
        params = list(inspect.signature(factory).parameters.values())
    except (TypeError, ValueError):
        return True
    if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    positional = [
        p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 2


def _safe_tracking_call(tracker: Any, method: str, *args: Any, **kwargs: Any) -> None:
    """Keep optional observability failures outside the indexing outcome."""
    if tracker is None:
        return
    try:
        getattr(tracker, method)(*args, **kwargs)
    except Exception:  # noqa: BLE001 - stage tracking cannot fail indexing
        logger.warning("Indexing stage progress update failed", operation=method)


@dataclass(slots=True, frozen=True)
class IndexingPipeline:
    """Sequential indexing pipeline assembled from worker stage functions."""

    parser: DocumentParser
    chunker: ChunkingStrategy
    embedder: Embedder
    vector_store: VectorStore
    vlm: VLM | None = None
    caption_prompt: str | None = None
    contextualizer: ChunkContextualizer | None = None
    topic_tagger: TopicTagger | None = None
    timeouts: PipelineTimeouts = PipelineTimeouts()
    indexation_config: IndexationPipelineConfig | None = None
    parser_factory: Callable[[str], DocumentParser] | None = None
    chunker_factory: Callable[..., ChunkingStrategy] | None = None
    # The chunking settings ``chunker`` was built from, so it can be rebuilt for
    # an embedder that serves a smaller window than the one configured.
    default_chunking: Any = None
    embedder_factory: Callable[[str], Embedder] | None = None
    # Resolves an embedder endpoint name to its context window, so the chunker
    # can derive a hard safety bound from the embedder this partition actually
    # uses rather than from the deployment default.
    embedder_window_resolver: Callable[[str], int | None] | None = None
    # Resolves an embedder endpoint name to the dense field it writes to.
    vector_field_resolver: Callable[[str], str | None] | None = None
    vlm_factory: Callable[[str], VLM] | None = None
    contextualizer_factory: Callable[[str], ChunkContextualizer] | None = None
    topic_tagger_factory: Callable[[str], TopicTagger] | None = None
    defer_replace_cleanup: bool = False
    collection_name: str = "default"
    # How many of a document's images may contend for the shared VLM gate at
    # once. ``None`` leaves the fan-out unbounded (one caller per image).
    caption_concurrency: int | None = None
    # ``loader.save_markdown``: keep a copy of the parsed markdown next to the
    # upload, for inspecting parser output.
    save_markdown: bool = False
    # The store that holds the uploads. The markdown copy is only written for
    # an upload it keeps; anything else (a file stored under an earlier
    # ``data_dir``) is skipped.
    upload_store: ObjectStore | None = None

    async def run(
        self,
        row: MutableMapping[str, Any],
        *,
        stage_tracker: Any | None = None,
        _processed: ProcessedDocument | None = None,
        _chunk_offset: int = 0,
        _indexed_at: datetime | None = None,
        _skip_topic_tagging: bool = False,
        _skip_contextualization: bool = False,
        _batch_context: BatchIndexingContext | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> MutableMapping[str, Any]:
        """Run a single row through parse, optional enrichments, embed, and store.

        ``stop_requested`` is asked before each stage; once it answers True the
        run raises :class:`~core.utils.exceptions.IndexingCancelledError`
        instead of starting the stage. A stage that has started runs to its end.

        Each stage is timed and a single structured line is logged per file
        (``ms_parse``, ``ms_chunk``, ``ms_embed``, …), so a slow backend or
        stage is easy to spot — e.g. comparing docling vs marker parse cost.
        Timings are emitted even when a stage fails, so a failure shows how far
        indexing got before erroring.

        CAVEAT — these are **wall-clock**, not CPU time. Files in a batch index
        concurrently and stages share resources (the parser pools, the
        ``asyncio.to_thread`` chunk executor + the GIL, async LLM calls), so a
        stage's value includes time spent **queued/contending** for a slot, not
        just its own work. Under concurrency a value can balloon far past the
        real cost (e.g. the same file chunking in 0.3 s in one run and 67 s in a
        busy batch). They are only a clean per-stage cost at **low concurrency**
        — index one file at a time for accurate numbers; for a batch, read the
        first-finishing (least-contended) file.
        """
        if _batch_context is None:
            config = self._effective_indexation_config(row)
            parser = self._select_parser(config)
            embedder_name = str(row.get("embedder_name") or "default")
            embedder = self._select_embedder(row)
            configured_window = self.embedder_window_resolver(embedder_name) if self.embedder_window_resolver else None
            embedder_window = await self._embedded_window(embedder, configured_window)
            chunker = self._select_chunker(
                config, embedder_name, embedder_window, window_lowered=embedder_window != configured_window
            )
            # Resolved up front, so a file with nowhere to store its vectors fails before parsing and embedding.
            vector_field = self.vector_field_resolver(embedder_name) if self.vector_field_resolver else None
            contextualizer, contextualization_llm = (
                (None, None) if _skip_contextualization else self._select_contextualizer(config)
            )
            topic_tagger, topic_tagging_llm = (None, None) if _skip_topic_tagging else self._select_topic_tagger(config)
        else:
            config = _batch_context.config
            parser = _batch_context.parser
            embedder_name = _batch_context.embedder_name
            embedder = _batch_context.embedder
            embedder_window = _batch_context.embedder_window
            chunker = _batch_context.chunker
            vector_field = _batch_context.vector_field
            contextualizer = _batch_context.contextualizer
            contextualization_llm = _batch_context.contextualization_llm
            topic_tagger = _batch_context.topic_tagger
            topic_tagging_llm = _batch_context.topic_tagging_llm
            configured_window = embedder_window

        document = row.get("document")
        if (
            _processed is None
            and isinstance(document, Document)
            and document.content_type
            in {
                DocumentType.CSV,
                DocumentType.XLS,
                DocumentType.XLSX,
            }
        ):
            format_label = document.content_type.value.upper()
            if contextualizer is not None:
                message = f"{format_label} streaming skips chunk contextualization"
                row.setdefault("degraded_stages", {})["contextualize"] = message
                logger.bind(task_id=row.get("task_id"), filename=row.get("filename", "")).warning(
                    f"{message}; continuing with labelled row chunks"
                )
            concrete_parser = parser.resolve(document) if hasattr(parser, "resolve") else parser
            if not isinstance(concrete_parser, TabularBatchParser):
                raise ConfigError(f"{format_label} indexing requires a configured tabular batch parser")
            batch_context = BatchIndexingContext(
                config=config,
                parser=parser,
                embedder_name=embedder_name,
                embedder=embedder,
                embedder_window=embedder_window,
                chunker=chunker,
                vector_field=vector_field,
                contextualizer=None,
                contextualization_llm=None,
                topic_tagger=None,
                topic_tagging_llm=None,
            )
            return await run_tabular_batches(
                self,
                row,
                concrete_parser,
                batch_context=batch_context,
                stage_tracker=stage_tracker,
                stop_requested=stop_requested,
                topic_tagger=topic_tagger,
                max_topic_tags=config.max_topic_tags if config is not None else 7,
            )

        timings: dict[str, float] = {}

        async def _timed(name: str, coro: Any, *, degradable: bool = False) -> None:
            try:
                raise_if_stop_requested(stop_requested, name)
            except BaseException:
                coro.close()  # the stage never starts
                raise
            start = time.perf_counter()
            stage_rank = STAGE_VALUES.index(name)
            _safe_tracking_call(stage_tracker, "start_stage", name, stage_rank)
            try:
                if name == "parse":
                    with bind_parser_progress(stage_tracker):
                        await coro
                else:
                    await coro
            except asyncio.CancelledError:
                _safe_tracking_call(stage_tracker, "finish_stage", cancelled=True)
                raise
            except Exception as exc:
                _safe_tracking_call(stage_tracker, "finish_stage", error=exc, degraded=degradable)
                raise
            else:
                degraded_error = (row.get("degraded_stages") or {}).get(name)
                if degraded_error is None:
                    _safe_tracking_call(stage_tracker, "finish_stage")
                else:
                    _safe_tracking_call(
                        stage_tracker,
                        "finish_stage",
                        error=RuntimeError(str(degraded_error)),
                        degraded=degradable,
                    )
            finally:
                elapsed = time.perf_counter() - start
                timings[name] = elapsed * 1000.0
                # Exported in seconds (the Prometheus base unit) while ``timings``
                # stays in milliseconds for the existing per-file log line.
                # Recorded in ``finally`` so a failed or timed-out stage is still
                # measured — a stage that hangs to its timeout is precisely what
                # the duration histogram exists to show. ``observe_stage_duration``
                # swallows its own errors; a raise here would replace the
                # pipeline's real exception with a metrics one.
                observe_stage_duration(name, elapsed)

        async def _timed_enrichment(name: str, coro: Any) -> None:
            """Run an enrichment stage best-effort (#702).

            Captioning, contextualization and topic tagging improve a file's
            index; they are not what makes it indexable. A failure here — a VLM
            timeout, an unreachable LLM, a malformed response — used to abort
            ``run()`` before chunk/embed/store, losing the whole file over an
            enrichment step even though the base content was ready to store.
            Skip the stage instead: warn, note it on the row, and index what we
            have. This extends to *invocation* the reasoning ``_select_vlm`` /
            ``_select_contextualizer`` / ``_select_topic_tagger`` already apply
            to endpoint *resolution*.

            Cancellation still propagates: ``CancelledError`` is a
            ``BaseException``, so a cancelled task is never mistaken for a
            degraded one, and a stop asked before the stage
            (``IndexingCancelledError``) is re-raised. Each stage leaves the row's input intact on failure
            (only successful stages overwrite ``processed_document``/``chunks``),
            so the next stage runs on the un-enriched value.
            """
            try:
                await _timed(name, coro, degradable=True)
            except IndexingCancelledError:
                # A stop asked before the stage is not the stage failing: the
                # run ends here, before the markdown copy or any later write.
                raise
            except Exception as exc:  # noqa: BLE001 - enrichment must not fail the file
                degraded = row.setdefault("degraded_stages", {})
                # The parser may have degraded the stage already (images it
                # dropped): keep its reason beside this one.
                previous = degraded.get(name)
                degraded[name] = f"{previous}; {exc}" if previous else str(exc)
                logger.bind(
                    task_id=row.get("task_id"),
                    filename=row.get("filename", ""),
                    partition=row.get("partition"),
                    stage=name,
                ).warning(f"{name} stage failed; indexing the file without it: {exc}")

        try:
            # Decided before the parse: it reads the document's type and the
            # preset, not the parse's output, and a parser that extracts images
            # needs it (``Document.extract_images``): a PDF whose images won't be
            # captioned no longer has them rendered, copied and held (#1533).
            vlm, vlm_name = self._select_vlm(config) if self._should_caption(row, config) else (None, None)
            if isinstance(document, Document):
                document.extract_images = vlm is not None
            if _processed is None:
                await _timed("parse", parse_stage(row, parser, timeout=self.timeouts.parse))
            else:
                row["processed_document"] = _processed
                row["stage"] = "parsed"
                row.pop("error", None)
            _release_raw_bytes(row)
            logger.bind(
                task_id=row.get("task_id"),
                filename=row.get("filename", ""),
                vlm=vlm_name if vlm is not None else None,
                contextualization_llm=contextualization_llm,
                topic_tagging_llm=topic_tagging_llm,
                embedder=str(row.get("embedder_name") or "default"),
            ).debug("model endpoints resolved for indexing (None = stage disabled)")
            if vlm is not None:
                # Inject the configured captioning template (image_describer)
                # unless the row already carries an explicit override, so the VLM
                # gets the real prompt instead of its bare built-in fallback.
                #
                # FORWARD-COMPAT: this ``row["caption_prompt"]`` seam is the
                # intended hook for the planned DB-backed prompt management — a
                # future ``PromptService.resolve(partition, "image_captioning")``
                # would populate it per-partition here (partition override →
                # global default → disk seed), superseding the process-wide
                # ``self.caption_prompt`` default. ``setdefault`` already lets a
                # per-row value win, so that migration is a one-line change.
                if self.caption_prompt is not None:
                    row.setdefault("caption_prompt", self.caption_prompt)
                await _timed_enrichment(
                    "caption",
                    caption_stage(
                        row,
                        vlm,
                        timeout=self.timeouts.caption,
                        per_image_timeout=self.timeouts.caption_per_image,
                        max_concurrency=self.caption_concurrency,
                    ),
                )
            # Outside the ``vlm is not None`` branch on purpose: if captioning
            # was skipped, the bytes were never going to be read at all.
            _release_image_bytes(row)
            # A streamed CSV is parsed one batch at a time. Saving here would
            # overwrite the same sidecar for every batch and leave only the
            # final rows, so CSV sidecars are intentionally skipped.
            if self.save_markdown and _batch_context is None:
                await _save_markdown(row, self.upload_store)
            # After the sidecar, which marks each such image ``[Image]`` instead.
            if isinstance(row.get("processed_document"), ProcessedDocument):
                row["processed_document"] = drop_uncaptioned_image_refs(row["processed_document"])
            await _timed("chunk", chunk_stage(row, chunker, timeout=self.timeouts.chunk))
            # Emptiness is the chunk count. Caption is the only enrichment that
            # has run, and only run() knows whether it ran (#1077).
            if not row["chunks"]:
                _raise_nothing_to_index(row, caption_ran=vlm is not None)
            for chunk in row["chunks"]:
                chunk.chunk_index += _chunk_offset
            if contextualizer is not None:
                await _timed_enrichment(
                    "contextualize",
                    contextualize_stage(
                        row,
                        contextualizer,
                        timeout=self.timeouts.contextualize,
                        per_chunk_timeout=self.timeouts.contextualize_per_chunk,
                    ),
                )
            # After contextualization, not before: the [CONTEXT] envelope is
            # prepended here and is part of what gets embedded, so measuring
            # earlier would miss exactly the chunks the envelope pushes over.
            length_function = getattr(chunker, "length_function", None)
            if embedder_window:
                await asyncio.to_thread(self._warn_on_embedder_overflow, row, embedder_window, length_function)
            if topic_tagger is not None:
                max_tags = config.max_topic_tags if config is not None else 7
                await _timed_enrichment(
                    "topic_tag",
                    topic_tag_stage(
                        row,
                        topic_tagger,
                        max_tags=max_tags,
                        timeout=self.timeouts.topic_tag,
                    ),
                )
            await _timed(
                "embed",
                embed_stage(
                    row,
                    embedder,
                    timeout=self.timeouts.embed,
                    per_chunk_timeout=self.timeouts.embed_per_chunk,
                ),
            )
            # The server can report a smaller window only now, having refused the
            # configured truncation during the embed: it was unreachable when
            # this file was chunked, or was redeployed with a smaller window
            # after this client read it. Chunks sized for the larger window would
            # be stored with only their head embedded, apparently indexed but
            # partly unsearchable. Fail before the store instead, so a retry
            # chunks the file for the window the server now serves.
            served_after_embed = await self._embedded_window(embedder, configured_window)
            if served_after_embed != embedder_window:
                cut = await asyncio.to_thread(
                    self._chunks_over_window, row, served_after_embed, length_function, unmeasured_is_over=True
                )
                if cut:
                    raise PipelineError(
                        f"Nothing stored: the embedder now serves {served_after_embed} tokens, less than the "
                        f"{embedder_window} this file was chunked for, so {len(cut)} chunk(s) would be embedded "
                        f"from their first {served_after_embed - 1} tokens only. Retry the file: it will be "
                        f"chunked for {served_after_embed}.",
                        code="EMBEDDER_WINDOW_SHRANK",
                        status_code=503,
                    )
            # After the embed: the dimension is measured, not configured.
            row["embedder_provenance"] = embedder_provenance(embedder, row.get("embedder_name"), vector_field)
            # What the catalog write checks the partition's embedder against (#958).
            row["embedder_fingerprint"] = getattr(embedder, "vector_fingerprint", None)
            # Re-index (``replace=True``) is insert-before-delete: snapshot the
            # file's existing chunk ids *before* the store stage inserts the new
            # set, then delete exactly that old set after a successful insert.
            # Worker pipelines defer that delete until after the catalog row is
            # successfully written; direct pipeline callers clean it up here.
            # The Milvus collection is ``auto_id``, so a plain insert can never
            # overwrite the previous chunks — without this cleanup every re-index
            # duplicates the whole file (#657). Insert-before-delete also means a
            # re-index that fails before/at store leaves the old chunks intact
            # (never an empty window).
            #
            # KNOWN SEAMS (Milvus has no transactions — both are strictly better
            # than the pre-fix behaviour, which duplicated on every re-index):
            #   * Not atomic under concurrency. Two overlapping re-indexes of the
            #     *same* file snapshot the same old ids and both keep their new
            #     set, leaving duplicates. With ``FILE_FENCES=postgres`` the file
            #     fence serializes replaces per (partition, file_id) (#1430); the
            #     ``ray`` default still allows the overlap.
            #   * A crash after store but before cleanup can orphan the old
            #     chunks; no reconciler removes them yet.
            row.pop(REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY, None)
            row.pop(REPLACE_OLD_CHUNK_IDS_ROW_KEY, None)
            replace = bool(row.get("replace"))
            old_chunk_ids = await self.existing_chunk_ids(row) if replace else []
            await _timed(
                "store",
                store_stage(
                    row,
                    self.vector_store,
                    indexed_at=_indexed_at,
                    timeout=self.timeouts.store,
                    per_chunk_timeout=self.timeouts.store_per_chunk,
                    vector_field=vector_field,
                ),
            )
            # BUG (#657 follow-up): ``store_stage`` completes successfully even
            # when it stores zero chunks — an empty/whitespace-only file, a
            # parser that extracts no text, etc. all legitimately chunk down to
            # ``[]`` without raising (see chunk_stage / BaseChunker.chunk). If the
            # delete below fired on ``old_chunk_ids`` alone, a re-index that
            # produces no new chunks would delete the *entire* previous chunk set
            # and leave the file with zero chunks in Milvus — worse than the
            # pre-fix duplication bug, and a violation of the "no empty window"
            # guarantee this whole insert-before-delete design is built on.
            # Gating on ``stored_count`` ensures cleanup only runs once we know
            # the new set actually replaced the old one.
            if replace and old_chunk_ids and row.get("stored_count"):
                await self.finalize_replacement(row, old_chunk_ids)
            return row
        finally:
            logger.bind(
                task_id=row.get("task_id"),
                filename=row.get("filename", ""),
                n_chunks=len(row.get("chunks") or []),
                **{f"ms_{name}": round(value) for name, value in timings.items()},
                ms_total=round(sum(timings.values())),
            ).info("indexing stage timings (ms)")

    async def run_processed_batch(
        self,
        row: MutableMapping[str, Any],
        processed: ProcessedDocument,
        *,
        stage_tracker: Any | None = None,
        chunk_offset: int,
        indexed_at: datetime,
        context: BatchIndexingContext,
        stop_requested: Callable[[], bool] | None = None,
    ) -> MutableMapping[str, Any]:
        """Index one already-parsed CSV batch through the normal stages.

        CSV orchestration uses this public seam instead of depending on the
        internal keyword arguments of :meth:`run`.
        """
        return await self.run(
            row,
            stage_tracker=stage_tracker,
            _processed=processed,
            _chunk_offset=chunk_offset,
            _indexed_at=indexed_at,
            _skip_topic_tagging=True,
            _skip_contextualization=True,
            _batch_context=context,
            stop_requested=stop_requested,
        )

    async def existing_chunk_ids(self, row: MutableMapping[str, Any]) -> list[str]:
        """Snapshot the chunk ids currently stored for this file (re-index only).

        Returns an empty list — skipping stale-chunk cleanup — when the target
        can't be resolved or the lookup fails. A snapshot failure must never lose
        the newly-indexed chunks: leftover duplicates are recoverable, deleting
        blindly is not.
        """
        file_id, partition = _replace_target(row)
        if not file_id or not partition:
            return []

        async def _lookup() -> list[str]:
            if not await self.vector_store.collection_exists(self.collection_name):
                return []
            return await self.vector_store.query_ids_by_filter(
                self.collection_name, {"partition": partition, "file_id": file_id}
            )

        try:
            # Bound the lookup by the store budget so a stalled Milvus can't hang
            # replace indexing indefinitely (a timeout just skips cleanup).
            return await run_with_optional_timeout(_lookup, self.timeouts.store)
        except Exception as exc:  # noqa: BLE001 - cleanup lookup must not fail the index
            logger.bind(task_id=row.get("task_id"), file_id=file_id, partition=partition).warning(
                f"re-index: could not snapshot existing chunks; skipping stale-chunk cleanup: {exc}"
            )
            return []

    async def finalize_replacement(self, row: MutableMapping[str, Any], ids: list[str]) -> None:
        """Delete the pre-re-index chunk set after the new chunks are stored."""
        if self.defer_replace_cleanup:
            row[REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY] = self.collection_name
            row[REPLACE_OLD_CHUNK_IDS_ROW_KEY] = ids
            return
        try:
            deleted = await run_with_optional_timeout(
                lambda: self.vector_store.delete(ids, self.collection_name), self.timeouts.store
            )
            logger.bind(task_id=row.get("task_id")).debug(f"re-index: removed {deleted} stale chunk(s) after replace")
        except Exception as exc:  # noqa: BLE001 - new chunks are stored; cleanup is best-effort
            logger.bind(task_id=row.get("task_id")).error(
                f"re-index: stored new chunks but failed to delete {len(ids)} stale chunk(s); "
                f"duplicates remain until reconciliation: {exc}"
            )

    def _effective_indexation_config(self, row: MutableMapping[str, Any]) -> IndexationPipelineConfig | None:
        raw_config = row.get("indexation_config", self.indexation_config)
        if raw_config is None:
            return None
        if isinstance(raw_config, IndexationPipelineConfig):
            return raw_config
        if isinstance(raw_config, dict):
            return IndexationPipelineConfig(**raw_config)
        raise ConfigError("indexation_config must be an IndexationPipelineConfig or dict")

    def _select_parser(self, config: IndexationPipelineConfig | None) -> DocumentParser:
        # parsing_strategy is None => the preset doesn't override PDF parsing, so
        # defer to the global dispatcher (self.parser), which routes PDFs to the
        # deployment's configured file_loaders.pdf. Only an explicit strategy
        # goes through the factory (and lazily builds that backend's pool).
        if config is not None and self.parser_factory is not None and config.parsing_strategy is not None:
            return self.parser_factory(config.parsing_strategy)
        return self.parser

    @staticmethod
    def _warn_on_embedder_overflow(
        row: MutableMapping[str, Any],
        window: int | None,
        length_function: Callable[[str], int] | None = None,
    ) -> None:
        """Warn when a chunk will be silently truncated by the embedder.

        vLLM sends ``truncate_prompt_tokens = max_model_len - 1``, so anything
        past that is dropped *before* it is embedded — no error, no log, just a
        vector that describes part of the chunk while the store keeps all of it.
        Retrieval then misses text the chunk visibly contains.

        The chunker deliberately does not prevent every case: an indivisible
        unit (a table row larger than the window) is kept whole rather than cut
        into fragments that are no longer valid rows. This makes that trade
        visible instead of silent.

        ``chunk.token_count`` is a *lower bound* on what actually gets embedded:
        contextualization rewrites ``text`` with the ``[CONTEXT]`` envelope via
        ``model_copy`` without refreshing the count, and the envelope only adds.
        So the stored count settles almost every chunk on its own — over the
        limit is already conclusive, and far enough under it cannot be pushed
        over by an envelope. Only the band in between is re-tokenised. Every
        registered chunker stores the count; a chunk without one is measured.

        Re-tokenising every chunk cost ~360 ms per 3000-chunk document (more
        than double that with the production tiktoken counter). The
        pipeline runs this check in a thread, like the chunker.
        """
        offenders = IndexingPipeline._chunks_over_window(row, window, length_function)
        if not offenders:
            return
        limit = window - 1  # truncate_prompt_tokens
        chunks = row.get("chunks") or []
        worst, worst_tokens = max(offenders, key=lambda pair: pair[1])
        logger.bind(
            task_id=row.get("task_id"),
            filename=row.get("filename", ""),
            partition=row.get("partition"),
            embedder_window=window,
            truncate_at=limit,
            offending_chunks=len(offenders),
            total_chunks=len(chunks),
            worst_tokens=worst_tokens,
            worst_chunk_index=getattr(worst, "chunk_index", None),
            worst_chunk_type=getattr(getattr(worst, "chunk_type", None), "value", None),
        ).warning(
            f"{len(offenders)} chunk(s) exceed the embedder's {limit}-token limit "
            f"(largest {worst_tokens}) and will be truncated before embedding — "
            f"their tail will not be retrievable"
        )

    @staticmethod
    def _chunks_over_window(
        row: MutableMapping[str, Any],
        window: int | None,
        length_function: Callable[[str], int] | None = None,
        *,
        unmeasured_is_over: bool = False,
    ) -> list[tuple[Any, int | None]]:
        """The row's chunks longer than what *window* embeds, with their token
        counts. How they are measured is explained in _warn_on_embedder_overflow.

        A chunk with no stored count is measured. Without a counter it cannot
        be, and it is left out, or listed with a None count when
        *unmeasured_is_over*: a check that must not store a cut chunk has to
        assume the worst."""
        if not window or window <= 0:
            return []
        limit = window - 1  # truncate_prompt_tokens
        chunks = row.get("chunks") or []

        def tokens(chunk: Any) -> int | None:
            stored = getattr(chunk, "token_count", None)
            text = getattr(chunk, "text", None)
            if not text:
                return stored or 0
            if length_function is None:
                return stored
            # Conclusive on the stored count alone: already over, or too far
            # under for any envelope to close the gap.
            if stored is not None and (stored > limit or stored <= limit - _ENVELOPE_HEADROOM_TOKENS):
                return stored
            return length_function(text)

        offenders: list[tuple[Any, int | None]] = []
        for chunk in chunks:
            count = tokens(chunk)
            if count is None:
                if unmeasured_is_over:
                    offenders.append((chunk, None))
            elif count > limit:
                offenders.append((chunk, count))
        return offenders

    @staticmethod
    async def _embedded_window(embedder: Any, configured: int | None) -> int | None:
        """The window *embedder* really embeds: the configured one, or the
        endpoint's own when that is smaller (``Embedder.served_window``).

        Chunk sizing and the overflow warning both follow it. Chunks sized for a
        window the server no longer accepts are embedded from their head only,
        and their tail is never retrievable.
        """
        if not configured:
            return configured
        served_window = getattr(embedder, "served_window", None)
        served = await served_window() if served_window is not None else None
        if isinstance(served, int) and 0 < served < configured:
            return served
        return configured

    def _select_chunker(
        self,
        config: IndexationPipelineConfig | None,
        embedder_name: str = "default",
        window: int | None = None,
        *,
        window_lowered: bool = False,
    ) -> ChunkingStrategy:
        if config is not None and self.chunker_factory is not None:
            # Decided from the signature, never by calling and catching
            # TypeError: a compatible factory that raises TypeError internally
            # would then be invoked a second time, duplicating whatever it had
            # already done and reporting the arity fallback instead of the real
            # error.
            if _accepts_embedder_window(self.chunker_factory):
                return self.chunker_factory(config.chunking, window)
            # A factory predating the window argument still works; it just falls
            # back to the chunker's own default bound.
            return self.chunker_factory(config.chunking)
        # self.chunker was built at startup for the configured window; the
        # embedder serving less needs the same chunking bounded by what it serves.
        if (
            window_lowered
            and self.default_chunking is not None
            and self.chunker_factory is not None
            and _accepts_embedder_window(self.chunker_factory)
        ):
            return self.chunker_factory(self.default_chunking, window)
        return self.chunker

    async def check_embedder(self, embedder_name: str | None) -> None:
        """Embed one short text through the embedder a file of ``embedder_name`` would use.

        Raises what the embedder raises: a connection error or a timeout when
        its service is down. An answer without exactly one non-empty vector
        (an HTTP 200 with ``{"data": []}``) raises ``EmbeddingAPIError`` with a
        503: the service is up but can't embed, a dependency failure, found
        here rather than by the embed stage after the parse.

        The request takes an ``embed_indexing`` permit, as the embed stage's
        do: it reaches the same endpoint, ahead of a file's batches.
        """
        from core.utils.exceptions import EmbeddingAPIError

        with indexing_embedding_permits():
            vectors = await self._select_embedder({"embedder_name": embedder_name}).embed(["health check"])
        if not isinstance(vectors, list) or len(vectors) != 1 or not vectors[0]:
            count = len(vectors) if isinstance(vectors, list) else type(vectors).__name__
            raise EmbeddingAPIError(
                f"The embedder's health check got {count} vector(s) for one text, not one non-empty vector",
                status_code=503,
            )

    def _select_embedder(self, row: MutableMapping[str, Any]) -> Embedder:
        embedder_name = row.get("embedder_name")
        if embedder_name and self.embedder_factory is not None:
            return self.embedder_factory(str(embedder_name))
        return self.embedder

    def _select_vlm(self, config: IndexationPipelineConfig | None) -> tuple[VLM | None, str | None]:
        """Pick the captioning VLM instance and its endpoint name for logging
        (availability only — policy is in ``_should_caption``).

        Captioning is an enrichment step, so an unresolvable endpoint name must
        not fail the file — same rationale as ``_select_contextualizer`` /
        ``_select_topic_tagger``. A named VLM whose endpoint was deleted or
        renamed after assignment (the factory raises ``KeyError``) falls back to
        the legacy VLM with a warning instead of breaking indexing for the whole
        partition.
        """
        if config is not None and self.vlm_factory is not None:
            name = config.vlm or "default"
            try:
                return self.vlm_factory(name), name
            except KeyError as exc:
                logger.warning(f"Skipping named VLM: cannot resolve '{name}' ({exc}) — falling back to the default VLM")
                return self.vlm, "default"
        return self.vlm, "default"

    def _should_caption(self, row: MutableMapping[str, Any], config: IndexationPipelineConfig | None) -> bool:
        """Decide whether to caption this document's images.

        A standalone image file's caption is its only text content, so it is
        always captioned when a VLM is available (legacy ``ImageLoader``
        parity). Images embedded in other documents are gated solely by the
        per-partition ``enable_image_captioning`` setting — the deployment's
        ``IMAGE_CAPTIONING`` env flag only seeds that setting's default on the
        ``default`` preset at first boot (see ``PresetService._finalize_seed``);
        it is not re-checked here, so a preset can enable/disable captioning
        independent of the current env value.
        """
        document = row.get("document")
        if isinstance(document, Document) and document.content_type is DocumentType.IMAGE:
            return True
        return config.enable_image_captioning if config is not None else True

    def _select_contextualizer(
        self, config: IndexationPipelineConfig | None
    ) -> tuple[ChunkContextualizer | None, str | None]:
        if config is not None:
            if not config.enable_contextualization:
                return None, None
            if self.contextualizer_factory is not None:
                name = config.contextualization_llm or "default"
                try:
                    return self.contextualizer_factory(name), name
                except KeyError as exc:
                    # Only an unresolvable endpoint name (the factory raises KeyError)
                    # is skipped — contextualization is an enhancement and must not fail
                    # the file over a missing/typo'd LLM. Any other factory error (prompt
                    # load, bad client config, ...) is a real fault and is left to surface.
                    logger.warning(f"Skipping contextualization: cannot resolve LLM '{name}' ({exc})")
                    return None, None
        if self.contextualizer is None:
            return None, None
        return self.contextualizer, "default"

    def _select_topic_tagger(self, config: IndexationPipelineConfig | None) -> tuple[TopicTagger | None, str | None]:
        if config is not None:
            if not config.enable_topic_tagging:
                return None, None
            if self.topic_tagger_factory is not None:
                name = config.topic_tagging_llm or "default"
                try:
                    return self.topic_tagger_factory(name), name
                except KeyError as exc:
                    # Only an unresolvable endpoint name (KeyError) is skipped; any other
                    # factory error is a real fault and is left to surface, not masked.
                    logger.warning(f"Skipping topic tagging: cannot resolve LLM '{name}' ({exc})")
                    return None, None
        if self.topic_tagger is None:
            return None, None
        return self.topic_tagger, "default"


def build_indexing_pipeline(
    *,
    parser: DocumentParser,
    chunker: ChunkingStrategy,
    embedder: Embedder,
    vector_store: VectorStore,
    vlm: VLM | None = None,
    caption_prompt: str | None = None,
    contextualizer: ChunkContextualizer | None = None,
    topic_tagger: TopicTagger | None = None,
    timeouts: PipelineTimeouts | None = None,
    indexation_config: IndexationPipelineConfig | None = None,
    parser_factory: Callable[[str], DocumentParser] | None = None,
    chunker_factory: Callable[..., ChunkingStrategy] | None = None,
    default_chunking: Any = None,
    embedder_window_resolver: Callable[[str], int | None] | None = None,
    vector_field_resolver: Callable[[str], str | None] | None = None,
    embedder_factory: Callable[[str], Embedder] | None = None,
    vlm_factory: Callable[[str], VLM] | None = None,
    contextualizer_factory: Callable[[str], ChunkContextualizer] | None = None,
    topic_tagger_factory: Callable[[str], TopicTagger] | None = None,
    defer_replace_cleanup: bool = False,
    caption_concurrency: int | None = None,
    save_markdown: bool = False,
    upload_store: ObjectStore | None = None,
) -> IndexingPipeline:
    """Build the default sequential indexing pipeline."""

    return IndexingPipeline(
        parser=parser,
        chunker=chunker,
        embedder=embedder,
        vector_store=vector_store,
        vlm=vlm,
        caption_prompt=caption_prompt,
        contextualizer=contextualizer,
        topic_tagger=topic_tagger,
        timeouts=timeouts or PipelineTimeouts(),
        indexation_config=indexation_config,
        parser_factory=parser_factory,
        chunker_factory=chunker_factory,
        default_chunking=default_chunking,
        embedder_window_resolver=embedder_window_resolver,
        vector_field_resolver=vector_field_resolver,
        embedder_factory=embedder_factory,
        vlm_factory=vlm_factory,
        contextualizer_factory=contextualizer_factory,
        topic_tagger_factory=topic_tagger_factory,
        defer_replace_cleanup=defer_replace_cleanup,
        caption_concurrency=caption_concurrency,
        save_markdown=save_markdown,
        upload_store=upload_store,
    )


async def _save_markdown(row: MutableMapping[str, Any], upload_store: ObjectStore | None) -> None:
    """Store the parsed markdown as ``{key}.md``, next to the upload's object.

    Runs after captioning, so image descriptions are already in the text. The
    upload is found by its ``object_key`` (its ``source`` for a task without
    one), not by the path the parser read, which another store gives as a
    temporary copy. A ``source`` the store doesn't keep (a file stored under
    an earlier ``data_dir``, or a URL MCP indexed before it downloaded there)
    is skipped, since the copy would land where nothing cleans up; so is a
    legacy name with no room for ``.md``. With the filesystem store, the copy
    is ``<upload>.md`` next to the file, as before, whether or not the upload
    has a suffix.
    Rendering runs off the event loop. Best effort: a debugging copy must
    never fail the file, so an error in either step is only logged.
    """
    document = row.get("document")
    processed = row.get("processed_document")
    if upload_store is None or document is None or not isinstance(processed, ProcessedDocument):
        return
    log = logger.bind(task_id=row.get("task_id"), filename=row.get("filename", ""))
    metadata = getattr(document, "metadata", None) or {}
    key = upload_store.key_of(metadata)
    if key is None:
        log.warning(f"SAVE_MARKDOWN: skipping {metadata.get('source')}, which the upload store doesn't keep")
        return
    try:
        sidecar = markdown_sidecar_key(key)
    except InvalidObjectKeyError:
        log.debug(f"SAVE_MARKDOWN: skipping {key}, which has no room for a markdown sidecar")
        return
    try:
        markdown = await asyncio.to_thread(_render_markdown, processed)
        await upload_store.put_bytes(sidecar, markdown.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - a debugging copy must not fail the file
        log.warning(f"SAVE_MARKDOWN: could not store {sidecar}: {exc}")


def _render_markdown(processed: ProcessedDocument) -> str:
    """Join a document's text blocks into a readable markdown file.

    Once the document spans more than one page, a ``<!-- page N -->`` line
    opens each run of blocks from page N. Images that were never described
    still have their parser placeholder (``![](docling_img_3)``) in the text,
    pointing at bytes released after the caption decision; each becomes its
    alt text, or ``[Image]`` when it has none, the fallback
    ``normalize_data_uri_images`` uses. Remote images keep their link, which
    still resolves.
    """
    readable_refs: dict[str, str] = {}
    for image in processed.images:
        ref = image.metadata.get("markdown_ref")
        if not ref or image.caption or image.source_url:
            continue
        readable_refs[ref] = (image.metadata.get("alt") or "").strip() or "[Image]"

    pages = {block.page_number for block in processed.text_blocks if block.page_number is not None}
    mark_pages = len(pages) > 1 or bool(pages - {1})

    parts: list[str] = []
    last_page: int | None = None
    for block in processed.text_blocks:
        text = block.text
        for ref, readable in readable_refs.items():
            text = text.replace(ref, readable)
        if not text:
            continue
        if mark_pages and block.page_number is not None and block.page_number != last_page:
            parts.append(f"<!-- page {block.page_number} -->")
            last_page = block.page_number
        parts.append(text)
    return "\n\n".join(parts)


def _raise_nothing_to_index(row: MutableMapping[str, Any], *, caption_ran: bool) -> NoReturn:
    processed = row.get("processed_document")
    caption_error = (row.get("degraded_stages") or {}).get("caption")
    # What the parser degraded itself, such as images it dropped uncaptioned:
    # the file's own outcome, not a captioning failure.
    parser_reason = (getattr(processed, "degraded_stages", None) or {}).get("caption")
    if caption_error is not None and caption_error != parser_reason:
        raise PipelineError(f"Nothing to index: image captioning failed: {caption_error}")
    if parser_reason is not None:
        raise NoIndexableContentError(
            f"No text was extracted and the document's images were not captioned: {parser_reason}"
        )
    images = getattr(processed, "images", None) or []
    if images and not caption_ran:
        raise NoIndexableContentError(
            f"No text was extracted and the document's {len(images)} image(s) were not captioned."
        )
    raise NoIndexableContentError("No indexable content was extracted from this document.")


def _release_image_bytes(row: MutableMapping[str, Any]) -> None:
    """Drop extracted image payloads once the caption decision has resolved.

    ``ImageBlock.image_bytes`` is raw PNG/JPEG lifted out of the document. The
    only consumer is ``caption_stage``: ``caption_one``
    (``services/workers/stages/caption.py``) hands the payload straight to
    ``VLM.caption_image``, which base64-encodes it for the request. Nothing
    downstream reads it. Chunking works from ``text_blocks``, and the caption has
    already been substituted into those via ``metadata["markdown_ref"]``; no
    post-caption stage touches ``.images`` at all.

    ``ImageBlock.image_url`` would also encode these bytes, but it has no callers
    anywhere in the tree — do not grep for it when re-checking this release, or
    the real reader above is the one you will miss.

    Held to the end of ``run()`` they outlast the file itself: a figure-heavy
    PDF through Marker extracts images that routinely exceed the source, and
    they survived embed and store — measured at 10.5 MB on a ten-image document
    where ``raw_bytes`` had already been freed. Same failure as
    ``_release_raw_bytes`` fixes, on the larger payload.

    Deliberately outside the ``vlm is not None`` branch. Captioning is optional
    and best-effort, so when it is disabled or the VLM is unresolvable the bytes
    are never read by anyone — holding them then is pure waste. Reached whether
    captioning ran, was skipped, or failed: ``_timed_enrichment`` swallows an
    enrichment failure, and a failed caption makes the bytes no more useful than
    a successful one.

    ``ImageBlock.pil_image`` goes too: it is the same figure still decoded, which
    a parser hands over instead of the bytes so that it is PNG-encoded only when
    captioning runs. Still decoded, it is several times the size of its PNG.

    Only ``image_bytes`` and ``pil_image`` are cleared. ``caption``,
    ``page_number``, ``mime_type``, ``source_url`` and ``metadata`` stay — the
    substitution and the chunkers read them.
    """
    processed = row.get("processed_document")
    for image in getattr(processed, "images", ()) or ():
        image.image_bytes = b""
        image.pil_image = None


def _release_raw_bytes(row: MutableMapping[str, Any]) -> None:
    """Drop the file payload once parsing has consumed it.

    ``Document.raw_bytes`` is the whole file, read into memory by
    ``indexer_actor._load_document`` before the pipeline starts. Nothing after
    ``parse_stage`` needs it: the remaining reads of ``row["document"]`` are
    ``content_type`` (the caption decision) and ``id``/``partition`` (the
    re-index delete target) — all of which survive this.

    Holding it to the end of ``run()`` kept the payload resident through
    contextualization, embedding and the vector-store write — the slow,
    network-bound stages where a batch spends nearly all its wall-clock. With
    ``ray.indexer.max_tasks_per_worker`` defaulting to 50, that is up to 50 whole
    files resident in one worker process at once, which is the OOM that #909's
    ``max_restarts`` recovers *from*. Freeing here bounds residency to the parse.

    Only reached on a successful parse: ``parse_stage`` re-raises, so a failure
    leaves the payload intact for the caller. Rows are never re-run
    (``ingest_batch`` runs each exactly once, and a task retry builds a fresh row
    by re-reading the file), so no parser sees a document this has emptied.

    This is the residency half of #846. It does not stop the file being read into
    memory in the first place — that needs a path-carrying ``Document``.
    """
    document = row.get("document")
    if isinstance(document, Document):
        document.raw_bytes = None


def _replace_target(row: MutableMapping[str, Any]) -> tuple[str | None, str | None]:
    """Resolve ``(file_id, partition)`` for a re-index row.

    ``file_id`` is the document's identity (``Document.id`` == ``Chunk.file_id``
    in Milvus); ``partition`` scopes the delete so only this file's chunks in
    this partition are ever touched.
    """
    document = row.get("document")
    file_id = getattr(document, "id", None)
    partition = row.get("partition") or getattr(document, "partition", None)
    return file_id, partition


__all__ = ["IndexingPipeline", "PipelineTimeouts", "build_indexing_pipeline"]
