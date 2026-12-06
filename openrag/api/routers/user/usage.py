"""What a caller's calls consumed, read by the quota service of a deployment.

Transport only: the parameters are checked here, the caller is the user of its
key (never something the request says), and the paging is the service's.
"""

from __future__ import annotations

from datetime import UTC, datetime

from api.dependencies.auth import current_user
from api.schemas.user.usage import UsagePageResponse
from core.utils.exceptions import ValidationError
from di.providers import get_usage_service
from fastapi import APIRouter, Depends, Query

router = APIRouter()

# The instant the rows carry: UTC, whole seconds, a ``Z``.
_INSTANT_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"


@router.get(
    "/records",
    response_model=UsagePageResponse,
    summary="The closed one-minute rows of what your key's calls consumed",
)
async def list_usage_records(
    after: str | None = Query(
        None,
        min_length=1,
        max_length=512,
        description="The ``next_cursor`` of the previous answer. Opaque.",
    ),
    since: str | None = Query(
        None,
        pattern=_INSTANT_PATTERN,
        examples=["2026-12-07T08:10:00Z"],
        description="Only rows whose ``bucket_start`` is at or after this instant (UTC, whole seconds, a ``Z``). "
        "Ignored when ``after`` is given.",
    ),
    limit: int = Query(500, ge=1, le=5000, description="The most rows in the page."),
    user=Depends(current_user),
    service=Depends(get_usage_service),
):
    """Rows come oldest first, once their minute is closed, and never change afterwards.

    A key reads only the rows of its own calls, whatever its role. Keep the
    ``next_cursor`` of each answer and send it back as ``after``; ``has_more``
    says the page was cut by ``limit``.
    """
    page = await service.list_records(
        user_id=user["id"],
        after=after,
        since=_epoch_seconds(since),
        limit=limit,
    )
    return UsagePageResponse.from_page(page)


def _epoch_seconds(instant: str | None) -> int | None:
    if instant is None:
        return None
    try:
        return int(datetime.fromisoformat(instant).replace(tzinfo=UTC).timestamp())
    except ValueError:
        raise ValidationError("'since' is not an instant that exists", code="INVALID_SINCE") from None
