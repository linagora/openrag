from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from services.workers.parsers import whisper_workers


def _config(whisper_num_gpus: float = 0.25):
    """Build the minimal config shape consumed by Whisper GPU selection."""
    return SimpleNamespace(loader=SimpleNamespace(local_whisper=SimpleNamespace(whisper_num_gpus=whisper_num_gpus)))


def test_whisper_num_gpus_uses_available_ray_resources_when_cuda_is_hidden(monkeypatch):
    """Whisper uses an available Ray GPU even when local CUDA is hidden.

    The ``WhisperPool`` actor runs with ``num_gpus=0``, so Ray hides CUDA in
    its process; the GPU request must use Ray's available capacity, not
    ``torch.cuda.is_available()``.
    """
    monkeypatch.setattr(whisper_workers.torch.cuda, "is_available", lambda: False)
    monkeypatch.setattr(whisper_workers.ray, "available_resources", lambda: {"GPU": 1.0})

    assert whisper_workers._whisper_num_gpus(_config()) == 0.25


def test_whisper_num_gpus_is_zero_when_disabled_by_config(monkeypatch):
    """A non-positive configured request keeps Whisper off the GPU."""
    monkeypatch.setattr(whisper_workers.torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(whisper_workers.ray, "available_resources", lambda: {"GPU": 1.0})

    assert whisper_workers._whisper_num_gpus(_config(whisper_num_gpus=0)) == 0


def test_whisper_num_gpus_falls_back_to_cuda_when_ray_lookup_fails(monkeypatch):
    """If Ray cannot report resources, fall back to the local CUDA check."""

    def _boom():
        raise RuntimeError("ray not ready")

    monkeypatch.setattr(whisper_workers.ray, "available_resources", _boom)
    monkeypatch.setattr(whisper_workers.torch.cuda, "is_available", lambda: True)
    assert whisper_workers._whisper_num_gpus(_config()) == 0.25

    monkeypatch.setattr(whisper_workers.torch.cuda, "is_available", lambda: False)
    assert whisper_workers._whisper_num_gpus(_config()) == 0


def test_whisper_falls_back_to_cpu_when_ray_has_no_free_gpu(monkeypatch):
    monkeypatch.setattr(whisper_workers.ray, "available_resources", lambda: {"GPU": 0.0})
    monkeypatch.setattr(whisper_workers.torch.cuda, "is_available", lambda: True)

    assert whisper_workers._whisper_num_gpus(_config()) == 0


def test_whisper_model_falls_back_to_cpu_when_cuda_model_does_not_fit(monkeypatch):
    calls = []

    def _create(model_name, *, device, compute_type):
        calls.append((model_name, device, compute_type))
        if device == "cuda":
            raise RuntimeError("out of memory")
        return "cpu-model"

    monkeypatch.setattr(whisper_workers.torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(whisper_workers, "WhisperModel", _create)

    logs = []
    sink = whisper_workers.logger.add(logs.append, diagnose=False)
    try:
        assert whisper_workers._load_whisper_model("base") == "cpu-model"
    finally:
        whisper_workers.logger.remove(sink)
    assert calls == [("base", "cuda", "float16"), ("base", "cpu", "int8")]
    warning = next(log for log in logs if "falling back to CPU" in log)
    assert warning.record["exception"].type is RuntimeError
    assert "Traceback" in warning
    assert "out of memory" in warning


def test_whisper_model_uses_cpu_when_cuda_is_unavailable(monkeypatch):
    calls = []
    monkeypatch.setattr(whisper_workers.torch.cuda, "is_available", lambda: False)
    monkeypatch.setattr(
        whisper_workers,
        "WhisperModel",
        lambda model_name, *, device, compute_type: calls.append((model_name, device, compute_type)) or "cpu-model",
    )

    assert whisper_workers._load_whisper_model("base") == "cpu-model"
    assert calls == [("base", "cpu", "int8")]


def test_whisper_actor_reads_cuda_device_from_faster_whisper(monkeypatch, tmp_path):
    import ctranslate2
    import tokenizers

    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
    tokenizer.save(str(tmp_path / "tokenizer.json"))
    config = _config()
    config.loader.local_whisper.model = str(tmp_path)
    monkeypatch.setattr("core.config.load_config", lambda: config)
    monkeypatch.setattr(whisper_workers.torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(ctranslate2.models, "Whisper", lambda path, *, device, **kwargs: SimpleNamespace(device=device))

    actor = whisper_workers.WhisperActor.__ray_metadata__.modified_class()

    assert isinstance(actor.model, whisper_workers.WhisperModel)
    assert actor.uses_gpu() is True


@pytest.mark.parametrize("cuda_loads", [True, False])
@pytest.mark.parametrize(
    "probe_error", [None, whisper_workers.ray.exceptions.RayActorError, whisper_workers.ray.exceptions.GetTimeoutError]
)
def test_whisper_pool_keeps_cuda_workers_and_replaces_cpu_fallback(monkeypatch, cuda_loads, probe_error):
    created = []
    killed = []
    devices = []
    actor_class = whisper_workers.WhisperActor.__ray_metadata__.modified_class

    def load_model(model_name, *, device, compute_type):
        devices.append(device)
        if device == "cuda" and not cuda_loads:
            raise RuntimeError("out of memory")
        return SimpleNamespace(model=SimpleNamespace(device=device))

    class RemoteActor:
        @staticmethod
        def options(**options):
            def start(**kwargs):
                actor = actor_class(**kwargs)
                handle = SimpleNamespace(uses_gpu=SimpleNamespace(remote=actor.uses_gpu))
                created.append((options["num_gpus"], handle))
                return handle

            return SimpleNamespace(remote=start)

    config = SimpleNamespace(
        loader=SimpleNamespace(
            local_whisper=SimpleNamespace(
                model="base",
                whisper_n_workers=2,
                whisper_num_gpus=0.25,
                whisper_concurrency_per_worker=1,
                whisper_timeout=3,
            )
        )
    )
    monkeypatch.setattr("core.config.load_config", lambda: config)
    monkeypatch.setattr(whisper_workers.torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(whisper_workers, "WhisperModel", load_model)
    monkeypatch.setattr(whisper_workers, "WhisperActor", RemoteActor)

    def available_resources():
        return {"GPU": 0.25 if not created else 0}

    def probe(result, *, timeout):
        assert timeout == 3
        if probe_error is not None:
            raise probe_error()
        return result

    monkeypatch.setattr(whisper_workers.ray, "available_resources", available_resources)
    monkeypatch.setattr(whisper_workers.ray, "get", probe)
    monkeypatch.setattr(whisper_workers.ray, "kill", lambda handle, **kwargs: killed.append((handle, kwargs)))

    pool = whisper_workers.WhisperPool.__ray_metadata__.modified_class()
    gpu_request, initial_worker = created[0]

    assert gpu_request == 0.25
    assert initial_worker.uses_gpu.remote() is cuda_loads
    cpu_request, second_worker = created[-1]
    assert cpu_request == 0
    if cuda_loads and probe_error is None:
        assert len(created) == 2
        assert killed == []
        assert [slot.worker for slot in pool.workers] == [initial_worker, second_worker]
    else:
        assert len(created) == 3
        assert killed == [(initial_worker, {"no_restart": True})]
        cpu_request, replacement = created[1]
        assert cpu_request == 0
        assert replacement.uses_gpu.remote() is False
        assert [slot.worker for slot in pool.workers] == [replacement, second_worker]


@pytest.mark.asyncio
@pytest.mark.parametrize("uses_cuda_after_restart", [True, False])
@pytest.mark.parametrize("language_detection", [False, True])
async def test_whisper_rechecks_device_after_worker_restart(monkeypatch, uses_cuda_after_restart, language_detection):
    config = _config()
    settings = config.loader.local_whisper
    settings.whisper_timeout = 3
    settings.whisper_concurrency_per_worker = 2
    settings.whisper_n_workers = 1
    settings.whisper_max_task_retry = 0
    settings.whisper_retry_base_delay = 0
    monkeypatch.setattr("core.config.load_config", lambda: config)
    monkeypatch.setattr(whisper_workers.ray, "available_resources", lambda: {"GPU": 0.25})
    monkeypatch.setattr(whisper_workers.ray, "get", lambda result, *, timeout: result)

    actor_class = whisper_workers.WhisperActor.__ray_metadata__.modified_class
    actor = object.__new__(actor_class)
    actor.using_gpu = True
    actor.logger = whisper_workers.logger
    actor.model = SimpleNamespace(transcribe=lambda path: ([SimpleNamespace(text="hello")], None))

    async def run_inline(callback):
        return callback()

    monkeypatch.setattr(whisper_workers.asyncio, "to_thread", run_inline)

    async def detect(*args, require_gpu=False):
        return None if require_gpu and not actor.uses_gpu() else "en"

    method = "detect_language" if language_detection else "transcribe"
    expected = "en" if language_detection else "hello"
    primary = SimpleNamespace(uses_gpu=SimpleNamespace(remote=actor.uses_gpu))
    setattr(primary, method, SimpleNamespace(remote=detect if language_detection else actor.transcribe))
    cpu_call = AsyncMock(return_value=expected)
    replacement = SimpleNamespace(**{method: SimpleNamespace(remote=cpu_call)})
    reservations = []
    killed = []

    def options(**options):
        def start(*, force_cpu=False):
            reservations.append((options["num_gpus"], force_cpu))
            return replacement if force_cpu else primary

        return SimpleNamespace(remote=start)

    async def await_result(submit, **kwargs):
        result = await submit()
        await asyncio.sleep(0)
        if result is None and killed:
            raise whisper_workers.ServiceUnavailableError("The previous worker was replaced")
        return result

    monkeypatch.setattr(whisper_workers.WhisperActor, "options", options)
    monkeypatch.setattr(whisper_workers.ray, "kill", lambda worker, **kwargs: killed.append((worker, kwargs)))
    monkeypatch.setattr(whisper_workers, "call_ray_actor_method_with_timeout", await_result)

    if language_detection:
        owner = whisper_workers.WhisperLanguageDetector.__ray_metadata__.modified_class()
    else:
        owner = whisper_workers.WhisperPool.__ray_metadata__.modified_class()
    actor.using_gpu = uses_cuda_after_restart

    call = getattr(owner, method)
    results = await asyncio.wait_for(asyncio.gather(call("audio.wav"), call("audio.wav")), timeout=2)
    assert results == [expected, expected]
    if uses_cuda_after_restart:
        assert reservations == [(0.25, False)]
        assert killed == []
        cpu_call.assert_not_called()
    else:
        assert reservations == [(0.25, False), (0, True)]
        assert killed == [(primary, {"no_restart": True})]
        assert cpu_call.await_count == 2


async def test_language_detection_decodes_only_its_sample(monkeypatch, tmp_path):
    """A long video's whole audio track is not decoded to detect its language."""
    import pydub

    decoded: list[dict] = []

    class _Sound:
        def __getitem__(self, _slice):
            return self

        def export(self, path, format):
            Path(path).write_bytes(b"RIFF")

    def from_file(path, **kwargs):
        decoded.append(kwargs)
        return _Sound()

    monkeypatch.setattr(pydub.AudioSegment, "from_file", staticmethod(from_file))
    actor_class = whisper_workers.WhisperActor.__ray_metadata__.modified_class
    actor = actor_class.__new__(actor_class)
    actor.logger = SimpleNamespace(info=lambda *a, **k: None, exception=lambda *a, **k: None)
    actor.model = SimpleNamespace(transcribe=lambda *a, **k: ([], SimpleNamespace(language="fr")))
    video = tmp_path / "talk.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    assert await actor._detect_local_language(video, "en", 30_000) == "fr"
    assert decoded == [{"duration": 30.0}]


@pytest.mark.asyncio
async def test_an_upload_the_gpu_detector_cannot_read_leaves_it_on_the_gpu(monkeypatch):
    """A store outage is the read's error: not the fallback language, and not taken for a missing GPU."""
    from contextlib import asynccontextmanager

    from core.models.document import PooledFile
    from core.utils.exceptions import ObjectStoreUnavailableError

    config = _config()
    config.loader.local_whisper.whisper_timeout = 3
    config.loader.local_whisper.whisper_concurrency_per_worker = 1
    monkeypatch.setattr("core.config.load_config", lambda: config)
    monkeypatch.setattr(whisper_workers.ray, "available_resources", lambda: {"GPU": 0.25})
    monkeypatch.setattr(whisper_workers.ray, "get", lambda result, *, timeout: result)

    @asynccontextmanager
    async def unreadable(_file):
        raise ObjectStoreUnavailableError("store down")
        yield  # pragma: no cover

    monkeypatch.setattr(whisper_workers, "local_path", unreadable)
    actor_class = whisper_workers.WhisperActor.__ray_metadata__.modified_class
    actor = object.__new__(actor_class)
    actor.using_gpu = True
    actor.logger = whisper_workers.logger
    primary = SimpleNamespace(
        uses_gpu=SimpleNamespace(remote=actor.uses_gpu),
        detect_language=SimpleNamespace(remote=actor.detect_language),
    )
    reservations: list[float] = []
    killed: list = []

    def options(**options):
        def start(*, force_cpu=False):
            reservations.append(options["num_gpus"])
            return primary

        return SimpleNamespace(remote=start)

    async def await_result(submit, **kwargs):
        return await submit()

    monkeypatch.setattr(whisper_workers.WhisperActor, "options", options)
    monkeypatch.setattr(whisper_workers.ray, "kill", lambda worker, **kwargs: killed.append(worker))
    monkeypatch.setattr(whisper_workers, "call_ray_actor_method_with_timeout", await_result)
    detector = whisper_workers.WhisperLanguageDetector.__ray_metadata__.modified_class()

    with pytest.raises(ObjectStoreUnavailableError):
        await detector.detect_language(PooledFile("/node-a/talk.mp3", "uploads/talk.mp3"), "en")
    assert killed == [] and reservations == [0.25]
