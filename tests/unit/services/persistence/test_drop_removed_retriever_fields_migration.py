"""Tests for the migration that drops the removed retrievers' fields and their unused presets."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest


@pytest.fixture
def migration(monkeypatch):
    alembic_dir = (
        Path(__file__).resolve().parents[4] / "openrag" / "services" / "persistence" / "migrations" / "alembic"
    )
    monkeypatch.syspath_prepend(str(alembic_dir))
    return importlib.import_module(
        "services.persistence.migrations.alembic.versions.d9e2e59a7a4e_drop_removed_retriever_fields",
    )


class _FakeOp:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement) -> None:
        self.statements.append(" ".join(str(statement).split()))


def test_revision_chain(migration) -> None:
    assert migration.down_revision == "d9f1c27b5e40"


def test_upgrade_drops_the_four_fields_from_retrieval_presets_only(monkeypatch, migration) -> None:
    fake_op = _FakeOp()
    monkeypatch.setattr(migration, "op", fake_op)
    monkeypatch.setattr(migration, "table_exists", lambda _t: True)
    monkeypatch.setattr(migration, "column_exists", lambda _t, _c: True)

    migration.upgrade()

    sql = fake_op.statements[2]
    removed = "'{type,llm,hyde_prompt_name,multi_query_prompt_name}'::text[]"
    assert f"SET config = config - {removed}" in sql
    assert "preset_type = 'retrieval'" in sql
    assert f"config <> config - {removed}" in sql


def test_upgrade_deletes_the_removed_presets_no_partition_uses(monkeypatch, migration) -> None:
    fake_op = _FakeOp()
    monkeypatch.setattr(migration, "op", fake_op)
    monkeypatch.setattr(migration, "table_exists", lambda _t: True)
    monkeypatch.setattr(migration, "column_exists", lambda _t, _c: True)

    migration.upgrade()

    lock_partitions, lock_presets, update, delete = fake_op.statements
    # partitions is locked before pipeline_presets, the order a rename takes them in.
    assert lock_partitions == "LOCK TABLE partitions IN SHARE MODE"
    # No preset write runs beside the upgrade: an edit of a deleted preset would deadlock with it.
    assert lock_presets == "LOCK TABLE pipeline_presets IN SHARE ROW EXCLUSIVE MODE"
    assert update.startswith("UPDATE pipeline_presets")
    assert delete.startswith("DELETE FROM pipeline_presets AS preset")
    assert "preset.preset_type = 'retrieval'" in delete
    assert "preset.name IN ('multiquery', 'hyde')" in delete
    assert "NOT EXISTS ( SELECT 1 FROM partitions WHERE partitions.retrieval_preset = preset.name )" in delete


def test_upgrade_keeps_the_presets_without_a_partitions_table(monkeypatch, migration) -> None:
    fake_op = _FakeOp()
    monkeypatch.setattr(migration, "op", fake_op)
    monkeypatch.setattr(migration, "table_exists", lambda table: table == "pipeline_presets")
    monkeypatch.setattr(migration, "column_exists", lambda table, _c: table == "pipeline_presets")

    migration.upgrade()

    lock, sql = fake_op.statements
    assert lock == "LOCK TABLE pipeline_presets IN SHARE ROW EXCLUSIVE MODE"
    assert sql.startswith("UPDATE pipeline_presets")


def test_upgrade_skips_when_table_or_column_is_missing(monkeypatch, migration) -> None:
    fake_op = _FakeOp()
    monkeypatch.setattr(migration, "op", fake_op)
    monkeypatch.setattr(migration, "table_exists", lambda _t: False)
    monkeypatch.setattr(migration, "column_exists", lambda _t, _c: False)

    migration.upgrade()

    assert fake_op.statements == []


def test_downgrade_is_a_noop(monkeypatch, migration) -> None:
    fake_op = _FakeOp()
    monkeypatch.setattr(migration, "op", fake_op)

    migration.downgrade()

    assert fake_op.statements == []
