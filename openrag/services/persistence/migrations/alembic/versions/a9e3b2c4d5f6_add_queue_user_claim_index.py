"""Index queued jobs for per-user claims.

Revision ID: a9e3b2c4d5f6
Revises: d9f1c27b5e40
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from services.persistence.migrations.alembic.schema_helpers import index_exists

revision: str = "a9e3b2c4d5f6"
down_revision: str | Sequence[str] | None = "d9f1c27b5e40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "jobs"
_INDEX = "ix_jobs_queue_user_claim"


def _index_validity() -> bool | None:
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
    validity = _index_validity()
    if validity is True:
        return

    # This index serves the user-by-user walk; don't hold up writes while it
    # builds, and recover cleanly if a previous concurrent build was cancelled.
    with op.get_context().autocommit_block():
        if validity is False:
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True)
        op.create_index(
            _INDEX,
            _TABLE,
            ["lane", "user_id", sa.text("priority DESC"), "created_at", "id"],
            postgresql_where=sa.text("status = 'QUEUED'"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    if index_exists(_TABLE, _INDEX):
        with op.get_context().autocommit_block():
            op.drop_index(_INDEX, table_name=_TABLE, postgresql_concurrently=True)
