"""Indexing routes — thin HTTP layer over :class:`IndexingService`.

Phase 8D.1: metadata assembly, existence/workspace checks and task
dispatch moved to
``services.orchestrators.indexing_service.IndexingService`` (the Ray
``Indexer`` / ``TaskStateManager`` actors now sit behind the
``IndexingDispatcher`` port). This module keeps HTTP transport only:
the upload's write to the object store, ``request.url_for`` link building, the shared
``Depends`` auth wrappers, and the conflict / not-found / bad-input
guards whose exact non-bracketed ``{"detail": ...}`` body the legacy
endpoints returned via ``HTTPException``.
"""

import json
from typing import Any
from urllib.parse import urlparse

from api.dependencies.auth import (
    check_user_file_quota,
    current_user,
    current_user_partitions,
    ensure_partition_role,
    file_slot_reservation_id,
    hand_off_file_slot,
    require_partition_editor,
    require_task_owner,
)
from api.dependencies.files import (
    StoredUpload,
    store_upload,
    validate_file_format,
    validate_file_id,
    validate_metadata,
)
from core.models.catalog import TERMINAL_TASK_STATES, QueueTaskDetails
from core.models.stage_progress import StageProgressEventCursor
from core.utils.error_summary import summarize_task_error
from core.utils.exceptions import (
    ConflictError,
    ObjectStoreError,
    ObjectStoreUnavailableError,
    OpenRAGError,
    indexing_worker_may_be_running,
)
from core.utils.filename import sanitize_filename
from core.utils.logging import get_logger
from core.utils.url_safety import is_safe_url
from di.providers import (
    get_auth_service,
    get_config,
    get_indexing_service,
    get_job_service,
    get_partition_service,
    get_upload_store,
)
from fastapi import (
    APIRouter,
    Depends,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse

logger = get_logger()


async def _store_upload(
    file: UploadFile, store, config, *, partition: str, file_id: str, mimetype: str | None
) -> StoredUpload:
    """Write the upload to the store, under ``originals/`` unless ``SAVE_UPLOADED_FILES`` is off.

    The caller's own errors keep their status (413 too large, 400 bad filename
    or id). A store outage is a 503 the client may retry. Anything else is
    logged and answered with a generic 500, so no server path or internal
    detail reaches the client.
    """
    keep_original = bool(getattr(getattr(config, "loader", None), "save_uploaded_files", True))
    try:
        return await store_upload(
            file, store, partition=partition, file_id=file_id, keep_original=keep_original, mimetype=mimetype
        )
    except ObjectStoreUnavailableError as exc:
        logger.bind(partition=partition, file_id=file_id, error=str(exc)).warning(
            "The store of uploaded files is unavailable."
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="The file store is unavailable. Try again later."
        ) from exc
    except OpenRAGError as exc:
        if not isinstance(exc, ObjectStoreError):
            raise
        logger.bind(partition=partition, file_id=file_id, error=str(exc)).error("Failed to store the uploaded file.")
    except Exception as exc:
        logger.bind(partition=partition, file_id=file_id, error=str(exc)).exception(
            "Failed to store the uploaded file."
        )
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Failed to save uploaded file.",
    )


def _validate_callback_url(callback_url: str | None, config) -> None:
    """Reject a callback_url the server must not POST to.

    The sender re-checks; this is only so the caller hears about it now rather
    than losing the callback silently.
    """
    if not callback_url:
        return
    allow_private = bool(getattr(getattr(config, "indexing_callback", None), "allow_private_urls", False))
    try:
        # is_safe_url never touches the port; a non-numeric one raises here.
        urlparse(callback_url).port
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="callback_url is not a valid URL",
        ) from exc
    if not is_safe_url(callback_url, allow_private_hosts=allow_private):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="callback_url must be a public http(s) URL",
        )


def build_url(request: Request, route_name: str, *, preferred_url_scheme: str | None = None, **path_params) -> str:
    """Build a URL using the preferred scheme if configured."""
    url = request.url_for(route_name, **path_params)
    if preferred_url_scheme:
        url = url.replace(scheme=preferred_url_scheme)
    return str(url)


