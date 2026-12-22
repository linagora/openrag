"""Unit tests for ``services.chat.prompt_settings.PartitionPromptSettings``."""

from __future__ import annotations

from types import SimpleNamespace

from core.config.retrieval_pipeline import RetrievalPipelineConfig
from services.chat.prompt_settings import PartitionPromptSettings


class _Settings:
    """``PartitionPromptSettings`` over a request whose partition configs are *partitions*."""

    def __init__(self, partitions: dict) -> None:
        self._settings = PartitionPromptSettings(
            SimpleNamespace(reranker=SimpleNamespace(top_k=5), rag=SimpleNamespace(chat_history_depth=4))
        )
        self._partitions = partitions

    def top_n(self, partition):
        return self._settings.top_n(partition, self._partitions)

    def generation_prompt_name(self, prompt_type, partition):
        return self._settings.generation_prompt_name(prompt_type, partition, self._partitions)


def _settings(**partitions) -> _Settings:
    """Settings over these partition configs, with ``reranker.top_k`` = 5 and a history depth of 4."""
    return _Settings(partitions)


def _partition(top_n: int | None = None, **generation_prompt_names) -> SimpleNamespace:
    return SimpleNamespace(
        retrieval=RetrievalPipelineConfig(top_n=top_n), generation_prompt_names=generation_prompt_names
    )


def test_top_n_follows_the_partition_preset():
    assert _settings(p=_partition(top_n=15)).top_n(["p"]) == 15


def test_unset_top_n_follows_reranker_top_k():
    assert _settings(p=_partition(top_n=None)).top_n(["p"]) == 5


def test_top_n_takes_the_largest_across_partitions():
    settings = _settings(small=_partition(top_n=15), unset=_partition(top_n=None))

    assert settings.top_n(["small", "unset"]) == 15
    assert settings.top_n(["all"]) == 15


def test_top_n_falls_back_to_reranker_top_k():
    settings = _settings(p=_partition(top_n=15))

    assert settings.top_n(None) == 5
    assert settings.top_n(["unknown"]) == 5


def test_only_a_single_owning_partition_names_the_generation_prompt():
    settings = _settings(p=_partition(sys_prompt="legal"), q=_partition())

    assert settings.generation_prompt_name("sys_prompt", ["p"]) == "legal"
    assert settings.generation_prompt_name("spoken_style_answer", ["p"]) is None
    assert settings.generation_prompt_name("sys_prompt", ["p", "q"]) is None
    assert settings.generation_prompt_name("sys_prompt", ["all"]) is None
    assert settings.generation_prompt_name("sys_prompt", ["unknown"]) is None
    assert settings.generation_prompt_name("sys_prompt", None) is None


def test_the_request_configs_are_read_not_the_live_cache():
    """The settings come from the configs the request captured; the live cache is never read."""
    live = SimpleNamespace(top_k=5)
    settings = PartitionPromptSettings(
        SimpleNamespace(
            reranker=live,
            rag=SimpleNamespace(chat_history_depth=4),
            partitions={"p": SimpleNamespace(retrieval=RetrievalPipelineConfig(top_n=1), chat_history_depth=1)},
        )
    )
    snapshot = {
        "p": SimpleNamespace(
            retrieval=RetrievalPipelineConfig(top_n=3),
            chat_history_depth=8,
            generation_prompt_names={"sys_prompt": "captured"},
        )
    }

    assert settings.top_n(["p"], snapshot) == 3
    assert settings.chat_history_depth(["p"], snapshot) == 8
    assert settings.generation_prompt_name("sys_prompt", ["p"], snapshot) == "captured"
