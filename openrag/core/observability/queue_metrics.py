"""Counters of the indexing queue's events.

Each is counted by the process that made the change: the API for a
supersession, the queue worker for a claim or a lost lease, and either for an
expired lease (the sweeper runs in both). None of them is a Ray actor, so
these always go to ``prometheus_client``: the API's ``/metrics``, or the queue
worker's own. The queue's state (depth, ages, leases) is not here: the API
samples it from the ``jobs`` table at each scrape (``monitoring``).

Every series exists at 0 from the start of the process: these events are rare,
and ``increase()`` misses one whose series is first scraped at 1.
"""

from __future__ import annotations

from core.models.catalog import QUEUE_LANES
from core.observability.metric_specs import JOB_LEASE_LOST_TOTAL as JOB_LEASE_LOST_TOTAL_SPEC
from core.observability.metric_specs import JOBS_CLAIMED_TOTAL as JOBS_CLAIMED_TOTAL_SPEC
from core.observability.metric_specs import JOBS_POISON_TOTAL as JOBS_POISON_TOTAL_SPEC
from core.observability.metric_specs import JOBS_RECLAIMED_TOTAL as JOBS_RECLAIMED_TOTAL_SPEC
from core.observability.metric_specs import JOBS_SUPERSEDED_TOTAL as JOBS_SUPERSEDED_TOTAL_SPEC
from prometheus_client import Counter

JOBS_CLAIMED_TOTAL = Counter(
    JOBS_CLAIMED_TOTAL_SPEC.name, JOBS_CLAIMED_TOTAL_SPEC.description, list(JOBS_CLAIMED_TOTAL_SPEC.labels)
)
JOBS_RECLAIMED_TOTAL = Counter(
    JOBS_RECLAIMED_TOTAL_SPEC.name, JOBS_RECLAIMED_TOTAL_SPEC.description, list(JOBS_RECLAIMED_TOTAL_SPEC.labels)
)
JOBS_POISON_TOTAL = Counter(
    JOBS_POISON_TOTAL_SPEC.name, JOBS_POISON_TOTAL_SPEC.description, list(JOBS_POISON_TOTAL_SPEC.labels)
)
JOBS_SUPERSEDED_TOTAL = Counter(
    JOBS_SUPERSEDED_TOTAL_SPEC.name, JOBS_SUPERSEDED_TOTAL_SPEC.description, list(JOBS_SUPERSEDED_TOTAL_SPEC.labels)
)
JOB_LEASE_LOST_TOTAL = Counter(
    JOB_LEASE_LOST_TOTAL_SPEC.name, JOB_LEASE_LOST_TOTAL_SPEC.description, list(JOB_LEASE_LOST_TOTAL_SPEC.labels)
)

for _counter in (JOBS_CLAIMED_TOTAL, JOBS_RECLAIMED_TOTAL, JOBS_POISON_TOTAL, JOB_LEASE_LOST_TOTAL):
    for _lane in QUEUE_LANES:
        _counter.labels(lane=_lane)


def record_queue_job_claimed(lane: str) -> None:
    """Count one job a worker took from the queue, whichever attempt it is."""
    JOBS_CLAIMED_TOTAL.labels(lane=lane).inc()


def record_queue_job_reclaimed(lane: str) -> None:
    """Count one job the sweeper put back in the queue: its lease had expired."""
    JOBS_RECLAIMED_TOTAL.labels(lane=lane).inc()


def record_queue_job_poisoned(lane: str) -> None:
    """Count one job failed for good, its attempts used up, by its worker or the sweeper."""
    JOBS_POISON_TOTAL.labels(lane=lane).inc()


def record_queue_jobs_superseded(count: int) -> None:
    """Count the queued jobs a newer replace of the same file cancelled."""
    JOBS_SUPERSEDED_TOTAL.inc(count)


def record_queue_lease_lost(lane: str) -> None:
    """Count one run its worker stopped because the job's lease was lost, or because nothing renewed it any more.

    The second is a precaution: when its heartbeat dies, a worker stops every
    run at once, while their last leases may still stand.
    """
    JOB_LEASE_LOST_TOTAL.labels(lane=lane).inc()
