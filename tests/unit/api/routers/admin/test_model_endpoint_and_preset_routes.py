from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from api.dependencies.auth import require_admin
from api.routers.admin import model_endpoints, presets
from di.providers import get_config, get_model_endpoint_service, get_preset_service
from fastapi import FastAPI


def _model_endpoint_row(**overrides: Any) -> dict[str, Any]:
    """Build a model endpoint response row for router tests."""
    row = {
        "name": "default",
        "model_type": "llm",
        "endpoint": "http://llm:8000/v1",
        "model_name": "mistral",
        "batch_size": 32,
        "timeout": 30.0,
        "extra": {},
        "is_default": True,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    row.update(overrides)
    return row


def _preset_row(**overrides: Any) -> dict[str, Any]:
    """Build a preset response row for router tests."""
    row = {
        "name": "default",
        "preset_type": "retrieval",
        "config": {"top_k": 50},
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    row.update(overrides)
    return row


class FakeModelEndpointService:
    """Fake model endpoint service that records router calls."""

    def __init__(self) -> None:
        """Initialize the call log."""
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.endpoint_extra: dict[str, Any] = {}
        self.endpoint_model_name: str | None = "mistral"
        self.endpoint_timeout = 30.0
        # `used_by_partitions` per (name, model_type), as usage_counts reports it.
        self.usage: dict[tuple[str, str], int] = {}

    async def create_model_endpoint(self, row: Any) -> dict[str, Any]:
        """Record endpoint creation (from a ModelEndpointRow) and echo a row."""
        payload = row.model_dump(exclude={"created_at", "updated_at"})
        self.calls.append(("create", payload))
        return _model_endpoint_row(**payload)

    async def indexed_file_usage(self, name: str, model_type: str) -> list[dict[str, Any]]:
        """Record the usage lookup and echo two partitions' worth of files."""
        self.calls.append(("indexed_file_usage", {"name": name, "model_type": model_type}))
        return [{"partition": "docs", "file_count": 31}, {"partition": "test_ah", "file_count": 11}]

    async def list_model_endpoints(self, model_type: str | None = None) -> list[dict[str, Any]]:
        """Record endpoint listing with the optional type filter."""
        self.calls.append(("list", {"model_type": model_type}))
        return [_model_endpoint_row(model_type=model_type or "llm")]

    async def get_model_endpoint(self, name: str, model_type: str) -> Any:
        """Record a single endpoint lookup."""
        from core.config.model_endpoints import ModelEndpointRow

        self.calls.append(("get", {"name": name, "model_type": model_type}))
        return ModelEndpointRow(
            **_model_endpoint_row(
                name=name,
                model_type=model_type,
                model_name=self.endpoint_model_name,
                timeout=self.endpoint_timeout,
                extra=self.endpoint_extra,
            )
        )

    async def update_model_endpoint(
        self,
        name: str,
        model_type: str,
        *,
        acknowledge_indexed_data: bool = False,
        **fields: Any,
    ) -> dict[str, Any]:
        """Record endpoint updates and echo the merged response row."""
        if model_type == "embedder" and isinstance(fields.get("extra"), dict):
            from core.config.model_endpoints import validate_embedder_extra_update
            from core.utils.exceptions import ValidationError

            try:
                validate_embedder_extra_update(fields["extra"], self.endpoint_extra)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        recorded = {"name": name, "model_type": model_type, **fields}
        if acknowledge_indexed_data:
            recorded["acknowledge_indexed_data"] = True
        self.calls.append(("update", recorded))
        return _model_endpoint_row(**{"name": name, "model_type": model_type, **fields})

    async def delete_model_endpoint(self, name: str, model_type: str) -> None:
        """Record endpoint deletion."""
        self.calls.append(("delete", {"name": name, "model_type": model_type}))

    async def set_default(self, model_type: str, name: str) -> None:
        """Record default promotion."""
        self.calls.append(("set_default", {"name": name, "model_type": model_type}))

    async def with_partition_usage(self, row: Any) -> dict[str, Any]:
        """Annotate a row with its partition count, as the real service does."""
        data = row.model_dump() if hasattr(row, "model_dump") else dict(row)
        return {**data, "used_by_partitions": self.usage.get((data["name"], data["model_type"]), 0)}

    async def validate_endpoint(
        self,
        url: str,
        model_name: str | None = None,
        *,
        api_key: str | None = None,
        model_type: str | None = None,
        timeout: float | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record endpoint validation."""
        payload = {"url": url, "model_type": model_type, "model_name": model_name, "api_key": api_key}
        if timeout is not None:
            payload["timeout"] = timeout
        if extra is not None:
            payload["extra"] = extra
        self.calls.append(("validate", payload))
        return {
            "reachable": True,
            "model_found": True,
            "models_served": ["mistral"],
            "transcription_supported": model_type == "stt",
            "detail": None,
        }


class FakePresetService:
    """Fake preset service that records router calls."""

    def __init__(self) -> None:
        """Initialize the call log."""
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def create_preset(self, name: str, preset_type: str, config: dict[str, Any]) -> dict[str, Any]:
        """Record preset creation (from unpacked kwargs) and echo a row."""
        payload = {"name": name, "preset_type": preset_type, "config": config}
        self.calls.append(("create", payload))
        return _preset_row(**payload)

    async def list_presets(self, preset_type: str | None = None) -> list[dict[str, Any]]:
        """Record preset listing with the optional type filter."""
        self.calls.append(("list", {"preset_type": preset_type}))
        return [_preset_row(preset_type=preset_type or "retrieval")]

    async def get_preset(self, name: str, preset_type: str) -> dict[str, Any]:
        """Record a single preset lookup."""
        self.calls.append(("get", {"name": name, "preset_type": preset_type}))
        return _preset_row(name=name, preset_type=preset_type)

    async def update_preset(self, name: str, preset_type: str, **fields: Any) -> dict[str, Any]:
        """Record preset updates and echo the merged response row."""
        self.calls.append(("update", {"name": name, "preset_type": preset_type, **fields}))
        return _preset_row(**{"name": name, "preset_type": preset_type, **fields})

    async def delete_preset(self, name: str, preset_type: str) -> None:
        """Record preset deletion."""
        self.calls.append(("delete", {"name": name, "preset_type": preset_type}))


# What the routes read from the config: the LLM token-budget fallbacks the
# endpoint responses report, and the top_n default /presets/options reports.
_ROUTE_CONFIG = SimpleNamespace(
    reranker=SimpleNamespace(top_k=10),
    llm_context=SimpleNamespace(max_llm_context_size=8192, max_output_tokens=1024),
)


def _build_app(
    *,
    model_service: FakeModelEndpointService | None = None,
    preset_service: FakePresetService | None = None,
) -> FastAPI:
    """Build a small app with the model endpoint and preset routers and fake dependencies."""
    app = FastAPI()
    app.include_router(model_endpoints.router, prefix="/model-endpoints")
    app.include_router(presets.router, prefix="/presets")
    app.dependency_overrides[require_admin] = lambda: {"id": "admin", "is_admin": True}
    app.dependency_overrides[get_config] = lambda: _ROUTE_CONFIG
    if model_service is not None:
        app.dependency_overrides[get_model_endpoint_service] = lambda: model_service
    if preset_service is not None:
        app.dependency_overrides[get_preset_service] = lambda: preset_service
    return app


@pytest.mark.asyncio
async def test_create_model_endpoint_normalizes_payload(async_client_factory):
    """Model endpoint creation should pass normalized schema data to the service."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/",
            json={
                "name": " default ",
                "model_type": "llm",
                "endpoint": " http://llm:8000/v1/ ",
                "model_name": "mistral",
            },
        )

    assert response.status_code == 201
    assert model_service.calls == [
        (
            "create",
            {
                "name": "default",
                "model_type": "llm",
                "endpoint": "http://llm:8000/v1",
                "model_name": "mistral",
                "batch_size": 32,
                "timeout": 30.0,
                "extra": {},
                "is_default": False,
                "vector_field": None,
            },
        )
    ]


@pytest.mark.parametrize(
    "bad_setting",
    [
        {"extra": {"embed_concurrency": "4"}},
        {"extra": {"embed_concurrency": 1.5}},
        {"extra": {"embed_concurrency": 1.0}},
        {"extra": {"embed_concurrency": True}},
        {"extra": {"embed_concurrency": False}},
        {"extra": {"embed_concurrency": 0}},
        {"extra": {"embed_concurrency": -3}},
        {"extra": {"batch_size": "4"}},
        {"extra": {"batch_size": 1.5}},
        {"extra": {"batch_size": 1.0}},
        {"extra": {"batch_size": True}},
        {"extra": {"batch_size": False}},
        {"extra": {"batch_size": 0}},
        {"extra": {"batch_size": -3}},
        {"batch_size": "4"},
        {"batch_size": 1.5},
        {"batch_size": 1.0},
        {"batch_size": True},
        {"batch_size": False},
        {"batch_size": 0},
        {"batch_size": -3},
    ],
)
@pytest.mark.asyncio
async def test_create_embedder_rejects_invalid_batching_settings(async_client_factory, bad_setting):
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    payload = {
        "name": "embed-a",
        "model_type": "embedder",
        "endpoint": "http://embedder:8000/v1",
        **bad_setting,
    }

    async with async_client_factory(app) as client:
        response = await client.post("/model-endpoints/", json=payload)

    assert response.status_code == 422
    assert model_service.calls == []


@pytest.mark.parametrize("model_type", ["stt", "llm", "vlm", "reranker"])
@pytest.mark.asyncio
async def test_non_embedder_create_and_update_coerce_batch_size(async_client_factory, model_type, monkeypatch):
    async def no_prime():
        return None

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", no_prime)
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    async with async_client_factory(app) as client:
        created = await client.post(
            "/model-endpoints/",
            json={
                "name": "endpoint",
                "model_type": model_type,
                "endpoint": "http://host/v1",
                "model_name": "model",
                "batch_size": "8",
            },
        )
        updated = await client.put(f"/model-endpoints/{model_type}/endpoint", json={"batch_size": "8"})

    assert created.status_code == 201
    assert updated.status_code == 200
    for operation, fields in model_service.calls:
        if operation in ("create", "update"):
            assert fields["batch_size"] == 8
            assert type(fields["batch_size"]) is int


@pytest.mark.asyncio
async def test_embedder_create_and_update_accept_positive_integer_batch_size(async_client_factory):
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    async with async_client_factory(app) as client:
        created = await client.post(
            "/model-endpoints/",
            json={"name": "embed-a", "model_type": "embedder", "endpoint": "http://host", "batch_size": 8},
        )
        updated = await client.put("/model-endpoints/embedder/embed-a", json={"batch_size": 8})
    assert created.status_code == 201
    assert updated.status_code == 200
    assert [fields["batch_size"] for op, fields in model_service.calls if op in ("create", "update")] == [8, 8]


@pytest.mark.parametrize(
    ("saved_extra", "submitted_extra", "timeout"),
    [
        ({"embed_concurrency": 0}, {"embed_concurrency": 0}, 60),
        (
            {"embed_concurrency": 0, "api_key": "old-key"},
            {"embed_concurrency": 0, "api_key": "rotated-key"},
            None,
        ),
        ({"batch_size": 0}, {"batch_size": 0}, None),
    ],
)
@pytest.mark.asyncio
async def test_update_embedder_allows_unchanged_legacy_batching_value(
    async_client_factory, saved_extra, submitted_extra, timeout
):
    """A full-form update may resubmit a legacy value without changing it."""
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    model_service.endpoint_extra = saved_extra
    app = _build_app(model_service=model_service)
    register_error_handlers(app)
    payload = {"extra": submitted_extra}
    if timeout is not None:
        payload["timeout"] = timeout

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/embedder/embed-a", json=payload)

    assert response.status_code == 200
    update = next(fields for name, fields in model_service.calls if name == "update")
    assert update["extra"] == submitted_extra
    assert update["extra"] is not saved_extra


@pytest.mark.parametrize(
    ("saved_extra", "submitted_extra"),
    [
        ({"embed_concurrency": 0}, {"embed_concurrency": -1}),
        ({"embed_concurrency": 0}, {"embed_concurrency": False}),
        ({"embed_concurrency": 1}, {"embed_concurrency": True}),
        ({"embed_concurrency": False}, {"embed_concurrency": 0}),
        (
            {"embed_concurrency": 0, "batch_size": 8},
            {"embed_concurrency": 0, "batch_size": 0},
        ),
        ({"batch_size": 0}, {"batch_size": -1}),
        ({"batch_size": 4}, {"batch_size": 0}),
    ],
)
@pytest.mark.asyncio
async def test_update_embedder_rejects_changed_or_new_invalid_legacy_batching_value(
    async_client_factory, saved_extra, submitted_extra
):
    """The unchanged-value exception cannot be used to introduce invalid data."""
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    model_service.endpoint_extra = saved_extra
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.put(
            "/model-endpoints/embedder/embed-a",
            json={"extra": submitted_extra},
        )

    assert response.status_code == 422
    assert model_service.calls == []


@pytest.mark.asyncio
async def test_update_embedder_can_correct_legacy_batching_value(async_client_factory):
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    model_service.endpoint_extra = {"embed_concurrency": 0}
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.put(
            "/model-endpoints/embedder/embed-a",
            json={"extra": {"embed_concurrency": 4}},
        )

    assert response.status_code == 200
    update = next(fields for name, fields in model_service.calls if name == "update")
    assert update["extra"] == {"embed_concurrency": 4}


@pytest.mark.asyncio
async def test_update_embedder_omitting_extra_does_not_reload_or_rewrite_it(async_client_factory):
    model_service = FakeModelEndpointService()
    model_service.endpoint_extra = {"embed_concurrency": 0}
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/embedder/embed-a", json={"timeout": 60})

    assert response.status_code == 200
    update = next(fields for name, fields in model_service.calls if name == "update")
    assert "extra" not in update


@pytest.mark.asyncio
async def test_indexed_usage_totals_files_across_partitions(async_client_factory):
    """The confirmation needs a real number, so the route sums what it returns."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.get("/model-endpoints/embedder/qwen/indexed-usage")

    assert response.status_code == 200
    assert response.json() == {
        "partitions": [
            {"partition": "docs", "file_count": 31},
            {"partition": "test_ah", "file_count": 11},
        ],
        "total_files": 42,
    }


@pytest.mark.asyncio
async def test_indexed_usage_is_empty_for_types_that_store_no_vectors(async_client_factory):
    """Repointing a reranker or an LLM strands nothing — don't query for it."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.get("/model-endpoints/llm/default/indexed-usage")

    assert response.status_code == 200
    assert response.json() == {"partitions": [], "total_files": 0}
    assert [c for c, _ in model_service.calls] == []


@pytest.mark.asyncio
async def test_update_model_endpoint_forwards_only_provided_fields(async_client_factory):
    """Model endpoint updates should exclude omitted fields."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.put(
            "/model-endpoints/llm/default",
            json={"endpoint": "http://llm-next:8000/v1", "timeout": 60},
        )

    assert response.status_code == 200
    assert model_service.calls == [
        (
            "update",
            {
                "name": "default",
                "model_type": "llm",
                "endpoint": "http://llm-next:8000/v1",
                "timeout": 60.0,
            },
        )
    ]


@pytest.mark.parametrize(
    "bad_setting",
    [
        {"extra": {"embed_concurrency": "4"}},
        {"extra": {"embed_concurrency": 1.5}},
        {"extra": {"embed_concurrency": True}},
        {"extra": {"embed_concurrency": False}},
        {"extra": {"embed_concurrency": 0}},
        {"extra": {"embed_concurrency": -3}},
        {"extra": {"batch_size": "4"}},
        {"extra": {"batch_size": 1.5}},
        {"extra": {"batch_size": True}},
        {"extra": {"batch_size": False}},
        {"extra": {"batch_size": 0}},
        {"extra": {"batch_size": -3}},
        {"batch_size": "4"},
        {"batch_size": 1.5},
        {"batch_size": True},
        {"batch_size": False},
        {"batch_size": 0},
        {"batch_size": -3},
    ],
)
@pytest.mark.asyncio
async def test_update_embedder_rejects_invalid_batching_settings(async_client_factory, bad_setting):
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/embedder/embed-a", json=bad_setting)

    assert response.status_code == 422
    assert not any(name == "update" for name, _ in model_service.calls)


@pytest.mark.parametrize(
    "bad_setting",
    [{"extra": {key: value}} for key in ("embed_concurrency", "batch_size") for value in (1.0,)]
    + [{"batch_size": 1.0}],
)
@pytest.mark.asyncio
async def test_update_embedder_rejects_float_batching_values(async_client_factory, bad_setting):
    """Even historically clamped float values remain invalid on new writes."""
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/embedder/embed-a", json=bad_setting)

    assert response.status_code == 422
    assert not any(name == "update" for name, _ in model_service.calls)


@pytest.mark.asyncio
async def test_update_model_endpoint_forwards_the_indexed_data_acknowledgement(async_client_factory):
    """The acknowledgement is a service argument, never a column to write."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.put(
            "/model-endpoints/embedder/default",
            json={"model_name": "bge-m3", "acknowledge_indexed_data": True},
        )

    assert response.status_code == 200
    assert model_service.calls == [
        (
            "update",
            {"name": "default", "model_type": "embedder", "model_name": "bge-m3", "acknowledge_indexed_data": True},
        )
    ]


@pytest.mark.asyncio
async def test_update_model_endpoint_rejects_an_acknowledgement_with_nothing_to_update(async_client_factory):
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/embedder/default", json={"acknowledge_indexed_data": True})

    assert response.status_code == 422
    assert model_service.calls == []


@pytest.mark.asyncio
async def test_update_model_endpoint_maps_name_to_new_name(async_client_factory):
    """Model endpoint rename should use the service rename field."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.put(
            "/model-endpoints/llm/default",
            json={"name": "mistral-small"},
        )

    assert response.status_code == 200
    assert model_service.calls == [
        (
            "update",
            {
                "name": "default",
                "model_type": "llm",
                "new_name": "mistral-small",
            },
        )
    ]


@pytest.mark.asyncio
async def test_model_endpoint_read_responses_hide_stored_api_key(async_client_factory):
    model_service = FakeModelEndpointService()
    model_service.endpoint_extra = {
        "implementation": "vllm",
        "api_key": "secret-token",
        "temperature": 0.2,
    }
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.get("/model-endpoints/llm/default")

    assert response.status_code == 200
    payload = response.json()
    assert "secret-token" not in response.text
    assert payload["has_api_key"] is True
    assert payload["extra"] == {"api_key": "sec********", "implementation": "vllm", "temperature": 0.2}


@pytest.mark.asyncio
async def test_model_endpoint_reveal_api_key_returns_stored_secret(async_client_factory, monkeypatch):
    model_service = FakeModelEndpointService()
    model_service.endpoint_extra = {"api_key": "secret-token", "implementation": "vllm"}
    app = _build_app(model_service=model_service)
    logs: list[tuple[dict[str, Any], str]] = []

    class FakeLogger:
        def __init__(self, context: dict[str, Any] | None = None) -> None:
            self.context = context or {}

        def bind(self, **kwargs: Any) -> FakeLogger:
            return FakeLogger({**self.context, **kwargs})

        def info(self, message: str) -> None:
            logs.append((self.context, message))

    monkeypatch.setattr(model_endpoints, "logger", FakeLogger())

    async with async_client_factory(app) as client:
        response = await client.post("/model-endpoints/llm/default/reveal-api-key")

    assert response.status_code == 200
    assert response.json() == {"api_key": "secret-token"}
    assert logs == [
        (
            {"model_type": "llm", "name": "default", "has_api_key": True},
            "Model endpoint API key revealed.",
        )
    ]


@pytest.mark.asyncio
async def test_validate_model_endpoint_uses_route_identity(async_client_factory):
    """Endpoint validation should resolve route identity before probing."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post("/model-endpoints/llm/default/validate")

    assert response.status_code == 200
    assert response.json()["reachable"] is True
    assert model_service.calls == [
        ("get", {"name": "default", "model_type": "llm"}),
        (
            "validate",
            {
                "url": "http://llm:8000/v1",
                "model_type": "llm",
                "model_name": "mistral",
                "api_key": None,
                "timeout": 30.0,
            },
        ),
    ]


@pytest.mark.asyncio
async def test_validate_model_endpoint_uses_stored_api_key(async_client_factory):
    """Endpoint validation should authenticate with the stored endpoint key."""
    model_service = FakeModelEndpointService()
    model_service.endpoint_extra = {"api_key": "secret-token"}
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post("/model-endpoints/llm/default/validate")

    assert response.status_code == 200
    assert model_service.calls == [
        ("get", {"name": "default", "model_type": "llm"}),
        (
            "validate",
            {
                "url": "http://llm:8000/v1",
                "model_type": "llm",
                "model_name": "mistral",
                "api_key": "secret-token",
                "timeout": 30.0,
            },
        ),
    ]


@pytest.mark.asyncio
async def test_validate_stored_reranker_forwards_implementation(async_client_factory):
    model_service = FakeModelEndpointService()
    model_service.endpoint_model_name = "jina-reranker-v2"
    model_service.endpoint_extra = {"implementation": "openai"}
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post("/model-endpoints/reranker/jina/validate")

    assert response.status_code == 200
    assert model_service.calls == [
        ("get", {"name": "jina", "model_type": "reranker"}),
        (
            "validate",
            {
                "url": "http://llm:8000/v1",
                "model_type": "reranker",
                "model_name": "jina-reranker-v2",
                "api_key": None,
                "timeout": 30.0,
                "extra": {"implementation": "openai"},
            },
        ),
    ]


@pytest.mark.asyncio
async def test_validate_stored_stt_endpoint_forwards_request_options(async_client_factory):
    model_service = FakeModelEndpointService()
    model_service.endpoint_model_name = "moss-transcribe-diarize"
    model_service.endpoint_extra = {
        "api_key": "secret-token",
        "language": "fr",
        "response_format": "json",
    }
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post("/model-endpoints/stt/moss/validate")

    assert response.status_code == 200
    assert model_service.calls == [
        ("get", {"name": "moss", "model_type": "stt"}),
        (
            "validate",
            {
                "url": "http://llm:8000/v1",
                "model_type": "stt",
                "model_name": "moss-transcribe-diarize",
                "api_key": "secret-token",
                "timeout": 30.0,
                "extra": {
                    "api_key": "secret-token",
                    "language": "fr",
                    "response_format": "json",
                },
            },
        ),
    ]


@pytest.mark.asyncio
async def test_validate_endpoint_draft_forwards_body_without_lookup(async_client_factory):
    """The draft-validate route probes arbitrary *unsaved* values: it forwards the
    request body straight to the service with no prior endpoint lookup/persist."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/validate",
            json={
                "endpoint": "http://candidate:8000/v1",
                "model_type": "stt",
                "model_name": "mistral-small",
                "api_key": "draft-key",
                "timeout": 900,
                "extra": {"language": "fr", "response_format": "json"},
            },
        )

    assert response.status_code == 200
    assert response.json()["reachable"] is True
    assert model_service.calls == [
        (
            "validate",
            {
                "url": "http://candidate:8000/v1",
                "model_type": "stt",
                "model_name": "mistral-small",
                "api_key": "draft-key",
                "timeout": 900.0,
                "extra": {"language": "fr", "response_format": "json"},
            },
        ),
    ]


@pytest.mark.asyncio
async def test_validate_reranker_draft_forwards_implementation(async_client_factory):
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/validate",
            json={
                "endpoint": "http://reranker:8000/v1",
                "model_type": "reranker",
                "model_name": "jina-reranker-v2",
                "extra": {"implementation": "openai"},
            },
        )

    assert response.status_code == 200
    assert model_service.calls == [
        (
            "validate",
            {
                "url": "http://reranker:8000/v1",
                "model_type": "reranker",
                "model_name": "jina-reranker-v2",
                "api_key": None,
                "extra": {"implementation": "openai"},
            },
        ),
    ]


@pytest.mark.asyncio
async def test_validate_endpoint_draft_uses_api_key_from_stt_extra(async_client_factory):
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/validate",
            json={
                "endpoint": "http://candidate:8000/v1",
                "model_type": "stt",
                "model_name": "moss-transcribe-diarize",
                "extra": {"api_key": "extra-key"},
            },
        )

    assert response.status_code == 200
    assert model_service.calls == [
        (
            "validate",
            {
                "url": "http://candidate:8000/v1",
                "model_type": "stt",
                "model_name": "moss-transcribe-diarize",
                "api_key": "extra-key",
                "extra": {"api_key": "extra-key"},
            },
        ),
    ]


@pytest.mark.asyncio
async def test_validate_endpoint_draft_can_reuse_stored_api_key(async_client_factory):
    model_service = FakeModelEndpointService()
    model_service.endpoint_extra = {"api_key": "secret-token"}
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/validate",
            json={
                "endpoint": "http://llm:8000/v1/",
                "model_name": "mistral-small",
                "stored_api_key_model_type": "llm",
                "stored_api_key_name": "default",
            },
        )

    assert response.status_code == 200
    assert model_service.calls == [
        ("get", {"name": "default", "model_type": "llm"}),
        (
            "validate",
            {"url": "http://llm:8000/v1", "model_type": None, "model_name": "mistral-small", "api_key": "secret-token"},
        ),
    ]


@pytest.mark.asyncio
async def test_validate_endpoint_draft_rejects_stored_key_for_different_endpoint(async_client_factory):
    model_service = FakeModelEndpointService()
    model_service.endpoint_extra = {"api_key": "secret-token"}
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/validate",
            json={
                "endpoint": "http://candidate:8000/v1",
                "model_name": "mistral-small",
                "stored_api_key_model_type": "llm",
                "stored_api_key_name": "default",
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Stored API key can only be reused with its saved endpoint URL."
    assert model_service.calls == [
        ("get", {"name": "default", "model_type": "llm"}),
    ]


@pytest.mark.asyncio
async def test_validate_endpoint_draft_defaults_optional_fields(async_client_factory):
    """``model_name`` and ``api_key`` are optional in the draft body."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/validate",
            json={"endpoint": "http://candidate:8000/v1"},
        )

    assert response.status_code == 200
    assert model_service.calls == [
        ("validate", {"url": "http://candidate:8000/v1", "model_type": None, "model_name": None, "api_key": None}),
    ]


