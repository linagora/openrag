"""Admin routes for the Phase 14 model endpoint registry.

The router is intentionally transport-only: auth, request validation and
response shaping live here, while endpoint persistence and validation are
delegated to the service resolved from the DI container.
"""

from datetime import UTC, datetime

from api.dependencies.auth import require_admin
from api.dependencies.model_limits import (
    invalidate_max_model_tokens,
    max_model_tokens_probe_pending,
    prime_max_model_tokens,
    probed_max_model_tokens,
    served_max_model_len,
)
from api.schemas.admin.model_endpoint_schemas import (
    CreateModelEndpointRequest,
    IndexedFileUsageResponse,
    IndexedPartitionUsage,
    ModelEndpointResponse,
    ModelEndpointType,
    RevealApiKeyResponse,
    UpdateModelEndpointRequest,
    ValidateEndpointRequest,
    ValidateEndpointResponse,
    validate_llm_token_extra,
    validate_stt_fields,
    validate_vlm_extra,
)
from core.config.model_endpoints import ModelEndpointRow
from core.llm.reasoning import validate_reasoning_extra
from core.utils.exceptions import ValidationError
from core.utils.logging import get_logger
from di.providers import get_config, get_model_endpoint_service
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status

router = APIRouter(dependencies=[Depends(require_admin)])
logger = get_logger()


def _same_endpoint_url(left: str, right: str) -> bool:
    """Compare endpoint URLs after the schema-level normalization rules."""
    return left.strip().rstrip("/") == right.strip().rstrip("/")


async def _reprime_llm_token_cache(model_type: str) -> None:
    """Refresh the auto-probed ``max_model_len`` cache after an LLM endpoint
    write (create/update/delete/set-default).

    ``config.models.llm`` itself is already refreshed synchronously inside
    the service call (``ModelEndpointService.load_all()``), but the
    ``/v1/models`` auto-probe cache (``model_limits._max_model_tokens_by_name``) is
    a separate cache that ``prime_max_model_tokens`` otherwise only
    populates once at process startup — without this, a newly added or
    edited LLM endpoint keeps falling back to the global context-size
    default until the next restart. No-op for non-LLM endpoint types.
    Best-effort: a probe failure must not fail the admin's CRUD request.

    Scheduled as a FastAPI background task (runs after the response is sent)
    rather than awaited inline: ``prime_max_model_tokens`` probes every
    registered LLM endpoint's ``/v1/models`` serially, so a single slow or
    unreachable endpoint would otherwise stall the admin's write by several
    probe timeouts for a refresh that is only best-effort anyway.
    """
    if model_type != "llm":
        return
    try:
        await prime_max_model_tokens()
    except Exception:
        logger.exception("Failed to refresh auto-probed LLM token cache after endpoint write")


def _refresh_llm_token_cache(background_tasks: BackgroundTasks, model_type: str) -> None:
    """Invalidate the auto-probed token cache now; re-probe after the response.

    The two halves are deliberately split across the response boundary. The
    service has already swapped ``config.models.llm`` synchronously, so leaving
    the probed cache untouched until the background task finishes would let a
    chat request in that window resolve the *new* endpoint but preflight
    against the *old* one's probed ``max_model_len``. Invalidating inline makes
    that window fall back to the conservative global default instead of a wrong
    value, while the slow part — probing every endpoint — still runs off the
    request path so a dead endpoint can't stall an admin write.

    No-op for non-LLM endpoint types: they have no entry in this cache, so
    neither half has anything to do.
    """
    if model_type != "llm":
        return
    invalidate_max_model_tokens()
    background_tasks.add_task(_reprime_llm_token_cache, model_type)


