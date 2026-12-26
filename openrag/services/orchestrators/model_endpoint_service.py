"""ModelEndpointService — CRUD, env-driven seeding, and client-cache invalidation.

Orchestrates ModelEndpointRepository to maintain the named endpoint registry
in the DB and in the in-memory config (Settings.models). On first boot it
seeds one default endpoint per model type from existing env/config values
so the system works without any admin interaction.
"""

from __future__ import annotations

import io
import math
import os
import wave
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from core.config.model_endpoints import (
    ENV_MANAGED_KEY,
    ENV_MANAGED_VALUE,
    STT_LANGUAGE_KEY,
    STT_REQUEST_CONTROL_EXTRA_KEYS,
    ModelEndpointConfig,
    ModelEndpointRow,
    embedder_fingerprint,
    is_placeholder_api_key,
    material_embedder_changes,
    normalize_embedder_extra,
    validate_embedder_extra_update,
)
from core.utils.exceptions import ConflictError, NotFoundError, ValidationError
from core.utils.logging import get_logger
from core.utils.redaction import preserve_existing_secrets

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.ports.model_endpoint_repo import ModelEndpointRepository
    from core.vector_stores import VectorStore

logger = get_logger()

_VALID_TYPES = frozenset({"embedder", "reranker", "llm", "vlm", "stt"})
_SAMPLING_TYPES = frozenset({"llm", "vlm"})
_STT_VALIDATION_TIMEOUT_SECONDS = 15.0
_STT_TEXT_RESPONSE_FORMATS = frozenset({"text", "srt", "vtt"})
# Which env var, if any, owns a given tunable per model type. `_build_default_seeds`
# always fills these from Settings, so their presence in the seed says nothing about
# whether the *environment* set them — without this table sync would write the config
# default over an admin's value (an llm row tuned to timeout=99 came back as 60).
# Absent from this table (e.g. llm timeout, which has no env var at all) means env
# does not own the field and sync must leave it alone.
_ENV_OWNED_TUNABLES: dict[str, dict[str, str]] = {
    "embedder": {"batch_size": "EMBEDDER_BATCH_SIZE", "timeout": "EMBEDDER_TIMEOUT"},
    "vlm": {"timeout": "VLM_TIMEOUT"},
    "reranker": {"timeout": "RERANKER_TIMEOUT"},
    "stt": {
        "batch_size": "TRANSCRIBER_MAX_CONCURRENT_CHUNKS",
        "timeout": "TRANSCRIBER_TIMEOUT",
    },
    "llm": {},
}
# The same rule for the ``extra`` keys env owns. The embedder's client only:
# ``RERANKER_PROVIDER`` is set by default, so owning it would undo every admin's
# reranker choice on each boot.
_ENV_OWNED_EXTRA: dict[str, dict[str, str]] = {
    "embedder": {
        "implementation": "EMBEDDER_PROVIDER",
    },
}


def _build_stt_validation_wav() -> bytes:
    """Build a portable one-second WAV sample for STT endpoint validation."""
    sample_rate = 16_000
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x00\x00" * sample_rate)
    return buffer.getvalue()


# Created once rather than encoding/transcoding a file for each Admin UI validation.
_STT_VALIDATION_WAV = _build_stt_validation_wav()


def _flatten_multipart_field(key: str, value: Any) -> list[tuple[str, str]]:
    """Serialize JSON-like values as OpenAI-style multipart form fields."""
    if isinstance(value, Mapping):
        return [
            item
            for nested_key, nested_value in value.items()
            for item in _flatten_multipart_field(f"{key}[{nested_key}]", nested_value)
        ]
    if isinstance(value, (list, tuple)):
        return [item for nested_value in value for item in _flatten_multipart_field(f"{key}[]", nested_value)]
    if value is True:
        serialized = "true"
    elif value is False:
        serialized = "false"
    elif value is None:
        serialized = ""
    else:
        serialized = str(value)
    return [(key, serialized)] if serialized else []


def _stt_validation_form_data(
    model_name: str,
    extra: dict[str, Any] | None,
    prompt: str | None = None,
) -> dict[str, Any]:
    """Build the sanitized multipart fields used by an STT runtime request."""
    request_options: dict[str, Any] = {"model": model_name}
    if prompt and prompt.strip():
        request_options["prompt"] = prompt.strip()
    if extra:
        language = extra.get(STT_LANGUAGE_KEY)
        if isinstance(language, str) and language.strip():
            request_options[STT_LANGUAGE_KEY] = language.strip()
        request_options.update(
            {key: value for key, value in extra.items() if key not in STT_REQUEST_CONTROL_EXTRA_KEYS}
        )

    serialized: dict[str, Any] = {}
    for key, value in request_options.items():
        for field_name, field_value in _flatten_multipart_field(key, value):
            existing = serialized.get(field_name)
            if existing is None:
                serialized[field_name] = field_value
            elif isinstance(existing, list):
                existing.append(field_value)
            else:
                serialized[field_name] = [existing, field_value]
    return serialized


def _stt_validation_response_is_compatible(response: Any, extra: dict[str, Any] | None) -> bool:
    """Check that the probe response has the shape consumed at runtime."""
    response_format = extra.get("response_format") if extra else None
    if response_format in _STT_TEXT_RESPONSE_FORMATS:
        return isinstance(response.text, str)
    try:
        payload = response.json()
    except (TypeError, ValueError):
        return False
    return isinstance(payload, Mapping) and isinstance(payload.get("text"), str)


def _slug(model_name: str) -> str:
    """'owner/model-name' → 'model-name'; '' → 'default'."""
    return model_name.split("/")[-1] if model_name else "default"


def _with_api_key(extra: dict[str, Any], api_key: str | None) -> dict[str, Any]:
    """Add ``api_key`` to endpoint extras when configured.

    ``EMPTY`` is kept: it is a key the bundled reranker enforces (#1113).
    """
    if api_key and api_key.strip():
        return {**extra, "api_key": api_key}
    return extra


def _with_enable_thinking(extra: dict[str, Any], enable_thinking: bool | None) -> dict[str, Any]:
    """Add chat-template thinking control only when explicitly configured."""
    if enable_thinking is None:
        return extra
    return {**extra, "enable_thinking": enable_thinking}


def _sampling_params(llm_cfg: Any) -> dict[str, Any]:
    """Extract the shared LLM/VLM sampling params (``LLMParamsConfig``) as a dict."""
    return {
        "temperature": llm_cfg.temperature,
        "max_retries": llm_cfg.max_retries,
        "logprobs": llm_cfg.logprobs,
    }


def _with_sampling_params(extra: dict[str, Any], llm_cfg: Any) -> dict[str, Any]:
    """Add the shared LLM/VLM sampling params (``LLMParamsConfig``) to endpoint extras.

    Without this, a named LLM/VLM endpoint built via the DB-backed registry
    (di/factories.py's ``make_component_factory``, which splats ``extra``
    straight into the client constructor) never receives ``temperature`` /
    ``max_retries`` / ``logprobs`` and silently runs at the provider default.
    Mirrors the fallback config built in
    ``indexer_pool._global_llm_endpoint_config``.
    """
    return {**extra, **_sampling_params(llm_cfg)}


