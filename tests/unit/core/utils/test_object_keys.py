"""Object keys: encoding, the builders, the limits and parsing back."""

import os
from pathlib import PurePosixPath

import pytest
from core.utils import object_keys as keys
from core.utils.exceptions import InvalidObjectKeyError, ValidationError

UPLOAD_ID = "0123456789abcdef0123456789abcdef"


# --- components --------------------------------------------------------------


@pytest.mark.parametrize("value", ["p", "..", ".", "a/b", "a:b-c_d.e", "é文", "x" * 191])
def test_component_round_trips(value):
    encoded = keys.encode_component(value)
    assert keys.decode_component(encoded) == value


@pytest.mark.parametrize("value", ["..", ".", "a/b", "/", "\\", "a.b"])
def test_component_never_holds_a_separator_or_a_dot(value):
    encoded = keys.encode_component(value)
    assert "/" not in encoded and "." not in encoded and "\\" not in encoded


def test_component_is_canonical():
    # b"A" encodes to "QQ"; "QR" decodes to the same byte with other trailing bits.
    assert keys.encode_component("A") == "QQ"
    with pytest.raises(InvalidObjectKeyError):
        keys.decode_component("QR")


@pytest.mark.parametrize("encoded", ["", "Q", "a=b", "a.b", "a/b", "QQ=="])
def test_decode_refuses_what_encode_never_writes(encoded):
    with pytest.raises(InvalidObjectKeyError):
        keys.decode_component(encoded)


def test_empty_component_is_refused():
    with pytest.raises(InvalidObjectKeyError):
        keys.encode_component("")


def test_component_limit_is_255_encoded_bytes():
    # 191 bytes encode to 255 characters, 192 to 256.
    assert len(keys.encode_component("x" * 191)) == 255
    with pytest.raises(InvalidObjectKeyError):
        keys.encode_component("x" * 192)


def test_invalid_key_error_is_a_400_validation_error():
    error = InvalidObjectKeyError("bad")
    assert isinstance(error, ValidationError)
    assert error.status_code == 400
    assert error.code == "INVALID_OBJECT_KEY"


# --- builders ----------------------------------------------------------------


def test_original_key_shape():
    key = keys.original_key("docs", "report-1", UPLOAD_ID, ".pdf")
    assert key == f"originals/{keys.encode_component('docs')}/{keys.encode_component('report-1')}/{UPLOAD_ID}.pdf"


def test_upload_and_tmp_key_shapes():
    assert keys.upload_key(UPLOAD_ID, ".docx") == f"uploads/{UPLOAD_ID}.docx"
    tmp = keys.tmp_key(".pdf")
    assert tmp.startswith("tmp/") and tmp.endswith(".pdf")
    assert keys.tmp_key() != keys.tmp_key()


def test_suffix_is_optional_and_keeps_its_case():
    assert keys.upload_key(UPLOAD_ID) == f"uploads/{UPLOAD_ID}"
    assert keys.upload_key(UPLOAD_ID, ".PDF").endswith(".PDF")


@pytest.mark.parametrize("file_id", ["..", ".", "a/b", "../../etc"])
def test_a_hostile_file_id_stays_inside_its_prefix(file_id):
    key = keys.original_key("p", file_id, UPLOAD_ID, ".pdf")
    parts = key.split("/")
    assert len(parts) == 4
    assert ".." not in parts and "." not in parts
    assert keys.parse_key(key).file_id == file_id


def test_ids_that_join_alike_get_different_keys():
    a = keys.original_key("a/b", "c", UPLOAD_ID)
    b = keys.original_key("a", "b/c", UPLOAD_ID)
    assert a != b


def test_new_upload_id_is_accepted_and_unique():
    first, second = keys.new_upload_id(), keys.new_upload_id()
    assert first != second
    keys.upload_key(first)


@pytest.mark.parametrize("upload_id", ["", "abc", UPLOAD_ID.upper(), UPLOAD_ID + "0", "../" + UPLOAD_ID[3:]])
def test_malformed_upload_id_is_refused(upload_id):
    with pytest.raises(InvalidObjectKeyError):
        keys.upload_key(upload_id)


