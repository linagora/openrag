"""The cursor of the usage API.

Opaque to the caller, who keeps the last one it was given and sends it back as
``after``; a position in the rows of its own user, so a cursor forged or taken
from another caller can only point somewhere in the caller's own rows. It is not
trusted all the same: anything that does not decode to a position is refused.
"""

from __future__ import annotations

import base64
import binascii
import json
import re

from core.usage.models import UsagePosition
from core.utils.exceptions import InvalidUsageCursorError

_VERSION = "u1"
_ROW_ID = re.compile(r"[A-Za-z0-9._:-]{0,200}")
# The last second of year 9999: the furthest instant that the query string of
# ``since`` can name and that both the database and the API can write. A position
# beyond it is no position a row can have, and would only fail in the query.
_LAST_EPOCH_SECOND = 253_402_300_799


def encode_cursor(position: UsagePosition) -> str:
    raw = json.dumps([position.bucket_start, position.row_id], separators=(",", ":")).encode()
    return f"{_VERSION}.{base64.urlsafe_b64encode(raw).decode().rstrip('=')}"


def decode_cursor(cursor: str) -> UsagePosition:
    """The position *cursor* stands for; :class:`InvalidUsageCursorError` for anything else."""
    version, _, body = cursor.partition(".")
    if version != _VERSION or not body:
        raise InvalidUsageCursorError()
    try:
        decoded = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (binascii.Error, ValueError):
        raise InvalidUsageCursorError() from None
    if not isinstance(decoded, list) or len(decoded) != 2:
        raise InvalidUsageCursorError()
    bucket_start, row_id = decoded
    if not isinstance(bucket_start, int) or isinstance(bucket_start, bool):
        raise InvalidUsageCursorError()
    if not 0 <= bucket_start <= _LAST_EPOCH_SECOND:
        raise InvalidUsageCursorError()
    if not isinstance(row_id, str) or not _ROW_ID.fullmatch(row_id):
        raise InvalidUsageCursorError()
    return UsagePosition(bucket_start=bucket_start, row_id=row_id)