def _with_llm_token_budgets(endpoint: dict, config) -> dict:
    """*endpoint* plus what its blank token budgets resolve to (LLM endpoints only).

    The same order ``get_max_model_tokens`` applies when a request is answered:
    the admin-set value (already in ``extra``), else the ``max_model_len`` the
    endpoint reported, else the global ``llm_context`` fallback.
    """
    if endpoint.get("model_type") != "llm":
        return endpoint
    return {
        **endpoint,
        "detected_max_llm_context_size": probed_max_model_tokens(endpoint["name"]),
        "context_size_detection_pending": max_model_tokens_probe_pending(),
        "default_max_llm_context_size": int(config.llm_context.max_llm_context_size),
        "default_max_output_tokens": int(config.llm_context.max_output_tokens),
    }


def _reject_non_llm_token_budgets(model_type: str, extra: dict | None) -> None:
    """Apply the LLM token-budget rules to *extra*, but only for LLM endpoints.

    ``UpdateModelEndpointRequest`` carries no ``model_type`` (it is a path
    parameter), so unlike the create schema it cannot scope this check itself.
    Validating here keeps ``max_llm_context_size`` / ``max_output_tokens`` from
    being globally reserved names: an embedder, reranker or VLM may legitimately
    carry same-named provider metadata of any shape, and the admin UI now
    preserves those keys, so re-submitting an untouched endpoint must not 422.
    """
    if model_type != "llm":
        return
    try:
        validate_llm_token_extra(extra)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def _reject_invalid_reasoning_extra(model_type: str, extra: dict | None) -> None:
    """Apply the reasoning-level rules on update to the endpoints whose client reads them: LLMs and VLMs."""
    if model_type not in ("llm", "vlm"):
        return
    try:
        validate_reasoning_extra(extra)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def _reject_invalid_vlm_extra(model_type: str, extra: dict | None) -> None:
    """Apply the VLM ``extra`` rules on update, scoped from the path like the LLM ones."""
    if model_type != "vlm":
        return
    try:
        validate_vlm_extra(extra)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


async def _reject_invalid_stt_fields(model_type: str, name: str, fields: dict, service) -> None:
    """Validate STT-only fields, including the model retained by a partial update."""
    if model_type != "stt":
        return
    if "model_name" not in fields and "extra" not in fields:
        return
    try:
        if "model_name" in fields:
            model_name = fields["model_name"]
        else:
            # ``extra``-only writes retain the stored model name. Fetch it so
            # an env-seeded endpoint with no model cannot be updated into a
            # silently ignored STT configuration.
            model_name = (await service.get_model_endpoint(name=name, model_type=model_type)).model_name
        validate_stt_fields(model_name, fields.get("extra"))
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


