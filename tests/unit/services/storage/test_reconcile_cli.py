import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def cli(monkeypatch):
    scripts = Path(__file__).resolve().parents[4] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("reconcile_catalog_cli", scripts / "reconcile_catalog.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("findings,code", [(0, 0), (2, 1)])
def test_cli_streams_json_and_returns_drift_status(cli, monkeypatch, capsys, findings, code):
    async def scan(args):
        assert args.partition == "a"
        assert args.repair is False
        yield {"type": "summary", "orphan_chunks": findings}

    monkeypatch.setattr(cli, "scan", scan)
    assert cli.main(["--partition", "a"]) == code
    assert json.loads(capsys.readouterr().out) == {"type": "summary", "orphan_chunks": findings}


def test_cli_unverified_catalog_timestamps_do_not_signal_drift(cli, monkeypatch):
    async def scan(args):
        yield {"type": "summary", "unverified_catalog_timestamps": 3}

    monkeypatch.setattr(cli, "scan", scan)
    assert cli.main(["--partition", "a"]) == 0


def test_cli_failure_emits_error_without_success_summary(cli, monkeypatch, capsys):
    async def scan(args):
        yield {"type": "orphan_chunks", "chunks": []}
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(cli, "scan", scan)
    assert cli.main(["--partition", "a", "--repair"]) == 2
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["type"] == "error"
    assert not any(e["type"] == "summary" for e in events)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--partition", ""],
        ["--partition", "all", "--repair"],
        ["--partition", "a", "--page-size", "0"],
        ["--partition", "a", "--grace-seconds", "nan"],
        ["--partition", "a", "--grace-seconds", "1e18"],
        ["--partition", "a", "--grace-seconds", "1e12"],
    ],
)
def test_cli_rejects_invalid_arguments_before_connecting(cli, args, monkeypatch):
    scan = MagicMock(side_effect=AssertionError("Invalid arguments must not open storage"))
    monkeypatch.setattr(cli, "scan", scan)
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 2
    scan.assert_not_called()


async def test_scan_opens_existing_stores_without_migrations_and_closes_on_failure(cli, monkeypatch):
    import core.config
    import services.persistence.connection
    import services.storage.milvus_store
    import services.storage.reconciliation
    from core.config.infrastructure import RDBConfig, VectorDBConfig

    settings = SimpleNamespace(rdb=RDBConfig(database=None), vectordb=VectorDBConfig(collection_name="test"))
    monkeypatch.setattr(core.config, "load_config", lambda: settings)
    manager = AsyncMock()
    connection = MagicMock(return_value=manager)
    monkeypatch.setattr(services.persistence.connection, "ConnectionManager", connection)
    vectors = AsyncMock()
    monkeypatch.setattr(services.storage.milvus_store, "MilvusVectorStore", lambda config: vectors)

    async def failed_scan(*args, **kwargs):
        assert kwargs["repair"] is False
        yield {"type": "finding"}
        raise RuntimeError("scan interrupted")

    monkeypatch.setattr(services.storage.reconciliation, "reconcile_partition", failed_scan)
    args = SimpleNamespace(
        partition="a", repair=False, sweep=False, all_partitions=False, grace_seconds=3600, page_size=500
    )
    with pytest.raises(RuntimeError, match="scan interrupted"):
        _ = [e async for e in cli.scan(args)]
    config = connection.call_args.args[0]
    assert config.database == "partitions_for_collection_test"
    assert config.auto_create_database is False
    assert settings.rdb.database is None
    manager.initialize.assert_awaited_once()
    manager.run_migrations.assert_not_awaited()
    manager.shutdown.assert_awaited_once()
    vectors.aclose.assert_awaited_once()


@pytest.mark.parametrize(
    "summary,code",
    [
        ({"orphan_chunks": 0, "replaced_chunks": 0, "unverified_files": 2}, 0),
        ({"orphan_chunks": 1, "replaced_chunks": 0}, 1),
        ({"orphan_chunks": 0, "replaced_chunks": 3}, 1),
        ({"orphan_chunks": 0, "replaced_chunks": 0, "provisional_chunks": 2}, 1),
    ],
)
def test_sweep_report_exit_code_says_whether_the_sweep_would_remove_anything(cli, monkeypatch, summary, code):
    async def scan(args):
        assert args.sweep is True
        yield {"type": "sweep_summary", **summary}

    monkeypatch.setattr(cli, "scan", scan)
    assert cli.main(["--partition", "a", "--sweep"]) == code


