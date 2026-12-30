"""Merge the queue claim index with the files object_key backfill.

Revision ID: 68a6d4734e36
Revises: 591ae1b145c9, 28e0fe341729

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "68a6d4734e36"
down_revision: str | Sequence[str] | None = ("591ae1b145c9", "28e0fe341729")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""


def downgrade() -> None:
    """Downgrade schema."""
