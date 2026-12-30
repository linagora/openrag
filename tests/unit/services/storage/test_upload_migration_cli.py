"""scripts/migrate_uploads_to_s3.py: its exit status, and the stores it opens."""

import asyncio
import importlib.util
import json
import signal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def cli(monkeypatch):
    scripts = Path(__file__).resolve().parents[4] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("migrate_uploads_to_s3_cli", scripts / "migrate_uploads_to_s3.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def summary(**counts):
    return {"type": "summary", "errors": 0, "no_object": 0, "missing": 0, "differs": 0, **counts}


@pytest.mark.parametrize(
    ("counts", "code"),
    [
        ({}, 0),
        ({"no_object": 2}, 1),
        ({"missing": 1}, 1),
        ({"differs": 1}, 1),
        ({"errors": 1, "missing": 1}, 2),
    ],
)
def test_the_exit_status_says_whether_every_row_has_its_object(cli, monkeypatch, capsys, counts, code):
    async def migrate(args):
        assert args.dry_run is False
        yield summary(**counts)

    monkeypatch.setattr(cli, "migrate", migrate)
    assert cli.main([]) == code
    assert json.loads(capsys.readouterr().out)["type"] == "summary"


def test_a_failure_emits_an_error_without_a_summary(cli, monkeypatch, capsys):
    async def migrate(args):
        assert args.dry_run is True
        yield {"type": "would_copy", "key": "legacy/a.pdf", "bytes": 1}
        raise RuntimeError("bucket unreachable")

    monkeypatch.setattr(cli, "migrate", migrate)
    assert cli.main(["--dry-run"]) == 2
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1] == {"type": "error", "message": "bucket unreachable"}


def test_an_interrupted_run_is_a_stopped_run(cli, monkeypatch, capsys):
    async def migrate(args):
        yield {"type": "copied", "key": "legacy/a.pdf", "bytes": 1}
        signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(60)

    monkeypatch.setattr(cli, "migrate", migrate)
    assert cli.main([]) == 2
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [event["type"] for event in events] == ["copied", "error"]


@pytest.fixture
def settings_env(monkeypatch, tmp_path):
    import core.config
    import core.config.loader

    # Read afresh, not the process's cached settings.
    monkeypatch.setattr(core.config, "load_config", core.config.loader.load_config)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    for name, value in {
        "UPLOAD_STORE": "fs",
        "S3_BUCKET": "openrag-uploads",
        "S3_ENDPOINT_URL": "http://127.0.0.1:1",
        "S3_TEMP_DIR": str(tmp_path / "s3tmp"),
        "DATA_DIR": str(data_dir),
        # The S3 store is built for real: no credential lookup on the host or its metadata service.
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_EC2_METADATA_DISABLED": "true",
    }.items():
        monkeypatch.setenv(name, value)
    return data_dir


async def collect(cli, args):
    return [event async for event in cli.migrate(args)]


async def test_it_opens_the_s3_store_over_data_dir_even_with_upload_store_fs(cli, monkeypatch, settings_env):
    monkeypatch.setenv("SAVE_UPLOADED_FILES", "false")
    import services.persistence.connection
    import services.storage.upload_migration
    from services.storage.fs_object_store import FsObjectStore
    from services.storage.s3_object_store import S3ObjectStore

    manager = AsyncMock()
    monkeypatch.setattr(services.persistence.connection, "ConnectionManager", MagicMock(return_value=manager))
    seen = {}

    async def copy_uploads(list_page, source, target, *, uploads_kept, dry_run):
        seen.update(source=source, target=target, uploads_kept=uploads_kept, dry_run=dry_run)
        yield summary()

    monkeypatch.setattr(services.storage.upload_migration, "copy_uploads", copy_uploads)
    events = await collect(cli, MagicMock(dry_run=True))

    assert events == [summary()]
    assert isinstance(seen["source"], FsObjectStore) and seen["source"].root == settings_env.resolve()
    target = seen["target"]
    assert isinstance(target, S3ObjectStore) and target.bucket == "openrag-uploads"
    # The paths older rows record map under this DATA_DIR, as the API's store maps them.
    assert target.key_for_source(str(settings_env / "1713700000000_a1b2_x.pdf")) == "legacy/1713700000000_a1b2_x.pdf"
    assert seen["dry_run"] is True
    assert seen["uploads_kept"] is False
    manager.initialize.assert_awaited_once()
    manager.shutdown.assert_awaited_once()


async def test_it_needs_a_bucket(cli, monkeypatch, settings_env):
    monkeypatch.setenv("S3_BUCKET", "")
    with pytest.raises(ValueError, match="S3_BUCKET"):
        await collect(cli, MagicMock(dry_run=False))


async def test_it_needs_the_apis_data_dir(cli, monkeypatch, settings_env, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "elsewhere"))
    with pytest.raises(FileNotFoundError, match="DATA_DIR"):
        await collect(cli, MagicMock(dry_run=False))
