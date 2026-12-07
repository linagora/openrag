"""What transcribing an audio file records: the seconds of audio that were sent.

``pydub`` is shimmed like in ``test_openai_audio.py`` so that the module imports
where ``audioop`` has gone from the standard library.
"""

from __future__ import annotations

import io
import sys
import types
import wave
from unittest.mock import AsyncMock, MagicMock

import pytest

if "pydub" not in sys.modules:
    try:
        import pydub  # noqa: F401  — prefer the real library when it imports cleanly
    except (ImportError, ModuleNotFoundError):
        fake_pydub = types.ModuleType("pydub")
        fake_pydub.AudioSegment = MagicMock()  # type: ignore[attr-defined]
        sys.modules["pydub"] = fake_pydub

from core.config.model_endpoints import ModelEndpointConfig  # noqa: E402
from core.models.document import Document, DocumentType  # noqa: E402
from core.usage import Quantity, UsageContext, bind_usage_context  # noqa: E402
from services.inference.parsers.openai_audio import OpenAIAudioClient  # noqa: E402
from services.usage import audio_duration  # noqa: E402

INDEXING = UsageContext(user_id=5, operation="indexing", partition="calls", end_user="partition:calls")


def wav_bytes(seconds: float, rate: int = 8000) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(b"\x00\x00" * int(seconds * rate))
    return out.getvalue()


def recording(seconds: float = 2.5) -> Document:
    return Document(filename="call.wav", content_type=DocumentType.AUDIO, raw_bytes=wav_bytes(seconds))


def client(*, transcript: str = "hello", error: Exception | None = None, **overrides) -> OpenAIAudioClient:
    fake = MagicMock()
    fake.audio.transcriptions.create = AsyncMock(return_value=transcript, side_effect=error)
    audio = OpenAIAudioClient(**{"base_url": "http://stt", "api_key": "k", "model": "whisper-mock", **overrides})
    audio._client = fake
    return audio


async def test_a_transcription_records_the_seconds_of_audio_that_were_sent(recorded_usage):
    with bind_usage_context(INDEXING):
        parsed = await client().parse(recording(2.5))

    assert parsed.text_blocks[0].text == "hello"
    assert recorded_usage.added == [(INDEXING, Quantity(model="whisper-mock", unit="second", units=2.5))]


async def test_the_model_is_the_one_of_the_endpoint_that_transcribed(recorded_usage, monkeypatch):
    from services.inference.parsers import openai_audio as module

    def make_openai_client(**kwargs):
        named = MagicMock()
        named.audio.transcriptions.create = AsyncMock(return_value="hello")
        named.close = AsyncMock()
        return named

    monkeypatch.setattr(module, "AsyncOpenAI", make_openai_client)
    endpoint = ModelEndpointConfig(name="moss", endpoint="http://moss:8000/v1", model_name="moss-transcribe")
    audio = client(transcription_endpoint_resolver=lambda: endpoint)

    with bind_usage_context(INDEXING):
        await audio.parse(recording(1.0))

    assert [quantity.model for quantity in recorded_usage.quantities] == ["moss-transcribe"]


async def test_a_transcription_that_failed_records_nothing(recorded_usage):
    audio = client(error=RuntimeError("the provider is down"))

    with bind_usage_context(INDEXING), pytest.raises(RuntimeError, match="provider is down"):
        await audio.parse(recording())

    assert recorded_usage.added == []


async def test_a_transcription_for_nobody_does_not_measure_the_audio(recorded_usage, monkeypatch):
    def never(path):
        raise AssertionError("nothing would be kept, so nothing should be measured")

    monkeypatch.setattr(audio_duration, "audio_duration_seconds", never)

    parsed = await client().parse(recording())

    assert parsed.text_blocks[0].text == "hello"
    assert recorded_usage.added == []


async def test_audio_that_cannot_be_measured_is_transcribed_all_the_same(recorded_usage, monkeypatch):
    monkeypatch.setattr(audio_duration, "audio_duration_seconds", lambda path: None)

    with bind_usage_context(INDEXING):
        parsed = await client().parse(recording())

    assert parsed.text_blocks[0].text == "hello"
    assert recorded_usage.added == []
