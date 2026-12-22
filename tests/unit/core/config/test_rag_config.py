"""The ``rag`` config: query rewriting, and the deprecated ``RAG_MODE`` it replaces."""

from __future__ import annotations

import pytest
from core.config import load_config
from core.config.retrieval import RAGConfig, _warn_deprecated_mode, rag_mode_name
from pydantic import ValidationError


@pytest.fixture
def conf(tmp_path):
    (tmp_path / "config.yaml").write_text("rag:\n  chat_history_depth: 4\n", encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("RAG_QUERY_REWRITE", "RAG_MODE"):
        monkeypatch.delenv(name, raising=False)
    _warn_deprecated_mode.cache_clear()
    yield
    _warn_deprecated_mode.cache_clear()


def test_by_default_the_question_is_rewritten(conf):
    assert load_config(config_path=conf).rag.query_rewrite is True


def test_the_shipped_config_rewrites_the_question():
    assert load_config().rag.query_rewrite is True


def test_query_rewriting_is_set_from_env(monkeypatch, conf):
    monkeypatch.setenv("RAG_QUERY_REWRITE", "false")

    assert load_config(config_path=conf).rag.query_rewrite is False


@pytest.mark.parametrize(("mode", "rewrite"), [("SimpleRag", False), ("ChatBotRag", True)])
def test_the_deprecated_rag_mode_still_decides_and_says_what_replaces_it(monkeypatch, conf, caplog, mode, rewrite):
    monkeypatch.setenv("RAG_MODE", mode)
    monkeypatch.setenv("RAG_QUERY_REWRITE", str(not rewrite).lower())

    with caplog.at_level("WARNING"):
        settings = load_config(config_path=conf)

    assert settings.rag.query_rewrite is rewrite, "a deployment that set RAG_MODE keeps what it chose"
    assert f"RAG_QUERY_REWRITE={str(rewrite).lower()}" in caplog.text
    assert "deprecated" in caplog.text


def test_the_deprecated_rag_mode_is_read_from_a_config_file_too(tmp_path):
    (tmp_path / "config.yaml").write_text("rag:\n  mode: SimpleRag\n", encoding="utf-8")

    assert load_config(config_path=tmp_path).rag.query_rewrite is False


def test_an_unknown_rag_mode_fails_the_config_rather_than_every_request(monkeypatch, conf):
    monkeypatch.setenv("RAG_MODE", "FancyRag")

    with pytest.raises(ValidationError, match="RAG_QUERY_REWRITE"):
        load_config(config_path=conf)


def test_the_deprecated_mode_is_not_kept_on_the_config():
    config = RAGConfig(mode="SimpleRag")

    assert "mode" not in config.model_dump()
    assert config.query_rewrite is False


@pytest.mark.parametrize(("query_rewrite", "name"), [(True, "ChatBotRag"), (False, "SimpleRag")])
def test_the_public_configuration_still_names_the_old_mode(query_rewrite, name):
    """Retrieval snapshots show ``contextualizer.mode``: its values, hence their fingerprints, don't change."""
    assert rag_mode_name(query_rewrite) == name
