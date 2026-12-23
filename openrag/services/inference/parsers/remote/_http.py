"""HTTP helpers shared by the remote-parsing adapters and the image fetcher."""

from __future__ import annotations

import zlib
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
from core.utils.exceptions import InferenceConnectionError, InferenceTimeoutError, RemoteInvalidResultError

#: The one encoding the clients ask for, decoded by :func:`read_capped` under its cap.
ACCEPT_ENCODING = {"Accept-Encoding": "gzip"}


@contextmanager
def transport_errors(what: str) -> Iterator[None]:
    """Raise a service that can't be reached as the inference errors the classifier reads as an outage."""
    try:
        yield
    except httpx.TimeoutException as exc:
        raise InferenceTimeoutError(f"{what} timed out") from exc
    except httpx.TransportError as exc:
        # Refused, reset, cut mid-response: an outage, whichever.
        raise InferenceConnectionError(f"Cannot reach {what}: {exc!r}") from exc


async def read_capped(response: httpx.Response, max_bytes: int, what: str) -> bytes:
    """A streamed response's body, refused as soon as it passes ``max_bytes``.

    A gzip body is inflated here, no further than the cap: httpx inflates a
    whole network chunk before handing it over, and a few kilobytes of gzip
    can hold megabytes. The body must be one whole gzip member: zlib would hold
    whatever follows it, uncounted, and leave a second member out unseen.
    """
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding in ("", "identity"):
        inflater = None
        # Only here: a gzip body's length is the compressed one, which can pass the decoded one.
        declared = response.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > max_bytes:
            raise RemoteInvalidResultError(f"{what} is {declared} bytes, over {max_bytes}.")
    elif encoding in ("gzip", "x-gzip"):
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    else:
        raise RemoteInvalidResultError(f"{what} came as {encoding[:40]!r}, which is not read.")
    body = bytearray()
    raw = b""
    try:
        async for raw in response.aiter_raw():
            # One byte past the cap is enough to know the body is over it.
            room = max_bytes - len(body) + 1
            body += raw[:room] if inflater is None else inflater.decompress(raw, room)
            if len(body) > max_bytes:
                raise RemoteInvalidResultError(f"{what} is over {max_bytes} bytes.")
            if inflater is not None and inflater.unused_data:
                raise RemoteInvalidResultError(f"{what} has data after its gzip body.")
    except zlib.error as exc:
        raise RemoteInvalidResultError(f"{what} is not valid gzip.") from exc
    if inflater is not None and raw and not inflater.eof:
        raise RemoteInvalidResultError(f"{what} is cut short.")
    return bytes(body)


def retry_after(response: httpx.Response) -> float | None:
    """``Retry-After`` in seconds, or ``None`` when absent or not a number."""
    value = response.headers.get("retry-after", "").strip()
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None
