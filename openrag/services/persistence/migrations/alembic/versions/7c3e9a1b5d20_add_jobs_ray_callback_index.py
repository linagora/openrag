"""Index the Ray rows that keep a callback, for the claim of a restart's failure callbacks (#1535).

The dispatch keeps a Ray task's callback in ``jobs.payload`` until the task
settles; a task failed with no worker to tell the client owes it, and
``claim_ray_failure_callbacks`` sends those, oldest first, and drops the ones
too old to send. It runs on every reconcile of the completion tracker and,
with `INDEXING_BACKEND=queue`, every round of the queue sweeper: without this
index each run would scan every Ray row, while only the few still keeping a
URL matter. No column changes: the payload column exists already.

Revision ID: 7c3e9a1b5d20
Revises: 335031c96fd2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from services.persistence.migrations.alembic.schema_helpers import index_exists

revision: str = "7c3e9a1b5d20"
down_revision: str | Sequence[str] | None = "335031c96fd2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "jobs"
_INDEX = "ix_jobs_ray_callback"
# Must stay the predicate of the claim's WHERE, and the one in schema.py.
_WHERE = "lane IS NULL AND payload ? 'callback_url'"


def _index_validity() -> bool | None:
    """``None`` when the index is missing, ``False`` when a cancelled concurrent build left it invalid."""
    return (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT i.indisvalid
                  FROM pg_catalog.pg_index i
                  JOIN pg_catalog.pg_class idx ON idx.oid = i.indexrelid
                 WHERE i.indrelid = to_regclass(:table_name) AND idx.relname = :index_name
                """
            ),
            {"table_name": _TABLE, "index_name": _INDEX},
        )
        .scalar_one_or_none()
    )


def upgrade() -> None:
    # create_all may have built it already (it runs first on a fresh database).
    validity = _index_validity()
    if validity is True:
        return
    # Built without holding up the writes every indexing task makes to jobs.
    with op.get_context().autocommit_block():
        if validity is False:
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True)
        op.create_index(
            _INDEX,
            _TABLE,
            ["completed_at", "id"],
            postgresql_where=sa.text(_WHERE),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    if index_exists(_TABLE, _INDEX):
        with op.get_context().autocommit_block():
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True)