async def _point_conflict_at_running_task(
    exc: BaseException,
    request: Request,
    config,
    *,
    user: dict[str, Any],
    job_service,
    auth_service,
) -> None:
    """Tell a caller turned away by the admission fence where to look.

    The fence lives in the dispatcher, which has no ``Request`` and so cannot
    build the link itself. Left as an extra field on the 409 body: a client that
    retried after a timeout can poll the task it already started instead of
    treating the refusal as a lost upload.

    The link is only given to someone the task-status route would serve (the
    task's owner or an admin). Another editor of the partition still gets
    ``existing_task_id``, but a URL that answers them 403 would only mislead.
    """
    if not isinstance(exc, ConflictError) or exc.code != "DOCUMENT_INDEXING_IN_PROGRESS":
        return
    existing_task_id = exc.extra.get("existing_task_id")
    if not existing_task_id:
        return
    try:
        task_details = await job_service.get_task_details(
            existing_task_id,
            require_owner_identity=not bool(user and user.get("is_admin", False)),
        )
    except Exception as lookup_error:  # noqa: BLE001 - the 409 stands without the link
        logger.warning(
            "Could not read the running task's owner for a 409 link.",
            task_id=existing_task_id,
            error=str(lookup_error),
        )
        return
    if not task_details or not auth_service.authorize(user=user, action="task:access", resource=task_details):
        return
    exc.extra["task_status_url"] = build_url(
        request,
        "get_task_status",
        preferred_url_scheme=config.server.preferred_url_scheme,
        task_id=existing_task_id,
    )


router = APIRouter()


@router.get(
    "/supported/types",
    description="""Get supported file types for indexing.

**Response:**
Returns a list of supported file extensions and MIME types that can be indexed by the system.
""",
    # The handler doesn't read the user, so the dependency is declared here
    # rather than left to AuthMiddleware alone.
    dependencies=[Depends(current_user)],
)
async def get_supported_types(config=Depends(get_config)):
    """
    Get a list of supported types for indexing.

    Returns:
        JSON object containing:
        - `extensions`: List of supported file extensions.
        - `mimetypes`: List of supported MIME types.
    """
    accepted_file_formats = config.loader.file_loaders.model_dump().keys()
    mimetypes = config.loader.mimetypes.to_dict()
    resp = {"extensions": list(accepted_file_formats), "mimetypes": list(mimetypes)}
    return JSONResponse(content=resp)


