from __future__ import annotations

from types import SimpleNamespace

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
        assert pool.workers == [initial_worker, second_worker]
    else:
        assert len(created) == 3
        assert killed == [(initial_worker, {"no_restart": True})]
        cpu_request, replacement = created[1]
        assert cpu_request == 0
        assert replacement.uses_gpu.remote() is False
        assert pool.workers == [replacement, second_worker]