@router.post(
    "/",
    response_model=ModelEndpointResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_model_endpoint(
    body: CreateModelEndpointRequest,
    background_tasks: BackgroundTasks,
    service=Depends(get_model_endpoint_service),
    config=Depends(get_config),
):
    """Register a named inference endpoint."""
    now = datetime.now(UTC)
    row = ModelEndpointRow(**body.model_dump(), created_at=now, updated_at=now)
    result = await service.create_model_endpoint(row)
    _refresh_llm_token_cache(background_tasks, body.model_type)
    return _with_llm_token_budgets(await service.with_partition_usage(result), config)


@router.get("/", response_model=list[ModelEndpointResponse])
async def list_model_endpoints(
    model_type: ModelEndpointType | None = None,
    service=Depends(get_model_endpoint_service),
    config=Depends(get_config),
):
    """List registered inference endpoints, optionally filtered by type."""
    return [_with_llm_token_budgets(e, config) for e in await service.list_model_endpoints(model_type=model_type)]


@router.get("/{model_type}/{name}", response_model=ModelEndpointResponse)
async def get_model_endpoint(
    model_type: ModelEndpointType,
    name: str,
    service=Depends(get_model_endpoint_service),
    config=Depends(get_config),
):
    """Return one registered inference endpoint."""
    endpoint = await service.with_partition_usage(await service.get_model_endpoint(name=name, model_type=model_type))
    return _with_llm_token_budgets(endpoint, config)


@router.get("/{model_type}/{name}/indexed-usage", response_model=IndexedFileUsageResponse)
async def get_model_endpoint_indexed_usage(
    model_type: ModelEndpointType,
    name: str,
    service=Depends(get_model_endpoint_service),
):
    """How many already-indexed files ride on this endpoint, per partition.

    Read-only: it sizes what an in-place edit of the endpoint's URL or model
    would strand, so a confirmation can state a real number rather than warn in
    the abstract (#762 C). Meaningful for embedders — a repointed reranker or
    LLM changes no stored vector — so other types answer empty.
    """
    if model_type != "embedder":
        return IndexedFileUsageResponse()
    rows = await service.indexed_file_usage(name=name, model_type=model_type)
    return IndexedFileUsageResponse(
        partitions=[IndexedPartitionUsage(**row) for row in rows],
        total_files=sum(row["file_count"] for row in rows),
    )


@router.put("/{model_type}/{name}", response_model=ModelEndpointResponse)
async def update_model_endpoint(
    model_type: ModelEndpointType,
    name: str,
    body: UpdateModelEndpointRequest,
    background_tasks: BackgroundTasks,
    service=Depends(get_model_endpoint_service),
    config=Depends(get_config),
):
    """Update a registered inference endpoint.

    Returns 409 ``EMBEDDER_EDIT_AFFECTS_INDEXED_DATA`` when an embedder's URL,
    model, ``implementation`` or ``max_model_len`` changes while partitions hold
    files indexed with it, unless ``acknowledge_indexed_data`` is true. The same
    change on the target of a running embedder swap returns 409
    ``EMBEDDER_SWAP_IN_PROGRESS``, acknowledged or not.
    """
    fields = body.model_dump(exclude_unset=True)
    acknowledge_indexed_data = bool(fields.pop("acknowledge_indexed_data", False))
    _reject_non_llm_token_budgets(model_type, fields.get("extra"))
    _reject_invalid_reasoning_extra(model_type, fields.get("extra"))
    _reject_invalid_vlm_extra(model_type, fields.get("extra"))
    await _reject_invalid_stt_fields(model_type, name, fields, service)
    if "name" in fields:
        fields["new_name"] = fields.pop("name")
    result = await service.update_model_endpoint(
        name=name,
        model_type=model_type,
        acknowledge_indexed_data=acknowledge_indexed_data,
        **fields,
    )
    _refresh_llm_token_cache(background_tasks, model_type)
    return _with_llm_token_budgets(await service.with_partition_usage(result), config)


@router.delete("/{model_type}/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_model_endpoint(
    model_type: ModelEndpointType,
    name: str,
    background_tasks: BackgroundTasks,
    service=Depends(get_model_endpoint_service),
):
    """Delete a registered inference endpoint.

    Returns 409 if a partition still names this embedder, or — when it is the
    default — a partition following the `default` alias already holds indexed
    files; reassign those partitions first. Empty partitions on the alias just
    follow the promoted default.
    An LLM endpoint deletes regardless; partitions naming it as `chat_llm` are
    reset to the default LLM they would have fallen back to anyway.
    """
    await service.delete_model_endpoint(name=name, model_type=model_type)
    _refresh_llm_token_cache(background_tasks, model_type)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{model_type}/{name}/set-default", response_model=ModelEndpointResponse)
async def set_default_model_endpoint(
    model_type: ModelEndpointType,
    name: str,
    background_tasks: BackgroundTasks,
    service=Depends(get_model_endpoint_service),
    config=Depends(get_config),
):
    """Promote a registered endpoint to the default for its type.

    For embedders, partitions following the ``default`` alias that already hold
    indexed files stay on the outgoing default (their embedder is written down
    by name); only partitions that have never received data move to the new
    one.
    """
    await service.set_default(model_type=model_type, name=name)
    _refresh_llm_token_cache(background_tasks, model_type)
    endpoint = await service.with_partition_usage(await service.get_model_endpoint(name=name, model_type=model_type))
    return _with_llm_token_budgets(endpoint, config)


@router.post("/{model_type}/{name}/reveal-api-key", response_model=RevealApiKeyResponse)
async def reveal_model_endpoint_api_key(
    model_type: ModelEndpointType,
    name: str,
    service=Depends(get_model_endpoint_service),
):
    """Return the stored API key only after an explicit admin reveal action."""
    endpoint = await service.get_model_endpoint(name=name, model_type=model_type)
    api_key = endpoint.extra.get("api_key")
    logger.bind(
        model_type=model_type,
        name=name,
        has_api_key=isinstance(api_key, str),
    ).info("Model endpoint API key revealed.")
    return {"api_key": api_key if isinstance(api_key, str) else None}


@router.post("/validate", response_model=ValidateEndpointResponse)
async def validate_endpoint_draft(
    body: ValidateEndpointRequest,
    service=Depends(get_model_endpoint_service),
):
    """Probe arbitrary endpoint values (before they are saved) for reachability
    and supported model capabilities."""
    api_key = body.api_key
    if api_key is None and body.model_type == "stt":
        extra_api_key = body.extra.get("api_key")
        if isinstance(extra_api_key, str):
            api_key = extra_api_key
    if api_key is None and body.stored_api_key_model_type and body.stored_api_key_name:
        endpoint = await service.get_model_endpoint(
            name=body.stored_api_key_name,
            model_type=body.stored_api_key_model_type,
        )
        if not _same_endpoint_url(body.endpoint, endpoint.endpoint):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Stored API key can only be reused with its saved endpoint URL.",
            )
        api_key = endpoint.extra.get("api_key")
    result = await service.validate_endpoint(
        url=body.endpoint,
        model_type=body.model_type,
        model_name=body.model_name,
        api_key=api_key,
        timeout=body.timeout,
        extra=body.extra or None,
    )
    return await _with_served_context(
        result,
        model_type=body.model_type,
        url=body.endpoint,
        model_name=body.model_name,
        api_key=api_key,
        timeout=body.timeout,
    )