_API_REPOINT_REMEDY = (
    "Resend with acknowledge_indexed_data=true to apply it anyway, or create a new endpoint and move partitions to it."
)
_BOOT_REPOINT_REMEDY = (
    "If indexed files still prevent the change, compare the embedder environment values with the saved configuration "
    "in the admin API. Set the environment to match the saved values, "
    "or apply it through the admin API with acknowledge_indexed_data=true. Include any replacement API key in the "
    "same acknowledged edit, and preserve other entries in extra because the API replaces that object as a whole."
)


async def _refuse_unacknowledged_repoint(
    locked: ModelEndpointRow,
    indexed_file_usage: Callable[[], Awaitable[list[dict]]],
    *,
    fields: Mapping[str, object],
    remedy: str = _API_REPOINT_REMEDY,
) -> None:
    """Raise unless this embedder edit leaves every indexed file's vectors valid.

    Runs inside the repo's update, on the row as locked there, so the usage it
    reads cannot go stale before the edit commits: a file being indexed against
    this endpoint is either counted here or refused when the indexer records it
    (#958). What counts as a change is ``material_embedder_changes``, the same
    fingerprint the indexer compares. *remedy* ends the message: the way out
    differs for an admin-API caller and an operator reading the boot log.
    """
    changed = material_embedder_changes(locked, fields)
    if not changed:
        return
    usage = await indexed_file_usage()
    total = sum(row["file_count"] for row in usage)
    if not total:
        return
    shown = ", ".join(row["partition"] for row in usage[:5])
    if len(usage) > 5:
        shown += f" and {len(usage) - 5} more"
    raise ConflictError(
        f"Changing {', '.join(changed)} on embedder '{locked.name}' leaves {total} indexed file(s) in "
        f"{len(usage)} partition(s) ({shown}) with vectors a different configuration no longer matches. {remedy}",
        code="EMBEDDER_EDIT_AFFECTS_INDEXED_DATA",
    )


def _is_unmodified_seed(row: ModelEndpointRow, data: dict[str, Any]) -> bool:
    """Is *row* still byte-identical to what the seeder would have written?

    Rows created before the marker existed carry no provenance, so the slug is
    the only handle on them — but a slug match alone cannot tell an old seed from
    an endpoint an admin happened to name after the model. Adopting the latter
    would overwrite their URL and model on the first synced restart.

    Requiring the row to still match env exactly makes adoption safe by
    construction: if it matches, taking ownership changes nothing; if an admin
    has touched it, it is left alone and simply never adopted.
    """
    return row.endpoint == data["endpoint"] and (row.model_name or "") == (data["model_name"] or "")


def _with_usage(row: ModelEndpointRow, counts: Mapping[tuple[str, str], int]) -> dict[str, Any]:
    # Types with no partition column (reranker/vlm/stt) count 0: partitions
    # reference them through presets, not by name.
    return {**row.model_dump(), "used_by_partitions": counts.get((row.name, row.model_type), 0)}


def _endpoint_config(row: ModelEndpointRow) -> ModelEndpointConfig:
    extra = row.extra
    if row.model_type == "embedder":
        # Older rows may still contain null even though the API now removes it
        # on writes. Keep the historical meaning: null inherits deployment
        # defaults instead of reaching the embedder constructor as None.
        extra = normalize_embedder_extra(extra)
        # Before batching values were validated on writes, VLLMEmbedder used
        # max(1, value). Preserve that result for legacy booleans, non-positive
        # integers, and finite floats <= 1 without changing the stored row. The
        # API and worker both clamped embed_concurrency. For extra.batch_size,
        # the API clamped it, while the old worker failed earlier on duplicate
        # keywords; the worker fix now aligns its behavior with the API. Other
        # malformed values remain untouched for strict constructor rejection.
        # Integer-valued legacy concurrency floats above one are also converted
        # to ints: asyncio.Semaphore uses an exact zero check, so 2.0 behaves as
        # a capacity of two. Fractional values above one are deliberately not
        # converted. Exact type checks keep bool separate from int and float.
        for key in ("embed_concurrency", "batch_size"):
            value = extra.get(key)
            legacy_clamped = (
                type(value) is bool
                or (type(value) is int and value <= 0)
                or (type(value) is float and math.isfinite(value) and value <= 1)
            )
            if legacy_clamped:
                logger.bind(endpoint=row.name, setting=key, value=value).warning(
                    "Legacy embedder batching value was clamped by the previous runtime; using 1."
                )
                extra[key] = 1
            elif (
                key == "embed_concurrency"
                and type(value) is float
                and math.isfinite(value)
                and value > 1
                and value.is_integer()
            ):
                logger.bind(endpoint=row.name, setting=key, value=value).warning(
                    "Legacy integer-valued embed concurrency float is being converted to int."
                )
                extra[key] = int(value)
    return ModelEndpointConfig(
        name=row.name,
        endpoint=row.endpoint,
        model_name=row.model_name,
        batch_size=row.batch_size,
        timeout=row.timeout,
        extra=extra,
        vector_field=row.vector_field,
    )


