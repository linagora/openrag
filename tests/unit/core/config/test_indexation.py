"""Tests for indexation config — TranscriberConfig pipe-string parsing."""

from __future__ import annotations

import pytest
from core.config import load_config
from core.config.indexation import (
    _DEFAULT_DIRECT_UPLOAD_SUFFIXES,
    LoaderConfig,
    TranscriberConfig,
)
from pydantic import ValidationError


@pytest.mark.parametrize("batch_size", [0, -1, True, 1.5, "10000"])
def test_csv_batch_size_must_be_a_positive_integer(batch_size):
    with pytest.raises(ValidationError):
        LoaderConfig(csv_batch_size=batch_size)


@pytest.mark.parametrize("delimiter", ["", "||", "\n"])
def test_csv_delimiter_must_be_one_character(delimiter):
    with pytest.raises(ValidationError):
        LoaderConfig(csv_delimiter=delimiter)


def test_csv_loader_settings_can_be_overridden_by_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CSV_BATCH_SIZE", "250")
    monkeypatch.setenv("CSV_DELIMITER", ";")

    settings = load_config(config_path=tmp_path)

    assert settings.loader.csv_batch_size == 250
    assert settings.loader.csv_delimiter == ";"


def test_xlsx_loader_defaults_are_bounded_and_automatic():
    cfg = LoaderConfig()

    assert cfg.xlsx_batch_size == 10_000
    # Header overrides were deployment-wide yet validated per file; they are
    # not configurable until a per-file or per-partition route exists.
    assert not {"xlsx_header_row", "xlsx_sheet_header_rows", "xlsx_sheet_headerless_schemas"} & set(
        type(cfg).model_fields
    )
    assert cfg.xlsx_limits == {}


def test_xlsx_limits_validate_names_at_config_load():
    assert LoaderConfig(xlsx_limits={"max_tables": 3}).xlsx_limits == {"max_tables": 3}
    with pytest.raises(ValidationError, match="max_table"):
        LoaderConfig(xlsx_limits={"max_table": 3})


def test_xlsx_charts_mode_defaults_to_full_and_rejects_unknown_modes():
    assert LoaderConfig().xlsx_charts == "full"
    assert LoaderConfig(xlsx_charts="off").xlsx_charts == "off"
    with pytest.raises(ValidationError):
        LoaderConfig(xlsx_charts="hidden")


def test_xlsx_charts_mode_can_be_set_by_env(monkeypatch, tmp_path):
    monkeypatch.setenv("XLSX_CHARTS", "without_hidden_data")

    assert load_config(config_path=tmp_path).loader.xlsx_charts == "without_hidden_data"


def test_transcriber_config_default_direct_upload_suffixes():
    cfg = TranscriberConfig()
    assert cfg.direct_upload_suffixes == set(_DEFAULT_DIRECT_UPLOAD_SUFFIXES)


def test_transcriber_config_parses_pipe_delimited_string():
    """The YAML default and TRANSCRIBER_DIRECT_UPLOAD_SUFFIXES env var both
    arrive as a pipe-delimited string. The validator must split + normalize
    into a set of dot-prefixed lowercase suffixes."""
    cfg = TranscriberConfig(direct_upload_suffixes=".wav|FLAC|mp3")
    assert cfg.direct_upload_suffixes == {".wav", ".flac", ".mp3"}


def test_transcriber_config_drops_empty_components():
    cfg = TranscriberConfig(direct_upload_suffixes="|.wav||.mp3|")
    assert cfg.direct_upload_suffixes == {".wav", ".mp3"}


def test_transcriber_config_set_input_passes_through():
    cfg = TranscriberConfig(direct_upload_suffixes={".wav", ".m4a"})
    assert cfg.direct_upload_suffixes == {".wav", ".m4a"}


def test_content_deduplication_is_enabled_by_default():
    assert LoaderConfig().content_deduplication_enabled is True


def test_content_deduplication_can_be_disabled_by_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTENT_DEDUPLICATION_ENABLED", "false")

    settings = load_config(config_path=tmp_path)

    assert settings.loader.content_deduplication_enabled is False


