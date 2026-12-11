import asyncio
from math import inf
from pathlib import Path
from time import monotonic

import ray
import torch
from core.config import load_config
from core.indexing.parsers.document_parser import BasePooledParser
from core.models.document import (
    Document,
    DocumentType,
    PooledFile,
    ProcessedDocument,
    TextBlock,
)
from core.utils.exceptions import ServiceUnavailableError
from core.utils.logging import get_logger
from faster_whisper import WhisperModel

from ..ray_utils import call_ray_actor_method_with_timeout, call_ray_actor_with_timeout, retry_with_backoff
from .pooled_input import local_path, pool_actor_name

logger = get_logger()


def _whisper_num_gpus(config) -> float:
    """Reserve a GPU for Whisper only when Ray currently has one available.

    The pool actor itself has no GPU reservation, so CUDA visibility there
    cannot tell us whether a worker GPU is free. Use Ray's available capacity
    so Whisper falls back to CPU instead of waiting behind occupied GPUs.
    """
    requested_gpus = config.loader.local_whisper.whisper_num_gpus
    if requested_gpus <= 0:
        return 0
    try:
        return requested_gpus if ray.available_resources().get("GPU", 0) >= requested_gpus else 0
    except Exception as exc:
        logger.warning("Failed to query Ray cluster GPU resources; falling back to CUDA check", error=str(exc))
        return requested_gpus if torch.cuda.is_available() else 0


def whisper_actor_options(config) -> dict[str, float | int]:
    return {
        "num_gpus": _whisper_num_gpus(config),
        "max_restarts": 5,
        "max_concurrency": config.loader.local_whisper.whisper_concurrency_per_worker,
    }


def _load_whisper_model(model_name: str, *, force_cpu: bool = False):
    if not force_cpu and torch.cuda.is_available():
        try:
            logger.info("Loading Whisper model", model_name=model_name, device="cuda", compute_type="float16")
            model = WhisperModel(model_name, device="cuda", compute_type="float16")
            logger.info("Whisper model loaded successfully", model_name=model_name, device="cuda")
            return model
        except Exception:
            logger.opt(exception=True).warning(
                "Whisper could not load on CUDA; falling back to CPU",
                model_name=model_name,
            )

    logger.info("Loading Whisper model", model_name=model_name, device="cpu", compute_type="int8")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    logger.info("Whisper model loaded successfully", model_name=model_name, device="cpu")
    return model


# Duration of the audio sample used for language detection
LANG_DETECT_SAMPLE_MS = 30_000  # 30 s


@ray.remote
class WhisperActor:
    def __init__(self, *, force_cpu: bool = False):
        from core.config import load_config
        from core.utils.logging import get_logger

        self.logger = get_logger()
        self.config = load_config()

        model_name = self.config.loader.local_whisper.model
        self.model = _load_whisper_model(model_name, force_cpu=force_cpu)
        self.using_gpu = self.model.model.device == "cuda"

    def uses_gpu(self) -> bool:
        return self.using_gpu

    async def transcribe(self, file: PooledFile | str | Path, *, require_gpu: bool = False) -> str | None:
        if require_gpu and not self.uses_gpu():
            return None
        self.logger.info("Transcribing audio file", file_path=Path(file).name)

        # Read from the store on this actor's node.
        async with local_path(file) as wav_path:

            def _transcribe_sync() -> str:
                segments, _ = self.model.transcribe(wav_path)
                return "".join(segment.text for segment in segments)

            return await asyncio.to_thread(_transcribe_sync)

    async def detect_language(
        self,
        file: PooledFile | str | Path,
        fallback_language: str = "en",
        sample_ms: int = LANG_DETECT_SAMPLE_MS,
        *,
        require_gpu: bool = False,
    ) -> str | None:
        if require_gpu and not self.uses_gpu():
            return None
        try:
            async with local_path(file) as local:
                return await self._detect_local_language(Path(local), fallback_language, sample_ms)
        except Exception:
            # The upload couldn't be read here (the store is down, the object
            # gone). Raised, not the fallback language: the transcription, which
            # reads its own copy, then detects the language itself
            # (``detect_language_via_actor`` answers None). Not None either,
            # which ``_WhisperWorker.call`` takes for a GPU actor without one.
            self.logger.exception("Error reading the audio file", file_path=Path(file).name)
            raise

    async def _detect_local_language(self, file_path: Path, fallback_language: str, sample_ms: int) -> str:
        import tempfile

        from pydub import AudioSegment

        self.logger.info("Detecting language for audio file", file_path=file_path.name)
        fd, tmp_path = tempfile.mkstemp(prefix="langdetect_", suffix=".wav")
        try:

            def _prepare_and_detect() -> str:
                import os

                os.close(fd)
                # ffmpeg decodes only the sample: the file may be a long video,
                # whose whole audio track would be decoded into memory. pydub
                # reads a .wav whole, then slices it.
                sound = AudioSegment.from_file(file_path, duration=sample_ms / 1000)
                sample = sound[:sample_ms]
                sample.export(tmp_path, format="wav")
                _, info = self.model.transcribe(tmp_path, beam_size=1, max_new_tokens=1)
                return info.language

            return await asyncio.to_thread(_prepare_and_detect)
        except Exception:
            self.logger.exception("Error detecting language", file_path=file_path.name)
            return fallback_language
        finally:
            Path(tmp_path).unlink(missing_ok=True)


