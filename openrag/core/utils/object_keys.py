"""Object keys for uploaded files: the one module that builds and parses them.

An uploaded file lives in an object store under a key. No other code
concatenates a key or turns an identifier into a path: it calls a builder
here, and the store adapters accept only keys :func:`parse_key` can read.

==============  ======================================================  =====================================
Prefix          Key                                                     Holds
==============  ======================================================  =====================================
``originals/``  ``originals/{partition}/{file_id}/{upload_id}{suffix}``  an upload kept after indexing
``uploads/``    ``uploads/{upload_id}{suffix}``                         an upload deleted once the last job using it settles
``tmp/``        ``tmp/{uuid}{suffix}``                                  a file read once, then deleted
``legacy/``     ``legacy/{path relative to data_dir}``                  a file stored before the object store
==============  ======================================================  =====================================

How a key is made safe:

* ``partition`` and ``file_id`` are written as URL-safe base64 without
  padding. The alphabet has neither ``/`` nor ``.``, so a file id of ``..``
  or ``a/b`` cannot leave its prefix or collide with another id. The
  encoding is canonical: one id, one component.
* ``upload_id`` is 32 lowercase hex digits (:func:`new_upload_id`): one
  object per revision, so a replace never overwrites the object a running
  job reads.
* The suffix is the one the file is parsed as (``.pdf``), so a path-based
  parser can open the stored file as it is. It is the only part of the
  filename in the key; the filename itself stays in the catalog row.
* A legacy path has no empty, ``.``, ``..`` or hidden (``.name``) part: the
  filesystem store keeps its own files under hidden names.
* No component is longer than 255 bytes (a filesystem name limit) and no
  key longer than 1,024 bytes (S3's limit). A partition or file id over
  191 bytes encodes past 255 and is refused.

A key can also name the markdown copy of a parse: ``{key}.md``
(:func:`markdown_sidecar_key`).

Under a filesystem root, the object of ``originals/…`` is the file at
``{root}/originals/…`` and the object of ``legacy/{path}`` the file at
``{root}/{path}``. :func:`key_for_path` reads a key back from such a path.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import PurePath, PurePosixPath

from .exceptions import InvalidObjectKeyError

ORIGINALS = "originals"
UPLOADS = "uploads"
TMP = "tmp"
LEGACY = "legacy"
PREFIXES = frozenset({ORIGINALS, UPLOADS, TMP, LEGACY})

MAX_KEY_BYTES = 1024
MAX_COMPONENT_BYTES = 255
MARKDOWN_SIDECAR_SUFFIX = ".md"

_HEX_ID_RE = re.compile(r"[0-9a-f]{32}")
_SUFFIX_RE = re.compile(r"\.[A-Za-z0-9]{1,16}")
_B64_COMPONENT_RE = re.compile(r"[A-Za-z0-9_-]+")
# The last component of an originals/, uploads/ or tmp/ key: the id, the parse
# suffix, then ``.md`` for a markdown sidecar.
_LEAF_RE = re.compile(r"(?P<id>[0-9a-f]{32})(?P<suffix>\.[A-Za-z0-9]{1,16})?(?P<sidecar>\.md)?")


@dataclass(frozen=True, slots=True)
class ParsedKey:
    """What a key names. Fields that don't apply to its prefix are ``None``."""

    prefix: str
    partition: str | None = None
    file_id: str | None = None
    # The upload_id of an originals/ or uploads/ key, the uuid of a tmp/ key.
    upload_id: str | None = None
    suffix: str = ""
    # True for ``{key}.md`` of an originals/ or uploads/ key with a suffix.
    # The sidecar of one without (``{upload_id}.md``) and a legacy/ path ending
    # in ``.md`` read as a markdown upload as much as a sidecar, so they are
    # never flagged.
    markdown_sidecar: bool = False
    # The path under data_dir of a legacy/ key.
    relative_path: str | None = None


def new_upload_id() -> str:
    """A fresh id for one stored revision of an upload."""
    return uuid.uuid4().hex


def encode_component(value: str) -> str:
    """Encode a partition or file id as one key component."""
    if not isinstance(value, str) or not value:
        raise InvalidObjectKeyError("An object key component cannot be empty.")
    encoded = base64.urlsafe_b64encode(_utf8(value)).rstrip(b"=").decode("ascii")
    _check_component_length(encoded)
    return encoded


def decode_component(encoded: str) -> str:
    """Decode a component written by :func:`encode_component`.

    Refuses anything :func:`encode_component` would not have written,
    non-canonical spellings of the same bytes included.
    """
    if not isinstance(encoded, str) or _B64_COMPONENT_RE.fullmatch(encoded) is None:
        raise InvalidObjectKeyError("Not an encoded object key component.")
    try:
        value = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise InvalidObjectKeyError("Not an encoded object key component.") from exc
    if not value or encode_component(value) != encoded:
        raise InvalidObjectKeyError("Not an encoded object key component.")
    return value