@router.post(
    "/partition/{partition}/file/{file_id}",
    description="""Upload and index a new file.

**File Type Support:**
- Supports standard file extensions listed in `/supported/types`
- For unsupported or missing extensions, specify `mimetype` in metadata: a
  supported mimetype then decides how the file is parsed (`minutes.cozy-note`
  sent as `text/markdown` is parsed as Markdown). A supported extension is
  never overridden by the mimetype.

**Metadata Format:**
JSON string containing file metadata. Example:
```json
{
    "mimetype": "text/plain",
    "author": "John Doe",
    ...
    "created_at": "2025-01-03T00:00:00+08:00"  // Optional temporal field (ISO 8601)
}
```

**Temporal Fields:**
- You can provide a temporal fields such as `created_at` in the metadata for time-based queries and filtering.
- Datetime values must be in ISO 8601 format (e.g., `2025-01-03T00:00:00+08:00`).

**Common Mimetypes:**
- `text/plain` - Plain text files
- `text/markdown` - Markdown files
- `application/pdf` - PDF documents
- `message/rfc822` - Email files

**Response:**
Returns 201 Created with a task status URL for tracking indexing progress.

**Unreadable PDF (422):** no task is queued.
- `INVALID_PDF` — no PDF loader can open the file: it is corrupt or truncated.
- `ENCRYPTED_PDF` — the PDF needs a password.

**Conflicts (409):**
- The file is already in the partition's catalog.
- `DOCUMENT_INDEXING_IN_PROGRESS` — another task is still indexing this
  `file_id`. `extra.existing_task_id` / `extra.task_status_url` point at it, so
  a client that re-sent after a timeout can poll the first task instead of
  re-uploading. `task_status_url` is only included for the task's owner or an
  admin, the callers the task-status route serves.
- `DOCUMENT_CONTENT_EXISTS` — content deduplication matched an existing file
  (`extra.existing_file_id`).
""",
)
async def add_file(
    request: Request,
    partition: str,
    file_id: str = Depends(validate_file_id),
    file: UploadFile = Depends(validate_file_format),
    metadata: dict = Depends(validate_metadata),
    workspace_ids: str | None = Form(None, description="JSON array of workspace IDs to add the file to"),
    callback_url: str | None = Form(None, description="Optional URL notified when async indexing finishes"),
    callback_token: str | None = Form(
        None,
        description="Optional bearer token sent as `Authorization` on the callback_url request",
    ),
    user=Depends(require_partition_editor),
    file_slot=Depends(check_user_file_quota),
    config=Depends(get_config),
    service=Depends(get_indexing_service),
    upload_store=Depends(get_upload_store),
    job_service=Depends(get_job_service),
    auth_service=Depends(get_auth_service),
):
    _validate_callback_url(callback_url, config)

    if await service.file_exists(file_id, partition):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"File '{file_id}' already exists in partition {partition}",
        )

    parsed_workspace_ids = None
    if workspace_ids:
        try:
            parsed_workspace_ids = json.loads(workspace_ids)
            if not isinstance(parsed_workspace_ids, list):
                raise ValueError
            if not all(isinstance(workspace_id, str) for workspace_id in parsed_workspace_ids):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="workspace_ids must be a JSON array of strings",
            )
        for ws_id in parsed_workspace_ids:
            if not await service.get_workspace(partition, ws_id):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Workspace '{ws_id}' not found in partition '{partition}'",
                )

    original_filename = file.filename
    file.filename = sanitize_filename(file.filename)
    stored = await _store_upload(
        file, upload_store, config, partition=partition, file_id=file_id, mimetype=metadata.get("mimetype")
    )

    try:
        task_id = await service.add_file(
            file_path=stored.source,
            object_key=stored.key,
            file_size=stored.size_bytes,
            file_id=file_id,
            partition=partition,
            metadata=metadata,
            sanitized_filename=file.filename,
            original_filename=original_filename,
            user=user,
            workspace_ids=parsed_workspace_ids,
            content_sha256=stored.sha256,
            callback_url=callback_url,
            callback_token=callback_token,
            # The task runs under the reservation's id, which is how the worker
            # consumes the slot and the completion tracker releases it (#664).
            task_id=file_slot_reservation_id(file_slot),
        )
    except BaseException as exc:
        # A submission whose outcome is unknown may have left a worker running
        # that has not read the file yet; deleting it would fail an indexing
        # run that could still succeed. The worker cleans up its own input.
        if indexing_worker_may_be_running(exc):
            # That worker would consume the slot, so it stays with the task:
            # the completion tracker or the reconcile sweep releases it once
            # the task settles, or once past the grace window if it never ran.
            hand_off_file_slot(file_slot)
        else:
            await upload_store.discard(stored.key)
        await _point_conflict_at_running_task(
            exc,
            request,
            config,
            user=user,
            job_service=job_service,
            auth_service=auth_service,
        )
        raise
    # Queued: the task owns the slot now. Any earlier exit left it with the
    # request, whose teardown released it.
    hand_off_file_slot(file_slot)

    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={
            "task_status_url": build_url(
                request,
                "get_task_status",
                preferred_url_scheme=config.server.preferred_url_scheme,
                task_id=task_id,
            )
        },
    )


