"""The retrieval plan a request resolves once: its pipelines and the description of their settings.

``RetrievalService.resolve_retrieval_plan`` builds it. A traced chat request
resolves it before retrieving, so the trace's configuration fingerprint
describes the pipelines the search then runs; the partition snapshot reads
its vector fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.retrieval.pipeline_factory import PipelineGroup


@dataclass(frozen=True, slots=True)
class ResolvedRetrievalPlan:
    """The pipelines a request retrieves with, and the description of the settings they were built from.

    *vector_fields* maps each concrete partition to the vector field it is
    searched on, read from the same partition settings as the pipelines.
    """

    groups: tuple[PipelineGroup, ...]
    public_configuration: dict[str, object]
    configuration_fingerprint: str
    vector_fields: dict[str, str | None]


__all__ = ["ResolvedRetrievalPlan"]