@pytest.mark.asyncio
async def test_set_default_model_endpoint_returns_promoted_endpoint(async_client_factory):
    """Default promotion should return the promoted endpoint row."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.post("/model-endpoints/llm/default/set-default")

    assert response.status_code == 200
    assert response.json()["is_default"] is True
    assert model_service.calls == [
        ("set_default", {"name": "default", "model_type": "llm"}),
        ("get", {"name": "default", "model_type": "llm"}),
    ]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/model-endpoints/embedder/jina", None),
        (
            "POST",
            "/model-endpoints/",
            {"name": "jina", "model_type": "embedder", "endpoint": "http://jina:8000/v1", "model_name": "jina-v3"},
        ),
        ("PUT", "/model-endpoints/embedder/jina", {"batch_size": 16}),
        ("POST", "/model-endpoints/embedder/jina/set-default", None),
    ],
)
@pytest.mark.asyncio
async def test_every_route_returning_an_endpoint_reports_its_partition_count(async_client_factory, method, path, body):
    """The list is not the only view of an endpoint: one read or written alone
    must not read as unused because only the list filled in the count."""
    model_service = FakeModelEndpointService()
    model_service.usage = {("jina", "embedder"): 3}
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.request(method, path, json=body)

    assert response.status_code in (200, 201)
    assert response.json()["used_by_partitions"] == 3


@pytest.mark.asyncio
async def test_an_embedder_endpoint_reports_the_vector_field_it_owns(async_client_factory):
    """The admin UI compares it with the field each file was indexed into."""
    from core.config.model_endpoints import ModelEndpointRow

    model_service = FakeModelEndpointService()

    async def get_model_endpoint(name: str, model_type: str) -> ModelEndpointRow:
        return ModelEndpointRow(**_model_endpoint_row(name=name, model_type=model_type, vector_field="vector_jina"))

    model_service.get_model_endpoint = get_model_endpoint
    app = _build_app(model_service=model_service)

    async with async_client_factory(app) as client:
        response = await client.get("/model-endpoints/embedder/jina")

    assert response.status_code == 200
    assert response.json()["vector_field"] == "vector_jina"


# --------------------------------------------------------------------------- #
# What a blank max context size / max output tokens resolves to, reported on
# every LLM endpoint so the admin UI can show the value in effect.
# --------------------------------------------------------------------------- #


@pytest.fixture
def probed_windows(monkeypatch):
    """Set the auto-probed max_model_len cache (and its pending flag) the routes report."""
    import api.dependencies.model_limits as model_limits

    def _set(windows: dict[str, int], *, pending: bool = False) -> None:
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", dict(windows))
        monkeypatch.setattr(model_limits, "_max_model_tokens_pending", pending)

    _set({})
    return _set


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/model-endpoints/?model_type=llm", None),
        ("GET", "/model-endpoints/llm/default", None),
        (
            "POST",
            "/model-endpoints/",
            {"name": "default", "model_type": "llm", "endpoint": "http://llm:8000/v1", "model_name": "mistral"},
        ),
        ("PUT", "/model-endpoints/llm/default", {"batch_size": 16}),
        ("POST", "/model-endpoints/llm/default/set-default", None),
    ],
)
@pytest.mark.asyncio
async def test_every_route_returning_an_llm_endpoint_reports_its_token_budgets(
    async_client_factory, monkeypatch, probed_windows, method, path, body
):
    # The write routes re-probe in the background; keep this test off the network.
    async def no_prime() -> None:
        return None

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", no_prime)
    probed_windows({"default": 131072})
    app = _build_app(model_service=FakeModelEndpointService())

    async with async_client_factory(app) as client:
        response = await client.request(method, path, json=body)

    assert response.status_code in (200, 201)
    payload = response.json()
    endpoint = payload[0] if isinstance(payload, list) else payload
    assert endpoint["default_max_llm_context_size"] == 8192
    assert endpoint["default_max_output_tokens"] == 1024
    if method == "GET":
        assert endpoint["detected_max_llm_context_size"] == 131072
        assert endpoint["context_size_detection_pending"] is False
    else:
        # A write clears the probed windows and re-probes after the response.
        assert endpoint["detected_max_llm_context_size"] is None
        assert endpoint["context_size_detection_pending"] is True


@pytest.mark.parametrize(
    ("windows", "detected"),
    [
        ({"default": 32768}, 32768),  # a vLLM endpoint reporting max_model_len
        ({}, None),  # a gateway that reports none: the UI falls back to the default
        ({"other": 4096}, None),  # another endpoint's window never leaks onto this one
    ],
)
@pytest.mark.asyncio
async def test_llm_endpoint_reports_only_its_own_detected_window(
    async_client_factory, probed_windows, windows, detected
):
    probed_windows(windows)
    app = _build_app(model_service=FakeModelEndpointService())

    async with async_client_factory(app) as client:
        response = await client.get("/model-endpoints/llm/default")

    assert response.json()["detected_max_llm_context_size"] == detected


@pytest.mark.asyncio
async def test_non_llm_endpoints_carry_no_token_budgets(async_client_factory, probed_windows):
    probed_windows({"default": 131072})
    app = _build_app(model_service=FakeModelEndpointService())

    async with async_client_factory(app) as client:
        response = await client.get("/model-endpoints/?model_type=embedder")

    (endpoint,) = response.json()
    assert endpoint["detected_max_llm_context_size"] is None
    assert endpoint["default_max_llm_context_size"] is None
    assert endpoint["default_max_output_tokens"] is None
    assert endpoint["context_size_detection_pending"] is False


# --------------------------------------------------------------------------- #
# Auto-probed max_model_len cache refresh after an LLM endpoint write (#639) —
# config.models.llm itself is refreshed synchronously inside the service call
# (ModelEndpointService.load_all()), but the separate /v1/models auto-probe
# cache otherwise only refreshes once at process startup. These tests stub
# out prime_max_model_tokens itself (no real network calls) and just verify
# it's invoked — its own probing/caching behavior is covered by
# tests/unit/test_token_validation.py::TestPrimeMaxModelTokens.
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_create_llm_endpoint_reprimes_token_cache(async_client_factory, monkeypatch):
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    calls: list[str] = []

    async def fake_prime() -> None:
        calls.append("primed")

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", fake_prime)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/",
            json={
                "name": "mistral",
                "model_type": "llm",
                "endpoint": "http://mistral:8000/v1",
                "model_name": "mistral",
            },
        )

    assert response.status_code == 201
    assert calls == ["primed"]


@pytest.mark.asyncio
async def test_create_non_llm_endpoint_does_not_reprime_token_cache(async_client_factory, monkeypatch):
    """The auto-probe cache is LLM-only — writes to embedder/reranker/vlm
    endpoints must not trigger a refresh."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    calls: list[str] = []

    async def fake_prime() -> None:
        calls.append("primed")

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", fake_prime)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/",
            json={"name": "embedder-1", "model_type": "embedder", "endpoint": "http://emb:8000/v1"},
        )

    assert response.status_code == 201
    assert calls == []


