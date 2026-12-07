"""drop the removed multiQuery and hyde retrievers from retrieval presets

``type``, ``llm``, ``hyde_prompt_name`` and ``multi_query_prompt_name`` configured
the two retrievers that were removed; retrieval ignores them. Removing them from
the stored presets keeps the admin UI and ``GET /presets`` from showing settings
that do nothing.

The retrieval presets named ``multiquery`` and ``hyde`` then no longer expand the
query, and their names mislead, so they are deleted, edited or not, unless a
partition uses one. One
that a partition uses stays, as ``DELETE /presets`` would refuse it: the partition
would name a preset that no longer exists.

Revision ID: d9e2e59a7a4e
Revises: d9f1c27b5e40
Create Date: 2026-11-18

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import column_exists, table_exists

# revision identifiers, used by Alembic.
revision: str = "d9e2e59a7a4e"
down_revision: str | Sequence[str] | None = "d9f1c27b5e40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REMOVED_FIELDS = ("type", "llm", "hyde_prompt_name", "multi_query_prompt_name")
REMOVED_PRESETS = ("multiquery", "hyde")


def upgrade() -> None:
    if not table_exists("pipeline_presets") or not column_exists("pipeline_presets", "config"):
        return
    delete_presets = table_exists("partitions") and column_exists("partitions", "retrieval_preset")
    if delete_presets:
        # The lock is the one PgPresetRepository.delete takes: until this transaction
        # ends, a partition can't be moved onto a preset deleted here. It is taken
        # before pipeline_presets, as a rename takes partitions first: in the other
        # order, a rename during the upgrade could deadlock with it.
        op.execute(sa.text("LOCK TABLE partitions IN SHARE MODE"))
    # No preset is written until this transaction ends. A preset edit locks its row,
    # then the configuration revision (the statement trigger on pipeline_presets);
    # the UPDATE below takes the revision, then the DELETE the rows: an edit of a
    # deleted preset in between would deadlock with the upgrade. Reads go on.
    op.execute(sa.text("LOCK TABLE pipeline_presets IN SHARE ROW EXCLUSIVE MODE"))
    removed = "'{" + ",".join(REMOVED_FIELDS) + "}'::text[]"
    # Only the rows that hold one of the fields are written, so running it again changes nothing.
    op.execute(
        sa.text(
            f"""
            UPDATE pipeline_presets
            SET config = config - {removed}
            WHERE preset_type = 'retrieval'
              AND config <> config - {removed}
            """
        )
    )
    if delete_presets:
        _delete_unused_removed_presets()


def _delete_unused_removed_presets() -> None:
    names = ", ".join(f"'{name}'" for name in REMOVED_PRESETS)
    op.execute(
        sa.text(
            f"""
            DELETE FROM pipeline_presets AS preset
            WHERE preset.preset_type = 'retrieval'
              AND preset.name IN ({names})
              AND NOT EXISTS (
                  SELECT 1 FROM partitions WHERE partitions.retrieval_preset = preset.name
              )
            """
        )
    )


def downgrade() -> None:
    """No-op: the removed fields were unused and the deleted presets no longer expanded the query."""