@pytest.mark.parametrize(
    "args",
    [
        ["--partition", "a", "--sweep", "--repair"],
        ["--all-partitions"],
        ["--all-partitions", "--sweep", "--partition", "a"],
        ["--sweep"],
        ["--all-partitions", "--sweep", "--page-size", "0"],
    ],
)
def test_sweep_arguments_are_checked_before_connecting(cli, args, monkeypatch):
    scan = MagicMock(side_effect=AssertionError("Invalid arguments must not open storage"))
    monkeypatch.setattr(cli, "scan", scan)
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 2
    scan.assert_not_called()


def _sweep_stores(monkeypatch, partitions, *, file_fences="postgres", failing=()):
    """Patch the stores and the sweep: each partition yields its summary, ``failing`` ones raise."""
    import core.config
    import services.persistence.connection
    import services.storage.milvus_store
    import services.storage.orphan_sweep
    from core.config.infrastructure import RDBConfig, VectorDBConfig

    settings = SimpleNamespace(
        rdb=RDBConfig(database=None),
        vectordb=VectorDBConfig(collection_name="test"),
        loader=SimpleNamespace(file_fences=file_fences),
    )
    monkeypatch.setattr(core.config, "load_config", lambda: settings)
    manager = AsyncMock()
    monkeypatch.setattr(services.persistence.connection, "ConnectionManager", MagicMock(return_value=manager))
    vectors = AsyncMock()
    monkeypatch.setattr(services.storage.milvus_store, "MilvusVectorStore", lambda config: vectors)

    async def partitions_to_sweep(partition_repo, jobs):
        for name in partitions:
            yield name

    swept = []

    async def sweep_partition(catalog, vectors, collection, partition, **kwargs):
        swept.append((collection, partition, kwargs["delete"]))
        if partition in failing:
            raise RuntimeError(f"{partition} unreadable")
        yield {"type": "sweep_summary", "partition": partition, "orphan_chunks": 1}

    monkeypatch.setattr(services.storage.orphan_sweep, "partitions_to_sweep", partitions_to_sweep)
    monkeypatch.setattr(services.storage.orphan_sweep, "sweep_partition", sweep_partition)
    return SimpleNamespace(manager=manager, vectors=vectors, swept=swept)


def _sweep_args(partition=None):
    return SimpleNamespace(
        partition=partition,
        repair=False,
        sweep=True,
        all_partitions=partition is None,
        grace_seconds=3600,
        page_size=500,
    )


async def test_a_sweep_of_all_partitions_reports_each_and_deletes_nothing(cli, monkeypatch, capsys):
    stores = _sweep_stores(monkeypatch, ["live", "deleted"])

    events = [e async for e in cli.scan(_sweep_args())]

    assert [e["partition"] for e in events] == ["live", "deleted"]
    assert stores.swept == [("test", "live", False), ("test", "deleted", False)]
    assert capsys.readouterr().err == ""
    stores.manager.run_migrations.assert_not_awaited()
    stores.manager.shutdown.assert_awaited_once()
    stores.vectors.aclose.assert_awaited_once()


async def test_a_partition_that_fails_is_named_and_the_next_are_still_swept(cli, monkeypatch, capsys):
    stores = _sweep_stores(monkeypatch, ["a", "b", "c"], failing={"b"})

    assert await cli._run(_sweep_args()) == 2

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(e["type"], e["partition"]) for e in lines] == [
        ("sweep_summary", "a"),
        ("error", "b"),
        ("sweep_summary", "c"),
    ]
    assert lines[1]["message"] == "b unreadable"
    assert [name for _, name, _ in stores.swept] == ["a", "b", "c"]
    stores.manager.shutdown.assert_awaited_once()


async def test_a_sweep_with_ray_fences_warns_on_stderr_and_keeps_the_report_ndjson(cli, monkeypatch, capsys):
    _sweep_stores(monkeypatch, [], file_fences="ray")

    assert await cli._run(_sweep_args("a")) == 1

    out, err = capsys.readouterr()
    assert "FILE_FENCES=ray" in err
    assert [json.loads(line)["type"] for line in out.splitlines()] == ["sweep_summary"]
