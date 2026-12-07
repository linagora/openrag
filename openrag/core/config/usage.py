"""Usage accounting configuration."""

from __future__ import annotations

from pydantic import Field

from .base import ConfigMixin


class UsageConfig(ConfigMixin):
    """What OpenRAG records of what it consumes per user, and how long it keeps it."""

    # Records tokens, analysed pages and seconds of audio per OpenRAG user,
    # partition and end user, and serves them on ``GET /usage/records``. Nothing
    # is refused on it: the admission of requests stays in the deployment.
    enabled: bool = True
    # A consumer that was down must be able to catch up: the Twake quota service
    # asks for at least 14 days, which is the least this accepts; 30 by default.
    retention_days: int = Field(default=30, ge=14)
