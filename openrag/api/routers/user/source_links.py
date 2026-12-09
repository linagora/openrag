"""Pure helpers for assembling source-link dicts in API responses.

Kept import-light (stdlib plus one constants module) so the logic can be
unit-tested without importing :mod:`api.routers.user.chat`, which pulls in Ray,
the audio loaders, and the OpenAI SDK.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from core.utils.consts import RETRIEVAL_SCORE_KEYS, STORE_METADATA_KEYS
from core.utils.object_keys import TMP, UPLOADS

if TYPE_CHECKING:
    from core.ports.object_store import ObjectStore

# Server-computed and authoritative: never taken from chunk metadata, which a
# write path could have injected them into. Stripped from the nested ``chunk``
# dict as well as the top level, so a client reading ``entry["chunk"]["file_url"]``
# can't be handed the attacker-controlled value the top level already rejected.
_AUTHORITATIVE_KEYS = ("source_type", "chunk_url", "file_url")

# Retrieval-time scores ride in chunk metadata (``ScoredChunk.to_langchain``)
# but are not *of* the chunk — they describe how this query ranked it, and the
# same chunk retrieved by another query gets different ones. So they surface as
# siblings of ``chunk`` rather than inside it.
#
# Promoting them here is only safe because the read boundary
# (``vector_store_searcher._dict_to_chunk``) drops these keys from persisted
# metadata: a score reaching this function was set by *this* retrieval, not
# written by whoever uploaded the file. Both ends share ``RETRIEVAL_SCORE_KEYS``
# so the guard and the promotion can't drift apart.
_SCORE_KEYS = RETRIEVAL_SCORE_KEYS


def original_may_be_kept(store: ObjectStore, metadata: Mapping[str, object]) -> bool:
    """Whether the original a chunk was indexed from may still be served from ``/static``.

    Read from the key the chunk names, as ``/static`` reads its row's
    (:meth:`ObjectStore.key_of`): its ``object_key``, which a spreadsheet's
    chunks carry too although their ``source`` is only the file name; else the
    key its ``source`` maps to. ``False`` for an upload under ``uploads/``,
    deleted once indexed (``SAVE_UPLOADED_FILES=false``), and for a file under
    ``tmp/``, read once. ``True`` otherwise, a chunk naming no key included:
    ``/static`` serves an older spreadsheet from its file's catalog row.
    """
    key = store.key_of(metadata)
    return key is None or key.split("/", 1)[0] not in (UPLOADS, TMP)


def build_document_source_link(
    doc_metadata: dict,
    static_url_builder: Callable[[str], str],
    chunk_url_builder: Callable[[str], str],
    original_kept: Callable[[Mapping[str, object]], bool] = lambda metadata: True,
) -> dict:
    """Build the response dict for one document source.

    The chunk's own metadata is nested under ``chunk`` rather than spread across
    the entry, so what the chunk carries stays visibly separate from what this
    endpoint computed about it (``source_type``, the URLs) and from what this
    retrieval scored it (``rerank_score``). Nesting also makes the spoofing
    guard structural instead of a manual overwrite: a metadata key can no longer
    collide with an authoritative one, because they no longer share a namespace.

    ``file_url`` is emitted only when the chunk has a non-empty ``source``
    filename and its original is kept (``original_kept``, see
    :func:`original_may_be_kept`), so a chunk with no source, or one whose
    upload was deleted once indexed, never produces a download URL. The URL
    is keyed by the chunk id (``_id``): the download is authorized server-side
    by partition membership, so it never exposes a raw, unguarded filesystem
    path. The URL is percent-encoded.

    Args:
        doc_metadata: The chunk metadata (must contain ``_id``).
        static_url_builder: Maps an extract id to its authorized download URL.
        chunk_url_builder: Maps an extract id to its chunk URL.
        original_kept: Whether the original the chunk metadata names is kept.
    """
    source = doc_metadata.get("source") or ""
    filename = Path(source).name

    link = {
        "source_type": "document",
        "chunk": {
            key: value
            for key, value in doc_metadata.items()
            if key not in _AUTHORITATIVE_KEYS and key not in _SCORE_KEYS and key not in STORE_METADATA_KEYS
        },
    }
    link.update({key: doc_metadata[key] for key in _SCORE_KEYS if key in doc_metadata})
    link["chunk_url"] = chunk_url_builder(doc_metadata["_id"])
    if filename and original_kept(doc_metadata):
        link["file_url"] = quote(static_url_builder(doc_metadata["_id"]), safe=":/")
    return link
