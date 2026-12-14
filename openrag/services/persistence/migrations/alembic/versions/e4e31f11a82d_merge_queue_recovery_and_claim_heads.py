"""Merge the queue recovery columns with the claim and object-key heads.

Revision ID: e4e31f11a82d
Revises: 293276cf64bc, 68a6d4734e36

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "e4e31f11a82d"
down_revision: str | Sequence[str] | None = ("293276cf64bc", "68a6d4734e36")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""


def downgrade() -> None:
    """Downgrade schema."""