@router.delete(
    "/partition/{partition}/file/{file_id}",
    description="""Delete a file from a partition.

**Parameters:**
- `partition`: The partition name
- `file_id`: The unique identifier of the file to delete

**Response:**
Returns 204 No Content on successful deletion.
""",
)
async def delete_file(
    partition: str,
    file_id: str,
    user=Depends(require_partition_editor),
    service=Depends(get_indexing_service),
):
    if not await service.file_exists(file_id, partition):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"'{file_id}' not found in partition '{partition}'",
        )
    await service.delete_file(file_id, partition)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/partition/{partition}/file/{file_id}",
    description="""Update an existing file by replacing it.

**Parameters:**
- `partition`: The partition name
- `file_id`: The unique identifier of the file to replace
- `file`: New file to upload
- `metadata`: Optional metadata as JSON string

**Behavior:**
- Uploads and indexes the new file under the same file_id
- Keeps the previous version until the new one is written to the catalog:
  a replace that fails before that keeps it
- Keeps the previous version's metadata; keys sent in `metadata` replace it.
  The file name, size and content hash come from the new file, and `mimetype`,
  `language` and `source_url` only if sent. The callback echoes only the metadata sent

**Metadata Format:**
JSON string containing file metadata. Example:
```json
{
    "mimetype": "text/plain",
    "author": "John Doe",
    ...
    "created_at": "2024-01-01T12:00:00+00:00"  // Optional temporal field (ISO 8601)
}
```

**Temporal Fields:**
- You can provide the temporal fields `created_at` in the metadata for time-based queries and filtering.
- Datetime values must be in ISO 8601 format (e.g., `2024-01-01T12:00:00+00:00`).

**Response:**
Returns 202 Accepted with a task status URL for tracking indexing progress.

**Unreadable PDF (422):** `INVALID_PDF` or `ENCRYPTED_PDF`, as for an upload;
nothing is queued.
""",
)
async def put_file(
    request: Request,
    partition: str,
    file_id: str = Depends(validate_file_id),
    file: UploadFile = Depends(validate_file_format),
    metadata: dict = Depends(validate_metadata),
    callback_url: str | None = Form(None, description="Optional URL notified when async indexing finishes"),
    callback_token: str | None = Form(
        None,
        description="Optional bearer token sent as `Authorization` on the callback_url request",
    ),
    user=Depends(require_partition_editor),
    config=Depends(get_config),
    service=Depends(get_indexing_service),
    upload_store=Depends(get_upload_store),
):
    _validate_callback_url(callback_url, config)

    if not await service.file_exists(file_id, partition):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"'{file_id}' not found in partition '{partition}'",
        )

    # No Milvus deletion here. The indexing pipeline is insert-before-delete on
    # replace: it snapshots the file's existing chunk ids, stores the new chunks,
    # then deletes the old set (see ``IndexingPipeline.run``, #657). The guarantee
    # is "no empty window" — a failed/crashed re-index keeps the old chunks rather
    # than zero — not atomicity: a crash between store and delete can leave stale
    # duplicates behind (recoverable; #658/#660 reconciliation covers that).
    original_filename = file.filename
    file.filename = sanitize_filename(file.filename)
    stored = await _store_upload(
        file, upload_store, config, partition=partition, file_id=file_id, mimetype=metadata.get("mimetype")
    )

    try:
        task_id = await service.add_file(
            file_path=stored.source,
            object_key=stored.key,
            file_size=stored.size_bytes,
            file_id=file_id,
            partition=partition,
            metadata=metadata,
            sanitized_filename=file.filename,
            original_filename=original_filename,
            user=user,
            replace=True,
            content_sha256=stored.sha256,
            callback_url=callback_url,
            callback_token=callback_token,
        )
    except BaseException as exc:
        # A submission whose outcome is unknown may have left a worker running
        # that has not read the file yet; deleting it would fail an indexing
        # run that could still succeed. The worker cleans up its own input.
        if not indexing_worker_may_be_running(exc):
            await upload_store.discard(stored.key)
        raise

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "task_status_url": build_url(
                request,
                "get_task_status",
                preferred_url_scheme=config.server.preferred_url_scheme,
                task_id=task_id,
            )
        },
    )


