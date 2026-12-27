from __future__ import annotations

from core.config.loader import load_config


def test_a_document_keeps_512_mib_of_marker_images_by_default(monkeypatch):
    monkeypatch.delenv("MARKER_MAX_IMAGE_MB_PER_DOCUMENT", raising=False)

    assert load_config().loader.marker_max_image_mb_per_document == 512


def test_the_env_variable_sets_the_marker_image_budget(monkeypatch):
    monkeypatch.setenv("MARKER_MAX_IMAGE_MB_PER_DOCUMENT", "0")

    assert load_config().loader.marker_max_image_mb_per_document == 0