@pytest.mark.asyncio
async def test_update_llm_endpoint_reprimes_token_cache(async_client_factory, monkeypatch):
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    calls: list[str] = []

    async def fake_prime() -> None:
        calls.append("primed")

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", fake_prime)

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/llm/default", json={"timeout": 45})

    assert response.status_code == 200
    assert calls == ["primed"]


@pytest.mark.asyncio
async def test_delete_llm_endpoint_reprimes_token_cache(async_client_factory, monkeypatch):
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    calls: list[str] = []

    async def fake_prime() -> None:
        calls.append("primed")

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", fake_prime)

    async with async_client_factory(app) as client:
        response = await client.delete("/model-endpoints/llm/default")

    assert response.status_code == 204
    assert calls == ["primed"]


@pytest.mark.asyncio
async def test_set_default_llm_endpoint_reprimes_token_cache(async_client_factory, monkeypatch):
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    calls: list[str] = []

    async def fake_prime() -> None:
        calls.append("primed")

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", fake_prime)

    async with async_client_factory(app) as client:
        response = await client.post("/model-endpoints/llm/default/set-default")

    assert response.status_code == 200
    assert calls == ["primed"]


@pytest.mark.asyncio
async def test_reprime_failure_does_not_fail_the_request(async_client_factory, monkeypatch):
    """A cache-refresh failure is logged, not raised — the admin's write must
    still succeed even if the post-write auto-probe refresh fails."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)

    async def failing_prime() -> None:
        raise RuntimeError("probe boom")

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", failing_prime)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/",
            json={
                "name": "mistral",
                "model_type": "llm",
                "endpoint": "http://mistral:8000/v1",
                "model_name": "mistral",
            },
        )

    assert response.status_code == 201


@pytest.mark.asyncio
async def test_preset_options_return_registered_choices(async_client_factory):
    """Preset options should expose available registry choices."""
    app = _build_app()
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(reranker=SimpleNamespace(top_k=12))

    async with async_client_factory(app) as client:
        response = await client.get("/presets/options")

    assert response.status_code == 200
    body = response.json()
    assert body["chunking_strategies"] == ["recursive_splitter", "structured_section"]
    # One retriever remains: there is no retrieval type to choose.
    assert "retrieval_types" not in body
    assert body["reranker_providers"] == ["infinity", "openai", "tei"]
    # An unset retrieval top_n follows RERANKER_TOP_K; the UI shows it as the placeholder.
    assert body["default_top_n"] == 12


@pytest.mark.asyncio
async def test_create_preset_forwards_schema_payload(async_client_factory):
    """Preset creation should pass normalized schema data to the service."""
    preset_service = FakePresetService()
    app = _build_app(preset_service=preset_service)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/presets/",
            json={"name": " default ", "preset_type": "retrieval", "config": {}},
        )

    assert response.status_code == 201
    assert preset_service.calls == [("create", {"name": "default", "preset_type": "retrieval", "config": {}})]


@pytest.mark.asyncio
async def test_update_preset_forwards_only_provided_fields(async_client_factory):
    """Preset updates should exclude omitted fields."""
    preset_service = FakePresetService()
    app = _build_app(preset_service=preset_service)

    async with async_client_factory(app) as client:
        response = await client.put(
            "/presets/retrieval/default",
            json={"config": {"type": "hyde", "top_k": 20}},
        )

    assert response.status_code == 200
    assert preset_service.calls == [
        (
            "update",
            {
                "name": "default",
                "preset_type": "retrieval",
                "config": {"type": "hyde", "top_k": 20},
            },
        )
    ]


@pytest.mark.asyncio
async def test_update_preset_maps_name_to_new_name(async_client_factory):
    """Preset rename should use the service rename field."""
    preset_service = FakePresetService()
    app = _build_app(preset_service=preset_service)

    async with async_client_factory(app) as client:
        response = await client.put(
            "/presets/retrieval/default",
            json={"name": "legal"},
        )

    assert response.status_code == 200
    assert preset_service.calls == [
        (
            "update",
            {
                "name": "default",
                "preset_type": "retrieval",
                "new_name": "legal",
            },
        )
    ]


# --------------------------------------------------------------------------- #
# Stale-window closure: the service swaps config.models.llm synchronously, but
# the /v1/models probe runs in a background task. Between the two, the probed
# cache still describes the *previous* endpoint — so a chat request would be
# answered by the new endpoint and preflighted against the old one's limit.
# The route therefore invalidates inline (degrading to the conservative global
# fallback) and only re-probes afterwards.
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_llm_write_invalidates_probed_cache_before_the_background_refresh(async_client_factory, monkeypatch):
    """Invalidation must happen inline, ahead of the background re-probe.

    Ordering is the whole point: if the invalidation ran inside the background
    task it would land no earlier than the re-probe it precedes, leaving the
    stale window exactly as wide as before.
    """
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    events: list[str] = []

    async def fake_prime() -> None:
        events.append("primed")

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", fake_prime)
    monkeypatch.setattr(model_endpoints, "invalidate_max_model_tokens", lambda: events.append("invalidated"))

    async with async_client_factory(app) as client:
        response = await client.post(
            "/model-endpoints/",
            json={
                "name": "mistral",
                "model_type": "llm",
                "endpoint": "http://mistral:8000/v1",
                "model_name": "mistral",
            },
        )

    assert response.status_code == 201
    assert events == ["invalidated", "primed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("put", "/model-endpoints/llm/default", {"timeout": 45}),
        ("delete", "/model-endpoints/llm/default", None),
        ("post", "/model-endpoints/llm/default/set-default", None),
    ],
)
async def test_every_llm_mutation_invalidates_the_probed_cache(
    async_client_factory, monkeypatch, method, path, payload
):
    """Update, delete and set-default repoint the registry just like create."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    events: list[str] = []

    async def fake_prime() -> None:
        events.append("primed")

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", fake_prime)
    monkeypatch.setattr(model_endpoints, "invalidate_max_model_tokens", lambda: events.append("invalidated"))

    async with async_client_factory(app) as client:
        kwargs = {"json": payload} if payload is not None else {}
        response = await getattr(client, method)(path, **kwargs)

    assert response.status_code in (200, 204)
    assert events == ["invalidated", "primed"]


