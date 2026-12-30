"""store blank user emails as NULL

A blank ``users.email`` was stored as ``''``, and ``ix_users_email`` allows only one
of those. The model and the repository now write ``NULL``.

Revision ID: e6b2f0d47c19
Revises: 7a1c3e5b9d20
Create Date: 2026-12-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import column_exists, table_exists

revision: str = "e6b2f0d47c19"
down_revision: str | Sequence[str] | None = "7a1c3e5b9d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# What ``str.strip()`` removes; ``btrim(email)`` alone only removes spaces.
_WHITESPACE = "".join(chr(code) for code in range(0x3001) if chr(code).isspace())


def upgrade() -> None:
    if table_exists("users") and column_exists("users", "email"):
        op.execute(
            sa.text("UPDATE users SET email = NULL WHERE btrim(email, :whitespace) = ''").bindparams(
                whitespace=_WHITESPACE
            )
        )


def downgrade() -> None:
    # Nothing to restore: a NULL email reads the same to the previous release.
    pass
