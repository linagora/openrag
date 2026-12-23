"""``GET /metrics`` for a process that has no HTTP server of its own: the queue worker.

Without Ray, the ingestion metrics are recorded in the worker's own
``prometheus_client`` registry (``ray_metrics``), and nothing else can read it.
This serves that registry on a port of its own, in a daemon thread, checked as
the API's ``/metrics`` is (``metrics_access``): a ``METRICS_TOKEN`` bearer, or
open only when ``METRICS_ALLOW_UNAUTHENTICATED`` says so.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterable
from socketserver import ThreadingMixIn
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from core.config.infrastructure import ServerConfig
from core.observability.metrics_access import metrics_access_refusal
from prometheus_client import REGISTRY, CollectorRegistry, make_wsgi_app

_StartResponse = Callable[..., Any]


class _Server(ThreadingMixIn, WSGIServer):
    """One thread per scrape: a slow scraper can't hold the next one."""

    daemon_threads = True


class _QuietHandler(WSGIRequestHandler):
    """No access log on stderr: every scrape would write a line."""

    #: Seconds a client may stay silent. Each connection holds a thread, and the token is only
    #: checked once the request is read: without a limit, silent clients pile threads up.
    timeout = 10

    def handle(self) -> None:
        try:
            super().handle()
        except TimeoutError:
            pass  # A silent client: the socket is closed next, and a traceback would say nothing more.

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's name
        pass


def _answer(start_response: _StartResponse, status: str, detail: str) -> Iterable[bytes]:
    body = json.dumps({"detail": detail}).encode()
    start_response(status, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
    return [body]


def metrics_app(server: ServerConfig, registry: CollectorRegistry = REGISTRY) -> Callable[..., Iterable[bytes]]:
    """The WSGI app: ``/metrics`` behind the scrape check, 404 on any other path."""
    exposition = make_wsgi_app(registry)

    def app(environ: dict[str, Any], start_response: _StartResponse) -> Iterable[bytes]:
        if environ.get("PATH_INFO") != "/metrics":
            return _answer(start_response, "404 Not Found", "Not found")
        refusal = metrics_access_refusal(server, environ.get("HTTP_AUTHORIZATION"))
        if refusal is not None:
            return _answer(start_response, "403 Forbidden", refusal)
        return exposition(environ, start_response)

    return app


class MetricsServer:
    """A running ``/metrics`` server; :meth:`stop` closes its port."""

    def __init__(self, httpd: WSGIServer, thread: threading.Thread) -> None:
        self._httpd = httpd
        self._thread = thread

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def start_metrics_server(
    port: int, server: ServerConfig, *, host: str = "0.0.0.0", registry: CollectorRegistry = REGISTRY
) -> MetricsServer:
    """Serve ``/metrics`` on ``host:port`` from a daemon thread. Raises ``OSError`` if the port is taken."""
    httpd = make_server(host, port, metrics_app(server, registry), server_class=_Server, handler_class=_QuietHandler)
    thread = threading.Thread(target=httpd.serve_forever, name="metrics-server", daemon=True)
    thread.start()
    return MetricsServer(httpd, thread)


__all__ = ["MetricsServer", "metrics_app", "start_metrics_server"]
