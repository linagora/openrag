"""Record a queue attempt's Milvus writes in flight, so what would race one waits for it (#1668, #1705).

Revision ID: c4e8a1f7d352
Revises: 335031c96fd2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import index_exists, table_exists

revision: str = "c4e8a1f7d352"
down_revision: str | Sequence[str] | None = "335031c96fd2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "queue_vector_writes"
FILE_INDEX = "ix_queue_vector_writes_file"
JOB_INDEX = "ix_queue_vector_writes_job"


def upgrade() -> None:
    if not table_exists(TABLE):
        op.create_table(
            TABLE,
            sa.Column("id", sa.Text(), primary_key=True),
            sa.Column("job_id", sa.Text(), nullable=False),
            sa.Column("partition_name", sa.Text(), nullable=False),
            sa.Column("file_id", sa.Text(), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        )
    if not index_exists(TABLE, FILE_INDEX):
        op.create_index(FILE_INDEX, TABLE, ["partition_name", "file_id"])
    if not index_exists(TABLE, JOB_INDEX):
        op.create_index(JOB_INDEX, TABLE, ["job_id"])


def downgrade() -> None:
    if table_exists(TABLE):
        op.drop_table(TABLE)
