"""How long an audio file lasts, for the transcriptions that are metered by the second.

Measured on the file that is sent for transcription: few providers report a
duration, and the request does not carry one. ``None`` when it cannot be
measured. That is not zero seconds, and nothing downstream records it as such.

A WAV is read from its header, so a machine without ``ffprobe`` still meters
what is already WAV. Everything else (mp3, m4a, ogg, webm, video) goes to
``ffprobe``, which the API and worker images ship with ffmpeg.
"""

from __future__ import annotations

import asyncio
import math
import subprocess
import wave
from pathlib import Path

from core.observability._reporting import report_once
from core.usage import is_recording, record_audio_seconds

#: A local file is probed in milliseconds. This only bounds a probe that hangs.
_FFPROBE_TIMEOUT_SECONDS = 15.0

_WAV_SUFFIXES = frozenset({".wav", ".wave"})

_REPORTED_AS = "usage_audio_duration"


def audio_duration_seconds(path: str | Path) -> float | None:
    """The length of the audio in *path*, or ``None`` when it cannot be measured.

    Blocking: it reads the file and may start a process, so run it off the event loop.
    """
    path = Path(path)
    if path.suffix.lower() in _WAV_SUFFIXES:
        seconds = _wav_seconds(path)
        if seconds is not None:
            return seconds
    return _ffprobe_seconds(path)


async def record_audio_duration(model: str, path: str | Path) -> None:
    """Measure the audio in *path* and record it for *model*, when anyone would keep it.

    Called once a transcription has succeeded, with the file that was sent. It
    never fails the transcription it follows.
    """
    if not is_recording():
        return
    try:
        seconds = await asyncio.to_thread(audio_duration_seconds, path)
    except Exception as exc:  # noqa: BLE001 - accounting must never fail the work it measures
        report_once(_REPORTED_AS, exc)
        return
    record_audio_seconds(model, seconds)


def _wav_seconds(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as audio:
            rate = audio.getframerate()
            frame_size = audio.getnchannels() * audio.getsampwidth()
            if rate <= 0 or frame_size <= 0:
                return None
            # A header can promise more than the file holds (a cut upload, a
            # stream that never knew its length): it is the bytes that count.
            frames = min(audio.getnframes(), path.stat().st_size // frame_size)
    except (wave.Error, EOFError, OSError):
        # Not a WAV this reader knows (floating point, extensible): ffprobe does.
        return None
    return frames / rate if frames > 0 else None


def _ffprobe_seconds(path: Path) -> float | None:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        # After an option, so that a file name starting with a dash is not read as one.
        "-i",
        str(path),
    ]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=_FFPROBE_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        # No ffprobe on this machine, or one that hangs: audio is not metered
        # here, and the operator is told once.
        report_once(_REPORTED_AS, exc)
        return None
    if done.returncode != 0:
        return None
    try:
        seconds = float(done.stdout.strip())
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


__all__ = ["audio_duration_seconds", "record_audio_duration"]
