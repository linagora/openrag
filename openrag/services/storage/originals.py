"""Deleting uploaded originals once the catalog no longer references them.

An upload is kept in the upload store as the object its catalog row's
``source`` names, and with ``SAVE_MARKDOWN`` a ``<source>.md`` copy of its
parse sits next to it (``{key}.md``). Deleting a file, a workspace's orphaned
files or a partition, replacing a file, and a failed job all leave such an
original behind; :class:`OriginalsCleaner` removes it.

Two rules make that safe:

* **Only what no row references.** A copy of a file made before copies got
  their own object keeps its source's ``source``, possibly in another
  partition, so a ``source`` is deleted only when
  :meth:`DocumentRepository.referenced_sources` no longer names it, checked
  just before the delete. That holds for each object deleted: an original,
  its ``.md`` copy, and a ``.md`` copy whose upload a row still references.
  Every ``source`` a row may name the object by counts
  (:meth:`ObjectStore.sources_for`): on S3, its key and the ``data_dir`` path
  it was copied from.
* **Only what the store keeps.** A ``source`` is deleted through the store,
  under the key :meth:`ObjectStore.key_for_source` gives. One it doesn't keep
  (a row from an older ``DATA_DIR``, or a URL MCP indexed before its
  downloads moved into ``data_dir``) names no key and is left alone; the
  filesystem store also refuses a key whose path leaves ``data_dir`` through
  a symlink.

Deleting is best effort: it runs after the user's operation has committed, so
a failure is logged and the object stays, for the orphan script to find
later. Nothing here raises, except a failed reference check when the orphan
script asks for it: that script must fail rather than end with a normal
summary.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from core.utils.exceptions import InvalidObjectKeyError, ObjectStoreError
from core.utils.logging import get_logger
from core.utils.object_keys import markdown_sidecar_key

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.ports.document_repo import DocumentRepository
    from core.ports.object_store import ObjectStore

logger = get_logger()

# Sources checked against the catalog in one query, and deleted in one call to the store.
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

    async def source_of(self, file_id: str, partition: str) -> str | None:
        """The ``source`` of a file whose row is about to go, read before the delete.

        ``None`` when the row has none, or when it can't be read: the original
        then stays, and the delete goes on.
        """
        try:
            metadata = await self._document_repo.get_file_metadata(file_id, partition)
        except Exception as exc:  # noqa: BLE001 - must not fail the delete it precedes
            logger.bind(file_id=file_id, partition=partition, error=str(exc)).warning(
                "Could not read a file's original before deleting it; it stays."
            )
            return None
        source = metadata.get("source") if isinstance(metadata, dict) else None
        return source if isinstance(source, str) and source else None

    async def sources_in_partition(
        self, partition: str, list_sources: Callable[[str], Awaitable[list[str]]] | None = None
    ) -> list[str]:
        """The ``source`` of every row in a partition about to go, read before the delete.

        ``list_sources`` reads them on a connection the caller already holds;
        the repository's pool is used otherwise. Empty when they can't be
        read: the originals then stay, and the delete goes on.
        """
        try:
            if list_sources is not None:
                return await list_sources(partition)
            return await self._document_repo.list_partition_sources(partition)
        except Exception as exc:  # noqa: BLE001 - must not fail the delete it precedes
            logger.bind(partition=partition, error=str(exc)).warning(
                "Could not list a partition's originals before deleting it; they stay."
            )
            return []

    async def delete_unreferenced(
        self, sources: Iterable[str | None], *, with_sidecars: bool = True, strict: bool = False
    ) -> int:
        """Delete each of ``sources`` that no catalog row references.

        Returns how many of them no longer have an object: deleted now, or
        already missing (the store doesn't tell the two apart). With
        ``with_sidecars``, each one's ``.md`` copy goes with it unless a row
        references that copy. Without, exactly ``sources`` are deleted: the
        orphan script deletes only the files that passed its filters. A ``.md``
        source stays while the upload it was parsed from is referenced. Empty
        and repeated sources are skipped. A batch whose reference check fails
        is left whole: when in doubt, keep the file. With ``strict``, that
        failure is raised, the batches before it gone: the orphan script then
        fails.
        """
        candidates = list(dict.fromkeys(source for source in sources if source))
        deleted = 0
        for start in range(0, len(candidates), self._batch_size):
            batch = candidates[start : start + self._batch_size]
            names = {source: self._names_of(source) for source in batch}
            sidecars = (
                {source: [str(markdown_sidecar_path(name)) for name in names[source]] for source in batch}
                if with_sidecars
                else {}
            )
            parsed_from = [parent for each in names.values() for name in each if (parent := _parsed_from(name))]
            checked = [
                *(name for each in names.values() for name in each),
                *(s for each in sidecars.values() for s in each),
            ]
            try:
                referenced = await self._document_repo.referenced_sources(list(dict.fromkeys([*checked, *parsed_from])))
            except Exception as exc:  # noqa: BLE001 - best effort, after the user's operation committed
                if strict:
                    raise
                logger.bind(count=len(batch), error=str(exc)).warning(
                    "Could not check whether uploaded originals are still referenced; keeping them."
                )
                continue
            unreferenced = [
                source
                for source in batch
                if not any(name in referenced or _parsed_from(name) in referenced for name in names[source])
            ]
            if len(unreferenced) < len(batch):
                logger.bind(count=len(batch) - len(unreferenced)).debug(
                    "Kept uploaded originals that another catalog row still references."
                )
            with_sidecar = {
                source
                for source in unreferenced
                if source in sidecars and not any(sidecar in referenced for sidecar in sidecars[source])
            }
            if unreferenced:
                deleted += await self._delete(unreferenced, with_sidecar)
        return deleted

    def _names_of(self, source: str) -> list[str]:
        """``source`` and every other ``source`` a row may name its object by."""
        key = self._store.key_for_source(source)
        if key is None:
            return [source]
        try:
            return list(dict.fromkeys([source, *self._store.sources_for(key)]))
        except InvalidObjectKeyError:
            return [source]

    async def _delete(self, sources: list[str], with_sidecar: set[str]) -> int:
        """Delete ``sources``, and the sidecar of those in ``with_sidecar``, in one call to the store."""
        keys: dict[str, str] = {}
        sidecar_keys: list[str] = []
        for source in sources:
            key = self._store.key_for_source(source)
            if key is None:
                logger.bind(source=source).debug("Not deleting an original the upload store doesn't keep.")
                continue
            keys[source] = key
            if source in with_sidecar:
                try:
                    sidecar_keys.append(markdown_sidecar_key(key))
                except InvalidObjectKeyError:
                    # No room for a sidecar (no suffix, or a legacy name too
                    # long for ".md"): none was ever written.
                    pass
        if not keys:
            return 0
        failed: set[str] = set()
        try:
            await self._store.delete_many([*keys.values(), *sidecar_keys])
        except ObjectStoreError as exc:
            failed = set(exc.extra.get("keys") or [*keys.values(), *sidecar_keys])
            logger.bind(count=len(failed), error=str(exc)).warning(
                "Could not delete uploaded originals; they stay until the orphan script removes them."
            )
        except Exception as exc:  # noqa: BLE001 - best effort, after the user's operation committed
            failed = {*keys.values(), *sidecar_keys}
            logger.bind(count=len(failed), error=str(exc)).warning(
                "Could not delete uploaded originals; they stay until the orphan script removes them."
            )
        deleted = sum(key not in failed for key in keys.values())
        if deleted:
            logger.bind(count=deleted).info("Deleted uploaded originals no catalog row references.")
        return deleted


def _parsed_from(source: str) -> str | None:
    """The upload a ``.md`` path may be the parse of; ``None`` for any other path."""
    return source.removesuffix(MARKDOWN_SUFFIX) if source.endswith(MARKDOWN_SUFFIX) else None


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
]