@pytest.mark.asyncio
async def test_non_llm_write_does_not_invalidate_the_probed_cache(async_client_factory, monkeypatch):
    """The probed cache holds LLM entries only — a non-LLM write must not clear
    every other endpoint's probed limit as a side effect."""
    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    events: list[str] = []

    async def fake_prime() -> None:
        events.append("primed")

    monkeypatch.setattr(model_endpoints, "prime_max_model_tokens", fake_prime)
    monkeypatch.setattr(model_endpoints, "invalidate_max_model_tokens", lambda: events.append("invalidated"))

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/embedder/default", json={"timeout": 45})

    assert response.status_code == 200
    assert events == []


# --------------------------------------------------------------------------- #
# The LLM token-budget keys are validated for LLM endpoints only. They are
# meaningless elsewhere, so enforcing their shape globally would reserve the
# names for every endpoint type — and since the admin UI preserves same-named
# non-LLM keys verbatim, an untouched endpoint would 422 on its next save.
# UpdateModelEndpointRequest has no model_type, so the route scopes the check
# from the path parameter.
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["max_llm_context_size", "max_output_tokens"])
async def test_update_llm_endpoint_rejects_bad_token_budget(async_client_factory, key):
    """An LLM update still gets the positive-int rule, now applied route-side."""
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/llm/default", json={"extra": {key: 0}})

    assert response.status_code == 422
    assert key in response.text
    assert model_service.calls == []  # rejected before reaching the service


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["max_llm_context_size", "max_output_tokens"])
@pytest.mark.parametrize("model_type", ["embedder", "reranker", "vlm"])
async def test_update_non_llm_endpoint_accepts_same_named_extra_keys(async_client_factory, key, model_type):
    """A non-LLM endpoint may carry these names as provider metadata of any
    shape — re-saving it must not 422."""
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.put(f"/model-endpoints/{model_type}/default", json={"extra": {key: "auto"}})

    assert response.status_code == 200
    assert model_service.calls[0][1]["extra"] == {key: "auto"}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -1, True, "1024", 1024.5])