@pytest.mark.parametrize("suffix", ["pdf", ".", "..", "./", ".p/f", ".p.f", "." + "a" * 17, ".pdf\n", ".é"])
def test_malformed_suffix_is_refused(suffix):
    with pytest.raises(InvalidObjectKeyError):
        keys.upload_key(UPLOAD_ID, suffix)


def test_validate_suffix():
    assert keys.validate_suffix(".pdf") == ".pdf"
    assert keys.validate_suffix("") == ""
    for bad in ("pdf", "../x", ".a/b", ".a.b", None):
        with pytest.raises(InvalidObjectKeyError):
            keys.validate_suffix(bad)


def test_long_partition_or_file_id_is_refused():
    with pytest.raises(InvalidObjectKeyError):
        keys.original_key("p" * 192, "f", UPLOAD_ID)
    with pytest.raises(InvalidObjectKeyError):
        keys.original_key("p", "f" * 192, UPLOAD_ID)
    # Both at the limit still fit the key limit.
    key = keys.original_key("p" * 191, "f" * 191, UPLOAD_ID, "." + "x" * 16)
    assert len(key.encode()) <= keys.MAX_KEY_BYTES


# --- legacy keys ---------------------------------------------------------------


def test_legacy_key_shape():
    assert keys.legacy_key("ab12_report.pdf") == "legacy/ab12_report.pdf"
    assert keys.legacy_key(PurePosixPath("sub/ab12_report.pdf")) == "legacy/sub/ab12_report.pdf"
    assert keys.legacy_key("ab12_rapport été.pdf") == "legacy/ab12_rapport été.pdf"


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../x",
        "a/../b",
        "a/./b",
        "a//b",
        "a/",
        ".hidden.pdf",
        "a/.part-0123",
        ".a/b.pdf",
        "a\\b",
        "a\x00b",
        "a\nb",
        "originals/x",
        "uploads/x",
        "tmp/x",
        "legacy/x",
        "x" * 256,
    ],
)
def test_legacy_key_refuses_an_unsafe_path(path):
    with pytest.raises(InvalidObjectKeyError):
        keys.legacy_key(path)


def test_legacy_key_refuses_a_key_over_1024_bytes():
    path = "/".join(["d" * 250] * 5)
    assert len(f"legacy/{path}".encode()) > keys.MAX_KEY_BYTES
    with pytest.raises(InvalidObjectKeyError):
        keys.legacy_key(path)


def test_legacy_key_for_source():
    assert keys.legacy_key_for_source("/app/data/ab12_report.pdf", "/app/data") == "legacy/ab12_report.pdf"
    assert keys.legacy_key_for_source(PurePosixPath("/app/data/x/y.pdf"), PurePosixPath("/app/data")) == (
        "legacy/x/y.pdf"
    )


@pytest.mark.parametrize(
    "source",
    ["/tmp/index_url_abc.pdf", "/app/data", "/app/database/x.pdf", "/app/data/../etc/passwd", "relative.pdf"],
)
def test_legacy_key_for_source_outside_data_dir_is_none(source):
    assert keys.legacy_key_for_source(source, "/app/data") is None


# --- text that isn't UTF-8 -------------------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        lambda: keys.encode_component("\ud800"),
        lambda: keys.original_key("\ud800docs", "f", UPLOAD_ID, ".pdf"),
        lambda: keys.original_key("docs", "f\udcff", UPLOAD_ID, ".pdf"),
        lambda: keys.legacy_key("\ud800x.pdf"),
        lambda: keys.validate_key("legacy/\ud800x.pdf"),
        lambda: keys.parse_key("legacy/a/\udcff.pdf"),
    ],
)
def test_a_lone_surrogate_is_an_invalid_key(build):
    # What a "\ud800" escape in JSON gives: refused as a bad key (400), not a 500.
    with pytest.raises(InvalidObjectKeyError):
        build()