class ModelEndpointService:
    """CRUD and lifecycle management for named model endpoints."""

    def __init__(
        self,
        *,
        model_endpoint_repo: ModelEndpointRepository,
        config: Settings,
        partition_service: Any = None,
        preset_service: Any = None,
        prompt_service: Any = None,
        client_caches: dict[str, dict[str, Any]] | None = None,
        vector_store: VectorStore | None = None,
    ) -> None:
        self._repo = model_endpoint_repo
        self._config = config
        self._partition_service = partition_service
        self._preset_service = preset_service
        self._prompt_service = prompt_service
        self._client_caches: dict[str, dict[str, Any]] = client_caches or {}
        self._vector_store = vector_store

    async def _resolve_stt_validation_prompt(self) -> str | None:
        """Resolve the same managed prompt used by runtime transcription."""
        if self._prompt_service is None:
            return None
        try:
            prompt = await self._prompt_service.resolve_prompt("asr_transcription")
        except Exception as exc:  # noqa: BLE001 - match runtime's provider-native fallback
            logger.bind(error=str(exc)).warning("STT validation prompt resolution failed")
            return None
        return prompt.strip() if prompt and prompt.strip() else None

    # ------------------------------------------------------------------
    # Startup lifecycle
    # ------------------------------------------------------------------

    async def seed_defaults(self) -> None:
        """Insert one default endpoint per type if the DB is empty for that type.

        Seeds are derived from existing Settings / env-var values so that
        existing deployments continue working after the Phase 14 upgrade
        without any admin intervention.

        For ``llm``/``vlm``, a type with existing rows is *not* skipped
        outright: those rows are backfilled with any sampling params missing
        from their ``extra`` first (see ``_backfill_sampling_params``), since
        endpoints created before #720's fix never had them written and would
        otherwise keep silently running at the provider default forever.

        When ``models.sync_on_boot`` is set (env ``MODEL_ENDPOINT_SYNC_ON_BOOT``),
        an env-managed endpoint is refreshed from Settings/env on each boot,
        subject to the embedder indexed-data and running-swap safety checks.
        Safe tunables can still sync while vector-affecting fields are held.

        That row is found by its ``ENV_MANAGED_KEY`` marker rather than by name,
        because the name is derived from the model slug: keying off the slug meant
        that changing the model produced a name that matched nothing, so the sync
        silently did nothing and the old model stayed live. Rows seeded before the
        marker existed are adopted on first sync by matching the slug once.

        For the marked row the sync can rotate the env-owned ``api_key`` while
        preserving other ``extra`` keys. During recovery from a held vector
        change, the saved URL and provider must still match and a real env key must
        be supplied. Endpoints created by hand (no marker) are never touched.
        """
        seeds = self._build_default_seeds()
        now = datetime.now(UTC)
        sync_on_boot = self._config.models.sync_on_boot
        for model_type, data in seeds.items():
            existing = await self._repo.list_all(model_type=model_type)
            if existing and model_type in _SAMPLING_TYPES:
                # #720: rows created before the fix never had the sampling params
                # written, so backfill them before anything else — independent of
                # whether the env still points anywhere or sync_on_boot is set.
                if await self._backfill_sampling_params(existing, getattr(self._config, model_type)):
                    # Re-read the rows, or the sync below would write the stale
                    # ``extra`` back and drop the keys just backfilled.
                    existing = await self._repo.list_all(model_type=model_type)

            endpoint: str = data["endpoint"]
            model_name: str = data["model_name"]
            if not endpoint:
                logger.info(f"No {model_type} endpoint configured — skipping seed.")
                continue

            name = _slug(model_name or "")
            # The marker survives a model change; the slug does not, so look for
            # the marker first and fall back to the slug only to adopt a row
            # seeded before the marker existed.
            managed_row = next((r for r in existing if r.extra.get(ENV_MANAGED_KEY) == ENV_MANAGED_VALUE), None)
            existing_row = managed_row or await self._repo.get(name, model_type)
            if existing_row is not None:
                if sync_on_boot and (managed_row is not None or _is_unmodified_seed(existing_row, data)):
                    await self._sync_env_managed(existing_row, model_type, data)
                continue

            if existing:
                # Some other endpoint of this type already exists (hand-created
                # via the admin API) — don't create a competing default. Reuses
                # the list fetched above (nothing added/removed a row since).
                continue

            row = ModelEndpointRow(
                name=name,
                model_type=model_type,
                endpoint=endpoint,
                model_name=model_name or None,
                batch_size=data.get("batch_size", 32),
                timeout=data.get("timeout", 30.0),
                extra={**data.get("extra", {}), ENV_MANAGED_KEY: ENV_MANAGED_VALUE},
                is_default=True,
                created_at=now,
                updated_at=now,
            )
            try:
                await self._repo.create(row)
            except ValidationError as exc:
                if exc.status_code != 409:
                    raise
                # Another replica can seed the same empty endpoint type
                # between our read above and this insert. The winner's row is
                # the desired default, so losing that race must not fail boot.
                logger.info(f"Default {model_type} endpoint was seeded concurrently; skipping.")
                continue
            logger.info(f"Seeded default {model_type} endpoint '{row.name}'.")

    async def _sync_env_managed(self, row: ModelEndpointRow, model_type: str, data: dict[str, Any]) -> None:
        """Refresh the env-seeded row from Settings/env.

        Only fields the environment owns are requested for update. Embedder
        endpoint, model and provider changes can be held when indexed data or a
        running swap makes them unsafe; unaffected tunables can still sync.
        ``batch_size``/``timeout`` are written only when their env var is set (see
        ``_ENV_OWNED_TUNABLES``), and the embedder provider only when
        ``EMBEDDER_PROVIDER`` is set (``_ENV_OWNED_EXTRA``).

        For embedders, only env-owned ``extra`` keys are patched into the locked
        row, and API-key rotation uses its own saved-key guard. This preserves
        unrelated settings and concurrent credential changes. Other endpoint
        types retain their merged ``extra`` snapshot. A placeholder key never
        clears a working credential.

        The row is deliberately **not renamed** when the model changes. The name
        is a stable identifier that partitions (``chat_llm``) and presets store by
        value, and nothing cascades a rename — so renaming would strand those
        references and the next job could not resolve the endpoint.
        """
        seed_extra: dict = data.get("extra", {}) or {}
        fields: dict[str, Any] = {
            "endpoint": data["endpoint"],
            "model_name": data["model_name"] or None,
        }
        embedder_extra_patch: dict[str, Any] | None = None
        if model_type == "embedder":
            # Patch only env-owned values onto the row held under the database
            # lock. A full ``extra`` snapshot could restore a stale API key or
            # overwrite an admin's unrelated settings during retry recovery.
            embedder_extra_patch = {ENV_MANAGED_KEY: ENV_MANAGED_VALUE}
            for key, env_var in _ENV_OWNED_EXTRA.get(model_type, {}).items():
                # Empty is unset, as for the config loader.
                if os.getenv(env_var) and key in seed_extra:
                    embedder_extra_patch[key] = seed_extra[key]
        else:
            new_extra = {**row.extra, ENV_MANAGED_KEY: ENV_MANAGED_VALUE}
            env_api_key = seed_extra.get("api_key")
            if not is_placeholder_api_key(env_api_key):
                new_extra["api_key"] = env_api_key
            for key, env_var in _ENV_OWNED_EXTRA.get(model_type, {}).items():
                # Empty is unset, as for the config loader.
                if os.getenv(env_var) and key in seed_extra:
                    new_extra[key] = seed_extra[key]
            fields["extra"] = new_extra
        for field, env_var in _ENV_OWNED_TUNABLES.get(model_type, {}).items():
            if os.getenv(env_var) is not None and field in data:
                fields[field] = data[field]

        # Reuse the admin API's vector fingerprint check. The endpoint URL and
        # provider implementation can change the vectors even when the model
        # name stays the same. A boot sync has no interactive acknowledgement,
        # so material changes wait for an explicit API edit.
        guard = None
        guarded_changes: list[str] = []
        if model_type == "embedder":

            async def guard(
                locked: ModelEndpointRow,
                indexed_file_usage: Callable[[], Awaitable[list[dict]]],
            ) -> None:
                candidate_fields = fields
                if embedder_extra_patch is not None:
                    candidate_fields = {
                        **fields,
                        "extra": {**locked.extra, **embedder_extra_patch},
                    }
                guarded_changes[:] = material_embedder_changes(
                    locked,
                    candidate_fields,
                )
                await _refuse_unacknowledged_repoint(
                    locked,
                    indexed_file_usage,
                    fields=candidate_fields,
                    remedy=_BOOT_REPOINT_REMEDY,
                )

        try:
            update_fields = dict(fields)
            if embedder_extra_patch is not None:
                update_fields["extra_patch"] = embedder_extra_patch
            synced_row = await self._repo.update(row.name, model_type, guard=guard, **update_fields)
        except ConflictError as exc:
            if exc.code == "EMBEDDER_SWAP_IN_PROGRESS":
                # The repository found this conflict against its freshly locked
                # row; the seeding snapshot may be stale. Hold the full material
                # configuration rather than guessing which fields changed.
                held = {"endpoint", "model_name", "extra"}
                label = "requested vector configuration"
                reason = "there is a running embedder swap"
                remedy = f"Restart once the swap ends to retry sync. {_BOOT_REPOINT_REMEDY}"
            elif exc.code == "EMBEDDER_EDIT_AFFECTS_INDEXED_DATA":
                changed_fields = guarded_changes
                reason = "indexed files depend on the stored configuration"
                remedy = ""
                held = set(changed_fields)
                if "endpoint" in held or any(field.startswith("extra.") for field in held):
                    held.add("extra")
                label = ", ".join(changed_fields)
            else:
                raise

            for field in ("endpoint", "model_name"):
                if field in held:
                    fields.pop(field, None)
            if "extra" in held:
                if embedder_extra_patch is not None:
                    for key in _ENV_OWNED_EXTRA.get(model_type, {}):
                        embedder_extra_patch.pop(key, None)
                else:
                    fields.pop("extra", None)

            if exc.code == "EMBEDDER_SWAP_IN_PROGRESS":
                warning_detail = f"Not syncing the {label} from env"
            else:
                warning_detail = f"Not syncing embedder field(s) {label} from env"
            logger.bind(endpoint=row.name, model_type=model_type).warning(
                f"{warning_detail} (MODEL_ENDPOINT_SYNC_ON_BOOT=true) for '{row.name}' because {reason}. "
                f"{exc.message}{f' {remedy}' if remedy else ''}"
            )
            try:
                # Recheck the safe remainder while holding the live row. A
                # concurrent endpoint edit or swap must not make this fallback
                # bypass the same guard that rejected the first update.
                update_fields = dict(fields)
                if embedder_extra_patch is not None:
                    update_fields["extra_patch"] = embedder_extra_patch
                await self._repo.update(row.name, model_type, guard=guard, **update_fields)
            except ConflictError as retry_exc:
                logger.bind(endpoint=row.name, model_type=model_type).warning(
                    f"Not syncing the remaining env-managed fields for '{row.name}' because the embedder changed "
                    f"during boot-sync recovery. {retry_exc.message}"
                )
                if await self._sync_embedder_api_key(row, data):
                    logger.bind(endpoint=row.name).info("Rotated the env-managed embedder API key.")
                return
            key_rotated = False
            if model_type == "embedder":
                key_rotated = await self._sync_embedder_api_key(row, data)
            if exc.code == "EMBEDDER_SWAP_IN_PROGRESS":
                sync_detail = "holding back the vector configuration"
                if key_rotated:
                    sync_detail += " while rotating its env-managed API key"
                logger.info(f"Synced {model_type} endpoint '{row.name}' from env, {sync_detail}.")
            else:
                rotation = " The env-managed API key was rotated." if key_rotated else ""
                logger.info(f"Synced {model_type} endpoint '{row.name}' from env, except its {label}.{rotation}")
            return
        key_rotated = False
        if model_type == "embedder":
            key_rotated = await self._sync_embedder_api_key(synced_row or row, data)
        if key_rotated:
            logger.bind(endpoint=row.name).info("Rotated the env-managed embedder API key.")
        logger.info(f"Synced {model_type} endpoint '{row.name}' from env (MODEL_ENDPOINT_SYNC_ON_BOOT=true).")

    async def _sync_embedder_api_key(self, row: ModelEndpointRow, data: dict[str, Any]) -> bool:
        """Rotate an env-owned key when material embedder fields are held.

        The repository merges the key patch into the locked row so concurrent
        admin changes survive. Refuse the write if the endpoint/provider or API
        key changed since the seeding snapshot.
        """
        requested_extra: dict = data.get("extra", {}) or {}
        api_key = requested_extra.get("api_key")
        if is_placeholder_api_key(api_key) or api_key == row.extra.get("api_key"):
            return False

        requested_endpoint = data["endpoint"]
        provider_is_env_managed = bool(os.getenv("EMBEDDER_PROVIDER"))
        requested_provider = (
            requested_extra.get("implementation") if provider_is_env_managed else row.extra.get("implementation")
        )

        requested_snapshot: dict[str, Any] = {"endpoint": requested_endpoint}
        requested_snapshot["extra"] = (
            {**row.extra, "implementation": requested_provider} if provider_is_env_managed else row.extra
        )
        if material_embedder_changes(
            row,
            requested_snapshot,
        ):
            return False

        saved_fingerprint = embedder_fingerprint(row.endpoint, row.model_name, row.extra)

        async def key_guard(
            locked: ModelEndpointRow,
            indexed_file_usage: Callable[[], Awaitable[list[dict]]],
        ) -> None:
            locked_fingerprint = embedder_fingerprint(locked.endpoint, locked.model_name, locked.extra)
            if any(locked_fingerprint[key] != saved_fingerprint[key] for key in ("endpoint", "extra.implementation")):
                raise ConflictError(
                    "The requested embedder endpoint or provider differs from the saved configuration.",
                    code="EMBEDDER_BOOT_SYNC_CONFLICT",
                )

            if locked.extra.get("api_key") != row.extra.get("api_key"):
                raise ConflictError(
                    "The embedder API key changed during boot sync.",
                    code="EMBEDDER_BOOT_SYNC_CONFLICT",
                )

        try:
            updated = await self._repo.update(
                row.name,
                "embedder",
                guard=key_guard,
                extra_patch={"api_key": api_key},
            )
            return updated is not None
        except ConflictError as exc:
            logger.bind(endpoint=row.name, model_type="embedder").warning(
                f"Not syncing the env-managed API key for '{row.name}' during boot-sync recovery because "
                f"the endpoint configuration changed. {exc.message}"
            )
            return False

    def _build_default_seeds(self) -> dict[str, dict[str, Any]]:
        """Build seed data from env overrides + existing Settings fallbacks.

        The ``*_ENDPOINT`` / ``*_MODEL`` env vars below are seed-specific names
        the config loader does NOT map onto ``Settings``, so they are read here
        directly. The api-key env vars (``API_KEY``, ``EMBEDDER_API_KEY``, ...)
        ARE mapped by the loader (loader.py), so ``s.<type>.api_key`` already
        reflects any env override — reading them via ``os.getenv`` again would
        be redundant double-handling (and non-deterministic when a local .env is
        loaded into the process via ``load_dotenv``).
        """
        s = self._config
        return {
            "embedder": {
                "endpoint": os.getenv("EMBEDDER_ENDPOINT", s.embedder.base_url),
                "model_name": os.getenv("EMBEDDING_MODEL", s.embedder.model_name),
                "batch_size": s.embedder.batch_size,
                "timeout": s.embedder.timeout,
                "extra": _with_api_key({"implementation": s.embedder.provider}, s.embedder.api_key),
            },
            "llm": {
                "endpoint": os.getenv("LLM_ENDPOINT", s.llm.base_url),
                "model_name": os.getenv("LLM_MODEL", s.llm.model),
                "timeout": s.llm.timeout,
                "extra": _with_enable_thinking(
                    _with_sampling_params(_with_api_key({"implementation": "vllm"}, s.llm.api_key), s.llm),
                    s.llm.enable_thinking,
                ),
            },
            "vlm": {
                "endpoint": os.getenv("VLM_ENDPOINT", s.vlm.base_url),
                "model_name": os.getenv("VLM_MODEL", s.vlm.model),
                "timeout": s.vlm.timeout,
                "extra": _with_enable_thinking(
                    _with_sampling_params(_with_api_key({"implementation": "vllm"}, s.vlm.api_key), s.vlm),
                    s.vlm.enable_thinking,
                ),
            },
            "reranker": {
                # Catalog the reranker endpoint whenever it is configured, like
                # the embedder — registration is about availability, not whether
                # reranking is on. Activation is the retrieval preset's
                # enable_reranker kill-switch, which inherits reranker.enabled,
                # so a disabled reranker is seeded but unused by default and
                # remains available for per-partition opt-in.
                "endpoint": os.getenv("RERANKER_ENDPOINT", s.reranker.base_url),
                "model_name": os.getenv("RERANKER_MODEL", s.reranker.model_name),
                "timeout": s.reranker.timeout,
                "extra": _with_api_key({"implementation": s.reranker.provider}, s.reranker.api_key),
            },
            "stt": {
                # Keep the existing TRANSCRIBER_* configuration as the source
                # for the first seed, so upgrades preserve a working Whisper,
                # MOSS, or other OpenAI-compatible transcription setup.
                "endpoint": s.loader.transcriber.base_url,
                "model_name": s.loader.transcriber.model_name,
                # ``batch_size`` is the common registry column; for STT it is
                # the per-worker concurrent-transcription limit used by
                # OpenAIAudioClient.
                "batch_size": s.loader.transcriber.max_concurrent_chunks,
                "timeout": s.loader.transcriber.timeout,
                # STT omits placeholder keys at seed time. Its audio client trims
                # stored keys and uses an empty key for anonymous endpoints.
                "extra": _with_api_key(
                    {},
                    None if is_placeholder_api_key(s.loader.transcriber.api_key) else s.loader.transcriber.api_key,
                ),
            },
        }

    async def _backfill_sampling_params(self, rows: list[ModelEndpointRow], llm_cfg: Any) -> bool:
        """Fill in sampling params missing from pre-existing llm/vlm rows' ``extra``.

        ``seed_defaults()`` only seeds a type when the DB has no rows for it,
        so an endpoint created before #720's fix keeps whatever ``extra`` it
        was given — which never included ``temperature``/``max_retries``/
        ``logprobs`` (see ``_with_sampling_params``). Only keys *absent* from
        ``extra`` are filled in here, so a value an admin explicitly set (or a
        prior backfill already wrote) is never overwritten.

        Returns whether any row was written, so the caller knows ``rows`` is stale.
        """
        backfilled = False
        for row in rows:
            missing = {k: v for k, v in _sampling_params(llm_cfg).items() if k not in row.extra}
            if not missing:
                continue
            await self._repo.update(row.name, row.model_type, extra={**row.extra, **missing})
            backfilled = True
            logger.info(
                f"Backfilled sampling params on existing {row.model_type} endpoint '{row.name}'.",
                keys=sorted(missing),
            )
        return backfilled

    async def load_all(self) -> None:
        """Fetch all endpoints from DB, rebuild config.models dicts atomically.

        Adds a virtual 'default' alias pointing to the is_default=True row for
        each model type so component factories can resolve 'default' without
        knowing the actual endpoint name.
        """
        rows = await self._repo.list_all()
        buckets: dict[str, dict[str, ModelEndpointConfig]] = {t: {} for t in _VALID_TYPES}
        default_cfgs: dict[str, ModelEndpointConfig] = {}

        for row in rows:
            bucket = buckets.get(row.model_type)
            if bucket is None:
                continue
            cfg = _endpoint_config(row)
            bucket[row.name] = cfg
            if row.is_default:
                default_cfgs[row.model_type] = cfg

        for model_type, default_cfg in default_cfgs.items():
            buckets[model_type]["default"] = default_cfg

        models = self._config.models
        for attr in ("embedder", "reranker", "llm", "vlm", "stt"):
            target: dict = getattr(models, attr)
            target.clear()
            target.update(buckets[attr])

        logger.info(
            "Loaded model endpoints.",
            n_embedder=len(buckets["embedder"]),
            n_llm=len(buckets["llm"]),
            n_reranker=len(buckets["reranker"]),
            n_vlm=len(buckets["vlm"]),
            n_stt=len(buckets["stt"]),
        )

    async def load_new(self) -> None:
        """Register the endpoints another process created since this one loaded them.

        Called when the configuration revision moves, before the presets and
        partitions reload: a partition a swap switched elsewhere, or a preset,
        can name an endpoint created on that other process, which a factory
        here would refuse with ``KeyError`` (#1016). Loaded endpoints and the
        ``default`` aliases are left as they are. Their clients are cached by
        name, so replacing the config under one would leave the two disagreeing,
        and a rename here keeps the old name aliased until its own ``load_all()``.
        """
        rows = await self._repo.list_all()
        models = self._config.models
        for row in rows:
            if row.model_type not in _VALID_TYPES:
                continue
            bucket: dict = getattr(models, row.model_type)
            if row.name not in bucket:
                bucket[row.name] = _endpoint_config(row)
                logger.bind(endpoint=row.name, model_type=row.model_type).info(
                    "Loaded a model endpoint created by another process."
                )

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    async def create_model_endpoint(self, row: ModelEndpointRow) -> ModelEndpointRow:
        """Register a new endpoint; raises 409 if (name, model_type) already exists."""
        if row.model_type not in _VALID_TYPES:
            raise ValidationError(f"Invalid model_type '{row.model_type}'. Must be one of: {sorted(_VALID_TYPES)}")
        if row.model_type == "embedder":
            row = row.model_copy(update={"extra": normalize_embedder_extra(row.extra)})
        existing = await self._repo.get(row.name, row.model_type)
        if existing is not None:
            raise ValidationError(
                f"Endpoint '{row.name}' of type '{row.model_type}' already exists.",
                status_code=409,
                code="ENDPOINT_EXISTS",
            )
        result = await self._repo.create(row)
        if row.is_default:
            await self._reload_partitions_after_default_change(row.model_type)
        await self.load_all()
        if row.is_default:
            # The new endpoint became the default (repo demoted the previous one in
            # the same transaction), so the cached 'default' alias client — built
            # against the old default — is stale and must be evicted.
            self._invalidate_client_cache(row.model_type, "default")
        return result

    async def get_model_endpoint(self, name: str, model_type: str) -> ModelEndpointRow:
        """Fetch one endpoint row; raises 404 if not found."""
        row = await self._repo.get(name, model_type)
        if row is None:
            raise NotFoundError(f"Endpoint '{name}' of type '{model_type}' not found.")
        return row

    async def list_model_endpoints(self, model_type: str | None = None) -> list[dict[str, Any]]:
        """List endpoints, each annotated with ``used_by_partitions``.

        One aggregate query for the counts rather than one per endpoint. The
        count is what makes the delete dialog honest: an embedder with a
        nonzero count cannot be deleted (the repo refuses it), so the UI can
        say so up front instead of offering a button that 409s.
        """
        rows = await self._repo.list_all(model_type=model_type)
        counts = await self._repo.usage_counts()
        return [_with_usage(row, counts) for row in rows]

    async def with_partition_usage(self, row: ModelEndpointRow) -> dict[str, Any]:
        """One endpoint annotated with ``used_by_partitions``, as the list has it.

        For every other route answering with an endpoint (get, create, update,
        set-default), so an endpoint never reads as unused on one route and in
        use on another. Same aggregate query as the list, so the two counts
        cannot disagree.
        """
        return _with_usage(row, await self._repo.usage_counts())

    async def indexed_file_usage(self, name: str, model_type: str) -> list[dict[str, Any]]:
        """Per-partition indexed-file counts for one endpoint, most files first.

        Sizes what an in-place edit would strand, so the confirmation can name a
        real number instead of warning in the abstract (#762 C). Empty when the
        endpoint holds no indexed data — nothing is at stake and the UI can say
        so rather than warning anyway.
        """
        return await self._repo.indexed_file_usage(name, model_type)

    async def update_model_endpoint(
        self,
        name: str,
        model_type: str,
        *,
        acknowledge_indexed_data: bool = False,
        **fields: object,
    ) -> ModelEndpointRow:
        """Update endpoint fields and/or rename it.

        Pass ``new_name=`` to rename. After any change the in-memory config is
        reloaded and the stale cached client instance is evicted so the next
        request builds a fresh client against the updated config.

        A rename also cascades to every stored reference — ``partitions.embedder``
        / ``partitions.chat_llm`` and endpoint-name fields embedded in
        ``pipeline_presets.config`` — inside the repo's own rename transaction
        (see ``PgModelEndpointRepository.rename``, #770). Those writes are
        invisible until the referencing services reload their in-memory caches,
        which is why a rename also refreshes presets then partitions here —
        the same order ``PresetService.update_preset`` uses, since partition
        resolution reads the presets dict.

        Both reload calls ``await``, so a concurrent request can run between
        them — and the DB rename has *already* committed by that point. Without
        ``_alias_renamed_name``, a request landing in that window could resolve
        a partition/preset that the cascade already repointed at ``new_name``
        against a registry that (until the final ``load_all()`` below) still
        only knows ``name`` — a bare ``KeyError``. The alias makes both ``name``
        and ``new_name`` resolve immediately, built from the row this call just
        wrote — not whatever the in-memory bucket held before it — so a rename
        combined with a field change (e.g. a new ``endpoint``) aliases the
        *updated* config, not a stale pre-update one. That also covers a reload
        call above raising: the registry stays queryable under both names,
        correctly, instead of the update's failure leaving it stuck on a stale
        config until process restart.

        An embedder edit that changes what its vectors are — URL, model,
        ``implementation`` or ``max_model_len`` — while partitions resolving to
        it hold indexed files is refused with ``EMBEDDER_EDIT_AFFECTS_INDEXED_DATA``
        (409) unless ``acknowledge_indexed_data`` is set (#762). Nothing errors
        after such an edit: queries are just embedded with another model than
        the stored vectors, so the caller has to have seen that first. The
        admin UI's confirmation dialog is one such caller, not the guard. The
        check runs in the repo's update transaction with the row locked, and
        the indexer refuses a file whose embedder changed under it, so a file
        still indexing during the edit cannot slip past it (#958).
        """
        existing = await self._repo.get(name, model_type)
        if existing is None:
            raise NotFoundError(f"Endpoint '{name}' of type '{model_type}' not found.")

        new_name: str | None = fields.pop("new_name", None)  # type: ignore[assignment]
        # 'is_default' is not a plain column edit: flipping it must clear the previous
        # default in the same transaction, so route a truthy value through set_default
        # (atomic clear-then-set) instead of letting the repo write a second
        # is_default=true row. A false/None value is a no-op here — you switch the
        # default by promoting another endpoint, never by leaving the type with none.
        promote_to_default = bool(fields.pop("is_default", None))

        if "extra" in fields and fields["extra"] is None:
            fields["extra"] = {}
        if isinstance(fields.get("extra"), dict):
            fields["extra"] = preserve_existing_secrets(existing.extra, fields["extra"])  # type: ignore[arg-type]

        if model_type == "embedder" and isinstance(fields.get("extra"), dict):
            fields["extra"] = normalize_embedder_extra(fields["extra"])

        guard = None
        if model_type == "embedder" and (not acknowledge_indexed_data or "extra" in fields):

            async def guard(locked: ModelEndpointRow, indexed_file_usage) -> None:
                # Repeat the route check against the row locked by the update
                # transaction. This closes the read/update race: only an
                # unchanged legacy value may bypass strict validation.
                if isinstance(fields.get("extra"), Mapping):
                    try:
                        validate_embedder_extra_update(fields["extra"], locked.extra)
                    except ValueError as exc:
                        raise ValidationError(str(exc)) from exc
                if not acknowledge_indexed_data:
                    await _refuse_unacknowledged_repoint(
                        locked,
                        indexed_file_usage,
                        fields=fields,
                    )

        if fields:
            updated = await self._repo.update(name, model_type, guard=guard, **fields)
        else:
            updated = existing

        effective_name = name
        renamed_from: str | None = None
        if new_name and new_name != name:
            await self._repo.rename(name, model_type, new_name)
            effective_name = new_name
            renamed_from = name
            self._alias_renamed_name(model_type, name, new_name, updated or existing)
            # A cached *client instance* under either name would otherwise survive
            # this alias — the factory checks its cache before consulting the
            # config registry, so a stale pre-rename/pre-update client would keep
            # serving until the eviction at the end of this method, which a
            # reload call below raising would skip entirely. The config alias
            # above is already fresh, so evicting now is safe: anything rebuilt
            # from either name resolves through the up-to-date config, not stale
            # cached state.
            self._invalidate_client_cache(model_type, name)
            self._invalidate_client_cache(model_type, new_name)
            # `refresh_if_stale` reloads partitions itself, but only when the
            # preset revision moved. A rename cascades into `pipeline_presets`
            # (and so bumps the revision) only for the model types listed in
            # model_endpoint_repo's preset-key maps — `embedder` is in neither,
            # yet `partitions.embedder` still holds the old name. Fall back to a
            # direct partition reload whenever the revision did not move, or that
            # rename leaves every partition pointing at a name the registry no
            # longer knows until the process restarts.
            preset_refreshed = False
            if self._preset_service is not None:
                preset_refreshed = await self._preset_service.refresh_if_stale()
            if not preset_refreshed and self._partition_service is not None:
                await self._partition_service.load_partitions()

        if promote_to_default:
            # Clears any prior default and sets this row in one transaction, then
            # re-points the 'default' alias to it — never leaves two defaults.
            await self._repo.set_default(model_type, effective_name)
            await self._reload_partitions_after_default_change(model_type)
        # The 'default' alias client is stale when this endpoint becomes the default
        # OR was already the default (its config just changed).
        evict_default = bool(promote_to_default or existing.is_default)

        # Reload the in-memory config FIRST, then evict, so a client rebuilt during
        # the reload window from the old config cannot survive in the cache.
        await self.load_all()
        if renamed_from is not None:
            self._invalidate_client_cache(model_type, renamed_from)
        self._invalidate_client_cache(model_type, effective_name)
        if evict_default:
            self._invalidate_client_cache(model_type, "default")
        return await self._repo.get(effective_name, model_type) or (updated or existing)

    async def _reload_partitions_after_default_change(self, model_type: str) -> None:
        """Show this replica the partitions a new default embedder pinned (#762).

        Changing the default embedder writes the old default's name onto
        indexed partitions still riding the alias (see
        ``PgModelEndpointRepository.set_default``); the in-memory partition
        configs would otherwise keep resolving them through the moved alias.

        Call it before ``load_all()`` moves the alias. The other way round, a
        query landing while this reload awaits its read still finds an indexed
        partition on ``default`` and embeds with the new model; this way round,
        an empty partition briefly keeps the old default, which holds no vectors
        to mismatch.
        """
        if model_type == "embedder" and self._partition_service is not None:
            await self._partition_service.load_partitions()

    async def delete_model_endpoint(self, name: str, model_type: str) -> None:
        """Delete an endpoint.

        Raises 404 if not found, 422 if it is the last endpoint of its type
        (would leave components with no fallback).

        Deleting an endpoint a preset still names would otherwise leave a
        dangling reference: indexation resolves an explicit selection strictly,
        so every audio upload on a preset whose ``stt`` names the deleted
        endpoint would fail permanently, with nothing surfaced here. The repo
        clears those selections in the delete's own transaction (see
        ``_clear_preset_references``), returning the preset to the default
        fallback; the cache reloads below make that visible to this replica.

        Partition references are settled in that same transaction, and not the
        same way for both columns (#762). An ``embedder`` a partition still
        names — or, for the default, that an alias partition with indexed files
        resolves to — refuses the delete outright — ConflictError, 409 — because
        clearing it would repoint indexed vectors at a different embedding
        model without saying so. Empty partitions on the alias just follow the
        promoted default. A ``chat_llm`` reference is cleared to NULL,
        which is precisely the request-time default it would have fallen back
        to anyway. See ``PgModelEndpointRepository._settle_partition_references``.

        A deleted embedder's vector field is dropped once the delete commits.
        """
        # The last-endpoint guard and the survivor/default choice are made INSIDE
        # the repo's locked transaction (not from a stale snapshot here), so
        # concurrent deletes of the same type can't both pass the count check or
        # promote an already-deleted survivor — which would leave the type with no
        # endpoint / no default. The repo reports what happened.
        status, promoted, vector_field = await self._repo.delete_and_promote_default(name, model_type)
        if status == "not_found":
            raise NotFoundError(f"Endpoint '{name}' of type '{model_type}' not found.")
        if status == "last":
            raise ValidationError(f"Cannot delete the last '{model_type}' endpoint. Register a replacement first.")

        # Reload the in-memory config FIRST, then evict: evicting before load_all
        # leaves a window where a concurrent request rebuilds a client from the old
        # config and re-caches it; evicting after the reload drops any such stale
        # client so the next request rebuilds from the fresh config.
        await self.load_all()
        # The repo cleared every preset selection naming the deleted endpoint, so
        # the in-memory preset/partition configs still carry it until they are
        # re-read. Without this, indexation keeps resolving the dead name and
        # fails strictly (audio uploads on that preset) even though the DB has
        # already restored the default fallback.
        preset_refreshed = False
        if self._preset_service is not None:
            preset_refreshed = await self._preset_service.refresh_if_stale()
        if not preset_refreshed and self._partition_service is not None:
            await self._partition_service.load_partitions()
        self._invalidate_client_cache(model_type, name)
        if promoted is not None:
            # The deleted endpoint was the default; its 'default' alias client is now stale.
            self._invalidate_client_cache(model_type, "default")
        if vector_field:
            await self._drop_vector_field(name, vector_field)

    async def _drop_vector_field(self, name: str, field: str) -> None:
        """Free the collection's vector-field slot, without failing the committed delete.

        The field is empty: the delete is refused while a partition uses the
        embedder. A failure only leaves that empty field behind.
        """
        if self._vector_store is None:
            return
        try:
            await self._vector_store.drop_vector_field(field)
        except Exception as exc:  # noqa: BLE001 - the delete has committed; report, don't undo
            logger.bind(endpoint=name, vector_field=field, error=str(exc)).warning(
                "Deleted embedder but kept its empty vector field"
            )

    async def set_default(self, model_type: str, name: str) -> None:
        """Promote ``name`` to the default endpoint for ``model_type``."""
        existing = await self._repo.get(name, model_type)
        if existing is None:
            raise NotFoundError(f"Endpoint '{name}' of type '{model_type}' not found.")
        await self._repo.set_default(model_type, name)
        await self._reload_partitions_after_default_change(model_type)
        # Reload before evicting so a client rebuilt during the window can't survive.
        await self.load_all()
        self._invalidate_client_cache(model_type, "default")

    # ------------------------------------------------------------------
    # Endpoint validation
    # ------------------------------------------------------------------

    async def validate_endpoint(
        self,
        url: str,
        model_name: str | None = None,
        *,
        api_key: str | None = None,
        model_type: str | None = None,
        timeout: float | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Probe an endpoint's model list and, for STT, transcription route.

        Returns a dict with ``reachable``, ``model_found``, ``models_served``,
        ``transcription_supported``, and ``detail`` keys — suitable as a
        ``ValidateEndpointResponse`` payload.
        """
        import httpx  # local import to avoid hard dep in tests that mock it

        result: dict[str, Any] = {
            "reachable": False,
            "model_found": None,
            "models_served": None,
            "transcription_supported": None,
            "detail": None,
        }
        normalized_model_name = model_name.strip() if model_name is not None else None
        if model_type == "stt" and not normalized_model_name:
            result["transcription_supported"] = False
            result["detail"] = "A model name is required to validate audio transcription."
            return result
        try:
            parsed = urlsplit(url)
        except ValueError:
            result["detail"] = "Endpoint URL must be an absolute HTTP(S) URL."
            return result
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            result["detail"] = "Endpoint URL must be an absolute HTTP(S) URL."
            return result
        if parsed.username or parsed.password:
            result["detail"] = "Endpoint URL must not include credentials."
            return result
        if model_type != "stt":
            from services.orchestrators.readiness_service import (
                LatestAliasTimeoutError,
                ModelEndpointProbeError,
                ModelListUnavailableError,
                ModelNotFoundError,
                check_model_endpoint,
            )

            config = ModelEndpointConfig(
                endpoint=url,
                model_name=normalized_model_name,
                timeout=timeout or 5.0,
                extra={
                    **(extra or {}),
                    **({"api_key": api_key} if api_key else {}),
                },
            )
            try:
                model_ids = await check_model_endpoint(config, model_type=model_type, timeout=timeout or 5.0)
            except httpx.TimeoutException:
                result["detail"] = "Model list request timed out."
            except ModelEndpointProbeError as exc:
                result["reachable"] = True
                result["detail"] = f"Model list returned HTTP {exc.status_code}."
            except ModelListUnavailableError as exc:
                result["reachable"] = True
                result["detail"] = str(exc)
            except ModelNotFoundError as exc:
                result["reachable"] = True
                result["models_served"] = exc.model_ids
                result["model_found"] = False
            except LatestAliasTimeoutError as exc:
                result["reachable"] = True
                result["models_served"] = exc.model_ids
                result["detail"] = (
                    f'Reachable, but the endpoint did not say in time whether it serves "{normalized_model_name}" '
                    f'as "{normalized_model_name}:latest".'
                )
            except Exception as exc:
                result["detail"] = str(exc)
            else:
                result["reachable"] = True
                result["models_served"] = model_ids
                # check_model_endpoint raises ModelNotFoundError for a model it does not serve.
                result["model_found"] = None if model_ids is None or not normalized_model_name else True
            return result
        base_url = url.rstrip("/")
        models_url = base_url + "/models"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            async with httpx.AsyncClient(timeout=5.0, headers=headers, follow_redirects=False) as client:
                try:
                    resp = await client.get(models_url)
                except httpx.TimeoutException:
                    if model_type != "stt":
                        raise
                    # Model discovery is intentionally short. STT validation
                    # can still be proven by the real audio request below.
                    result["detail"] = "Model list request timed out."
                else:
                    if resp.status_code in {401, 403} and model_type == "stt":
                        result["transcription_supported"] = False
                        result["detail"] = (
                            f"Model list request was rejected with HTTP {resp.status_code}. Check the API key."
                        )
                        return result
                    result["reachable"] = True
                    if resp.status_code == 200:
                        try:
                            data = resp.json()
                            models = data.get("data") if isinstance(data, dict) else None
                            if not isinstance(models, list):
                                raise ValueError("missing list-valued data field")
                        except (TypeError, ValueError):
                            # A reachable endpoint may expose a non-standard or
                            # broken /models response while still implementing the
                            # audio route. Do not let that prevent the STT probe.
                            result["detail"] = "Endpoint returned an invalid model list."
                        else:
                            served = [
                                item["id"]
                                for item in models
                                if isinstance(item, dict) and isinstance(item.get("id"), str)
                            ]
                            result["models_served"] = served
                            if normalized_model_name is not None:
                                result["model_found"] = normalized_model_name in served
                    else:
                        result["detail"] = f"Model list returned HTTP {resp.status_code}."
                if model_type == "stt":
                    # The UI already rejects an unavailable model, so avoid a
                    # needless upload and inference request in that case.
                    if result["model_found"] is False:
                        return result
                    prompt = await self._resolve_stt_validation_prompt()
                    # A well-formed request is required to validate credentials:
                    # some providers reject a missing file/model with 400/422
                    # before they authenticate the request.
                    transcription_response = await client.post(
                        base_url + "/audio/transcriptions",
                        data=_stt_validation_form_data(normalized_model_name, extra, prompt),
                        files={
                            "file": (
                                "openrag-stt-validation.wav",
                                _STT_VALIDATION_WAV,
                                "audio/wav",
                            )
                        },
                        follow_redirects=True,
                        timeout=httpx.Timeout(
                            connect=5.0,
                            read=timeout if timeout is not None else _STT_VALIDATION_TIMEOUT_SECONDS,
                            write=5.0,
                            pool=5.0,
                        ),
                    )
                    result["reachable"] = True
                    transcription_status = transcription_response.status_code
                    if 200 <= transcription_status < 300:
                        if _stt_validation_response_is_compatible(transcription_response, extra):
                            result["transcription_supported"] = True
                        else:
                            result["transcription_supported"] = False
                            result["detail"] = "Transcription endpoint returned an incompatible response."
                    elif transcription_status in {401, 403}:
                        result["transcription_supported"] = False
                        result["detail"] = (
                            f"Transcription capability check was rejected with HTTP {transcription_status}. "
                            "Check the API key."
                        )
                    elif transcription_status in {404, 405}:
                        result["transcription_supported"] = False
                        result["detail"] = "Endpoint does not support OpenAI-compatible audio transcriptions."
                    elif 300 <= transcription_status < 400 or transcription_status >= 500:
                        result["transcription_supported"] = False
                        result["detail"] = f"Transcription capability check returned HTTP {transcription_status}."
                    else:
                        result["transcription_supported"] = False
                        result["detail"] = f"Transcription validation request returned HTTP {transcription_status}."
        except httpx.ConnectError as exc:
            if result["reachable"] and model_type == "stt":
                result["transcription_supported"] = False
                result["detail"] = f"Transcription capability check failed: {exc}"
            else:
                result["detail"] = f"Connection error: {exc}"
        except httpx.TimeoutException:
            if result["reachable"] and model_type == "stt":
                result["transcription_supported"] = False
                result["detail"] = "Transcription capability check timed out"
            else:
                result["detail"] = "Connection timed out"
        except Exception as exc:  # noqa: BLE001
            result["detail"] = str(exc)
        return result

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _alias_renamed_name(self, model_type: str, old_name: str, new_name: str, row: ModelEndpointRow) -> None:
        """Make both ``old_name`` and ``new_name`` resolve to *row* before any reload runs.

        Runs synchronously right after the rename ``await`` returns — no
        further ``await`` happens before this executes, so no concurrent
        request can observe the DB already renamed while the registry still
        only answers to ``old_name``.

        Built from ``row`` — the just-written DB state — rather than copying
        whatever the in-memory bucket currently holds under ``old_name``: a
        rename can land in the same call as a field update (e.g. a new
        ``endpoint`` URL), applied to the DB *before* this runs, so the stale
        in-memory entry would alias both names to the pre-update config. If a
        reload below then raises, that staleness would never get corrected
        by the final ``load_all()`` this call never reaches — the registry
        would keep serving the old endpoint under the new (DB-authoritative)
        name until process restart. The next full ``load_all()`` (below, or
        from any later CRUD call) rebuilds the bucket straight from DB and
        drops the ``old_name`` entry on its own.
        """
        bucket: dict[str, Any] | None = getattr(self._config.models, model_type, None)
        if bucket is None:
            return
        # The registry identity after rename is ``new_name``. Hydrate both
        # aliases through the same runtime normalization as ordinary registry
        # loads, while model_copy keeps legacy normalization off the stored row.
        cfg = _endpoint_config(row.model_copy(update={"name": new_name}))
        bucket[old_name] = cfg
        bucket[new_name] = cfg

    def _invalidate_client_cache(self, model_type: str, name: str) -> None:
        """Evict ``name`` from the component-factory cache for ``model_type``."""
        cache = self._client_caches.get(model_type)
        if cache is not None:
            cache.pop(name, None)


__all__ = ["ModelEndpointService"]