async def test_update_vlm_endpoint_rejects_bad_max_image_side(async_client_factory, value):
    """The client is built lazily, so a bad value must fail the save, not every caption."""
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/vlm/default", json={"extra": {"max_image_side": value}})

    assert response.status_code == 422
    assert "max_image_side" in response.text
    assert model_service.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("model_type", ["embedder", "reranker", "llm"])
async def test_update_non_vlm_endpoint_accepts_a_max_image_side_key(async_client_factory, model_type):
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.put(f"/model-endpoints/{model_type}/default", json={"extra": {"max_image_side": "x"}})

    assert response.status_code == 200


def test_create_vlm_endpoint_validates_max_image_side():
    from api.schemas.admin.model_endpoint_schemas import CreateModelEndpointRequest
    from pydantic import ValidationError

    body = {"name": "vlm", "model_type": "vlm", "endpoint": "http://vlm:8000/v1"}
    assert CreateModelEndpointRequest(**body, extra={"max_image_side": 1024}).extra == {"max_image_side": 1024}
    assert CreateModelEndpointRequest(**body, extra={"max_image_side": None}).extra == {"max_image_side": None}
    with pytest.raises(ValidationError, match="max_image_side"):
        CreateModelEndpointRequest(**body, extra={"max_image_side": 0})