def test_marker_child_timeout_is_strictly_inside_marker_timeout():
    """It must expire before the bounds wrapping it, or the recycle never runs."""
    cfg = LoaderConfig()

    assert cfg.marker_child_timeout < cfg.marker_timeout
    assert cfg.marker_child_timeout < cfg.parse_timeout


def test_marker_child_timeout_scales_with_marker_timeout():
    cfg = LoaderConfig(marker_timeout=900, marker_child_timeout_ratio=0.9)

    assert cfg.marker_child_timeout == 810


def test_marker_child_timeout_stays_inside_a_shortened_marker_timeout():
    cfg = LoaderConfig(marker_timeout=60)

    assert 0 < cfg.marker_child_timeout < 60


def test_marker_child_timeout_ratio_rejects_values_that_break_the_ordering():
    for bad in (1.0, 1.5, 0.0, -0.1):
        with pytest.raises(ValidationError):
            LoaderConfig(marker_child_timeout_ratio=bad)


def test_marker_child_timeout_ratio_reads_its_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv("MARKER_CHILD_TIMEOUT_RATIO", "0.5")

    settings = load_config(config_path=tmp_path)

    assert settings.loader.marker_child_timeout_ratio == 0.5


def test_marker_child_timeout_follows_a_shortened_parse_timeout():
    """parse_timeout also wraps the child, so it caps the child bound too."""
    cfg = LoaderConfig(marker_timeout=3600, parse_timeout=60)

    assert cfg.marker_child_timeout < cfg.parse_timeout
    assert cfg.marker_child_timeout == 54


def test_marker_timeout_rejects_zero_and_negative_values():
    """A non-positive marker_timeout would drive marker_child_timeout to <= 0."""
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            LoaderConfig(marker_timeout=bad)


def test_docling_document_timeout_is_strictly_inside_every_wrapping_bound():
    cfg = LoaderConfig()

    assert cfg.docling_document_timeout < cfg.docling_timeout
    assert cfg.docling_document_timeout < cfg.parse_timeout


def test_docling_document_timeout_is_the_shortest_bound_times_the_ratio():
    assert LoaderConfig(docling_timeout=900, docling_document_timeout_ratio=0.8).docling_document_timeout == 720
    assert LoaderConfig(docling_timeout=3600, parse_timeout=60).docling_document_timeout == 54


def test_docling_document_timeout_ratio_rejects_values_that_break_the_ordering():
    for bad in (1.0, 1.5, 0.0, -0.1):
        with pytest.raises(ValidationError):
            LoaderConfig(docling_document_timeout_ratio=bad)


def test_docling_document_timeout_ratio_reads_its_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv("DOCLING_DOCUMENT_TIMEOUT_RATIO", "0.5")

    assert load_config(config_path=tmp_path).loader.docling_document_timeout_ratio == 0.5


def test_docling_timeout_rejects_zero_and_negative_values():
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            LoaderConfig(docling_timeout=bad)


def test_removed_image_captioning_url_key_is_ignored():
    # Removed in #1294: configs that still set it must keep loading.
    assert not hasattr(LoaderConfig(image_captioning_url=True), "image_captioning_url")


def test_unfinished_job_limits_are_independent_and_opt_in(monkeypatch, tmp_path):
    for scope in ("PARTITION", "USER"):
        monkeypatch.setenv(f"INDEXING_MAX_UNFINISHED_JOBS_PER_{scope}", "")
    config = load_config(config_path=tmp_path).rdb
    assert config.indexing_max_unfinished_jobs_per_partition is None
    assert config.indexing_max_unfinished_jobs_per_user is None
    monkeypatch.setenv("INDEXING_MAX_UNFINISHED_JOBS_PER_PARTITION", "17")
    monkeypatch.setenv("INDEXING_MAX_UNFINISHED_JOBS_PER_USER", "42")
    config = load_config(config_path=tmp_path).rdb
    assert config.indexing_max_unfinished_jobs_per_partition == 17
    assert config.indexing_max_unfinished_jobs_per_user == 42
