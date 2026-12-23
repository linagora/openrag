"""The indexing backend switch: its setting, and the configurations it refuses at startup."""

from __future__ import annotations

import pytest
from core.config import indexing_backend
from core.config.indexation import LoaderConfig
from core.config.indexing_backend import check_indexing_backend, uses_ray
from core.config.loader import load_config
from core.utils.exceptions import ConfigError
from cryptography.fernet import Fernet
from pydantic import ValidationError

_KEY = Fernet.generate_key().decode()
_AUDIO_LOADERS = {"LocalWhisperLoader", "OpenAIAudioLoader"}


def _audio_loaders(settings, loader: str):
    """Every audio extension's loader set to *loader*, as ``AUDIOLOADER`` does."""
    file_loaders = settings.loader.file_loaders
    audio = [ext for ext, value in file_loaders.model_dump().items() if value in _AUDIO_LOADERS]
    return file_loaders.model_copy(update=dict.fromkeys(audio, loader))


def _settings(
    backend: str = "queue", *, serve: bool = False, fences: str = "postgres", audio: str = "OpenAIAudioLoader"
):
    settings = load_config()
    return settings.model_copy(
        update={
            "loader": settings.loader.model_copy(
                update={
                    "indexing_backend": backend,
                    "file_fences": fences,
                    "file_loaders": _audio_loaders(settings, audio),
                }
            ),
            "ray": settings.ray.model_copy(update={"serve": settings.ray.serve.model_copy(update={"enable": serve})}),
        }
    )


@pytest.fixture
def queue_dispatcher(monkeypatch):
    """The API running without Ray (#1602), which lifts the refusal of ``queue``."""
    monkeypatch.setattr(indexing_backend, "QUEUE_DISPATCHER_AVAILABLE", True)


def test_ray_is_the_default(monkeypatch):
    # Neither the environment nor a developer's .env, which load_config merges, may set it.
    monkeypatch.delenv("INDEXING_BACKEND", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    assert LoaderConfig().indexing_backend == "ray"
    assert load_config().loader.indexing_backend == "ray"


def test_the_env_variable_sets_the_backend(monkeypatch):
    monkeypatch.setenv("INDEXING_BACKEND", "queue")

    assert load_config().loader.indexing_backend == "queue"


@pytest.mark.parametrize("value", ["Ray", "kafka", ""])
def test_another_backend_is_refused(value):
    with pytest.raises(ValidationError, match="indexing_backend"):
        LoaderConfig.model_validate({"indexing_backend": value})


def test_only_the_ray_backend_uses_ray():
    assert uses_ray(_settings("ray"))
    assert not uses_ray(_settings("queue"))


def test_the_ray_backend_is_never_refused():
    """Ray Serve and a Ray cluster are the Ray backend's own settings."""
    check_indexing_backend(
        _settings("ray", serve=True, fences="ray", audio="LocalWhisperLoader"), {"RAY_ADDRESS": "ray://head:10001"}
    )


@pytest.mark.parametrize(
    ("serve", "environ", "fences"),
    [(False, {}, "postgres"), (True, {"RAY_ADDRESS": "ray://head:10001"}, "ray")],
    ids=["alone", "before any conflict"],
)
def test_the_queue_backend_is_refused_until_the_api_can_run_without_ray(serve, environ, fences):
    """First, so a deployment that also sets a Ray setting is told the backend isn't open, not to change it."""
    with pytest.raises(ConfigError, match=r"INDEXING_BACKEND=queue \(or loader.indexing_backend") as refused:
        check_indexing_backend(_settings("queue", serve=serve, fences=fences), environ)

    assert refused.value.code == "INDEXING_BACKEND_UNAVAILABLE"


@pytest.mark.usefixtures("queue_dispatcher")
def test_the_queue_backend_starts_without_ray_settings():
    check_indexing_backend(_settings("queue"), {"RAY_ADDRESS": "  ", "INDEXING_SECRETS_KEY": _KEY})


@pytest.mark.usefixtures("queue_dispatcher")
@pytest.mark.parametrize(
    ("serve", "environ", "fences", "names"),
    [
        (True, {}, "postgres", "ENABLE_RAY_SERVE"),
        (False, {"RAY_ADDRESS": "ray://head:10001"}, "postgres", "RAY_ADDRESS"),
        (False, {}, "ray", "FILE_FENCES=ray"),
    ],
    ids=["ray serve", "ray cluster", "ray fences"],
)
def test_the_queue_backend_refuses_a_ray_setting_with_the_setting_to_fix(serve, environ, fences, names):
    with pytest.raises(ConfigError, match=names) as refused:
        check_indexing_backend(_settings("queue", serve=serve, fences=fences), environ)

    assert refused.value.code == "INDEXING_BACKEND_CONFLICT"
    assert "INDEXING_BACKEND" in refused.value.message


@pytest.mark.usefixtures("queue_dispatcher")
def test_the_queue_backend_refuses_the_local_whisper_loader():
    """It transcribes in a Ray actor: audio has to go to a speech-to-text endpoint."""
    with pytest.raises(ConfigError, match="AUDIOLOADER=OpenAIAudioLoader") as refused:
        check_indexing_backend(_settings("queue", audio="LocalWhisperLoader"), {"INDEXING_SECRETS_KEY": _KEY})

    assert refused.value.code == "INDEXING_BACKEND_CONFLICT"
    assert "mp3" in refused.value.message


@pytest.mark.usefixtures("queue_dispatcher")
@pytest.mark.parametrize("extension", ["wav", "flac", "mp4"])
def test_one_audio_extension_on_local_whisper_is_enough_to_refuse_the_queue(extension):
    """Any of them, not only the dispatcher's fallbacks (mp3, wav)."""
    settings = _settings("queue")
    loaders = settings.loader.file_loaders.model_copy(update={extension: "LocalWhisperLoader"})
    settings = settings.model_copy(update={"loader": settings.loader.model_copy(update={"file_loaders": loaders})})

    with pytest.raises(ConfigError, match=f"LocalWhisperLoader is the loader of {extension} "):
        check_indexing_backend(settings, {"INDEXING_SECRETS_KEY": _KEY})


@pytest.mark.usefixtures("queue_dispatcher")
@pytest.mark.parametrize("value", [None, " , ", "not-a-key", f"{_KEY},not-a-key"])
def test_the_queue_backend_refuses_a_missing_or_malformed_callback_key(value):
    """Without it an upload with a callback token would fail when it is enqueued."""
    environ = {} if value is None else {"INDEXING_SECRETS_KEY": value}

    with pytest.raises(ConfigError, match="INDEXING_SECRETS_KEY") as refused:
        check_indexing_backend(_settings("queue"), environ)

    assert "not-a-key" not in refused.value.message
    assert refused.value.code == "INDEXING_BACKEND_CONFLICT"
    assert "INDEXING_BACKEND=ray" in refused.value.message


@pytest.mark.usefixtures("queue_dispatcher")
def test_the_queue_backend_accepts_rotated_callback_keys():
    check_indexing_backend(_settings("queue"), {"INDEXING_SECRETS_KEY": f"{_KEY}, {Fernet.generate_key().decode()}"})