def original_key(partition: str, file_id: str, upload_id: str, suffix: str = "") -> str:
    """The key of an upload kept after indexing."""
    leaf = _leaf(upload_id, suffix)
    return _finish(f"{ORIGINALS}/{encode_component(partition)}/{encode_component(file_id)}/{leaf}")


def upload_key(upload_id: str, suffix: str = "") -> str:
    """The key of an upload that is deleted once the last job using it settles."""
    return _finish(f"{UPLOADS}/{_leaf(upload_id, suffix)}")


def tmp_key(suffix: str = "") -> str:
    """A fresh key for a file read once, then deleted."""
    return _finish(f"{TMP}/{_leaf(uuid.uuid4().hex, suffix)}")


def legacy_key(relative_path: str | PurePath) -> str:
    """The key of a file stored under data_dir before the object store existed."""
    return _finish(f"{LEGACY}/{_check_relative_path(relative_path)}")


def legacy_key_for_source(source: str | PurePath, data_dir: str | PurePath) -> str | None:
    """The legacy/ key of a ``source`` path, or ``None`` when it is not under ``data_dir``.

    Lexical: both paths are taken as given (the upload routes store ``source``
    resolved), so pass ``data_dir`` resolved too.
    """
    try:
        relative = PurePosixPath(source).relative_to(PurePosixPath(data_dir))
    except ValueError:
        return None
    if not relative.parts:
        return None
    try:
        return legacy_key(relative)
    except InvalidObjectKeyError:
        return None


def key_for_path(path: str | PurePath, root: str | PurePath) -> str | None:
    """The key of the object a filesystem store under ``root`` keeps at ``path``, or ``None``.

    A path under ``originals/``, ``uploads/`` or ``tmp/`` is that key, if this
    module could have built it. Any other path under ``root`` is a file stored
    before the object store: its ``legacy/`` key. ``None`` for a path outside
    ``root``, one under ``legacy/`` (which holds no file: ``legacy/x`` is the
    file at ``x``), or one no key names. Lexical, like
    :func:`legacy_key_for_source`.
    """
    try:
        relative = PurePosixPath(path).relative_to(PurePosixPath(root))
    except ValueError:
        return None
    if not relative.parts:
        return None
    if relative.parts[0] in PREFIXES - {LEGACY}:
        try:
            return validate_key(relative.as_posix())
        except InvalidObjectKeyError:
            return None
    # legacy_key refuses a path under any prefix, legacy/ included.
    return legacy_key_for_source(path, root)


def absolute_source(source: str) -> str:
    """A catalog row's ``source`` as an absolute path, to read a key back from.

    Releases up to 1.1.7 recorded ``DATA_DIR`` joined to the name without
    resolving it: ``../data/<name>`` with the default ``DATA_DIR``, read from
    the API's working directory, where the process reading it runs too. Such a
    path is joined to the working directory and normalized; an absolute one is
    returned as it is, and so is an empty one, which names nothing.
    """
    if not source or os.path.isabs(source):
        return source
    return os.path.normpath(os.path.join(os.getcwd(), source))


def path_for_key(key: str, root: str | PurePath) -> PurePosixPath:
    """The path under ``root`` the object under ``key`` has on a filesystem store.

    The inverse of :func:`key_for_path`: a ``legacy/`` key names the file at
    its relative path, any other key the file at the key itself. Lexical.
    Raises ``InvalidObjectKeyError`` for an invalid key.
    """
    parsed = parse_key(key)
    relative = parsed.relative_path if parsed.prefix == LEGACY else key
    return PurePosixPath(root).joinpath(*relative.split("/"))


def markdown_sidecar_key(key: str) -> str:
    """The key of the markdown copy of an upload's parse: ``{key}.md``.

    That of a key without a suffix, ``{upload_id}.md``, parses as a markdown
    upload's key. No upload has it, since an upload id names one object, and
    the orphan scan keeps a ``.md`` while the key it may be the parse of is
    referenced.
    """
    parsed = parse_key(key)
    if parsed.prefix == TMP or parsed.markdown_sidecar:
        raise InvalidObjectKeyError("Only an originals/, uploads/ or legacy/ object has a markdown sidecar.")
    # Checked whole: a legacy name near 255 bytes has no room for ``.md``.
    return validate_key(key + MARKDOWN_SIDECAR_SUFFIX)


def suffix_of(key: str) -> str:
    """The suffix the object under ``key`` is parsed as.

    The key's own suffix; for a ``legacy/`` key, its file name's, if it could
    end a key (``""`` otherwise). What a copy of the object is stored under.
    """
    parsed = parse_key(key)
    if parsed.prefix != LEGACY:
        return parsed.suffix
    suffix = PurePosixPath(parsed.relative_path).suffix
    return suffix if _SUFFIX_RE.fullmatch(suffix) else ""


def storable_suffix(suffix: str) -> str:
    """The suffix to store a file under: ``suffix`` if a key can end with it, else none.

    A name's suffix can be anything (``minutes.cozy-note``); one no key can
    hold is left out, and a parser that needs it gets a copy under it.
    """
    return suffix if isinstance(suffix, str) and (not suffix or _SUFFIX_RE.fullmatch(suffix)) else ""


