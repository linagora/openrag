"""``POST /queue/fail-unserved``: failing the queue jobs a Ray backend will never run (IDX_03, rollback)."""

from __future__ import annotations

from api.dependencies.auth import require_admin
from api.error_handlers import register_error_handlers
from api.routers.admin.jobs import router as jobs_router
from di.providers import get_config, get_job_service
from fastapi import FastAPI
from fastapi.testclient import TestClient


class _Settings:
    class loader:  # noqa: N801 - mirrors the config object's shape
        indexing_backend = "ray"


class _Service:
    def __init__(self, failed: int) -> None:
        self.failed = failed
        self.calls = 0

    async def fail_unserved_queue_jobs(self) -> int:
        self.calls += 1
        return self.failed


def _client(service: _Service, backend: str) -> TestClient:
    settings = _Settings()
    settings.loader = type("loader", (), {"indexing_backend": backend})
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(jobs_router, prefix="/queue")
    app.dependency_overrides[require_admin] = lambda: object()
    app.dependency_overrides[get_job_service] = lambda: service
    app.dependency_overrides[get_config] = lambda: settings
    return TestClient(app)


def test_it_fails_the_waiting_jobs_and_reports_how_many_with_the_ray_backend():
    service = _Service(failed=3)

    response = _client(service, "ray").post("/queue/fail-unserved")

    assert (response.status_code, response.json(), service.calls) == (200, {"failed": 3}, 1)


def test_it_refuses_while_the_backend_is_the_queue():
    service = _Service(failed=3)

    response = _client(service, "queue").post("/queue/fail-unserved")

    assert response.status_code == 409
    assert service.calls == 0
