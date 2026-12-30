"""Which metrics backend a process records through (``_dual_backend.use_ray_backend``)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import ray
from core.observability import _dual_backend


@pytest.fixture(autouse=True)
def _fresh_answer():
    _dual_backend.use_ray_backend.cache_clear()
    yield
    _dual_backend.use_ray_backend.cache_clear()


def test_a_process_ray_is_not_connected_in_does_not_start_ray(monkeypatch):
    """Asking Ray's context there would start a local Ray instance: it is never asked."""
    asked = []
    monkeypatch.setattr(ray, "is_initialized", lambda: False)
    monkeypatch.setattr(ray, "get_runtime_context", lambda: asked.append(True))

    assert _dual_backend.use_ray_backend() is False
    # Checked apart: use_ray_backend swallows any error the context raises.
    assert asked == []


@pytest.mark.parametrize(("actor_id", "expected"), [("an-actor", True), (None, False)])
def test_a_process_ray_is_connected_in_records_through_ray_only_in_an_actor(monkeypatch, actor_id, expected):
    monkeypatch.setattr(ray, "is_initialized", lambda: True)
    monkeypatch.setattr(ray, "get_runtime_context", lambda: SimpleNamespace(get_actor_id=lambda: actor_id))

    assert _dual_backend.use_ray_backend() is expected