@pytest.mark.parametrize(
    "build",
    [
        lambda: keys.original_key("docs", "report", UPLOAD_ID, ".pdf"),
        lambda: keys.original_key("..", "a/b", UPLOAD_ID, ".pdf"),
        lambda: keys.markdown_sidecar_key(keys.original_key("docs", "report", UPLOAD_ID, ".pdf")),
        lambda: keys.upload_key(UPLOAD_ID, ".docx"),
        lambda: keys.upload_key(UPLOAD_ID),
        lambda: keys.tmp_key(".pdf"),
    ],
)
def test_key_for_path_reads_back_a_key_stored_under_its_own_path(build):
    key = build()
    assert keys.key_for_path(f"/app/data/{key}", "/app/data") == key
    assert keys.key_for_path(PurePosixPath("/app/data", key), PurePosixPath("/app/data")) == key


def test_key_for_path_of_a_file_stored_before_the_object_store_is_its_legacy_key():
    assert keys.key_for_path("/app/data/1713700000000_a1b2_report.pdf", "/app/data") == (
        "legacy/1713700000000_a1b2_report.pdf"
    )
    assert keys.key_for_path("/app/data/1713700000000_a1b2_report.pdf.md", "/app/data") == (
        "legacy/1713700000000_a1b2_report.pdf.md"
    )
    assert keys.key_for_path("/app/data/x/y.pdf", "/app/data") == "legacy/x/y.pdf"


@pytest.mark.parametrize(
    "path",
    [
        # Outside the root.
        "/tmp/index_url_abc.pdf",
        "/app/database/x.pdf",
        "relative.pdf",
        # The root itself, and paths that climb out of it.
        "/app/data",
        "/app/data/../etc/passwd",
        "/app/data/originals/../../etc/passwd",
        # legacy/x is the file at x: nothing is stored under legacy/.
        "/app/data/legacy/x.pdf",
        # Under a prefix, but not a key the builders make.
        "/app/data/originals/x.pdf",
        "/app/data/uploads/report.pdf",
        "/app/data/tmp/a/b.pdf",
        f"/app/data/originals/ZG9jcw/cmVwb3J0/{UPLOAD_ID}.pdf/extra",
        # The store's own hidden files.
        f"/app/data/originals/ZG9jcw/cmVwb3J0/.{UPLOAD_ID}.pdf.meta",
        "/app/data/.part-0123",
        "/app/data/a/.hidden.pdf",
    ],
)
def test_key_for_path_of_a_path_no_key_names_is_none(path):
    assert keys.key_for_path(path, "/app/data") is None


def test_a_name_on_disk_that_isnt_utf8_has_no_legacy_key():
    source = "/app/data/" + os.fsdecode(b"\xff_report.pdf")
    assert keys.legacy_key_for_source(source, "/app/data") is None
    assert keys.key_for_path(source, "/app/data") is None
    assert keys.key_for_path("/app/data/uploads/" + os.fsdecode(b"\xff.pdf"), "/app/data") is None


# --- markdown sidecars -----------------------------------------------------------


def test_markdown_sidecar_key():
    original = keys.original_key("p", "f", UPLOAD_ID, ".pdf")
    sidecar = keys.markdown_sidecar_key(original)
    assert sidecar == original + ".md"
    parsed = keys.parse_key(sidecar)
    assert parsed.markdown_sidecar and parsed.suffix == ".pdf"
    assert keys.markdown_sidecar_key("legacy/ab12_report.pdf") == "legacy/ab12_report.pdf.md"


def test_a_markdown_upload_is_not_a_sidecar():
    parsed = keys.parse_key(keys.upload_key(UPLOAD_ID, ".md"))
    assert parsed.suffix == ".md" and not parsed.markdown_sidecar
    sidecar = keys.parse_key(keys.markdown_sidecar_key(keys.upload_key(UPLOAD_ID, ".md")))
    assert sidecar.suffix == ".md" and sidecar.markdown_sidecar


@pytest.mark.parametrize("key", [keys.upload_key(UPLOAD_ID), keys.original_key("p", "f", UPLOAD_ID)])
def test_a_key_without_a_suffix_has_a_markdown_sidecar(key):
    # As every upload had one before the object store, with a suffix or not.
    assert keys.markdown_sidecar_key(key) == key + ".md"


@pytest.mark.parametrize(
    "key",
    [
        keys.tmp_key(".pdf"),
        keys.markdown_sidecar_key(keys.upload_key(UPLOAD_ID, ".pdf")),
    ],
)
def test_markdown_sidecar_key_refuses(key):
    with pytest.raises(InvalidObjectKeyError):
        keys.markdown_sidecar_key(key)


