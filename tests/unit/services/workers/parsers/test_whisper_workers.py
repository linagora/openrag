from __future__ import annotations

from types import SimpleNamespace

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

    assert whisper_workers._load_whisper_model("base") == "cpu-model"
    assert calls == [("base", "cuda", "float16"), ("base", "cpu", "int8")]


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


def test_whisper_pool_replaces_cpu_fallback_actor_without_gpu(monkeypatch):
    created = []
    killed = []

    class Method:
        def remote(self):
            return "gpu-check"

    class Handle:
        def __init__(self, force_cpu):
            self.force_cpu = force_cpu
            self.uses_gpu = SimpleNamespace(remote=Method().remote)

    class RemoteActor:
        @staticmethod
        def options(**options):
            return SimpleNamespace(
                remote=lambda **kwargs: created.append((options, kwargs)) or Handle(kwargs.get("force_cpu", False))
            )

    config = SimpleNamespace(
        loader=SimpleNamespace(
            local_whisper=SimpleNamespace(whisper_n_workers=1, whisper_num_gpus=0.25, whisper_concurrency_per_worker=1)
        )
    )
    monkeypatch.setattr(whisper_workers, "WhisperActor", RemoteActor)
    monkeypatch.setattr(whisper_workers.ray, "get", lambda _ref: False)
    monkeypatch.setattr(whisper_workers.ray, "kill", lambda handle, **kwargs: killed.append((handle, kwargs)))
    monkeypatch.setattr(
        whisper_workers,
        "whisper_actor_options",
        lambda _config: {"num_gpus": 0.25, "max_restarts": 5, "max_concurrency": 1},
    )
    monkeypatch.setattr("core.config.load_config", lambda: config)

    pool = whisper_workers.WhisperPool.__ray_metadata__.modified_class()

    assert len(killed) == 1
    assert killed[0][1] == {"no_restart": True}
    assert created[-1][0]["num_gpus"] == 0
    assert created[-1][1] == {"force_cpu": True}
    assert len(pool.workers) == 1