class _WhisperWorker:
    def __init__(self, config):
        self.options = whisper_actor_options(config)
        self.timeout = config.loader.local_whisper.whisper_timeout
        self.worker = WhisperActor.options(**self.options).remote(force_cpu=self.options["num_gpus"] == 0)
        if self.options["num_gpus"] > 0:
            try:
                uses_gpu = ray.get(self.worker.uses_gpu.remote(), timeout=self.timeout)
            except ray.exceptions.RayError as exc:
                logger.warning("Whisper GPU startup probe failed", error=str(exc))
                uses_gpu = False
            if not uses_gpu:
                self._replace_with_cpu()

    def _replace_with_cpu(self):
        logger.warning("Replacing Whisper actor with a CPU actor to release its GPU reservation")
        ray.kill(self.worker, no_restart=True)
        self.worker = WhisperActor.options(**{**self.options, "num_gpus": 0}).remote(force_cpu=True)
        self.options["num_gpus"] = 0

    async def call(self, method, *args, timeout, task_description):
        worker = self.worker
        deadline = monotonic() + timeout
        try:
            result = await call_ray_actor_method_with_timeout(
                lambda: getattr(worker, method).remote(*args, require_gpu=self.options["num_gpus"] > 0),
                timeout=timeout,
                task_description=task_description,
            )
        except ServiceUnavailableError:
            if worker is self.worker:
                raise
            # Another request replaced the worker while this call was in flight.
            result = None

        # The device check and inference run in the same actor incarnation.
        if result is None:
            if worker is self.worker:
                self._replace_with_cpu()
            return await call_ray_actor_method_with_timeout(
                lambda: getattr(self.worker, method).remote(*args),
                timeout=max(0, deadline - monotonic()),
                task_description=task_description,
            )
        return result


@ray.remote
class WhisperLanguageDetector:
    """Owns the worker behind the stable, named language detection actor."""

    def __init__(self):
        from core.config import load_config

        self.worker = _WhisperWorker(load_config())

    async def detect_language(self, file_path, fallback_language="en", sample_ms=LANG_DETECT_SAMPLE_MS):
        return await self.worker.call(
            "detect_language",
            file_path,
            fallback_language,
            sample_ms,
            timeout=inf,  # The caller sets the language detection deadline.
            task_description="Whisper language detection",
        )


