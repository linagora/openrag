"""Filename sanitization and generation utilities.

Pure functions — no infrastructure imports.

Extracted from: components/indexer/utils/files.py (pure parts only).
"""

import re
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path

from core.utils.exceptions import ValidationError


def sanitize_filename(filename: str) -> str:
    """Sanitize a filename by removing special characters.

    Keeps only word characters and underscores. Hyphens are converted
    to underscores. Multiple underscores are collapsed.

    Args:
        filename: Original filename (with extension)

    Returns:
        Sanitized filename with extension preserved
    """
    path = Path(filename)
    name = path.stem
    ext = path.suffix

    name = re.sub(r"[^\w\-]", "_", name)
    name = name.replace("-", "_")
    name = re.sub(r"_+", "_", name)
    name = name.strip("_")

    return name + ext


def make_unique_filename(filename: str) -> str:
    """Generate a unique filename by prepending timestamp + random hex.

    Args:
        filename: Original filename

    Returns:
        Unique filename like "1713700000000_a1b2_original.pdf"
    """
    ts = int(time.time() * 1000)
    rand = secrets.token_hex(2)
    return f"{ts}_{rand}_{filename}"


def truncate_filename(filename: str, max_bytes: int) -> str:
    """Cut *filename* to at most *max_bytes* bytes of UTF-8, keeping its suffix.

    File systems limit a name in bytes, not characters. The cut falls in the
    stem, on a character boundary. A suffix that leaves no room for a stem, or
    whose stem would be cut to nothing, is cut with the rest of the name.
    """
    if max_bytes < 1:
        raise ValueError(f"max_bytes must be at least 1, not {max_bytes}")
    if len(filename.encode()) <= max_bytes:
        return filename
    suffix = Path(filename).suffix
    if len(suffix.encode()) < max_bytes:
        stem = filename.removesuffix(suffix).encode()[: max_bytes - len(suffix.encode())].decode(errors="ignore")
        if stem:
            return stem + suffix
    return filename.encode()[:max_bytes].decode(errors="ignore")


def extract_temporal_fields(metadata: dict, temporal_fields: list) -> dict:
    """Extract and validate ISO-8601 temporal metadata fields.

    An empty (or blank) string means the caller has no value: it is
    normalized to ``None`` so the typed vector-store field receives a null
    instead of an unparsable string, and the upload is not rejected.
    """
    result = {}
    for field in temporal_fields:
        if field not in metadata or metadata[field] is None:
            continue

        datetime_str = metadata[field]
        if isinstance(datetime_str, str) and not datetime_str.strip():
            result[field] = None
            continue
        try:
            parsed = datetime.fromisoformat(datetime_str)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            result[field] = parsed.isoformat()
        except Exception:
            raise ValidationError(
                f"Invalid ISO 8601 datetime field ({datetime_str}) for field '{field}'.",
                status_code=400,
            )

    return result