@router.patch(
    "/partition/{partition}/file/{file_id}",
    description="""Update file metadata without re-uploading the file.

**Parameters:**
- `partition`: The partition name
- `file_id`: The unique identifier of the file
- `metadata`: Metadata fields to update as JSON string

**Behavior:**
- Updates only the specified metadata fields
- Does not require file re-upload
- Does not move the file: a `partition` other than the file's own is refused
  with `400 Bad Request`. Copy the file to the other partition, then delete it.

**Response:**
Returns 200 OK with a success message.
""",
)
async def patch_file(
    partition: str,
    file_id: str = Depends(validate_file_id),
    metadata: Any | None = Depends(validate_metadata),
    user=Depends(require_partition_editor),
    service=Depends(get_indexing_service),
):
    await service.update_metadata(file_id, metadata, partition, user)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"message": f"Metadata for file '{file_id}' successfully updated."},
    )


@router.post(
    "/partition/{partition}/file/{file_id}/copy",
    description="""Copy a file from one partition to another.

**Parameters:**
- `partition`: Destination partition name
- `file_id`: New file ID in destination partition
- `source_partition`: Source partition name (form data)
- `source_file_id`: Source file ID (form data)
- `metadata`: Optional metadata to override as JSON string

**Permissions:**
- Requires viewer access to source partition
- Requires editor access to destination partition

**Response:**
Returns 201 Created on successful copy, 409 (`DOCUMENT_ALREADY_EXISTS`) when
`file_id` already exists in the destination partition, 404 when the source
file or the destination partition doesn't exist, and 400 (`INVALID_OBJECT_KEY`)
when the destination partition name or `file_id` is longer than 191 bytes: the
copy's original couldn't be stored under its own directory.
""",
)
async def copy_file_between_partitions(
    partition: str,
    file_id: str = Depends(validate_file_id),
    metadata: Any | None = Depends(validate_metadata),
    source_partition: str = Form(...),
    source_file_id: str = Form(...),
    user=Depends(require_partition_editor),
    user_partitions=Depends(current_user_partitions),
    file_slot=Depends(check_user_file_quota),
    service=Depends(get_indexing_service),
    auth_service=Depends(get_auth_service),
    partition_service=Depends(get_partition_service),
):
    # source_file_id arrives as a form field (not a path param with the
    # validate_file_id dependency), so validate it here against the same safe
    # identifier allowlist before it reaches a Milvus filter expression.
    await validate_file_id(source_file_id)
    # Make sure user has access to the source partition
    await ensure_partition_role(
        partition=source_partition,
        user=user,
        user_partitions=user_partitions,
        required_role="viewer",
        auth_service=auth_service,
        partition_service=partition_service,
    )

    # The copy is synchronous, so the slot is never handed off: the catalog
    # insert consumes it, and the teardown release that follows is then a
    # no-op. A copy that writes no row (empty source, refused write) gets it
    # back from that same release (#664).
    await service.copy_file(
        source_file_id=source_file_id,
        source_partition=source_partition,
        target_file_id=file_id,
        target_partition=partition,
        metadata=metadata,
        user=user,
        quota_reservation_id=file_slot_reservation_id(file_slot),
    )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={"message": "File copied successfully."},
    )


