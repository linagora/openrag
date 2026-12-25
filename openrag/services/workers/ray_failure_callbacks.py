"""The callbacks of Ray tasks failed for want of a worker (#1535).

A Ray task's worker sends its callback from the task's arguments. A restart
takes both: the completion tracker then fails the task's row
(``fail_orphaned_jobs``), and so does the queue sweeper for a task a switch to
the queue left unfinished (``fail_abandoned_ray_jobs``). A task the task-state
actor failed itself (a stale submission, a worker lost before starting it; not
one a delete failed: it sends nothing) has no worker to send it either, and its
settle marks it owed the same way. The
dispatch kept the callback on that row (``record_ray_callback``); this sends
what those failures owe, once each. The claim drops one settled over an hour
ago, or whose file was uploaded again since, without a send.

At most once, as a queue job's callback: the claim drops the URL and the token
before the send, so a send that fails, or a process that dies before sending,
is not tried again. One attempt, never retried, as every indexing callback.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from core.ports.job_repo import JobRepository, QueueCallback
from core.utils.logging import get_logger

logger = get_logger()

CallbackSender = Callable[..., Awaitable[None]]

#: Callbacks claimed, then sent concurrently, at a time: each send waits up to
#: 5 s, so a batch takes about that long whatever its size.
BATCH_SIZE = 32

#: Batches per call, a bound on how long one call runs (about 5 s each): the
#: rest waits for the next reconcile or sweep.
MAX_BATCHES = 10


async def send_ray_failure_callbacks(
    repository: JobRepository,
    sender: CallbackSender,
    *,
    batch_size: int = BATCH_SIZE,
    max_batches: int = MAX_BATCHES,
    stopping: Callable[[], bool] | None = None,
) -> int:
    """Claim and send the callbacks failed Ray tasks owe; returns how many rows were claimed.

    ``sender`` is :func:`~services.workers.indexing_callback.send_indexing_callback`
    (one attempt, a 5 s deadline, never raises). Never raises either, but for a
    cancellation: a claim that fails is logged and tried again by the next call.
    Once ``stopping`` answers ``True`` no further batch is claimed: a shutdown
    waits for the batch in flight, whose claim already took it from the rows,
    and leaves the rest due for the next process.
    """
    claimed = 0
    for _ in range(max_batches):
        if stopping is not None and stopping():
            break
        try:
            claim = await repository.claim_ray_failure_callbacks(limit=batch_size)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - claimed by the next call
            logger.warning(
                "Failure callbacks of interrupted Ray tasks not claimed; will retry", error_type=type(exc).__name__
            )
            break
        claimed += claim.claimed
        await asyncio.gather(*(_send(target, sender) for target in claim.callbacks))
        # By the rows claimed, not the callbacks sent: a full batch of rows
        # dropped without a send (stale, superseded) may have more behind it.
        if claim.claimed < batch_size:
            break
    return claimed


async def _send(target: QueueCallback, sender: CallbackSender) -> None:
    try:
        await sender(
            target.callback_url,
            target.partition,
            target.file_id,
            target.status,
            metadata=target.metadata,
            callback_token=target.callback_token,
            failure=target.failure,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - its claim already gave up on it
        # Neither the URL nor the token: either may carry a credential.
        logger.warning(
            "Failure callback of an interrupted Ray task was not sent",
            job_id=target.job_id,
            error_type=type(exc).__name__,
        )
