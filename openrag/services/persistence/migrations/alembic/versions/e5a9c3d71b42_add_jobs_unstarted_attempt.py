"""Record a queue attempt its worker has not started yet, so its expiry is not charged.

The claim sets ``unstarted_attempt`` to the attempt it grants and the worker's
start clears it. When a lease expires with the two still equal, nothing of the
job ran, and the sweeper requeues it uncharged, solo or shared as it was. A
worker older than the column never sets it, so its attempts are charged as
before. Nullable with no default: no ``ADD COLUMN`` rewrite.

Revision ID: e5a9c3d71b42
Revises: 335031c96fd2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import column_exists

revision: str = "e5a9c3d71b42"
down_revision: str | Sequence[str] | None = "335031c96fd2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if not column_exists("jobs", "unstarted_attempt"):
        op.add_column("jobs", sa.Column("unstarted_attempt", sa.Integer(), nullable=True))


def downgrade() -> None:
    if column_exists("jobs", "unstarted_attempt"):
        op.drop_column("jobs", "unstarted_attempt")
