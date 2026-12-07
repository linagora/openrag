"""Deleting uploaded originals once the catalog no longer references them.

An upload is kept in the upload store as the object its catalog row's
``object_key`` names (for a row written before the key was recorded, the one
its ``source`` maps to), and with ``SAVE_MARKDOWN`` a ``{key}.md`` copy of its
parse sits next to it. Deleting a file, a workspace's orphaned files or a
partition, replacing a file, and a failed job all leave such an original
behind; :class:`OriginalsCleaner` removes it.

Two rules make that safe:

* **Only what no row references.** A copy of a file made before copies got
  their own object names its source's original, possibly in another
  partition, so a key is deleted only when
  :meth:`DocumentRepository.referenced_object_keys` no longer finds a row
  naming it, by ``object_key``, or by ``source`` for a row without one,
  checked just before the delete. That holds for each object deleted: an
  original, its ``.md`` copy, and a ``.md`` copy whose upload a row still
  references.
* **Only what the store keeps.** A row naming no key (a ``source`` from an
  older ``DATA_DIR``, or a URL MCP indexed before its downloads moved into
  ``data_dir``) is left alone; the filesystem store also refuses a key whose
  path leaves ``data_dir`` through a symlink.

Deleting is best effort: it runs after the user's operation has committed, so
a failure is logged and the object stays, for the orphan script to find
later. Nothing here raises, except a failed reference check when the orphan
script asks for it: that script must fail rather than end with a normal
summary.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.utils.exceptions import InvalidObjectKeyError, ObjectStoreError
from core.utils.logging import get_logger
from core.utils.object_keys import markdown_sidecar_key, validate_key

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.ports.document_repo import DocumentRepository
    from core.ports.object_store import ObjectStore

logger = get_logger()

# Keys checked against the catalog in one query, and deleted in one call to the store.
DEFAULT_BATCH_SIZE = 500
MARKDOWN_SUFFIX = ".md"


def markdown_sidecar_path(source_path: str | os.PathLike[str]) -> Path:
    """Path of the ``SAVE_MARKDOWN`` copy for an upload stored at ``source_path``.

    The suffix is appended rather than swapped so a markdown upload is never
    overwritten.
    """
    return Path(f"{source_path}{MARKDOWN_SUFFIX}")


class OriginalsCleaner:
    """Deletes uploaded originals, with their markdown sidecar, once nothing references them."""

    def __init__(
        self,
        document_repo: DocumentRepository,
        store: ObjectStore,
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        self._document_repo = document_repo
        self._store = store
        self._batch_size = batch_size

    async def original_of(self, file_id: str, partition: str) -> str | None:
        """The key of the original of a file whose row is about to go, read before the delete.

        ``None`` when the row names none the store keeps, or when it can't be
        read: the original then stays, and the delete goes on.
        """
        try:
            metadata = await self._document_repo.get_file_metadata(file_id, partition)
        except Exception as exc:  # noqa: BLE001 - must not fail the delete it precedes
            logger.bind(file_id=file_id, partition=partition, error=str(exc)).warning(
                "Could not read a file's original before deleting it; it stays."
            )
            return None
        return self._store.key_of(metadata if isinstance(metadata, Mapping) else None)

    async def originals_in_partition(
        self,
        partition: str,
        list_originals: Callable[[str], Awaitable[list[Mapping[str, Any]]]] | None = None,
    ) -> list[str]:
        """The keys of the originals of a partition about to go, read before the delete.

        ``list_originals`` reads the rows' ``object_key`` and ``source`` on a
        connection the caller already holds; the repository's pool is used
        otherwise. Empty when they can't be read: the originals then stay, and
        the delete goes on.
        """
        try:
            if list_originals is not None:
                rows = await list_originals(partition)
            else:
                rows = await self._document_repo.list_partition_originals(partition)
        except Exception as exc:  # noqa: BLE001 - must not fail the delete it precedes
            logger.bind(partition=partition, error=str(exc)).warning(
                "Could not list a partition's originals before deleting it; they stay."
            )
            return []
        return list(dict.fromkeys(key for row in rows if (key := self._store.key_of(row))))

    async def delete_unreferenced(
        self, keys: Iterable[str | None], *, with_sidecars: bool = True, strict: bool = False
    ) -> int:
        """Delete each of ``keys`` that no catalog row references.

        Returns how many of them no longer have an object: deleted now, or
        already missing (the store doesn't tell the two apart). With
        ``with_sidecars``, each one's ``.md`` copy goes with it unless a row
        references that copy. Without, exactly ``keys`` are deleted: the
        orphan script deletes only the files that passed its filters. A ``.md``
        key stays while the upload it was parsed from is referenced. Empty,
        invalid and repeated keys are skipped. A batch whose reference check
        fails is left whole: when in doubt, keep the file. With ``strict``,
        that failure is raised, the batches before it gone: the orphan script
        then fails.
        """
        candidates = list(dict.fromkeys(key for key in keys if key and _is_key(key)))
        deleted = 0
        for start in range(0, len(candidates), self._batch_size):
            batch = candidates[start : start + self._batch_size]
            sidecars = {key: sidecar for key in batch if (sidecar := _sidecar_of(key))} if with_sidecars else {}
            parsed_from = {key: origin for key in batch if (origin := parsed_from_key(key))}
            checked = dict.fromkeys([*batch, *sidecars.values(), *parsed_from.values()])
            try:
                referenced = await self._document_repo.referenced_object_keys(
                    {key: self._store.source_for(key) for key in checked}
                )
            except Exception as exc:  # noqa: BLE001 - best effort, after the user's operation committed
                if strict:
                    raise
                logger.bind(count=len(batch), error=str(exc)).warning(
                    "Could not check whether uploaded originals are still referenced; keeping them."
                )
                continue
            unreferenced = [key for key in batch if key not in referenced and parsed_from.get(key) not in referenced]
            if len(unreferenced) < len(batch):
                logger.bind(count=len(batch) - len(unreferenced)).debug(
                    "Kept uploaded originals that another catalog row still references."
                )
            with_sidecar = [
                sidecars[key] for key in unreferenced if key in sidecars and sidecars[key] not in referenced
            ]
            if unreferenced:
                deleted += await self._delete(unreferenced, with_sidecar)
        return deleted

    async def _delete(self, keys: list[str], sidecar_keys: list[str]) -> int:
        """Delete ``keys`` and ``sidecar_keys`` in one call to the store; return how many of ``keys`` went."""
        failed: set[str] = set()
        try:
            await self._store.delete_many([*keys, *sidecar_keys])
        except ObjectStoreError as exc:
            failed = set(exc.extra.get("keys") or [*keys, *sidecar_keys])
            logger.bind(count=len(failed), error=str(exc)).warning(
                "Could not delete uploaded originals; they stay until the orphan script removes them."
            )
        except Exception as exc:  # noqa: BLE001 - best effort, after the user's operation committed
            failed = {*keys, *sidecar_keys}
            logger.bind(count=len(failed), error=str(exc)).warning(
                "Could not delete uploaded originals; they stay until the orphan script removes them."
            )
        deleted = sum(key not in failed for key in keys)
        if deleted:
            logger.bind(count=deleted).info("Deleted uploaded originals no catalog row references.")
        return deleted


def _is_key(key: str) -> bool:
    try:
        validate_key(key)
    except InvalidObjectKeyError:
        logger.bind(key=key).debug("Not deleting what no object key names.")
        return False
    return True


def _sidecar_of(key: str) -> str | None:
    """The key of ``key``'s ``SAVE_MARKDOWN`` copy; ``None`` for a legacy name with no room for ``.md``."""
    try:
        return markdown_sidecar_key(key)
    except InvalidObjectKeyError:
        return None


def parsed_from_key(key: str) -> str | None:
    """The upload a ``.md`` key may be the parse of; ``None`` for any other key."""
    if not key.endswith(MARKDOWN_SUFFIX):
        return None
    origin = key.removesuffix(MARKDOWN_SUFFIX)
    try:
        return validate_key(origin)
    except InvalidObjectKeyError:
        return None


def originals_cleaner_for(
    settings: Settings, document_repo: DocumentRepository, store: ObjectStore
) -> OriginalsCleaner | None:
    """The cleaner a process deletes originals from ``store`` with, or ``None`` while that is off.

    Deleting originals comes with the v2.4.0 defaults, so it is on only with
    ``FILE_FENCES=postgres``. Until then every original stays, as before.
    """
    if settings.loader.file_fences != "postgres":
        return None
    return OriginalsCleaner(document_repo, store)


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "MARKDOWN_SUFFIX",
    "OriginalsCleaner",
    "markdown_sidecar_path",
    "originals_cleaner_for",
    "parsed_from_key",
]
