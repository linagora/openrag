"""The settings of the store that holds uploaded files, and the env variables that set them."""

from __future__ import annotations

import pytest
from core.config.infrastructure import UploadStoreConfig
from core.config.loader import load_config
from pydantic import ValidationError


def test_the_filesystem_is_the_default():
    assert UploadStoreConfig().type == "fs"


def test_s3_needs_a_bucket():
    with pytest.raises(ValidationError, match="S3_BUCKET"):
        UploadStoreConfig.model_validate({"type": "s3"})


@pytest.mark.parametrize("field", ["endpoint_url", "region"])
def test_a_blank_endpoint_or_region_is_unset(field):
    assert getattr(UploadStoreConfig.model_validate({"s3": {field: "  "}}).s3, field) is None


@pytest.mark.parametrize(
    ("s3", "error"),
    [
        ({"part_size_mb": 4}, "part_size_mb"),
        ({"addressing_style": "dns"}, "addressing_style"),
    ],
)
def test_values_s3_cannot_take_are_refused(s3, error):
    with pytest.raises(ValidationError, match=error):
        UploadStoreConfig.model_validate({"s3": s3})


def test_the_env_variables_set_the_store(monkeypatch):
    for name, value in {
        "UPLOAD_STORE": "s3",
        "S3_BUCKET": "uploads",
        "S3_ENDPOINT_URL": "http://silo:9000",
        "S3_REGION": "eu-west-3",
        "S3_ADDRESSING_STYLE": "path",
        "S3_MAX_POOL_CONNECTIONS": "20",
        "S3_CONNECT_TIMEOUT": "2.5",
        "S3_READ_TIMEOUT": "30",
        "S3_MAX_ATTEMPTS": "3",
        "S3_PART_SIZE_MB": "16",
        "S3_TEMP_DIR": "/scratch",
    }.items():
        monkeypatch.setenv(name, value)

    store = load_config().upload_store

    assert store.type == "s3"
    assert store.s3.model_dump() == {
        "endpoint_url": "http://silo:9000",
        "bucket": "uploads",
        "region": "eu-west-3",
        "addressing_style": "path",
        "max_pool_connections": 20,
        "connect_timeout": 2.5,
        "read_timeout": 30.0,
        "max_attempts": 3,
        "part_size_mb": 16,
        "temp_dir": __import__("pathlib").Path("/scratch"),
    }
