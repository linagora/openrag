"""Tools routes — thin HTTP layer over :class:`ConversionService`.

The ``extractText`` serialization lives in
``services.orchestrators.conversion_service.ConversionService``, which calls
the ``FileSerializer`` port (an in-process parser-dispatcher serializer).
This module keeps HTTP transport only: the upload's write to the store + cleanup,
tool validation/dispatch, and the 4xx/5xx error mapping whose exact
``{"detail": ...}`` body the legacy endpoint returned via
``HTTPException``.
"""

import json

from api.dependencies.auth import current_user
from api.dependencies.files import (
    store_upload_to_read_once,
    validate_file_format,
    validate_metadata,
)
from api.schemas.admin.tools import ToolInfo
from core.utils.exceptions import ObjectStoreError, ObjectStoreUnavailableError, OpenRAGError
from core.utils.logging import get_logger
from di.providers import get_conversion_service, get_upload_store
from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile, status
from fastapi.responses import JSONResponse

logger = get_logger()

# No handler here reads the user, so declare the dependency on the router
# rather than leaving it to AuthMiddleware alone.
router = APIRouter(dependencies=[Depends(current_user)])


AVAILABLE_TOOLS: list[ToolInfo] = [
    ToolInfo(
        name="extractText",
        description="Extract raw text from a file (PDF, Office, audio, etc.)",
    ),
]


def validate_tool(tool: str = Form(...)):
    try:
        json_tool = json.loads(tool)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=400,
            detail="Invalid 'tool' field: must be valid JSON.",
        )

    name = json_tool.get("name")
    if not name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid 'tool' field: missing 'name'.",
        )

    if not any(t.name == name for t in AVAILABLE_TOOLS):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tool {name} not found",
        )

    return json_tool


@router.get(
    "/tools",
    response_model=list[ToolInfo],
    summary="List available tools",
    description="""List available tools
**Response Format:**
[
    {
        "name": "Tool name",
        "description": "Tool description"
    }
]
""",
)
async def list_tools():
    return AVAILABLE_TOOLS


@router.post(
    "/tools/execute",
    summary="Tools execution",
    description="""Execute given tool
**Response Format:**
{
    "message": "<Tool output>"
}

With the queue backend (`INDEXING_BACKEND=queue`), a PDF whose loader is Marker
or Docling, or an email with one attached, is refused: 409 with code
`PDF_LOADER_NEEDS_RAY`.
""",
)
async def execute_tool(
    file: UploadFile = Depends(validate_file_format),
    tool: str = Depends(validate_tool),
    metadata: dict = Depends(validate_metadata),
    service=Depends(get_conversion_service),
    upload_store=Depends(get_upload_store),
):
    stored = None
    try:
        if tool["name"] == "extractText":
            # Under tmp/: read once, then deleted below.
            stored = await store_upload_to_read_once(file, upload_store, mimetype=metadata.get("mimetype"))

            logger.debug(f"Execute tool extractText with file {file.filename}")
            async with upload_store.local_copy(stored.key) as file_path:
                sanitized_content = await service.serialize_file(
                    file_path=str(file_path),
                    filename=file.filename,
                    metadata=metadata,
                    object_key=stored.key,
                )
            logger.debug("extractText done")

            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"message": sanitized_content},
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Tool {tool['name']} not found",
            )

    except HTTPException:
        raise
    except ObjectStoreUnavailableError as exc:
        # An outage: the client may try again.
        logger.bind(error=str(exc)).warning("The store of uploaded files is unavailable.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="The file store is unavailable. Try again later."
        ) from exc
    except ObjectStoreError as exc:
        # As the upload routes answer it: the store's message names the key and
        # the reason, for the log only.
        logger.bind(error=str(exc)).warning("Could not store the file to extract.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Tool execution failed due to an internal error.",
        ) from exc
    except OpenRAGError:
        # Domain errors (e.g. 413 too-large, 400 bad filename from
        # store_upload_to_read_once) carry their own HTTP status; let the
        # OpenRAGError handler map them instead of masking the rejection as a 500.
        raise
    except TimeoutError:
        logger.warning("Tool execution timed out.", extra={"filename": file.filename})
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Tool execution timed out. The file may be too large or complex to process.",
        )
    except Exception as e:
        logger.exception("Failed during tool execution.", extra={"error": str(e)})
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Tool execution failed due to an internal error.",
        )
    finally:
        # Read once: deleted whatever happened, a cancelled request included.
        if stored is not None:
            await upload_store.discard(stored.key)