@pytest.mark.asyncio
async def test_update_stt_endpoint_validates_model_and_language_hint(async_client_factory):
    """The route knows the endpoint type that the generic update schema lacks."""
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        invalid = await client.put("/model-endpoints/stt/default", json={"model_name": ""})
        invalid_speaker_setting = await client.put(
            "/model-endpoints/stt/default", json={"extra": {"moss_speaker_aware": "true"}}
        )
        invalid_structured_speaker_setting = await client.put(
            "/model-endpoints/stt/default", json={"extra": {"moss_speaker_aware": []}}
        )
        valid = await client.put(
            "/model-endpoints/stt/default", json={"extra": {"language": "fr", "moss_speaker_aware": True}}
        )

    assert invalid.status_code == 422
    assert invalid_speaker_setting.status_code == 422
    assert invalid_structured_speaker_setting.status_code == 422
    assert valid.status_code == 200
    assert model_service.calls == [
        ("get", {"name": "default", "model_type": "stt"}),
        ("get", {"name": "default", "model_type": "stt"}),
        ("get", {"name": "default", "model_type": "stt"}),
        (
            "update",
            {
                "name": "default",
                "model_type": "stt",
                "extra": {"language": "fr", "moss_speaker_aware": True},
            },
        ),
    ]


@pytest.mark.asyncio
async def test_update_stt_endpoint_rejects_extra_only_update_without_stored_model(async_client_factory):
    """Extra-only STT writes must not leave an incomplete endpoint silently ignored."""
    from api.error_handlers import register_error_handlers

    model_service = FakeModelEndpointService()
    model_service.endpoint_model_name = None
    app = _build_app(model_service=model_service)
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.put("/model-endpoints/stt/default", json={"extra": {"temperature": 0}})

    assert response.status_code == 422
    assert "model_name is required" in response.text
    assert model_service.calls == [("get", {"name": "default", "model_type": "stt"})]