def test_a_legacy_name_without_room_for_md_has_no_sidecar_key():
    assert keys.parse_key(keys.markdown_sidecar_key(keys.legacy_key("r" * 252))).relative_path == "r" * 252 + ".md"
    with pytest.raises(InvalidObjectKeyError):
        keys.markdown_sidecar_key(keys.legacy_key("r" * 253))


# --- parsing ---------------------------------------------------------------------


def test_parse_original_key():
    parsed = keys.parse_key(keys.original_key("docs", "..", UPLOAD_ID, ".pdf"))
    assert parsed == keys.ParsedKey(
        prefix="originals", partition="docs", file_id="..", upload_id=UPLOAD_ID, suffix=".pdf"
    )


def test_parse_upload_tmp_and_legacy_keys():
    assert keys.parse_key(keys.upload_key(UPLOAD_ID, ".mp3")) == keys.ParsedKey(
        prefix="uploads", upload_id=UPLOAD_ID, suffix=".mp3"
    )
    tmp = keys.parse_key(keys.tmp_key())
    assert tmp.prefix == "tmp" and tmp.suffix == "" and tmp.upload_id is not None
    assert keys.parse_key("legacy/a/b.pdf") == keys.ParsedKey(prefix="legacy", relative_path="a/b.pdf")


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/",
        "originals",
        "objects/x",
        "/uploads/" + UPLOAD_ID,
        "uploads/" + UPLOAD_ID + "/",
        "uploads//" + UPLOAD_ID,
        "uploads/x/" + UPLOAD_ID,
        "uploads/" + UPLOAD_ID + ".p/df",
        "tmp/" + UPLOAD_ID + ".pdf.md",
        "originals/cA/" + UPLOAD_ID,
        "originals/cA/ZA/../" + UPLOAD_ID,
        "originals/cA/ZA/x/" + UPLOAD_ID,
        "originals/cA==/ZA/" + UPLOAD_ID,
        "originals/../ZA/" + UPLOAD_ID,
        "legacy/",
        "legacy/../x",
        "legacy/tmp/x",
        "legacy/" + "x" * 1020,
    ],
)
def test_parse_refuses_a_key_no_builder_makes(key):
    with pytest.raises(InvalidObjectKeyError):
        keys.parse_key(key)


def test_validate_key_returns_the_key():
    key = keys.original_key("p", "f", UPLOAD_ID, ".pdf")
    assert keys.validate_key(key) == key
    with pytest.raises(InvalidObjectKeyError):
        keys.validate_key("../etc/passwd")


# --- the suffix an object is parsed as -----------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "suffix"),
    [
        (keys.original_key("p", "f", UPLOAD_ID, ".pdf"), ".pdf"),
        (keys.upload_key(UPLOAD_ID), ""),
        (keys.tmp_key(".TXT"), ".TXT"),
        ("legacy/1713700000000_a1b2_report.docx", ".docx"),
        ("legacy/x/notes", ""),
        ("legacy/1713700000000_a1b2_archive.tar-gz", ""),
    ],
)
def test_suffix_of(key, suffix):
    assert keys.suffix_of(key) == suffix


@pytest.mark.parametrize(
    ("suffix", "stored"),
    [
        (".pdf", ".pdf"),
        (".PDF", ".PDF"),
        ("", ""),
        (".cozy-note", ""),
        (".tar.gz", ""),
        ("." + "x" * 17, ""),
        ("pdf", ""),
    ],
)
def test_storable_suffix(suffix, stored):
    assert keys.storable_suffix(suffix) == stored


def test_source_spellings_are_the_path_and_the_path_from_the_working_directory(tmp_path, monkeypatch):
    (tmp_path / "openrag").mkdir()
    monkeypatch.chdir(tmp_path / "openrag")
    source = str(tmp_path / "data" / "1713700000000_a1b2_x.pdf")
    assert keys.source_spellings(source) == (source, "../data/1713700000000_a1b2_x.pdf")
    assert all(keys.absolute_source(s) == source for s in keys.source_spellings(source))
    assert keys.source_spellings("../data/x.pdf") == ("../data/x.pdf",)
    assert keys.source_spellings("") == ()
