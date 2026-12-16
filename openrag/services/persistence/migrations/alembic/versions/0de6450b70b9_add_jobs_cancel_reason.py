"""Record why a queue job was asked to stop.

A delete asks its running jobs to stop and removes the catalog row a job
committed. Whichever way the job then ends (its settle, a failure, a give-back,
the sweeper's reclaim), only this column tells that end it was deleted. A job
asked before it existed ends ``cancelled``, as it did.

Revision ID: 0de6450b70b9
Revises: e4e31f11a82d
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import column_exists

revision: str = "0de6450b70b9"
down_revision: str | Sequence[str] | None = "e4e31f11a82d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if not column_exists("jobs", "cancel_reason"):
        op.add_column("jobs", sa.Column("cancel_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    if column_exists("jobs", "cancel_reason"):
        op.drop_column("jobs", "cancel_reason")
