"""record each file's object key

A file's catalog row names its upload by ``object_key``, the key of the upload
store. Rows written before it name the upload only by ``source``, its path:
this sets ``object_key`` from that path, so every file the store keeps is named
one way. A ``source`` outside ``DATA_DIR`` (an earlier ``DATA_DIR``, an
``index_url`` download in ``/tmp`` from before #1474) names no object, and its
row gets none.

Every row is recomputed, an ``object_key`` already there included, which is
replaced or removed: before this revision the key wasn't protected, so an
upload's or a metadata update's caller could set one, naming another file's
object. No value written before can be trusted. A replica of the previous
release still lets a caller set it, so none may run once this has.

Each batch commits on its own, so a row stays locked only while its batch is
written. A backfill stopped midway is redone whole by the next upgrade, which
gives the same keys.

``DATA_DIR`` is read from the configuration and resolved as the API resolves
it: a relative one against the working directory of the process migrating,
which is the API's when the API runs the migrations at startup. So is a
relative ``source``, which releases up to 1.1.7 recorded (``../data/<name>``).

The ``ix_files_object_key`` index makes the "does another row still name this
original?" lookup an index scan, and ``ix_files_keyless_relative_source`` the
same lookup for a row without a key that records a relative ``source``. They
are built ``CONCURRENTLY``, so writes to ``files`` go on while they build; a
build that failed leaves an invalid index behind, which the next upgrade drops
and builds again.

The downgrade removes ``object_key`` from every row, so that a release that
doesn't protect the key can't be given one through a metadata update and act
on it once upgraded again: the upgrade then fills it in from ``source`` anew.

Revision ID: 28e0fe341729
Revises: d9e2e59a7a4e
Create Date: 2026-12-07
"""

from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from schema_helpers import table_exists

revision: str = "28e0fe341729"
down_revision: str | Sequence[str] | None = "d9e2e59a7a4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "files"
_INDEX = "ix_files_object_key"
# Keyless rows naming their file by a relative ``source``, as releases up to
# 1.1.7 recorded it: the reference check normalizes their sources. Normally
# empty once the backfill has run.
_RELATIVE_INDEX = "ix_files_keyless_relative_source"
_INDEXES = {
    _INDEX: "((file_metadata ->> 'object_key'))",
    _RELATIVE_INDEX: "((file_metadata ->> 'source')) "
    "WHERE file_metadata ->> 'object_key' IS NULL AND left(file_metadata ->> 'source', 1) <> '/'",
}
_BATCH = 1000


def _index_validity(name: str) -> bool | None:
    """``True`` for a usable index, ``False`` for one a failed build left, ``None`` for none."""
    result = op.get_bind().execute(
        sa.text(
            """
            SELECT i.indisvalid
            FROM pg_catalog.pg_class index_class
            JOIN pg_catalog.pg_index i ON i.indexrelid = index_class.oid
            JOIN pg_catalog.pg_class table_class ON table_class.oid = i.indrelid
            JOIN pg_catalog.pg_namespace namespace ON namespace.oid = index_class.relnamespace
            WHERE namespace.nspname = current_schema()
              AND table_class.relname = :table_name
              AND index_class.relname = :index_name
            """,
        ),
        {"table_name": _TABLE, "index_name": name},
    )
    validity = result.scalar()
    return bool(validity) if validity is not None else None


def _drop_index_concurrently(name: str) -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY {name}"))


def _data_dir() -> Path:
    from core.config import load_config

    return Path(load_config().paths.data_dir).resolve()


def _backfill_object_keys() -> None:
    from core.utils.object_keys import absolute_source, key_for_path

    data_dir = _data_dir()
    bind = op.get_bind()
    after = 0
    # Outside alembic's transaction: each statement commits on its own.
    with op.get_context().autocommit_block():
        while True:
            rows = bind.execute(
                sa.text(
                    f"""
                    SELECT id,
                           file_metadata ->> 'source' AS source,
                           file_metadata ->> 'object_key' AS object_key,
                           file_metadata -> 'object_key' IS NOT NULL AS has_key
                    FROM {_TABLE}
                    WHERE id > :after
                      AND (file_metadata ->> 'source' IS NOT NULL OR file_metadata -> 'object_key' IS NOT NULL)
                    ORDER BY id LIMIT :batch
                    """,
                ),
                {"after": after, "batch": _BATCH},
            ).all()
            if not rows:
                return
            after = rows[-1].id
            changed = []
            for row in rows:
                key = key_for_path(absolute_source(row.source), data_dir) if row.source else None
                # A JSON null or a non-string value is replaced too.
                if key != row.object_key or (key is None and row.has_key):
                    changed.append((row.id, key))
            if changed:
                bind.execute(
                    sa.text(
                        f"""
                        UPDATE {_TABLE} AS f
                        SET file_metadata = CASE
                            WHEN k.key IS NULL THEN (f.file_metadata::jsonb - 'object_key')::json
                            ELSE (f.file_metadata::jsonb || jsonb_build_object('object_key', k.key))::json
                        END
                        FROM unnest(CAST(:ids AS integer[]), CAST(:keys AS text[])) AS k(id, key)
                        WHERE f.id = k.id
                        """,
                    ),
                    {"ids": [file_id for file_id, _ in changed], "keys": [key for _, key in changed]},
                )


def upgrade() -> None:
    if not table_exists(_TABLE):
        return
    _backfill_object_keys()
    for name, definition in _INDEXES.items():
        # ``metadata.create_all()`` runs at startup and may have built it already.
        validity = _index_validity(name)
        if validity is True:
            continue
        if validity is False:
            _drop_index_concurrently(name)
        # Outside alembic's transaction, which ``CONCURRENTLY`` refuses.
        with op.get_context().autocommit_block():
            op.execute(sa.text(f"CREATE INDEX CONCURRENTLY {name} ON {_TABLE} {definition}"))


def downgrade() -> None:
    if not table_exists(_TABLE):
        return
    for name in _INDEXES:
        if _index_validity(name) is not None:
            _drop_index_concurrently(name)
    _remove_object_keys()


def _remove_object_keys() -> None:
    """Remove ``object_key`` from every row, in batches committed one by one, as the upgrade sets it."""
    bind = op.get_bind()
    after = 0
    with op.get_context().autocommit_block():
        while True:
            batch = bind.execute(
                sa.text(
                    f"""
                    WITH batch AS (
                        SELECT id FROM {_TABLE}
                        WHERE id > :after AND file_metadata -> 'object_key' IS NOT NULL
                        ORDER BY id LIMIT :batch
                    )
                    UPDATE {_TABLE} AS f
                    SET file_metadata = (f.file_metadata::jsonb - 'object_key')::json
                    FROM batch WHERE f.id = batch.id
                    RETURNING f.id
                    """,
                ),
                {"after": after, "batch": _BATCH},
            )
            ids = batch.scalars().all()
            if not ids:
                return
            after = max(ids)
