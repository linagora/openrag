"""Who may read a ``/metrics`` exposition: one rule for every process that serves one.

The API (``api.routers.admin.monitoring``) and the queue worker
(``core.observability.metrics_server``) both serve the default registry, and
both check the scraper the same way, against ``server.metrics_token``
(``METRICS_TOKEN``). It fails closed:

* ``METRICS_TOKEN`` set: the scraper must send ``Authorization: Bearer
  <METRICS_TOKEN>``. User and admin tokens are refused: a scraper never holds
  one, and an admin never holds the scrape secret.
* ``METRICS_ALLOW_UNAUTHENTICATED=true`` and no token: open to anyone who
  reaches the port, a deliberate opt-in.
* neither: refused, with the two settings named.
"""

from __future__ import annotations

import secrets

from core.config.infrastructure import ServerConfig

DISABLED_DETAIL = (
    "Metrics endpoint disabled: set METRICS_TOKEN, or METRICS_ALLOW_UNAUTHENTICATED=true to serve it without a token"
)
INVALID_TOKEN_DETAIL = "Invalid metrics token"


def metrics_access_refusal(server: ServerConfig, authorization: str | None) -> str | None:
    """Why a scrape carrying ``authorization`` (the raw header) is refused, or ``None`` if it may read."""
    expected = server.metrics_token
    if expected is None:
        return None if server.metrics_allow_unauthenticated else DISABLED_DETAIL
    scheme, _, credential = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(credential.strip().encode(), expected.encode()):
        return INVALID_TOKEN_DETAIL
    return None


__all__ = ["DISABLED_DETAIL", "INVALID_TOKEN_DETAIL", "metrics_access_refusal"]
