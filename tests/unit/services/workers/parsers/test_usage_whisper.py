"""What transcribing with the local Whisper pool records: the seconds of audio it was given."""

from __future__ import annotations

import io
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from core.models.document import Document, DocumentType
from core.usage import Quantity, UsageContext, bind_usage_context
from services.usage import audio_duration
from services.workers.parsers import whisper_workers

INDEXING = UsageContext(user_id=8, operation="indexing", partition="calls", end_user="partition:calls")


def recording(seconds: float, rate: int = 8000) -> Document:
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(b"\x00\x00" * int(seconds * rate))
    return Document(filename="call.wav", content_type=DocumentType.AUDIO, raw_bytes=out.getvalue())


def loader(*, text: str = "hello", error: Exception | None = None) -> whisper_workers.LocalWhisperLoader:
    pool = SimpleNamespace(transcribe=SimpleNamespace(remote=AsyncMock(return_value=text, side_effect=error)))
    instance = object.__new__(whisper_workers.LocalWhisperLoader)  # the constructor reads the whole configuration
    instance.config = SimpleNamespace(loader=SimpleNamespace(local_whisper=SimpleNamespace(model="large-v3")))
    instance._pool = lambda: pool
    return instance


async def test_a_transcription_records_the_seconds_of_audio_the_pool_was_given(recorded_usage):
    with bind_usage_context(INDEXING):
        parsed = await loader().parse(recording(2.0))

    assert parsed.text_blocks[0].text == "hello"
    assert recorded_usage.added == [(INDEXING, Quantity(model="large-v3", unit="second", units=2.0))]


async def test_a_transcription_that_failed_records_nothing(recorded_usage):
    with bind_usage_context(INDEXING), pytest.raises(RuntimeError, match="the pool is gone"):
        await loader(error=RuntimeError("the pool is gone")).parse(recording(2.0))

    assert recorded_usage.added == []


async def test_a_transcription_for_nobody_does_not_measure_the_audio(recorded_usage, monkeypatch):
    def never(path):
        raise AssertionError("nothing would be kept, so nothing should be measured")

    monkeypatch.setattr(audio_duration, "audio_duration_seconds", never)

    parsed = await loader().parse(recording(2.0))

    assert parsed.text_blocks[0].text == "hello"
    assert recorded_usage.added == []


async def test_a_file_with_no_audio_is_not_sent_and_records_nothing(recorded_usage):
    empty = Document(filename="call.wav", content_type=DocumentType.AUDIO, raw_bytes=b"")

    with bind_usage_context(INDEXING):
        parsed = await loader().parse(empty)

    assert parsed.text_blocks == []
    assert recorded_usage.added == []
