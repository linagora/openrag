"""asyncpg-backed :class:`ModelEndpointRepository`.

Manages the ``model_endpoints`` table — named inference endpoint
configurations for embedders, LLMs, rerankers, and VLMs. Phase 14D
replaces the earlier stub with real SQL.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

import asyncpg
from core.config.model_endpoints import (
    DEFAULT_ENDPOINT_ALIAS,
    ModelEndpointConfig,
    ModelEndpointRow,
    ModelEndpointType,
    material_embedder_changes,
    normalize_embedder_extra,
)
from core.models.embedder_swap import EmbedderSwapStatus
from core.models.readiness import ConfigurationReferenceFinding, ModelEndpointDiscovery, ModelEndpointTarget
from core.ports.model_endpoint_repo import EndpointEditGuard, ModelEndpointRepository
from core.utils.exceptions import ConflictError, NotFoundError, ValidationError
from core.utils.logging import get_logger
from core.vector_stores.vector_field import allocate_vector_field_name

logger = get_logger()

# 'is_default' is deliberately excluded: a bare ``UPDATE ... SET is_default = true``
# cannot clear the previous default in the same statement, so it would leave two
# is_default=true rows for one model_type — and load_all() then resolves the
# 'default' alias to whichever endpoint sorts last by name, not the one the caller
# picked. (Verified against the live admin API: a single PUT of {"is_default": true}
# on a non-default endpoint yielded two defaults for the type.) Promotion must go
# through set_default / delete_and_promote_default, which clear-then-set inside one
# transaction; ModelEndpointService.update_model_endpoint routes is_default there.
# ``vector_field`` is absent too: an endpoint keeps its vectors' field for life.
_ALLOWED_UPDATE_FIELDS = frozenset({"endpoint", "model_name", "batch_size", "timeout", "extra"})

# Running embedder swaps re-embedding partitions with an endpoint.
_RUNNING_SWAPS_ONTO_SQL = (
    "SELECT COUNT(*)::int FROM partition_embedder_swaps WHERE target_embedder = $1 AND status = $2"
)

# Endpoint names are referenced by value elsewhere, and nothing updates those
# references when an endpoint is renamed (#770) — so ``rename()`` cascades to
# every known reference in the same transaction as the name change. Direct
# endpoint-name columns on ``partitions``, keyed by the model_type they hold:
_PARTITION_COLUMN_BY_TYPE = {"embedder": "embedder", "llm": "chat_llm"}
# Endpoint-name keys embedded in ``pipeline_presets.config`` (JSONB), by the
# preset_type that carries them — see core/config/retrieval_pipeline.py and
# core/config/indexation_pipeline.py for the field definitions.
_RETRIEVAL_PRESET_KEYS_BY_TYPE = {"llm": ("llm",), "reranker": ("reranker",)}
_INDEXATION_PRESET_KEYS_BY_TYPE = {
    "llm": ("contextualization_llm", "metadata_extraction_llm", "topic_tagging_llm"),
    "vlm": ("vlm",),
    "stt": ("stt",),
}

# A delete has to do something about the partition columns above, and the right
# something differs by column — the asymmetry is the whole point (#762).
#
# BLOCK: `embedder` names the model a partition's vectors were built with.
# Clearing it (the ``_clear_preset_references`` shape) would silently repoint an
# indexed partition at a different embedding model, which is exactly the
# corruption this guards against — there is no safe fallback, so the delete is
# refused and the operator reassigns first.
_BLOCKING_PARTITION_COLUMN_BY_TYPE = {"embedder": "embedder"}
# CLEAR: `chat_llm` is resolved per request and falls back to the default LLM
# when unset, so clearing it restores exactly the behaviour a dangling name
# would have limped along with anyway — minus the dead name in the UI.
_CLEARABLE_PARTITION_COLUMN_BY_TYPE = {"llm": "chat_llm"}

# Partitions a delete would break: the ones naming the endpoint outright, plus
# — when it is the default being deleted — the ones riding the `default` alias
# that already hold files, which promotion would move to another model. An
# alias partition with no files just follows the promoted survivor, the same as
# on any change of default: a partition is pinned off the alias when it first
# receives data (PartitionService.pin_embedder_for_write), so an empty one has
# nothing to strand. Split so the error can say which is which.
_EMBEDDER_USAGE_SQL = """
    SELECT
        COUNT(*) FILTER (WHERE embedder = $1)::int AS direct,
        COUNT(*) FILTER (
            WHERE $2::boolean AND embedder = $3
              AND EXISTS (SELECT 1 FROM files f WHERE f.partition_name = partitions.partition)
        )::int AS via_default
    FROM partitions
    """
# Run inside a change of default embedder: the partitions still riding the
# `default` alias that already hold files keep the outgoing default by name. The
# first write pins a partition itself; this catches the ones indexed before that
# existed, so a default change never moves indexed vectors to another model.
_PIN_INDEXED_ALIAS_PARTITIONS_SQL = """
    UPDATE partitions p
    SET embedder = $1, updated_at = now()
    WHERE p.embedder = $2
      AND EXISTS (SELECT 1 FROM files f WHERE f.partition_name = p.partition)
    RETURNING p.partition
    """
# Same resolution, for every endpoint at once (powers ``used_by_partitions`` on
# the list view). Types with no partition column — reranker, vlm, stt — are
# referenced through presets rather than partitions and correctly count 0.
#
# ``chat_llm IS NULL`` counts for the default LLM: the column is optional and
# ChatService.resolve_chat_request falls through to the catalog default for a partition
# that sets none, so those partitions really are served by that endpoint. The
# embedder column has no such case — it is NOT NULL, defaulting to the alias.
_PARTITION_USAGE_COUNTS_SQL = """
    SELECT e.name, e.model_type, COUNT(p.partition)::int AS cnt
    FROM model_endpoints e
    LEFT JOIN partitions p ON (
        (e.model_type = 'embedder' AND (p.embedder = e.name OR (e.is_default AND p.embedder = $1)))
        OR (
            e.model_type = 'llm'
            AND (p.chat_llm = e.name OR (e.is_default AND (p.chat_llm = $1 OR p.chat_llm IS NULL)))
        )
    )
    GROUP BY e.name, e.model_type
    """

# Run inside an embedder delete, whose field is dropped next. The files still
# recorded in it — re-embedded by a swap cancelled before it completed, so their
# partition never moved there — lose the vectors that record points to. And the
# field's name is free again (allocate_vector_field_name): an endpoint created
# under the same name gets it back, and a swap onto it would skip these files as
# already done, then complete with them absent from search. Forgetting the field
# makes them unrecorded, which a swap re-embeds.
_FORGET_DROPPED_VECTOR_FIELD_SQL = """
    UPDATE files
    SET indexation_config = indexation_config - 'embedder_vector_field'
    WHERE indexation_config->>'embedder_vector_field' = $1
    """

# Count existing files by either their current partition assignment or their
# recorded vector field. The branches let PostgreSQL plan each match separately,
# and the partition branch excludes files already counted by vector field.
_EMBEDDER_INDEXED_USAGE_SQL = """
    WITH target AS (
        SELECT e.name, e.vector_field, e.is_default
        FROM model_endpoints e
        WHERE e.name = $1 AND e.model_type = $2
    ), matching_files AS (
        SELECT f.partition_name
        FROM target e
        JOIN files f ON f.indexation_config->>'embedder_vector_field' = e.vector_field

        UNION ALL

        SELECT f.partition_name
        FROM target e
        JOIN partitions p ON (p.embedder = e.name OR (e.is_default AND p.embedder = $3))
        JOIN files f ON f.partition_name = p.partition
        WHERE (f.indexation_config->>'embedder_vector_field' = e.vector_field) IS NOT TRUE
    )
    SELECT partition_name AS partition, COUNT(*)::int AS file_count
    FROM matching_files
    GROUP BY partition_name
    ORDER BY file_count DESC, partition_name
    """


class PgModelEndpointRepository(ModelEndpointRepository):
    """asyncpg-backed implementation of :class:`ModelEndpointRepository`."""

    def __init__(self, pool_getter: Callable[[], asyncpg.Pool]) -> None:
        self._pool_getter = pool_getter

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool_getter()

    @staticmethod
    def _to_model(row: asyncpg.Record) -> ModelEndpointRow:
        return ModelEndpointRow(
            name=row["name"],
            model_type=row["model_type"],
            endpoint=row["endpoint"],
            model_name=row["model_name"],
            batch_size=row["batch_size"],
            timeout=row["timeout"],
            extra=row["extra"] or {},
            is_default=row["is_default"],
            vector_field=row["vector_field"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def create(self, row: ModelEndpointRow) -> ModelEndpointRow:
        if row.model_type == "embedder":
            row = row.model_copy(update={"extra": normalize_embedder_extra(row.extra)})
        # A bare INSERT with is_default=true cannot clear the previous default, so
        # POST /model-endpoints/ {"is_default": true} would leave two is_default=true
        # rows for one model_type (same hazard the update path avoids by routing
        # through set_default). Demote any existing default in the SAME transaction
        # as the insert so the new endpoint becomes the sole default atomically.
        #
        # A new default embedder also keeps indexed partitions on the old one —
        # see ``_keep_indexed_partitions_on_outgoing_default``.
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    if row.is_default:
                        if row.model_type == "embedder":
                            await conn.execute("LOCK TABLE partitions IN SHARE ROW EXCLUSIVE MODE")
                            outgoing = await conn.fetchval(
                                "SELECT name FROM model_endpoints WHERE model_type = $1 AND is_default FOR UPDATE",
                                row.model_type,
                            )
                            await self._keep_indexed_partitions_on_outgoing_default(
                                conn, row.model_type, outgoing, row.name
                            )
                        await conn.execute(
                            "UPDATE model_endpoints SET is_default = false, updated_at = now() WHERE model_type = $1",
                            row.model_type,
                        )
                    vector_field = await self._allocate_vector_field(conn, row)
                    rec = await conn.fetchrow(
                        """
                        INSERT INTO model_endpoints
                            (name, model_type, endpoint, model_name, batch_size, timeout, extra,
                             is_default, vector_field)
                        VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9)
                        RETURNING *
                        """,
                        row.name,
                        row.model_type,
                        row.endpoint,
                        row.model_name,
                        row.batch_size,
                        row.timeout,
                        row.extra,
                        row.is_default,
                        vector_field,
                    )
        except asyncpg.UniqueViolationError as exc:
            # The service's preflight check cannot make a concurrent create
            # atomic. Surface the same typed 409 to both an admin race and a
            # startup-seeding race instead of leaking a database exception.
            raise ValidationError(
                f"Endpoint '{row.name}' of type '{row.model_type}' already exists.",
                status_code=409,
                code="ENDPOINT_EXISTS",
            ) from exc
        return self._to_model(rec)

    @staticmethod
    async def _allocate_vector_field(conn: asyncpg.Connection, row: ModelEndpointRow) -> str | None:
        """The dense field a new embedder will own; ``None`` for other endpoint types.

        Allocated inside the insert's transaction, under a lock that keeps two
        creates from picking the same name. Any ``vector_field`` on ``row`` is
        ignored: the server owns the column.
        """
        if row.model_type != "embedder":
            return None
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('model_endpoints.vector_field'))")
        taken = await conn.fetch("SELECT vector_field FROM model_endpoints WHERE vector_field IS NOT NULL")
        return allocate_vector_field_name(row.name, {rec["vector_field"] for rec in taken})

    async def get(self, name: str, model_type: str) -> ModelEndpointRow | None:
        rec = await self.pool.fetchrow(
            "SELECT * FROM model_endpoints WHERE name = $1 AND model_type = $2",
            name,
            model_type,
        )
        return self._to_model(rec) if rec else None

    async def list_all(self, model_type: str | None = None) -> list[ModelEndpointRow]:
        if model_type is not None:
            rows = await self.pool.fetch(
                "SELECT * FROM model_endpoints WHERE model_type = $1 ORDER BY name",
                model_type,
            )
        else:
            rows = await self.pool.fetch(
                "SELECT * FROM model_endpoints ORDER BY model_type, name",
            )
        return [self._to_model(r) for r in rows]

    async def discover_readiness_targets(
        self, *, default_model_kinds: tuple[ModelEndpointType, ...] = ()
    ) -> ModelEndpointDiscovery:
        rows = await self.pool.fetch(
            """
            WITH used_presets AS (
                SELECT DISTINCT indexation_preset AS name, 'indexation'::text AS preset_type
                FROM partitions
                WHERE indexation_preset IS NOT NULL
                UNION
                SELECT DISTINCT retrieval_preset AS name, 'retrieval'::text AS preset_type
                FROM partitions
                WHERE retrieval_preset IS NOT NULL
            ),
            missing_presets AS (
                SELECT
                    used.name,
                    CASE used.preset_type
                        WHEN 'indexation' THEN 'indexation_preset'
                        ELSE 'retrieval_preset'
                    END AS reference_kind
                FROM used_presets AS used
                LEFT JOIN pipeline_presets AS preset
                    ON preset.name IS NOT DISTINCT FROM used.name
                    AND preset.preset_type = used.preset_type
                WHERE preset.name IS NULL
            ),
            direct_references AS (
                SELECT embedder AS provider, 'embedder'::text AS kind
                FROM partitions
                UNION
                SELECT chat_llm AS provider, 'llm'::text AS kind
                FROM partitions
                WHERE chat_llm IS NOT NULL AND chat_llm <> ''
            ),
            preset_references AS (
                SELECT preset.config ->> 'llm' AS provider, 'llm'::text AS kind
                FROM used_presets AS used
                JOIN pipeline_presets AS preset
                    ON preset.name = used.name
                    AND preset.preset_type = used.preset_type
                WHERE used.preset_type = 'retrieval'
                UNION
                SELECT COALESCE(NULLIF(preset.config ->> 'reranker', ''), 'default'), 'reranker'::text
                FROM used_presets AS used
                JOIN pipeline_presets AS preset
                    ON preset.name = used.name
                    AND preset.preset_type = used.preset_type
                WHERE used.preset_type = 'retrieval'
                    AND CASE
                        WHEN preset.config ? 'enable_reranker'
                        THEN preset.config -> 'enable_reranker' = 'true'::jsonb
                        ELSE true
                    END
                UNION
                SELECT preset.config ->> 'vlm', 'vlm'::text
                FROM used_presets AS used
                JOIN pipeline_presets AS preset
                    ON preset.name = used.name
                    AND preset.preset_type = used.preset_type
                WHERE used.preset_type = 'indexation'
                UNION
                SELECT btrim(preset.config ->> 'stt'), 'stt'::text
                FROM used_presets AS used
                JOIN pipeline_presets AS preset
                    ON preset.name = used.name
                    AND preset.preset_type = used.preset_type
                WHERE used.preset_type = 'indexation'
                    AND 'stt' = ANY($1::text[])
                UNION
                SELECT preset.config ->> 'contextualization_llm', 'llm'::text
                FROM used_presets AS used
                JOIN pipeline_presets AS preset
                    ON preset.name = used.name
                    AND preset.preset_type = used.preset_type
                WHERE used.preset_type = 'indexation'
                UNION
                SELECT preset.config ->> 'metadata_extraction_llm', 'llm'::text
                FROM used_presets AS used
                JOIN pipeline_presets AS preset
                    ON preset.name = used.name
                    AND preset.preset_type = used.preset_type
                WHERE used.preset_type = 'indexation'
                UNION
                SELECT preset.config ->> 'topic_tagging_llm', 'llm'::text
                FROM used_presets AS used
                JOIN pipeline_presets AS preset
                    ON preset.name = used.name
                    AND preset.preset_type = used.preset_type
                WHERE used.preset_type = 'indexation'
            ),
            endpoint_references AS (
                SELECT provider, kind
                FROM direct_references
                WHERE provider IS NOT NULL AND provider <> ''
                UNION
                SELECT provider, kind
                FROM preset_references
                WHERE provider IS NOT NULL AND provider <> ''
            ),
            reference_targets AS (
                SELECT
                    COALESCE(endpoint.name, reference.provider) AS provider,
                    reference.kind,
                    endpoint.endpoint,
                    endpoint.model_name,
                    endpoint.batch_size,
                    endpoint.timeout,
                    endpoint.extra,
                    COALESCE(endpoint.is_default, false) AS is_default
                FROM endpoint_references AS reference
                LEFT JOIN model_endpoints AS endpoint
                    ON endpoint.model_type = reference.kind
                    AND (
                        (reference.provider = 'default' AND endpoint.is_default)
                        OR (reference.provider <> 'default' AND endpoint.name = reference.provider)
                    )
            ),
            default_targets AS (
                SELECT
                    name AS provider,
                    model_type AS kind,
                    endpoint,
                    model_name,
                    batch_size,
                    timeout,
                    extra,
                    is_default
                FROM model_endpoints
                WHERE is_default
                    AND model_type = ANY($1::text[])
            )
            SELECT
                'endpoint'::text AS record_type,
                provider,
                kind,
                endpoint,
                model_name,
                batch_size,
                timeout,
                extra,
                is_default,
                NULL::text AS reference_kind,
                NULL::text AS reference_name
            FROM reference_targets
            UNION
            SELECT
                'endpoint'::text,
                provider,
                kind,
                endpoint,
                model_name,
                batch_size,
                timeout,
                extra,
                is_default,
                NULL::text,
                NULL::text
            FROM default_targets
            UNION
            SELECT
                'configuration_reference'::text,
                NULL::text,
                NULL::text,
                NULL::text,
                NULL::text,
                NULL::integer,
                NULL::double precision,
                NULL::jsonb,
                false,
                reference_kind,
                name
            FROM missing_presets
            """,
            list(default_model_kinds),
        )

        targets: list[ModelEndpointTarget] = []
        findings: list[ConfigurationReferenceFinding] = []
        for row in rows:
            if row["record_type"] == "configuration_reference":
                findings.append(
                    ConfigurationReferenceFinding(
                        kind=row["reference_kind"],
                        name=row["reference_name"],
                    )
                )
                continue

            config = None
            if row["endpoint"] is not None:
                config = ModelEndpointConfig(
                    name=row["provider"],
                    endpoint=row["endpoint"],
                    model_name=row["model_name"],
                    batch_size=row["batch_size"],
                    timeout=row["timeout"],
                    extra=row["extra"] or {},
                )
            targets.append(
                ModelEndpointTarget(
                    provider=row["provider"],
                    kind=row["kind"],
                    config=config,
                    is_default=row["is_default"],
                )
            )

        return ModelEndpointDiscovery(
            targets=tuple(sorted(targets, key=lambda target: (target.kind, target.provider))),
            configuration_references=tuple(sorted(findings, key=lambda finding: (finding.kind, finding.name))),
        )

    async def update(
        self,
        name: str,
        model_type: str,
        *,
        guard: EndpointEditGuard | None = None,
        extra_patch: Mapping[str, object] | None = None,
        **fields: object,
    ) -> ModelEndpointRow | None:
        updates = {k: v for k, v in fields.items() if k in _ALLOWED_UPDATE_FIELDS}
        if "extra" in updates and updates["extra"] is None:
            updates["extra"] = {}
        proposed_extra = updates.get("extra")
        if (
            model_type == "embedder"
            and isinstance(proposed_extra, Mapping)
            and "embed_concurrency" in proposed_extra
            and proposed_extra["embed_concurrency"] is None
        ):
            updates["extra"] = normalize_embedder_extra(proposed_extra)
        if extra_patch is not None and (model_type != "embedder" or "extra" in updates):
            raise ValueError("extra_patch is only valid for embedder updates without a replacement extra object")
        if not updates and not extra_patch:
            return await self.get(name, model_type)

        params: list = [name, model_type]
        sets: list[str] = []
        for col, val in updates.items():
            idx = len(params) + 1
            sets.append(f"{col} = ${idx}::jsonb" if col == "extra" else f"{col} = ${idx}")
            params.append(val)
        if extra_patch is not None:
            idx = len(params) + 1
            sets.append(f"extra = COALESCE(extra, '{{}}'::jsonb) || ${idx}::jsonb")
            params.append(dict(extra_patch))
        sql = (
            f"UPDATE model_endpoints SET {', '.join(sets)}, updated_at = now() "
            f"WHERE name = $1 AND model_type = $2 RETURNING *"
        )

        if guard is None and model_type != "embedder":
            rec = await self.pool.fetchrow(sql, *params)
            return self._to_model(rec) if rec else None
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # The lock a catalog write takes FOR SHARE on this row to record
                # a file (document_repo._refuse_if_embedder_changed). Only this
                # row: the usage read below locks nothing, so this never waits
                # on `partitions` and cannot deadlock with that write.
                locked = await conn.fetchrow(
                    "SELECT * FROM model_endpoints WHERE name = $1 AND model_type = $2 FOR UPDATE",
                    name,
                    model_type,
                )
                if locked is None:
                    return None
                existing = self._to_model(locked)
                if model_type == "embedder":
                    swap_updates = updates
                    if extra_patch is not None:
                        swap_updates = {**updates, "extra": {**existing.extra, **extra_patch}}
                    await self._refuse_edit_under_a_swap(conn, existing, swap_updates)
                if guard is not None:
                    await guard(existing, lambda: self._indexed_file_usage(conn, name, model_type))
                rec = await conn.fetchrow(sql, *params)
        return self._to_model(rec) if rec else None

    async def _refuse_edit_under_a_swap(
        self,
        conn: asyncpg.Connection,
        existing: ModelEndpointRow,
        updates: dict[str, object],
    ) -> None:
        """Refuse an edit that changes the vectors of an embedder a running swap fills.

        The swap skips a file recorded with the target's model and field, so the
        files it re-embedded before such an edit would pass for done after it,
        and the field would hold vectors from two configurations nothing tells
        apart. Acknowledging indexed data does not lift this: cancel the swap,
        or let it finish. A swap starts with this row locked FOR SHARE, so it is
        either counted here or starts after the edit.
        """
        changed = material_embedder_changes(
            existing,
            updates,
        )
        if not changed:
            return
        swapping = await conn.fetchval(_RUNNING_SWAPS_ONTO_SQL, existing.name, EmbedderSwapStatus.RUNNING.value)
        if swapping:
            raise ConflictError(
                f"Embedder '{existing.name}' is the target of {swapping} running embedder swap(s), and changing "
                f"{', '.join(changed)} would change the vectors they write. "
                "Wait for them to finish, or cancel them, before editing it.",
                code="EMBEDDER_SWAP_IN_PROGRESS",
            )

    async def rename(self, name: str, model_type: str, new_name: str) -> None:
        """Rename an endpoint and cascade the new name to every stored reference.

        Left alone, a rename silently strands every partition or preset that
        pointed at the old name — ``partitions.embedder`` / ``partitions.chat_llm``,
        and the endpoint-name fields embedded in ``pipeline_presets.config``
        (JSONB) — since nothing else in the schema updates those when the
        referenced row's name changes (#770). All writes run in this one
        transaction so a partial cascade can never leave the registry and its
        referents disagreeing.

        The caller (``ModelEndpointService.update_model_endpoint``) still owns
        refreshing the in-memory partition/preset caches afterwards — this
        method only makes the DB-side references consistent.

        Raises :class:`NotFoundError` if ``name`` vanished between the
        service's existence check and this transaction (a concurrent delete)
        — mirroring ``PgPipelinePresetRepository.rename``. Without the
        ``RETURNING`` check, a lost race would still run the cascade below,
        repointing partitions/presets at a ``new_name`` that was never
        actually created.

        Also ``LOCK``s ``partitions`` ``IN SHARE MODE`` before touching
        anything — the same lock :meth:`PgPresetRepository.delete` takes, and
        the same table :meth:`PgPartitionRepository.update_partition` writes
        to *before* its own DB-authoritative ``chat_llm`` re-check. Without
        this, a partition PATCH could validate ``name`` against the in-memory
        catalog, then block behind this transaction's cascade on the exact
        row it's about to write, and resume writing the now-renamed-away
        ``name`` straight back once this commits — permanently stranding that
        partition the moment the service's temporary alias (see
        ``ModelEndpointService._alias_renamed_name``) drops. Locking first, in
        the same order both call sites use, makes the two block on each other
        instead of interleaving: whichever transaction's ``partitions`` write
        commits first is the one the other observes.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("LOCK TABLE partitions IN SHARE MODE")

                renamed = await conn.fetchrow(
                    "UPDATE model_endpoints SET name = $3, updated_at = now() "
                    "WHERE name = $1 AND model_type = $2 RETURNING name",
                    name,
                    model_type,
                    new_name,
                )
                if renamed is None:
                    raise NotFoundError(f"Endpoint '{name}' of type '{model_type}' not found.")

                partition_col = _PARTITION_COLUMN_BY_TYPE.get(model_type)
                if partition_col:
                    await conn.execute(
                        f"UPDATE partitions SET {partition_col} = $2 WHERE {partition_col} = $1",
                        name,
                        new_name,
                    )
                if model_type == "embedder":
                    # A running swap completes by writing its target into
                    # partitions.embedder, so it must name the endpoint as it is
                    # called by then. Finished ones are history, and
                    # follow along so they keep resolving too.
                    for column in ("source_embedder", "target_embedder"):
                        await conn.execute(
                            f"UPDATE partition_embedder_swaps SET {column} = $2 WHERE {column} = $1",
                            name,
                            new_name,
                        )

                for preset_type, keys in (
                    ("retrieval", _RETRIEVAL_PRESET_KEYS_BY_TYPE.get(model_type, ())),
                    ("indexation", _INDEXATION_PRESET_KEYS_BY_TYPE.get(model_type, ())),
                ):
                    for key in keys:
                        # Indexation workers trim explicit STT selections before
                        # lookup, so the cascade must recognize the same stored
                        # whitespace-padded value during a rename.
                        reference_match = "btrim(config->>$4) = $5" if key == "stt" else "config->>$4 = $5"
                        await conn.execute(
                            f"""
                            UPDATE pipeline_presets
                            SET config = jsonb_set(config, $1::text[], to_jsonb($2::text)), updated_at = now()
                            WHERE preset_type = $3 AND {reference_match}
                            """,
                            [key],
                            new_name,
                            preset_type,
                            key,
                            name,
                        )

    async def delete(self, name: str, model_type: str) -> bool:
        result = await self.pool.execute(
            "DELETE FROM model_endpoints WHERE name = $1 AND model_type = $2",
            name,
            model_type,
        )
        return result == "DELETE 1"

    async def set_default(self, model_type: str, name: str) -> None:
        """Promote ``name`` to the default for ``model_type``, atomically.

        Locks the type's rows (FOR UPDATE) and confirms ``name`` still exists
        *inside* the transaction before clearing the old default. Without the
        lock + existence check, a concurrent delete of ``name`` between the
        caller's existence check and this transaction would make the second
        UPDATE match 0 rows AFTER the first already cleared the previous default
        — leaving the type with no default at all. Same invariant
        ``delete_and_promote_default`` protects. Raises ``NotFoundError`` if the
        target endpoint is gone.

        For an embedder, the partitions riding the ``default`` alias that already
        hold files are pinned to the outgoing default first, in the same
        transaction — see ``_keep_indexed_partitions_on_outgoing_default``.
        ``partitions`` is locked before the endpoint rows, the order every other
        writer of both tables takes (see ``delete_and_promote_default``).
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if model_type == "embedder":
                    await conn.execute("LOCK TABLE partitions IN SHARE ROW EXCLUSIVE MODE")
                rows = await conn.fetch(
                    "SELECT name, is_default FROM model_endpoints WHERE model_type = $1 FOR UPDATE",
                    model_type,
                )
                if name not in {r["name"] for r in rows}:
                    raise NotFoundError(f"Endpoint '{name}' of type '{model_type}' not found.")
                outgoing = next((r["name"] for r in rows if r["is_default"]), None)
                await self._keep_indexed_partitions_on_outgoing_default(conn, model_type, outgoing, name)
                await conn.execute(
                    "UPDATE model_endpoints SET is_default = false, updated_at = now() WHERE model_type = $1",
                    model_type,
                )
                await conn.execute(
                    "UPDATE model_endpoints SET is_default = true, updated_at = now() "
                    "WHERE name = $1 AND model_type = $2",
                    name,
                    model_type,
                )

    @staticmethod
    async def _keep_indexed_partitions_on_outgoing_default(
        conn: asyncpg.Connection,
        model_type: str,
        outgoing: str | None,
        incoming: str,
    ) -> None:
        """Pin partitions with indexed files to the embedder that built them (#762).

        A change of default embedder moves every partition on the ``default``
        alias with it. For an empty partition that is the point of the alias;
        for one with files it points queries at a model those files were never
        embedded with. So the indexed ones are written down under the outgoing
        default's name before the flag moves, and only the empty ones follow.

        Partitions are normally pinned when they first receive data
        (``PartitionService.pin_embedder_for_write``), so this only finds files
        indexed before that existed. Must run after ``partitions`` is locked.
        """
        if model_type != "embedder" or outgoing is None or outgoing == incoming:
            return
        rows = await conn.fetch(_PIN_INDEXED_ALIAS_PARTITIONS_SQL, outgoing, DEFAULT_ENDPOINT_ALIAS)
        if rows:
            logger.bind(embedder=outgoing, partitions=[r["partition"] for r in rows]).info(
                "Kept indexed partitions on the outgoing default embedder."
            )

    @staticmethod
    async def _clear_preset_references(conn: asyncpg.Connection, name: str, model_type: str) -> None:
        """Drop every preset selection naming *name*, restoring the default fallback.

        Presets reference endpoints by name in JSONB rather than through a FK, so
        nothing in the schema clears those when the row goes away. Indexation
        resolves an explicit selection *strictly* — a named endpoint that no
        longer exists fails the file instead of silently switching provider — so
        a dangling reference is not a soft fallback but a permanent break: every
        audio upload on a preset whose ``stt`` names the deleted endpoint fails
        until an admin edits the preset, with nothing surfaced at delete time.

        Clearing the key here (rather than repointing it at the survivor) is the
        same resolution ``PgPromptRepository.delete`` already uses for a deleted
        ASR prompt: an absent selection is the documented "use the default"
        state, so the preset lands back on the normal fallback path. Runs in the
        caller's transaction, before the DELETE, so no window exists where a
        preset names a row that is already gone.
        """
        for preset_type, keys in (
            ("retrieval", _RETRIEVAL_PRESET_KEYS_BY_TYPE.get(model_type, ())),
            ("indexation", _INDEXATION_PRESET_KEYS_BY_TYPE.get(model_type, ())),
        ):
            for key in keys:
                # Indexation workers trim explicit STT selections before lookup, so
                # the stored value may be whitespace-padded — match it the same way
                # ``rename`` does, or a padded reference survives the delete.
                reference_match = "btrim(config->>$1) = $3" if key == "stt" else "config->>$1 = $3"
                await conn.execute(
                    f"""
                    UPDATE pipeline_presets
                    SET config = config - $1::text, updated_at = now()
                    WHERE preset_type = $2 AND {reference_match}
                    """,
                    key,
                    preset_type,
                    name,
                )

    async def _settle_partition_references(
        self,
        conn: asyncpg.Connection,
        name: str,
        model_type: str,
        *,
        was_default: bool,
    ) -> None:
        """Refuse or clear the ``partitions`` references to a doomed endpoint.

        Runs inside ``delete_and_promote_default``'s transaction, after it has
        locked ``partitions``, so the count it refuses on cannot be raced by a
        concurrent assign (which needs a conflicting lock on the same table).
        """
        if model_type in _BLOCKING_PARTITION_COLUMN_BY_TYPE:
            row = await conn.fetchrow(_EMBEDDER_USAGE_SQL, name, was_default, DEFAULT_ENDPOINT_ALIAS)
            direct, via_default = row["direct"], row["via_default"]
            if direct or via_default:
                raise ConflictError(_embedder_in_use_message(name, direct, via_default))
            # Not referenced by a partition yet, but a running swap is filling
            # its field: deleting it would drop that field under the swap. A
            # swap records itself while holding a lock that conflicts with the
            # SHARE lock taken on partitions above.
            swapping = await conn.fetchval(_RUNNING_SWAPS_ONTO_SQL, name, EmbedderSwapStatus.RUNNING.value)
            if swapping:
                raise ConflictError(
                    f"Embedder '{name}' is the target of {swapping} running embedder swap(s). "
                    "Wait for them to finish, or cancel them, before deleting it.",
                    code="EMBEDDER_SWAP_IN_PROGRESS",
                )
            return

        column = _CLEARABLE_PARTITION_COLUMN_BY_TYPE.get(model_type)
        if column is not None:
            # Only the literal name: a partition on the `default` alias is
            # asking for whatever is default, which promotion keeps true.
            await conn.execute(
                f"UPDATE partitions SET {column} = NULL, updated_at = now() WHERE {column} = $1",
                name,
            )

    async def usage_counts(self) -> dict[tuple[str, str], int]:
        """Return ``{(name, model_type): partition_count}`` in one aggregate query.

        Lets the list view annotate every endpoint with a real ``used_by_partitions``
        instead of the static "partitions referencing it will break" the delete
        dialog used to guess with. Counts resolved references, so the default
        endpoint also carries the partitions riding the ``default`` alias.
        """
        rows = await self.pool.fetch(_PARTITION_USAGE_COUNTS_SQL, DEFAULT_ENDPOINT_ALIAS)
        return {(r["name"], r["model_type"]): r["cnt"] for r in rows}

    async def indexed_file_usage(self, name: str, model_type: str) -> list[dict]:
        """Counts indexed files by partition assignment or recorded embedder vector field.

        What an in-place edit of an embedder's URL or model would strand (#762
        C). Unlike a delete or a rename, that edit never touches the partitions
        table, so nothing else in the schema records that it happened — this is
        the only way to size it before it does.
        """
        return await self._indexed_file_usage(self.pool, name, model_type)

    @staticmethod
    async def _indexed_file_usage(
        conn: asyncpg.Connection | asyncpg.Pool,
        name: str,
        model_type: str,
    ) -> list[dict]:
        rows = await conn.fetch(_EMBEDDER_INDEXED_USAGE_SQL, name, model_type, DEFAULT_ENDPOINT_ALIAS)
        return [{"partition": r["partition"], "file_count": r["file_count"]} for r in rows]

    async def delete_and_promote_default(self, name: str, model_type: str) -> tuple[str, str | None, str | None]:
        """Delete an endpoint and, if it was the default, promote a survivor to
        default — all atomically and decided under a row lock.

        Locking and deciding inside one transaction means concurrent deletes of the
        same model type can't both pass a stale last-endpoint check or promote an
        already-deleted survivor, so the type is never left with no endpoint or no
        default. Returns ``(status, promoted_name, vector_field)`` where
        ``status`` is ``"not_found" | "last" | "ok"``, ``promoted_name`` is set
        only when a deleted default was replaced, and ``vector_field`` is the
        deleted row's own, so a concurrent rename cannot swap it for another's.

        Partition references are settled here too, differently per column (#762):
        an ``embedder`` still referenced refuses the delete with
        :class:`ConflictError` (409), while a ``chat_llm`` reference is cleared
        back to its request-time default. See
        ``_BLOCKING_PARTITION_COLUMN_BY_TYPE`` for why the two differ.

        ``partitions`` is locked first — before the ``model_endpoints`` rows —
        because ``rename()`` and :meth:`PgPresetRepository.delete` both take it
        in that order, and ``PgPartitionRepository.update_partition`` writes
        ``partitions`` before reading ``model_endpoints``. Taking the row lock
        first would invert that against every one of them and deadlock.

        The mode is ``SHARE ROW EXCLUSIVE``, not the ``SHARE`` those two take,
        because this transaction goes on to write ``partitions`` itself when it
        clears ``chat_llm``. ``SHARE`` does not conflict with itself: two
        concurrent deletes would both hold it, then each wait on the other's to
        write — a deadlock. ``SHARE ROW EXCLUSIVE`` conflicts with itself and
        with ``SHARE``, so a delete queues behind another delete or a rename.
        """
        # Lock every row of this model_type (FOR UPDATE) so concurrent deletes of
        # the same type serialize, then make the last-endpoint guard and survivor
        # choice from the LOCKED, current state — not a stale snapshot. Otherwise two
        # concurrent deletes could each pass a snapshot count check and remove the
        # last row, or promote a survivor that another tx just deleted, leaving the
        # type with no endpoint / no default. Returns (status, promoted_name):
        # status is "not_found" | "last" | "ok"; promoted_name is set only when the
        # deleted row was the default and a survivor was promoted.
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("LOCK TABLE partitions IN SHARE ROW EXCLUSIVE MODE")
                rows = await conn.fetch(
                    "SELECT name, is_default FROM model_endpoints WHERE model_type = $1 ORDER BY name FOR UPDATE",
                    model_type,
                )
                names = [r["name"] for r in rows]
                if name not in names:
                    return ("not_found", None, None)
                if len(names) <= 1:
                    return ("last", None, None)
                was_default = next(r["is_default"] for r in rows if r["name"] == name)
                await self._settle_partition_references(conn, name, model_type, was_default=was_default)
                await self._clear_preset_references(conn, name, model_type)
                vector_field = await conn.fetchval(
                    "DELETE FROM model_endpoints WHERE name = $1 AND model_type = $2 RETURNING vector_field",
                    name,
                    model_type,
                )
                if vector_field:
                    await conn.execute(_FORGET_DROPPED_VECTOR_FIELD_SQL, vector_field)
                promoted: str | None = None
                if was_default:
                    promoted = next(n for n in names if n != name)  # deterministic: first by name
                    await conn.execute(
                        "UPDATE model_endpoints SET is_default = false, updated_at = now() WHERE model_type = $1",
                        model_type,
                    )
                    await conn.execute(
                        "UPDATE model_endpoints SET is_default = true, updated_at = now() "
                        "WHERE name = $1 AND model_type = $2",
                        promoted,
                        model_type,
                    )
                return ("ok", promoted, vector_field)


def _embedder_in_use_message(name: str, direct: int, via_default: int) -> str:
    """Explain *which* partitions block the delete, so the fix is actionable."""
    parts = []
    if direct:
        parts.append(f"{direct} partition(s) name it")
    if via_default:
        parts.append(
            f"{via_default} follow the '{DEFAULT_ENDPOINT_ALIAS}' alias with indexed files that would silently "
            "move to another model"
        )
    return f"Embedder '{name}' is still in use: {', and '.join(parts)}. Reassign them before deleting."


__all__ = ["PgModelEndpointRepository"]
