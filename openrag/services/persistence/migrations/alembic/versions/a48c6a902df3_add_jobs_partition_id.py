"""Keep a queue job tied to the partition that accepted it.

Recreating a partition reuses its name. Old jobs keep their original ID
even after deletion. A queue job without a partition id (one written
before this migration; no release has shipped queue jobs, so only a stack
that ran ``develop`` before it can hold one) matches no partition: no
worker claims it, and the sweeper cancels it as an orphan (#1622). Its
original partition can't be inferred safely, so it isn't backfilled. One
whose catalog write had already committed is cancelled the same way: its
file stays indexed, and ``files.indexed_by_job`` still names the
cancelled job.

Revision ID: a48c6a902df3
Revises: 0de6450b70b9
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import column_exists

revision: str = "a48c6a902df3"
down_revision: str | Sequence[str] | None = "0de6450b70b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if not column_exists("jobs", "partition_id"):
        op.add_column("jobs", sa.Column("partition_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    if column_exists("jobs", "partition_id"):
        op.drop_column("jobs", "partition_id")