@router.get(
    "/task/{task_id}",
    description="""Get the status of an indexing task.

**Parameters:**
- `task_id`: The unique task identifier returned when uploading a file

**Response:**
Returns task status information including:
- `task_id`: The task identifier
- `task_state`: Current state (QUEUED, RUNNING, SUCCESS, FAILED)
- `details`: Additional task details
  - For a queued job waiting to retry a dependency, `error_code` is `dependency_unavailable`
    and `first_failed_at` is the ISO 8601 timestamp of the first failure.
    Both fields are `null` for other queue jobs and absent for Ray tasks.
- `error_url`: URL to get error details (if task failed)
""",
)
async def get_task_status(
    request: Request,
    task_id: str,
    task_details=Depends(require_task_owner),
    config=Depends(get_config),
    service=Depends(get_indexing_service),
):
    state = task_details.state if isinstance(task_details, QueueTaskDetails) else await service.get_task_state(task_id)
    if state is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Task '{task_id}' not found.",
        )

    content: dict[str, Any] = {
        "task_id": task_id,
        "task_state": state,
        "details": task_details,
    }

    if state == "FAILED":
        content["error_url"] = build_url(
            request,
            "get_task_error",
            preferred_url_scheme=config.server.preferred_url_scheme,
            task_id=task_id,
        )

    return JSONResponse(status_code=status.HTTP_200_OK, content=content)


@router.get(
    "/task/{task_id}/stages",
    description="Read a bounded, per-file indexing-stage history page.",
)
async def get_task_stage_progress(
    task_id: str,
    before_attempt: int | None = Query(default=None, ge=1, le=2_147_483_647),
    before_sequence: int | None = Query(default=None, ge=1, le=9_223_372_036_854_775_807),
    limit: int = Query(default=100, ge=1, le=200),
    task_details=Depends(require_task_owner),
    job_service=Depends(get_job_service),
):
    # Keep this route under the same task-owner policy as status and errors.
    # The dependency must finish before any stage event or failure evidence is read.
    if (before_attempt is None) != (before_sequence is None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="before_attempt and before_sequence must be supplied together",
        )
    cursor = (
        StageProgressEventCursor(attempt=before_attempt, sequence=before_sequence)
        if before_attempt is not None and before_sequence is not None
        else None
    )
    progress = await job_service.get_task_stage_progress(task_id, before=cursor, limit=limit)
    if progress is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Task '{task_id}' not found.")
    return JSONResponse(status_code=status.HTTP_200_OK, content=progress)


@router.get(
    "/task/{task_id}/error",
    description="""Get error details for a failed task.

**Parameters:**
- `task_id`: The unique task identifier

**Response:**
Returns error information including:
- `task_id`: The task identifier
- `reason`: Complete failure reason for administrators
- `summary`: Concise failure reason for backward-compatible clients
- `traceback`: Error traceback as an array of lines

**Note:** Only available if task state is FAILED.
""",
)
async def get_task_error(
    task_id: str,
    task_details=Depends(require_task_owner),
    service=Depends(get_indexing_service),
    user=Depends(current_user),
):
    error = await service.get_task_error(task_id)
    if error is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No error found for task '{task_id}'.",
        )
    # The raw traceback exposes filesystem paths and internals; only return it
    # to admins. Task owners get a generic failure indicator.
    if user and user.get("is_admin", False):
        reason = await service.get_task_error_reason(task_id)
        return {
            "task_id": task_id,
            "reason": reason,
            "summary": summarize_task_error(error, reason=reason) or "Task failed.",
            "traceback": error.splitlines(),
        }
    message = "Task failed. Contact an administrator for details."
    return {"task_id": task_id, "summary": message, "traceback": [message]}


@router.delete(
    "/task/{task_id}",
    name="cancel_task",
    description="""Cancel a running or queued task.

**Parameters:**
- `task_id`: The unique task identifier

**Behavior:**
- Sends cancellation signal to the task
- Recursively cancels all subtasks
- Does not guarantee immediate cancellation

**Response:**
Returns confirmation message that cancellation signal was sent.
""",
)
async def cancel_task(
    task_id: str,
    task_details=Depends(require_task_owner),
    service=Depends(get_indexing_service),
):
    cancelled = await service.cancel_task(task_id)
    if not cancelled:
        task_state = await service.get_task_state(task_id)
        if task_state in TERMINAL_TASK_STATES:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"Task {task_id} is already {task_state.lower()} and cannot be cancelled",
            )
        raise HTTPException(404, f"No ObjectRef stored for task {task_id}")
    return {"message": f"Cancellation signal sent for task {task_id}"}