@ray.remote
class WhisperPool:
    """Ray-actor pool of ``WhisperActor``s. Internal — the public
    ``BasePooledParser`` face is ``LocalWhisperLoader``.
    """

    def __init__(self):
        from core.config import load_config
        from core.utils.logging import get_logger

        self.logger = get_logger()
        self.config = load_config()

        n_workers = self.config.loader.local_whisper.whisper_n_workers
        self.logger.info(f"Starting WhisperPool with {n_workers} workers")
        self.workers = [_WhisperWorker(self.config) for _ in range(n_workers)]
        self._pending = [0] * n_workers

    async def _transcribe_chunk(self, idx: int, path):
        return await self.workers[idx].call(
            "transcribe",
            path,
            timeout=self.config.loader.local_whisper.whisper_timeout,
            task_description=f"WhisperPool transcribe ({Path(path).name})",
        )

    async def transcribe(self, path):
        async def attempt(_i: int):
            idx = min(range(len(self._pending)), key=lambda j: self._pending[j])
            self._pending[idx] += 1
            try:
                return await self._transcribe_chunk(idx, path)
            finally:
                self._pending[idx] -= 1

        return await retry_with_backoff(
            attempt,
            max_retries=self.config.loader.local_whisper.whisper_max_task_retry,
            base_delay=self.config.loader.local_whisper.whisper_retry_base_delay,
            task_description=f"WhisperPool transcribe ({Path(path).name})",
        )


async def detect_language_via_actor(
    file_path: PooledFile | str | Path,
    *,
    fallback_language: str = "en",
    timeout: float | None = None,
) -> str | None:
    """Detect the spoken language of ``file_path`` via the singleton WhisperActor.

    Wraps the ``.remote()`` call so non-worker code (the OpenAI audio
    loader's optional language detector) can stay Ray-free. Returns
    ``None`` on failure so callers can fall back to a default behaviour.
    """
    config = load_config()
    try:
        actor = WhisperLanguageDetector.options(
            name=pool_actor_name("WhisperActor"), namespace="openrag", get_if_exists=True, max_restarts=5
        ).remote()
    except Exception:
        logger.exception("Error getting WhisperActor")
        return None

    effective_timeout = timeout if timeout is not None else config.loader.local_whisper.whisper_timeout
    try:
        return await call_ray_actor_with_timeout(
            actor.detect_language.remote(file_path, fallback_language),
            timeout=effective_timeout,
            task_description=f"WhisperActor detect_language ({Path(file_path).name})",
        )
    except Exception:
        logger.exception("Language detection failed", file_path=str(file_path))
        return None


class LocalWhisperLoader(BasePooledParser):
    """Public ``BasePooledParser`` facade for the local-Whisper Ray pool.

    Holds a handle to the named ``WhisperPool`` Ray actor and dispatches
    each ``parse()`` call to it. Whisper requires a file path on disk,
    so ``Document.raw_bytes`` is written to a NamedTemporaryFile before
    handoff.
    """

    def __init__(self):
        self.config = load_config()

    def _pool(self) -> WhisperPool:
        """Look up the named ``WhisperPool`` actor; call once per dispatch.

        Never cached: this loader lives as long as its indexer worker, and
        ``POST /actors/WhisperPool-v2/restart`` replaces the pool with a new actor,
        so a cached handle would keep dispatching to the killed one. Store the
        result before calling a method on it: Ray's ``ActorMethod`` holds its
        handle weakly, so ``self._pool().transcribe.remote()`` raises
        "Lost reference to actor".
        """
        # Self-provision the pool on first use — mirrors MarkerLoader; bootstrap
        # no longer pre-warms parser pools at startup.
        from services.workers.bootstrap import get_or_create_actor

        return get_or_create_actor(pool_actor_name("WhisperPool"), WhisperPool, lifetime="detached")

    def supported_types(self) -> list[str]:
        return [DocumentType.AUDIO.value, DocumentType.VIDEO.value]

    async def parse(self, document: Document) -> ProcessedDocument:
        if not document.raw_bytes:
            return ProcessedDocument(
                document_id=document.id,
                metadata=dict(document.metadata),
            )

        pool = self._pool()
        async with document.as_temporary_file() as path:
            try:
                text = await pool.transcribe.remote(document.pooled_file(path))
            except Exception as e:
                logger.error("Error transcribing audio", error=str(e))
                raise

        text_blocks = [TextBlock(text=text, page_number=1)] if text else []
        return ProcessedDocument(
            document_id=document.id,
            text_blocks=text_blocks,
            metadata=dict(document.metadata),
            page_count=1 if text else 0,
        )