def validate_suffix(suffix: str) -> str:
    """Return ``suffix`` if it is empty or a dot and 1 to 16 letters or digits, else raise.

    The rule for the suffix a key ends with, and for the one a store's
    ``local_copy`` is asked to give its path: it can't hold a separator.
    """
    if not isinstance(suffix, str) or (suffix and _SUFFIX_RE.fullmatch(suffix) is None):
        raise InvalidObjectKeyError("A suffix is a dot followed by 1 to 16 letters or digits.")
    return suffix


def validate_key(key: str) -> str:
    """Return ``key`` if this module could have built it, else raise ``InvalidObjectKeyError``."""
    parse_key(key)
    return key


def parse_key(key: str) -> ParsedKey:
    """Read a key back into what it names. Refuses any key the builders here can't produce."""
    if not isinstance(key, str) or not key:
        raise InvalidObjectKeyError("An object key cannot be empty.")
    _check_key_length(key)
    prefix, sep, rest = key.partition("/")
    if not sep or prefix not in PREFIXES:
        raise InvalidObjectKeyError("Unknown object key prefix.")
    if prefix == LEGACY:
        return ParsedKey(prefix=LEGACY, relative_path=_check_relative_path(rest))

    parts = rest.split("/")
    if prefix == ORIGINALS:
        if len(parts) != 3:
            raise InvalidObjectKeyError("An originals/ key has a partition, a file id and an upload id.")
        partition, file_id = decode_component(parts[0]), decode_component(parts[1])
    else:
        if len(parts) != 1:
            raise InvalidObjectKeyError(f"A {prefix}/ key has a single component.")
        partition = file_id = None
    match = _LEAF_RE.fullmatch(parts[-1])
    if match is None:
        raise InvalidObjectKeyError("Malformed object id or suffix.")
    sidecar = match["sidecar"] is not None
    if sidecar and prefix == TMP:
        raise InvalidObjectKeyError("A tmp/ object has no markdown sidecar.")
    return ParsedKey(
        prefix=prefix,
        partition=partition,
        file_id=file_id,
        upload_id=match["id"],
        suffix=match["suffix"] or "",
        markdown_sidecar=sidecar,
    )


def _leaf(object_id: str, suffix: str) -> str:
    if not isinstance(object_id, str) or _HEX_ID_RE.fullmatch(object_id) is None:
        raise InvalidObjectKeyError("An upload id is 32 lowercase hex digits.")
    return object_id + validate_suffix(suffix)


def _check_relative_path(relative_path: str | PurePath) -> str:
    """Check a legacy path component by component and return it with ``/`` separators."""
    text = relative_path.as_posix() if isinstance(relative_path, PurePath) else relative_path
    if not isinstance(text, str) or not text:
        raise InvalidObjectKeyError("A legacy path cannot be empty.")
    if "\\" in text or any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise InvalidObjectKeyError("A legacy path cannot hold a backslash or a control character.")
    parts = text.split("/")
    if parts[0] in PREFIXES:
        # data_dir/originals/... is where the filesystem store keeps new
        # objects: a legacy key must not reach them under another prefix.
        raise InvalidObjectKeyError("A legacy path cannot start with an object key prefix.")
    for part in parts:
        if not part or part.startswith("."):
            # Covers "." and "..", and the hidden names a store keeps its own
            # files under. Uploads were always written under a timestamp.
            raise InvalidObjectKeyError("A legacy path must be relative, without empty or hidden ('.') parts.")
        _check_component_length(part)
    return text


def _utf8(text: str) -> bytes:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate: a "\ud800" escape in JSON, or a non-UTF-8 name on
        # disk read through os.fsdecode.
        raise InvalidObjectKeyError("An object key must be valid UTF-8 text.") from None


def _check_component_length(component: str) -> None:
    if len(_utf8(component)) > MAX_COMPONENT_BYTES:
        raise InvalidObjectKeyError(f"An object key component is longer than {MAX_COMPONENT_BYTES} bytes.")


def _check_key_length(key: str) -> None:
    if len(_utf8(key)) > MAX_KEY_BYTES:
        raise InvalidObjectKeyError(f"An object key is longer than {MAX_KEY_BYTES} bytes.")


def _finish(key: str) -> str:
    _check_key_length(key)
    return key


__all__ = [
    "LEGACY",
    "MARKDOWN_SIDECAR_SUFFIX",
    "MAX_COMPONENT_BYTES",
    "MAX_KEY_BYTES",
    "ORIGINALS",
    "PREFIXES",
    "TMP",
    "UPLOADS",
    "ParsedKey",
    "absolute_source",
    "decode_component",
    "encode_component",
    "key_for_path",
    "legacy_key",
    "legacy_key_for_source",
    "markdown_sidecar_key",
    "new_upload_id",
    "original_key",
    "parse_key",
    "path_for_key",
    "storable_suffix",
    "suffix_of",
    "tmp_key",
    "upload_key",
    "validate_key",
    "validate_suffix",
]
