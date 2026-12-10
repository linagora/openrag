"""Merge queue claim index and superseded upload cleanup.

Revision ID: 591ae1b145c9
Revises: a9e3b2c4d5f6, ab304ea03541

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "591ae1b145c9"
down_revision: str | Sequence[str] | None = ("a9e3b2c4d5f6", "ab304ea03541")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""


def downgrade() -> None:
    """Downgrade schema."""