@router.post("/{model_type}/{name}/validate", response_model=ValidateEndpointResponse)
async def validate_model_endpoint(
    model_type: ModelEndpointType,
    name: str,
    service=Depends(get_model_endpoint_service),
):
    """Probe a registered endpoint for reachability and model capabilities."""
    endpoint = await service.get_model_endpoint(name=name, model_type=model_type)
    validation_extra = (
        endpoint.extra
        if model_type == "stt"
        else {key: value for key, value in endpoint.extra.items() if key != "api_key"}
    )
    result = await service.validate_endpoint(
        url=endpoint.endpoint,
        model_type=model_type,
        model_name=endpoint.model_name,
        api_key=endpoint.extra.get("api_key"),
        timeout=endpoint.timeout,
        extra=validation_extra or None,
    )
    return await _with_served_context(
        result,
        model_type=model_type,
        url=endpoint.endpoint,
        model_name=endpoint.model_name,
        api_key=endpoint.extra.get("api_key"),
        timeout=endpoint.timeout,
    )


async def _with_served_context(
    result: dict,
    *,
    model_type: str | None,
    url: str,
    model_name: str | None,
    api_key: str | None,
    timeout: float | None,
) -> dict:
    """*result* with the ``max_model_len`` the endpoint reports, for an LLM it serves.

    A blank context size falls back to it, else to the system default, which
    is usually far smaller than the model's window: the form says which applies.
    """
    name = (model_name or "").strip()
    if model_type != "llm" or not name or not result.get("reachable") or result.get("model_found") is False:
        return result
    served = await served_max_model_len(base_url=url, model_id=name, api_key=api_key or "", timeout=timeout or 5.0)
    return {**result, "max_model_len": served}
