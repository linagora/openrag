"""The queue worker's ``/metrics`` (#1601): the API's scrape rule, on a port of its own."""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest
from core.config.infrastructure import ServerConfig
from core.observability.metrics_access import DISABLED_DETAIL, INVALID_TOKEN_DETAIL, metrics_access_refusal
from core.observability.metrics_server import _QuietHandler, start_metrics_server
from prometheus_client import CollectorRegistry, Counter


@pytest.mark.parametrize(
    ("server", "header", "refusal"),
    [
        (ServerConfig(), None, DISABLED_DETAIL),
        (ServerConfig(), "Bearer anything", DISABLED_DETAIL),
        (ServerConfig(metrics_allow_unauthenticated=True), None, None),
        (ServerConfig(metrics_token="s3cret"), None, INVALID_TOKEN_DETAIL),
        (ServerConfig(metrics_token="s3cret"), "Bearer wrong", INVALID_TOKEN_DETAIL),
        (ServerConfig(metrics_token="s3cret"), "Basic s3cret", INVALID_TOKEN_DETAIL),
        (ServerConfig(metrics_token="s3cret"), "Bearer s3cret", None),
        (ServerConfig(metrics_token="s3cret"), "bearer  s3cret ", None),
        # A configured token always wins over the opt-in.
        (ServerConfig(metrics_token="s3cret", metrics_allow_unauthenticated=True), None, INVALID_TOKEN_DETAIL),
    ],
)
def test_the_scrape_rule(server: ServerConfig, header: str | None, refusal: str | None) -> None:
    assert metrics_access_refusal(server, header) == refusal


def _serve(server: ServerConfig) -> Iterator[str]:
    registry = CollectorRegistry()
    Counter("openrag_ingest_documents", "test", ["status"], registry=registry).labels(status="completed").inc()
    running = start_metrics_server(0, server, host="127.0.0.1", registry=registry)
    try:
        yield f"http://127.0.0.1:{running.port}"
    finally:
        running.stop()


@pytest.fixture
def guarded() -> Iterator[str]:
    yield from _serve(ServerConfig(metrics_token="s3cret"))


def _get(url: str, token: str | None = None) -> tuple[int, str]:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - a local test server
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def test_the_worker_serves_its_registry_to_the_scrape_token(guarded: str) -> None:
    status, body = _get(f"{guarded}/metrics", "s3cret")

    assert status == 200
    assert 'openrag_ingest_documents_total{status="completed"} 1.0' in body


@pytest.mark.parametrize("token", [None, "wrong"])
def test_the_worker_refuses_a_scrape_without_the_token(guarded: str, token: str | None) -> None:
    status, body = _get(f"{guarded}/metrics", token)

    assert (status, json.loads(body)) == (403, {"detail": INVALID_TOKEN_DETAIL})


def test_the_worker_serves_metrics_on_no_other_path(guarded: str) -> None:
    assert _get(f"{guarded}/", "s3cret")[0] == 404
    assert _get(f"{guarded}/metrics/", "s3cret")[0] == 404


def test_the_worker_fails_closed_without_a_token() -> None:
    for url in _serve(ServerConfig()):
        status, body = _get(f"{url}/metrics")

    assert (status, json.loads(body)) == (403, {"detail": DISABLED_DETAIL})


def test_the_worker_is_open_only_when_allowed() -> None:
    for url in _serve(ServerConfig(metrics_allow_unauthenticated=True)):
        status, _ = _get(f"{url}/metrics")

    assert status == 200


def test_a_silent_client_is_dropped_without_a_traceback(monkeypatch, capfd) -> None:
    assert _QuietHandler.timeout == 10
    monkeypatch.setattr(_QuietHandler, "timeout", 0.2)
    running = start_metrics_server(0, ServerConfig(), host="127.0.0.1", registry=CollectorRegistry())
    try:
        with socket.create_connection(("127.0.0.1", running.port), timeout=5) as client:
            # The server closes the connection, which ends its thread; without a limit, recv times out here.
            assert client.recv(1) == b""
    finally:
        running.stop()
    assert capfd.readouterr().err == ""


def test_a_stopped_server_frees_its_port() -> None:
    running = start_metrics_server(0, ServerConfig(), host="127.0.0.1", registry=CollectorRegistry())
    port = running.port
    running.stop()

    again = start_metrics_server(port, ServerConfig(), host="127.0.0.1", registry=CollectorRegistry())
    again.stop()
