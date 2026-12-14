import pytest
from core.models.catalog import IndexationJob, normalize_degraded_stages
from pydantic import ValidationError


def test_normalize_degraded_stages_ignores_non_string_candidates() -> None:
    stages = ["caption", ["contextualize"], {"topic_tag": True}, 7, "unknown", "topic_tag"]

    assert normalize_degraded_stages(stages) == ["caption", "topic_tag"]


@pytest.mark.parametrize(
    ("field", "value"),
    [("priority", -32769), ("priority", 32768), ("attempt", -1), ("max_attempts", 0), ("available_at", None)],
)
def test_job_rejects_invalid_queue_fields(field, value):
    with pytest.raises(ValidationError, match=field):
        IndexationJob(id="job", **{field: value})


@pytest.mark.parametrize("priority", [-32768, 32767])
def test_job_reads_future_lanes_and_accepts_priority_bounds(priority):
    job = IndexationJob(id="job", lane="future-lane", priority=priority)
    assert job.lane == "future-lane"
    assert job.priority == priority
    assert job.available_at.tzinfo is not None
