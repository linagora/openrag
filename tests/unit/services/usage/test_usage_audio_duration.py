"""How long an audio file lasts, measured on the file that is sent for transcription.

A transcription is metered by the second, and most providers report no
duration, so OpenRAG measures it. A duration that cannot be measured is not
zero seconds: it is ``None``, and nothing downstream records it.
"""

from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import pytest
from core.usage import Quantity, UsageContext, bind_usage_context
from services.usage import audio_duration
from services.usage.audio_duration import audio_duration_seconds, record_audio_duration

needs_ffprobe = pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe is not installed")

RATE = 8000

INDEXING = UsageContext(user_id=2, operation="indexing", partition="calls", end_user="partition:calls")


def write_wav(path: Path, seconds: float, *, rate: int = RATE) -> Path:
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(b"\x00\x00" * int(seconds * rate))
    return path


def no_process(*_args, **_kwargs):
    pytest.fail("a WAV is read from its header: no process should be started")


def test_a_wav_is_measured_from_its_header(tmp_path, monkeypatch):
    # No process is needed for a WAV: a machine without ffprobe still meters it.
    monkeypatch.setattr(audio_duration.subprocess, "run", no_process)

    assert audio_duration_seconds(write_wav(tmp_path / "call.wav", 2.5)) == pytest.approx(2.5)


def test_an_upper_case_suffix_is_a_wav_too(tmp_path, monkeypatch):
    monkeypatch.setattr(audio_duration.subprocess, "run", no_process)

    assert audio_duration_seconds(write_wav(tmp_path / "CALL.WAV", 1.0)) == pytest.approx(1.0)


def test_a_wav_cannot_last_longer_than_the_bytes_it_holds(tmp_path, monkeypatch):
    # A header that promises an hour in a file of two seconds (a cut upload, a
    # stream that never knew its length) must not be billed as an hour.
    monkeypatch.setattr(audio_duration.subprocess, "run", no_process)
    path = write_wav(tmp_path / "cut.wav", 2.0)
    path.write_bytes(path.read_bytes()[: -(RATE * 2)])  # one second of 16-bit mono samples gone

    assert audio_duration_seconds(path) == pytest.approx(1.0, abs=0.01)


@needs_ffprobe
def test_any_other_container_is_measured_by_ffprobe(tmp_path):
    # ffprobe recognises a file by its content: the name does not matter.
    path = write_wav(tmp_path / "call.wav", 3.0)
    renamed = path.rename(tmp_path / "call.recording")

    assert audio_duration_seconds(renamed) == pytest.approx(3.0, abs=0.05)


@needs_ffprobe
def test_a_file_that_is_not_audio_has_no_duration(tmp_path):
    path = tmp_path / "notes.mp3"
    path.write_bytes(b"this is text and not an mp3 at all")

    assert audio_duration_seconds(path) is None


@needs_ffprobe
def test_a_wav_the_header_reader_refuses_falls_back_to_ffprobe_and_gives_up_with_it(tmp_path):
    path = tmp_path / "broken.wav"
    path.write_bytes(b"RIFF....WAVEjunk")

    assert audio_duration_seconds(path) is None


def test_a_machine_without_ffprobe_cannot_measure_and_says_so_once(tmp_path, monkeypatch, caplog):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError("ffprobe")

    monkeypatch.setattr(audio_duration.subprocess, "run", missing)
    reported: list[str] = []
    monkeypatch.setattr(audio_duration, "report_once", lambda name, exc: reported.append(name))
    path = tmp_path / "call.mp3"
    path.write_bytes(b"x")

    assert audio_duration_seconds(path) is None
    assert audio_duration_seconds(path) is None
    assert reported and set(reported) == {"usage_audio_duration"}


def test_a_probe_that_hangs_is_given_up_on(tmp_path, monkeypatch):
    def hang(*_args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="ffprobe", timeout=kwargs["timeout"])

    monkeypatch.setattr(audio_duration.subprocess, "run", hang)
    monkeypatch.setattr(audio_duration, "report_once", lambda *_: None)
    path = tmp_path / "call.mp3"
    path.write_bytes(b"x")

    assert audio_duration_seconds(path) is None


@pytest.mark.parametrize("stdout", ["", "N/A\n", "garbage", "nan\n", "inf\n", "-3.2\n", "0\n"])
def test_an_answer_that_is_not_a_duration_is_no_duration(tmp_path, monkeypatch, stdout):
    def probe(*_args, **_kwargs):
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(audio_duration.subprocess, "run", probe)
    path = tmp_path / "call.mp3"
    path.write_bytes(b"x")

    assert audio_duration_seconds(path) is None


def test_a_probe_that_fails_is_no_duration(tmp_path, monkeypatch):
    def probe(*_args, **_kwargs):
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="12.5\n", stderr="Invalid data")

    monkeypatch.setattr(audio_duration.subprocess, "run", probe)
    path = tmp_path / "call.mp3"
    path.write_bytes(b"x")

    assert audio_duration_seconds(path) is None


def test_the_probe_names_the_file_after_an_option_so_that_no_file_name_is_read_as_one(tmp_path, monkeypatch):
    seen: list[list[str]] = []

    def probe(command, **_kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(args=command, returncode=0, stdout="4.0\n", stderr="")

    monkeypatch.setattr(audio_duration.subprocess, "run", probe)
    path = tmp_path / "-i call.mp3"
    path.write_bytes(b"x")

    assert audio_duration_seconds(path) == 4.0
    command = seen[0]
    assert command[command.index("-i") + 1] == str(path)
    assert command[0] == "ffprobe"


# ---------------------------------------------------------------------------
# Recording what was measured
# ---------------------------------------------------------------------------


async def test_the_seconds_of_a_transcribed_file_are_recorded_for_the_model_that_transcribed_it(
    tmp_path, recorded_usage
):
    with bind_usage_context(INDEXING):
        await record_audio_duration("whisper-large", write_wav(tmp_path / "call.wav", 2.5))

    assert recorded_usage.added == [(INDEXING, Quantity(model="whisper-large", unit="second", units=2.5))]


async def test_nothing_is_measured_when_nothing_would_be_kept(tmp_path, recorded_usage, monkeypatch):
    # A probe is a process: it is not worth starting for a call made for nobody.
    monkeypatch.setattr(audio_duration, "audio_duration_seconds", no_process)

    await record_audio_duration("whisper-large", write_wav(tmp_path / "call.wav", 2.5))

    assert recorded_usage.added == []


async def test_a_duration_that_could_not_be_measured_records_nothing_and_not_zero(
    tmp_path, recorded_usage, monkeypatch
):
    monkeypatch.setattr(audio_duration, "audio_duration_seconds", lambda path: None)

    with bind_usage_context(INDEXING):
        await record_audio_duration("whisper-large", tmp_path / "call.mp3")

    assert recorded_usage.added == []


async def test_a_failure_to_measure_never_fails_the_transcription_it_follows(tmp_path, recorded_usage, monkeypatch):
    def broken(path):
        raise RuntimeError("the disk went away")

    monkeypatch.setattr(audio_duration, "audio_duration_seconds", broken)
    monkeypatch.setattr(audio_duration, "report_once", lambda *_: None)

    with bind_usage_context(INDEXING):
        await record_audio_duration("whisper-large", tmp_path / "call.mp3")

    assert recorded_usage.added == []
