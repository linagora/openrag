"""Revision dea3780305d6 — the usage ledger table."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
import sqlalchemy as sa
from services.persistence.schema import usage_ledger


@pytest.fixture
def migration(monkeypatch):
    alembic_dir = (
        Path(__file__).resolve().parents[4] / "openrag" / "services" / "persistence" / "migrations" / "alembic"
    )
    monkeypatch.syspath_prepend(str(alembic_dir))
    return importlib.import_module("services.persistence.migrations.alembic.versions.dea3780305d6_add_usage_ledger")


class _FakeOp:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def create_table(self, name, *elements):
        self.calls.append(("create_table", name, elements))

    def create_index(self, name, table, columns):
        self.calls.append(("create_index", name, table, tuple(columns)))

    def drop_table(self, name):
        self.calls.append(("drop_table", name))


def test_it_follows_the_job_queue_columns(migration):
    assert migration.down_revision == "d9f1c27b5e40"


def test_upgrade_creates_the_table_and_its_indexes(monkeypatch, migration):
    op = _FakeOp()
    monkeypatch.setattr(migration, "op", op)
    monkeypatch.setattr(migration, "table_exists", lambda _t: False)

    migration.upgrade()

    assert [call[:2] for call in op.calls] == [
        ("create_table", "usage_ledger"),
        ("create_index", "ix_usage_ledger_user_bucket_row"),
        ("create_index", "ix_usage_ledger_bucket_start"),
    ]


def test_upgrade_builds_the_table_the_metadata_describes(monkeypatch, migration):
    op = _FakeOp()
    monkeypatch.setattr(migration, "op", op)
    monkeypatch.setattr(migration, "table_exists", lambda _t: False)

    migration.upgrade()

    elements = op.calls[0][2]
    columns = {element.name: element for element in elements if isinstance(element, sa.Column)}
    assert set(columns) == set(usage_ledger.columns.keys())
    assert {name for name, column in columns.items() if not column.nullable} == set(usage_ledger.columns.keys())
    assert [name for name, column in columns.items() if column.primary_key] == [
        column.name for column in usage_ledger.primary_key.columns
    ]
    assert {name: str(column.type) for name, column in columns.items()} == {
        column.name: str(column.type) for column in usage_ledger.columns
    }
    assert {name: column.server_default.arg for name, column in columns.items() if column.server_default} == {
        column.name: column.server_default.arg for column in usage_ledger.columns if column.server_default
    }
    checks = {element.name for element in elements if isinstance(element, sa.CheckConstraint)}
    assert checks == {
        constraint.name for constraint in usage_ledger.constraints if isinstance(constraint, sa.CheckConstraint)
    }
    indexes = {(call[1], call[3]) for call in op.calls if call[0] == "create_index"}
    assert indexes == {(index.name, tuple(column.name for column in index.columns)) for index in usage_ledger.indexes}


def test_upgrade_is_a_no_op_on_a_database_create_all_already_built(monkeypatch, migration):
    """create_all() runs before alembic at startup (see CLAUDE.md)."""
    op = _FakeOp()
    monkeypatch.setattr(migration, "op", op)
    monkeypatch.setattr(migration, "table_exists", lambda _t: True)

    migration.upgrade()

    assert op.calls == []


def test_downgrade_drops_the_table_only_when_it_is_there(monkeypatch, migration):
    op = _FakeOp()
    monkeypatch.setattr(migration, "op", op)

    monkeypatch.setattr(migration, "table_exists", lambda _t: False)
    migration.downgrade()
    assert op.calls == []

    monkeypatch.setattr(migration, "table_exists", lambda _t: True)
    migration.downgrade()
    assert op.calls == [("drop_table", "usage_ledger")]
