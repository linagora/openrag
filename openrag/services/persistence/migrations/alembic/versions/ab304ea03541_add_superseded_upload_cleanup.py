"""Record staged uploads superseded by newer queued work.

Revision ID: ab304ea03541
Revises: d9e2e59a7a4e
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import index_exists, table_exists

revision: str = "ab304ea03541"
down_revision: str | Sequence[str] | None = "d9e2e59a7a4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "queue_superseded_uploads"
INDEX = "ix_queue_superseded_uploads_due"
KEY_INDEX = "ix_queue_superseded_uploads_object_key"
JOBS_KEY_INDEX = "ix_jobs_object_key"


def upgrade() -> None:
    if not table_exists(TABLE):
        op.create_table(
            TABLE,
            sa.Column("job_id", sa.Text(), primary_key=True),
            sa.Column("object_key", sa.Text(), nullable=False),
            sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        )
    if not index_exists(TABLE, INDEX):
        op.create_index(INDEX, TABLE, ["retry_at", "job_id"])
    # Every queue enqueue checks its key in the table, and the sweep looks up
    # queue jobs by key: without these both scan, and the table grows for as
    # long as nothing sweeps it (FILE_FENCES=ray).
    if not index_exists(TABLE, KEY_INDEX):
        op.create_index(KEY_INDEX, TABLE, ["object_key"])
    if not index_exists("jobs", JOBS_KEY_INDEX):
        op.create_index(JOBS_KEY_INDEX, "jobs", ["object_key"], postgresql_where=sa.text("lane IS NOT NULL"))

    # Record the supersessions already written by this branch's earlier
    # revisions: only a database that ran them has any, since nothing on
    # develop writes ``superseded_by``. Keyed on ``superseded_by``, not on the
    # ``'superseded'`` code, which moves from ``error_reason`` to
    # ``error_code`` with 3b-2 (IDX_03B_SPEC, T11). A job whose successor
    # staged the same key is left out: that object is still in use.
    op.execute(
        """
        INSERT INTO queue_superseded_uploads (job_id, object_key)
        SELECT old.id, old.object_key FROM jobs old
          LEFT JOIN jobs successor ON successor.id = old.superseded_by
         WHERE old.lane IS NOT NULL AND old.status = 'CANCELLED' AND old.superseded_by IS NOT NULL
           AND old.object_key IS NOT NULL AND old.object_key IS DISTINCT FROM successor.object_key
        ON CONFLICT (job_id) DO NOTHING
        """
    )


def downgrade() -> None:
    if index_exists("jobs", JOBS_KEY_INDEX):
        op.drop_index(JOBS_KEY_INDEX, table_name="jobs")
    if table_exists(TABLE):
        op.drop_table(TABLE)
