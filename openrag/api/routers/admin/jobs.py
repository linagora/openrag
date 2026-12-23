"""Queue routes — thin HTTP layer over :class:`JobService`.

Phase 8D.2: queue aggregation and the ``?task_status=`` filtering moved
to ``services.orchestrators.job_service.JobService``. This module keeps
HTTP transport only: the shared admin/current-user ``Depends`` wrappers
and the ``request.url_for`` link building.
"""

from typing import Annotated

from api.dependencies.auth import current_user, require_admin
from core.config.indexing_backend import uses_ray
from core.utils.exceptions import OpenRAGError
from di.providers import get_config, get_job_service
from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import JSONResponse

router = APIRouter()


@router.post(
    "/fail-unserved",
    description="""Fail the queue jobs a Ray backend will never run.

For a deployment that went back from `INDEXING_BACKEND=queue` to `ray`: jobs still
waiting in a lane have no worker, so they would stay `QUEUED` forever. Each ends
`FAILED` with the retryable code `dependency_unavailable`, gives back its file
fence, quota slot and content claim, and its failure callback is sent, once, as for any
failed job. The callbacks go out in the background, some after this answer, and a request
cut short doesn't lose them; one not sent yet when the API stops is lost, and its client
has to poll.

**Permissions:**
- Requires admin role

A job that already committed its file is left queued, and so is one whose locks
stay busy. A committed job never ends `FAILED`: its file is indexed. Until it ends,
it keeps its file locked: a replace, a metadata update or a copy into that file is
refused with 409, if the API runs with `FILE_FENCES=postgres`: keep it on every replica
until `remaining` is 0. With `ray` these requests are accepted. To finish it, run a queue worker for its lane
(`python -m di.indexing_worker --lane <lane>`, with `FILE_FENCES=postgres`,
`INDEXING_SECRETS_KEY` and `AUDIOLOADER=OpenAIAudioLoader`: it refuses to start with the
default `LocalWhisperLoader`, even on the Ray backend) until `remaining` reaches 0. Stop
it with SIGTERM, wait for it to exit, then call this route again: a job the worker had not finished is given back
and counted again (after its 90 s lease, if the worker was killed). The worker ends the
job `COMPLETED`. For a new file it first tries to add it to the workspaces the upload
named; check them, since the job completes even if that fails. It does not write the
topic tags or remove what a replaced version left (its chunks and original). Deleting
the file also ends the job, as `CANCELLED`, and removes the file.

The uploads of the failed jobs are deleted by an API that runs with
`FILE_FENCES=postgres`; with `ray` they stay in storage until one does.

**Response:** `{"failed": <count>, "remaining": <count>, "complete": <bool>}`, `remaining`
being the jobs still waiting in a lane. `complete` is `false` when the queue's sweeper kept
its lock for the whole wait, so some jobs were not looked at: call the route again.
Refused with 409 while the backend is `queue`, and when the API has no valid
`INDEXING_SECRETS_KEY`. Set the one the queue ran with before calling: another valid key
is not detected, and the callbacks then go out without their `Authorization` header, for
good, since a failed job is not selected again.
""",
)
async def fail_unserved_queue_jobs(
    admin=Depends(require_admin),
    service=Depends(get_job_service),
    config=Depends(get_config),
):
    if not uses_ray(config):
        raise OpenRAGError(
            "The indexing backend is the queue: its jobs are served by the queue workers.",
            code="INDEXING_BACKEND_IS_QUEUE",
            status_code=409,
        )
    outcome = await service.fail_unserved_queue_jobs()
    return {"failed": outcome.failed, "remaining": outcome.remaining, "complete": outcome.complete}


@router.get(
    "/info",
    description="""Get queue and worker pool information.

**Permissions:**
- Requires admin role

**Response:**
Returns system status including:

**Workers:**
All three values are `null` when the queue has no Ray worker pool. Task counts remain available.

- `total_slots`: Total available worker capacity
- `pool_size`: Number of worker actors
- `max_per_actor`: Max concurrent tasks per worker

**Tasks:**
- `active`: Total active tasks
- `active_statuses`: Breakdown by status (QUEUED, SERIALIZING)
- `total_completed`: Count of completed tasks
- `total_cancelled`: Count of cancelled tasks
- `total_failed`: Count of failed tasks

**Use Case:**
Monitor system load and worker utilization.
""",
)
async def get_queue_info(
    admin=Depends(require_admin),
    service=Depends(get_job_service),
):
    return await service.get_queue_info()


@router.get(
    "/tasks",
    name="list_tasks",
    description="""List indexing tasks with optional filtering.

**Query Parameters:**
- `task_status`: Filter by status (optional)
  - `active`: Show QUEUED or SERIALIZING tasks
  - `completed`: Show completed tasks
  - `failed`: Show failed tasks
  - `cancelled`: Show cancelled tasks
  - Any exact status name (case-insensitive)
  - Omit to show all tasks
- `limit` and `offset`: Optional server-side pagination. When either is supplied, limit defaults to 50 and is capped at 100.

**Permissions:**
- Regular users: See only their own tasks
- Admins: See all tasks

**Response:**
Returns list of tasks with:
- `task_id`: Unique task identifier
- `state`: Current task state
- `outcome`: Completion result, including `completed_degraded`
- `details`: Task metadata (file_id, partition, etc.)
  - For a queued job waiting to retry a dependency, `error_code` is `dependency_unavailable`
    and `first_failed_at` is the ISO 8601 timestamp of the first failure.
    Both fields are `null` for other queue jobs and absent for Ray tasks.
- `created_at`: Date and time when the task was created
- `duration_ms`: Total task duration in milliseconds
- `stage_progress`: Compact current stage and history quality, when available
- `error_summary`: Concise failure reason for admins (if failed)
- `url`: Link to detailed task status
- `error_url`: Link to error details (if failed)

**Task States:**
- `QUEUED`: Waiting to start
- `SERIALIZING`: Parsing, chunking, embedding, and storing the document
- `COMPLETED`: Successfully finished
- `CANCELLED`: Cancelled by user/admin
- `FAILED`: Error occurred
""",
)
async def list_tasks(
    request: Request,
    task_status: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    offset: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
    user=Depends(current_user),
    service=Depends(get_job_service),
):
    """
    - ?task_status=active  → QUEUED | SERIALIZING
    - ?task_status=<exact> → exact match (case-insensitive)
    - (none)               → all tasks
    """
    result = await service.list_tasks(
        is_admin=bool(user.get("is_admin")),
        user_id=user.get("id"),
        task_status=task_status,
        limit=limit,
        offset=offset,
    )
    pagination = None
    if isinstance(result, dict):
        rows = result["tasks"]
        pagination = result["pagination"]
    else:
        rows = result

    tasks = []
    for row in rows:
        task_id = row["task_id"]
        item = {
            "task_id": task_id,
            "state": row["state"],
            "outcome": row["outcome"],
            "details": row["details"],
            "created_at": row["created_at"],
            "duration_ms": row["duration_ms"],
            **({"stage_progress": row["stage_progress"]} if row.get("stage_progress") is not None else {}),
            **({"error_summary": row["error_summary"]} if user.get("is_admin") and row.get("error_summary") else {}),
            **(
                {"error_url": str(request.url_for("get_task_error", task_id=task_id))}
                if row["state"] == "FAILED"
                else {}
            ),
            "url": str(request.url_for("get_task_status", task_id=task_id)),
        }
        tasks.append(item)

    payload = {"tasks": tasks}
    if pagination is not None:
        payload["pagination"] = pagination
    return JSONResponse(status_code=status.HTTP_200_OK, content=payload)
