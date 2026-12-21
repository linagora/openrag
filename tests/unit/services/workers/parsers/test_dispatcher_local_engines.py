"""ParserDispatcher: starting, sizing and closing the local PDF engines it builds, and the lane of each."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from core.config.indexation_pipeline import IndexationPipelineConfig
from core.models.catalog import QUEUE_LANES
from core.models.document import Document, DocumentType
from core.utils.exceptions import ConfigError
from core.utils.failure_kind import classify_failure
from loguru import logger
from services.workers.parsers import docling_engine, marker_engine
from services.workers.parsers.marker_engine import MarkerBackend
from services.workers.parsers.marker_workers import RayMarkerConversion
from services.workers.parsers.parser_dispatcher import LOCAL_ENGINE_BACKENDS, ParserDispatcher
from services.workers.parsers.pdf_engine import LocalPdfEngine
from services.workers.parsers.routing import backend_for_lane, lane_for


class _Engine:
    """Stands in for a LocalPdfEngine: records what the dispatcher asks of it."""

    def __init__(self, name: str, events: list, *, slots: int = 2, close_error: BaseException | None = None) -> None:
        self.name = name
        self.slots = slots
        self._events = events
        self._close_error = close_error
        self.release_close: asyncio.Event | None = None

    async def start(self) -> None:
        self._events.append(("start", self.name))

    async def close(self, grace: float) -> None:
        self._events.append(("closing", self.name, grace))
        if self.release_close is not None:
            await self.release_close.wait()
        if self._close_error is not None:
            raise self._close_error
        self._events.append(("closed", self.name))


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        loader=SimpleNamespace(docling_parse_memory_limit_mb=0, file_loaders=SimpleNamespace(pdf="MarkerLoader"))
    )


@pytest.fixture
def engines(monkeypatch):
    """The engines the dispatcher builds, by backend, and the calls they got."""
    events: list = []
    built: dict[str, _Engine] = {}

    def factory(name: str, **kwargs):
        def build(config):
            engine = _Engine(name, events, **kwargs.get(name, {}))
            built[name] = engine
            return engine

        return build

    def install(**kwargs):
        monkeypatch.setattr(marker_engine, "local_marker_engine", factory("marker", **kwargs))
        monkeypatch.setattr(docling_engine, "local_docling_engine", factory("docling", **kwargs))

    install()
    return SimpleNamespace(events=events, built=built, install=install)


async def test_start_engines_starts_only_the_named_backends_once_each(engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")

    await dispatcher.start_engines(["marker", "marker"])

    assert engines.events == [("start", "marker")]
    assert set(engines.built) == {"marker"}


async def test_the_started_engine_is_the_one_the_parser_converts_with(engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")

    await dispatcher.start_engines(["marker", "docling"])

    assert dispatcher._get("marker")._pool._conversion is engines.built["marker"]
    assert dispatcher._get("docling")._pool._conversion is engines.built["docling"]
    assert engines.events == [("start", "marker"), ("start", "docling")]


async def test_on_the_ray_pools_nothing_is_built_or_started(engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines="ray")

    await dispatcher.start_engines(["marker", "docling"])
    await dispatcher.close_engines(5.0)

    assert dispatcher.engine_slots("marker") is None
    assert engines.events == []
    assert engines.built == {}


@pytest.mark.parametrize("pdf_engines", ["local", "ray"])
async def test_a_backend_without_a_local_engine_is_refused(engines, pdf_engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines=pdf_engines)

    with pytest.raises(ValueError, match="No local engine for \\['pymupdf'\\]"):
        await dispatcher.start_engines(["marker", "pymupdf"])
    with pytest.raises(ValueError, match="No local engine"):
        dispatcher.engine_slots("pdf_client")
    assert engines.events == []


def test_engine_slots_is_the_engine_s_own(engines):
    engines.install(marker={"slots": 3}, docling={"slots": 1})
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")

    assert (dispatcher.engine_slots("marker"), dispatcher.engine_slots("docling")) == (3, 1)
    assert engines.events == []  # sizing an engine doesn't start it


def test_a_local_engine_reports_its_backend_s_slots():
    config = SimpleNamespace(
        loader=SimpleNamespace(
            marker_max_processes=3,
            marker_chunk_size=10,
            marker_child_timeout=27.0,
            marker_timeout=30,
            marker_max_task_retry=2,
            marker_retry_base_delay=0.5,
            marker_parse_memory_limit_mb=4096,
            marker_max_tasks_per_child=20,
            marker_pdftext_workers=1,
            marker_max_page_megapixels=16.0,
            marker_max_image_mb_per_document=512,
        ),
        verbose=SimpleNamespace(format="text"),
    )

    assert LocalPdfEngine(MarkerBackend(config)).slots == 3


async def test_close_engines_closes_every_built_engine_at_the_same_time(engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")
    await dispatcher.start_engines(["marker", "docling"])
    release = asyncio.Event()
    for engine in engines.built.values():
        engine.release_close = release

    closing = asyncio.create_task(dispatcher.close_engines(7.5))
    for _ in range(5):
        await asyncio.sleep(0)
    both_closing = [event for event in engines.events if event[0] == "closing"]
    release.set()
    await closing

    assert both_closing == [("closing", "marker", 7.5), ("closing", "docling", 7.5)]
    assert {event for event in engines.events if event[0] == "closed"} == {("closed", "marker"), ("closed", "docling")}


async def test_close_engines_builds_no_engine_and_closes_only_those_built(engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")
    await dispatcher.close_engines(1.0)
    assert engines.built == {}

    await dispatcher.start_engines(["docling"])
    await dispatcher.close_engines(1.0)

    assert engines.events == [("start", "docling"), ("closing", "docling", 1.0), ("closed", "docling")]


async def test_a_failed_close_is_logged_and_the_other_engines_still_close(engines):
    engines.install(marker={"close_error": RuntimeError("child stuck")})
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")
    await dispatcher.start_engines(["marker", "docling"])
    errors: list[str] = []
    sink = logger.add(lambda message: errors.append(message.record["message"]), level="ERROR")
    try:
        await dispatcher.close_engines(1.0)
    finally:
        logger.remove(sink)

    assert errors == ["Closing the marker engine failed"]
    assert ("closed", "docling") in engines.events


async def test_a_close_that_ends_cancelled_is_raised_once_the_others_closed(engines):
    """A cancel is not a failed close to log and pass over: the caller asked to stop, and must hear it."""
    engines.install(marker={"close_error": asyncio.CancelledError()})
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")
    await dispatcher.start_engines(["marker", "docling"])

    with pytest.raises(asyncio.CancelledError):
        await dispatcher.close_engines(1.0)

    assert ("closed", "docling") in engines.events


@pytest.mark.parametrize(
    ("lane", "backend"),
    [("gpu-marker", "marker"), ("gpu-docling", "docling"), ("cpu", None), ("remote", None)],
)
def test_backend_for_lane(lane, backend):
    assert backend_for_lane(lane) == backend


def test_every_queue_lane_is_mapped():
    assert {lane: backend_for_lane(lane) for lane in QUEUE_LANES} == {
        "cpu": None,
        "gpu-marker": "marker",
        "gpu-docling": "docling",
        "remote": None,
    }


@pytest.mark.parametrize("backend", sorted(LOCAL_ENGINE_BACKENDS))
def test_lane_for_and_backend_for_lane_agree_on_every_local_engine(backend):
    """A PDF routed to a GPU lane is parsed there by the backend that routed it."""
    preset = IndexationPipelineConfig(parsing_strategy=backend)
    settings = SimpleNamespace(loader=SimpleNamespace(file_loaders=SimpleNamespace(pdf="PyMuPDFLoader")))

    lane = lane_for("a.pdf", "application/pdf", preset, settings)

    assert lane != "cpu"
    assert backend_for_lane(lane) == backend


def test_an_engine_for_a_lane_the_worker_does_not_serve_is_refused(engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")
    dispatcher.allow_local_engines(["docling"])

    with pytest.raises(
        ConfigError, match="needs marker, which runs on the gpu-marker lane; this worker serves gpu-docling"
    ):
        dispatcher._get("marker")

    assert set(engines.built) == set()
    dispatcher._get("docling")
    assert set(engines.built) == {"docling"}


async def test_a_cpu_lane_worker_fails_a_marker_pdf_without_loading_marker(engines):
    """A CPU pod that meets a Marker file anyway (its lane and strategy disagree) never loads the models."""
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")
    dispatcher.allow_local_engines([])

    with pytest.raises(ConfigError, match="serves no GPU lane") as raised:
        await dispatcher.parse(Document(filename="a.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF-1.7"))

    assert engines.built == {}
    assert classify_failure(raised.value).retryable is False


def test_without_an_allowance_every_local_engine_can_be_built(engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")

    dispatcher._get("marker")
    dispatcher._get("docling")

    assert set(engines.built) == {"marker", "docling"}


def test_the_allowance_leaves_the_ray_pools_alone(engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines="ray")
    dispatcher.allow_local_engines([])

    assert isinstance(dispatcher._get("marker")._pool._conversion, RayMarkerConversion)


def test_an_allowance_for_a_backend_without_a_local_engine_is_refused():
    with pytest.raises(ValueError, match="No local engine for \\['pymupdf'\\]"):
        ParserDispatcher(_config(), pdf_engines="local").allow_local_engines(["pymupdf"])


def test_a_marker_lane_worker_refuses_to_build_docling(engines):
    dispatcher = ParserDispatcher(_config(), pdf_engines="local")
    dispatcher.allow_local_engines(["marker"])

    with pytest.raises(
        ConfigError, match="needs docling, which runs on the gpu-docling lane; this worker serves gpu-marker"
    ):
        dispatcher._get("docling")

    assert engines.built == {}
