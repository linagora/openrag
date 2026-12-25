"""Tests for the structure-aware ``structured_section`` chunker."""

from __future__ import annotations

import re
import time

import pytest
from core.chunking.registry import chunking_registry
from core.chunking.structured_section import (
    _CLAUSE_RES,
    StructuredSectionChunker,
    _greedy_split,
    _md_heading,
    _paragraphs_keeping_code_blocks,
    _Unit,
)
from core.models.chunk import ChunkType
from core.models.document import ProcessedDocument, TextBlock


def _words(text: str) -> int:
    return len(text.split())


def _chunker(**kw) -> StructuredSectionChunker:
    kw.setdefault("length_function", _words)
    return StructuredSectionChunker(**kw)


def _doc(text: str, page: int = 1, **meta) -> ProcessedDocument:
    return ProcessedDocument(
        document_id="d1",
        text_blocks=[TextBlock(text=text, page_number=page)],
        metadata={"filename": "code.pdf", **meta},
    )


LEGAL = """Livre Ier : Dispositions générales

Titre Ier : Principes

Chapitre unique

Article L110-1
Le présent code régit l'entrée et le séjour des étrangers.

Article L110-2
L'étranger qui séjourne régulièrement peut solliciter une carte.

Titre II : Séjour

Article L120-1
Un étranger peut se voir délivrer une carte de résident valable dix ans.
"""


def test_registered():
    assert "structured_section" in chunking_registry


def test_registered_via_package_import_only():
    # Production never imports ``core.chunking.structured_section`` directly: the
    # factory and the admin preset options both go through ``core.chunking`` and
    # rely on the strategy self-registering when the package is imported. This
    # test file imports the module at the top (registering it process-wide), so
    # it can't observe the gap — a clean subprocess that imports ONLY the package
    # can. Regression: the strategy was registered nowhere in the import graph,
    # so ``create_chunker('structured_section')`` raised and the admin UI never
    # listed it.
    import os
    import subprocess
    import sys

    import core

    src = os.path.dirname(os.path.dirname(os.path.abspath(core.__file__)))
    code = (
        "from core.chunking import chunking_registry\n"
        "assert 'structured_section' in chunking_registry, sorted(chunking_registry.list_registered())\n"
    )
    env = {**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert r.returncode == 0, f"structured_section not registered via package import: {r.stderr}"


def test_returns_chunks_with_structure_metadata():
    chunks = _chunker(chunk_size=40).chunk(_doc(LEGAL), partition="p1")
    assert chunks
    assert all(c.partition == "p1" for c in chunks)
    assert all(c.document_id == "d1" for c in chunks)
    # Every chunk is self-describing: a heading-path breadcrumb in the header
    # and in metadata.
    assert all(c.header and c.header.startswith("[") for c in chunks)
    assert all("hierarchy_path" in c.metadata for c in chunks)
    assert any(c.metadata["hierarchy_path"] for c in chunks)


def test_no_orphan_heading_chunks():
    # Heading lines live in the body (so they reach the index at all), so a
    # chunk may legitimately *open* with its heading — what must never happen
    # is a chunk that is nothing but headings, carrying no content of its own.
    chunks = _chunker(chunk_size=40).chunk(_doc(LEGAL))
    for c in chunks:
        body_lines = [ln for ln in (c.content or "").splitlines() if ln.strip()]
        assert body_lines, "chunk body should never be empty"
        headings = [ln for ln in body_lines if ln.startswith(("Livre", "Titre", "Chapitre"))]
        assert len(headings) < len(body_lines), f"chunk is only headings: {body_lines}"


def _is_bare_marker(line: str) -> bool:
    """An ``Article`` marker line with no body of its own (<=2 trailing words)."""
    line = line.strip()
    return line.startswith("Article") and len(line.split()) <= 3


def test_articles_kept_whole_and_packed():
    # Short articles under one heading pack together; none is torn (no chunk
    # ends on a *bare* article marker whose body spilled into the next chunk).
    chunks = _chunker(chunk_size=60).chunk(_doc(LEGAL))
    for c in chunks:
        last = (c.content or "").strip().splitlines()[-1]
        assert not _is_bare_marker(last), "article marker stranded at chunk end"
    joined = "\n".join(c.content or "" for c in chunks)
    for marker in ("Article L110-1", "Article L110-2", "Article L120-1"):
        assert joined.count(marker) == 1, f"{marker} duplicated or dropped"


def test_heading_path_tracks_hierarchy():
    chunks = _chunker(chunk_size=30).chunk(_doc(LEGAL))
    # The L120-1 article sits under Titre II, not Titre I.
    l120 = next(c for c in chunks if "Article L120-1" in (c.content or ""))
    assert "Titre II : Séjour" in l120.metadata["hierarchy_path"]
    assert "Titre Ier : Principes" not in l120.metadata["hierarchy_path"]


def test_zero_overlap_no_duplication():
    chunks = _chunker(chunk_size=30).chunk(_doc(LEGAL))
    bodies = [(c.content or "") for c in chunks]
    # No article body text is replayed across adjacent chunks.
    for a, b in zip(bodies, bodies[1:]):
        tail = " ".join(a.split()[-5:])
        assert tail not in b


def test_page_markers_become_metadata_not_text():
    doc = ProcessedDocument(
        document_id="d1",
        text_blocks=[
            TextBlock(text="Article L1\nBody on page one here.", page_number=1),
            TextBlock(text="Article L2\nBody on page two here.", page_number=2),
        ],
        metadata={"filename": "code.pdf"},
    )
    chunks = _chunker(chunk_size=30).chunk(doc)
    assert chunks
    for c in chunks:
        assert "[PAGE_" not in c.text
        assert c.page_number in (1, 2)


def test_marker_too_long_to_be_a_page_stays_text():
    # int() refuses more than 4,300 digits: such a marker used to fail the file.
    marker = "[PAGE_" + "1" * 5_000 + "]"
    chunks = _chunker(chunk_size=30).chunk(_doc(f"Article L1\nBody on page one.\n{marker}\nMore body."))
    assert any(marker in c.text for c in chunks)
    assert all(c.page_number == 1 for c in chunks)


def test_large_table_is_atomic_table_chunk():
    table = "| Domain | Value |\n|---|---|\n" + "\n".join(f"| D{i} | {' '.join(['x'] * 40)} |" for i in range(8))
    doc = _doc(f"Article L1\nSome intro prose.\n\n{table}\n\nArticle L2\nMore prose after the table.")
    chunks = _chunker(chunk_size=50).chunk(doc)
    assert any(c.chunk_type == ChunkType.TABLE for c in chunks), "expected an atomic table chunk"


def test_table_caption_travels_into_the_table_chunk():
    """A caption below its table used to open the next prose chunk, leaving the
    table untitled and the prose chunk led by a stray caption."""
    table = "| Domain | Value |\n|---|---|\n" + "\n".join(f"| D{i} | {' '.join(['x'] * 40)} |" for i in range(8))
    doc = _doc(f"Some intro prose.\n\n{table}\n\n*Table 1. Regional totals*\n\nMore prose after the table.")
    chunks = _chunker(chunk_size=50).chunk(doc)
    table_chunk = next(c for c in chunks if c.chunk_type == ChunkType.TABLE)
    assert "*Table 1. Regional totals*\n\n| Domain | Value |" in table_chunk.content
    assert all(c.chunk_type == ChunkType.TABLE for c in chunks if "Table 1. Regional totals" in c.text)


def test_split_table_repeats_its_caption_on_every_piece():
    rows = "\n".join(f"| Region {i} | {i * 11} | {i * 12} | {i * 13} |" for i in range(60))
    caption = "Table 4: " + " ".join(["Quarterly sales"] * 20)
    md = f"| Region | Q1 | Q2 | Q3 |\n|---|---|---|---|\n{rows}\n\n{caption}\n\nClosing remarks."
    chunker = _chunker(chunk_size=200)
    # csv_columns sends the table down chunk_table's CSV path.
    for meta in ({}, {"csv_columns": ["Region", "Q1", "Q2", "Q3"]}):
        tables = [c for c in chunker.chunk(_doc(md, **meta)) if c.chunk_type == ChunkType.TABLE]
        assert len(tables) > 1, "the table must split"
        for piece in tables:
            assert f"{caption}\n\n| Region | Q1 | Q2 | Q3 |" in piece.content
            assert _words(piece.text) <= chunker.max_tokens


def test_caption_beside_a_placeholder_image_stays_in_the_text():
    """A placeholder takes no caption, so the caption neither keeps an empty
    image block alive nor moves onto another block."""
    placeholder = "<image_description>\n\n[Image Placeholder]\n\n</image_description>"
    doc = _doc(f"Some prose.\n\n*Figure 2. Logo*\n\n{placeholder}\n\nMore prose.")
    joined = "\n".join(c.content for c in _chunker(chunk_size=512).chunk(doc))
    assert "Figure 2. Logo" in joined
    assert "<image_description>" not in joined


def test_oversize_article_is_split_not_dropped():
    big_body = " ".join(f"clause{i}." for i in range(200))
    doc = _doc(f"Article L1\n{big_body}")
    chunks = _chunker(chunk_size=30, max_tokens=45).chunk(doc)
    assert len(chunks) > 1, "an over-max article must be split"
    assert all(c.chunk_type == ChunkType.TEXT for c in chunks)
    # All split pieces keep the same section path.
    paths = {tuple(c.metadata["hierarchy_path"]) for c in chunks}
    assert len(paths) == 1


def test_caption_over_max_tokens_is_left_whole():
    # ``max_tokens`` is the *packing* ceiling for prose; an atomic caption is
    # exempt. Splitting one strands the figure it describes — measured on the
    # marker corpus it fragmented 55 captions for no embedding benefit.
    caption = " ".join(f"sentence{i} describing the figure." for i in range(120))
    doc = _doc(f"Article L1\nIntro prose.\n\n<image_description>{caption}</image_description>\n")
    captions = [c for c in _chunker(chunk_size=30, max_tokens=45).chunk(doc) if c.chunk_type == ChunkType.IMAGE_CAPTION]
    assert len(captions) == 1, "a caption must not be split by the packing ceiling"
    assert _words(captions[0].text) > 45


def test_caption_over_hard_max_tokens_is_split():
    # The hard bound is the embedder's window, not the packing target: past it
    # content would be silently truncated, so a pathological caption is cut.
    caption = " ".join(f"sentence{i} describing the figure." for i in range(120))
    doc = _doc(f"Article L1\nIntro prose.\n\n<image_description>{caption}</image_description>\n")
    chunks = _chunker(chunk_size=30, max_tokens=45, hard_max_tokens=200).chunk(doc)
    captions = [c for c in chunks if c.chunk_type == ChunkType.IMAGE_CAPTION]
    assert len(captions) > 1, "a caption past the hard bound must be split"
    assert all(_words(c.text) <= 200 for c in captions)


def test_hard_max_tokens_cuts_as_few_times_as_possible():
    # Splitting back down to ``chunk_size`` would shred a tripped caption; the
    # net packs to the bound itself instead.
    caption = " ".join(f"sentence{i} describing the figure." for i in range(120))
    doc = _doc(f"Article L1\nIntro prose.\n\n<image_description>{caption}</image_description>\n")
    captions = [
        c
        for c in _chunker(chunk_size=30, max_tokens=45, hard_max_tokens=300).chunk(doc)
        if c.chunk_type == ChunkType.IMAGE_CAPTION
    ]
    assert len(captions) <= 3, f"expected a minimal number of cuts, got {len(captions)}"


def test_split_caption_never_ends_on_its_own_heading():
    # VLM captions carry their own ``###`` sub-headings, so packing paragraphs
    # could strand one at a piece's end, away from the body it introduces.
    body = " ".join(f"detail{i} about the chart." for i in range(60))
    caption = f"{body}\n\n### Key Trends\n\n{body}\n\n### Conclusions\n\n{body}"
    doc = _doc(f"Article L1\nIntro.\n\n<image_description>{caption}</image_description>\n")
    chunks = _chunker(chunk_size=40, max_tokens=60, hard_max_tokens=120).chunk(doc)
    captions = [c for c in chunks if c.chunk_type == ChunkType.IMAGE_CAPTION]
    assert len(captions) > 1, "expected the caption to be split"
    for chunk in captions:
        last = [line for line in chunk.text.splitlines() if line.strip()][-1]
        assert not last.lstrip().startswith("#"), f"heading stranded at chunk end: {last!r}"


def test_public_chunker_keeps_merged_text_within_character_limit(monkeypatch):
    document = ProcessedDocument(
        document_id="d1",
        text_blocks=[TextBlock(text="beta\n\nx\n\n😀", page_number=1)],
        metadata={},
    )
    chunker = _chunker(chunk_size=25, hard_max_tokens=8, length_function=len, layout="flowing")
    original_merge = chunker._merge_small
    merge_calls = []

    def record_merge(units, filename):
        merge_calls.append(True)
        return original_merge(units, filename)

    monkeypatch.setattr(chunker, "_merge_small", record_merge)
    chunks = chunker.chunk(document)

    assert merge_calls
    assert all(chunk.token_count == len(chunk.text) <= 8 for chunk in chunks)
    assert [word for chunk in chunks for word in chunk.content.split()] == ["beta", "x", "😀"]


def test_merge_small_counts_joiners_and_updates_token_count():
    chunker = _chunker(chunk_size=25, hard_max_tokens=8, length_function=len, layout="flowing")
    units = [_Unit([], text, len(text), pages={1}) for text in ("beta", "x", "😀")]

    merged = chunker._merge_small(units, "")

    assert [unit.text for unit in merged] == ["beta\n\nx", "😀"]
    assert all(unit.tokens == len(unit.text) <= 8 for unit in merged)


def test_greedy_split_does_not_rehome_heading_past_max_tokens():
    pieces = _greedy_split("alpha beta\n\n### Heading\n\ngamma delta", 2, 2, _words)

    assert pieces == ["alpha beta", "### Heading", "gamma delta"]
    assert all(_words(piece) <= 2 for piece in pieces), pieces


def test_greedy_split_counts_joiner_when_packing_to_target():
    pieces = _greedy_split("a\n\n### H\n\nb", 6, 6, len)

    assert pieces == ["a", "### H", "b"]
    assert all(len(piece) <= 6 for piece in pieces), pieces


def test_greedy_split_keeps_hard_limit_when_target_is_larger():
    pieces = _greedy_split("aa\n\nbb", 8, 4, len)
    wrapped = _greedy_split("aa bb cc dd", 8, 4, len)

    assert pieces == ["aa", "bb"]
    assert all(len(piece) <= 4 for piece in pieces), pieces
    assert wrapped == ["aa", "bb", "cc", "dd"]
    assert all(len(piece) <= 4 for piece in wrapped), wrapped


def test_greedy_split_rehomes_heading_when_receiver_still_fits():
    pieces = _greedy_split("alpha beta\n\n### Heading\n\ngamma delta", 4, 4, _words)

    assert pieces == ["alpha beta", "### Heading\n\ngamma delta"]
    assert all(_words(piece) <= 4 for piece in pieces), pieces


def test_greedy_split_rehomes_intact_heading_after_sentence_split_when_it_fits():
    pieces = _greedy_split("alpha beta.\n### Heading.\ngamma delta.", 2, 4, _words)

    assert pieces == ["alpha beta.", "### Heading.\n\ngamma delta."]
    assert all(_words(piece) <= 4 for piece in pieces), pieces


def test_greedy_split_does_not_rehome_hard_wrapped_heading_fragment():
    pieces = _greedy_split("#### **Article L700-2 w1 details", 2, 4, _words)

    assert pieces == ["#### **Article", "L700-2 w1", "details"]
    assert all(_words(piece) <= 4 for piece in pieces), pieces


def test_greedy_split_does_not_rehome_sentence_split_heading_fragment():
    pieces = _greedy_split("## Scope. alpha beta. gamma delta epsilon", 2, 4, _words)

    assert pieces == ["## Scope.", "alpha beta.", "gamma delta epsilon"]


def test_greedy_split_rehomes_complete_heading_from_word_wrapped_item():
    pieces = _greedy_split("### Heading\nalpha beta gamma", 2, 4, _words)

    assert pieces == ["### Heading\n\nalpha beta", "gamma"]
    assert all(_words(piece) <= 4 for piece in pieces), pieces


def test_greedy_split_cascades_consecutive_headings_to_nonempty_receiver():
    text = "### A\n\n### B\n\nbody"
    pieces = _greedy_split(text, 2, 5, _words)
    bounded_pieces = _greedy_split(text, 2, 4, _words)

    assert pieces == [text]
    assert bounded_pieces == ["### A", "### B\n\nbody"]
    assert all(_words(piece) <= 4 for piece in bounded_pieces), bounded_pieces


def test_greedy_split_rehomes_headings_packed_together_when_combined_piece_fits():
    text = "intro\n\n### A\n\n### B\n\nbody"

    pieces = _greedy_split(text, 5, 8, _words)

    assert pieces == ["intro", "### A\n\n### B\n\nbody"]
    assert all(_words(piece) <= 8 for piece in pieces), pieces


def test_greedy_split_keeps_rehomed_heading_run_within_max_tokens():
    text = "intro\n\n### A\n\n### B\n\nbody extra"

    pieces = _greedy_split(text, 5, 5, _words)

    assert pieces == ["intro\n\n### A", "### B\n\nbody extra"]
    assert all(_words(piece) <= 5 for piece in pieces), pieces


def test_greedy_split_distinguishes_fragment_from_duplicate_source_heading():
    text = "#### **Article L700-2 w1 details\n\n#### **Article\n\nalpha beta"
    pieces = _greedy_split(text, 2, 4, _words)

    assert pieces == ["#### **Article", "L700-2 w1", "details", "#### **Article\n\nalpha beta"]


def test_breakless_paragraph_splits_on_clauses_not_mid_sentence():
    # A long recital with no '.' — only semicolons/commas. Word-wrapping was the
    # only fallback, so pieces landed mid-sentence; the clause ladder splits on
    # the punctuation that is actually there.
    clauses = "; ".join(f"considerant que le point {i} demeure applicable" for i in range(40))
    doc = _doc(f"Article L1\n{clauses}")
    chunks = _chunker(chunk_size=30, max_tokens=45).chunk(doc)
    assert len(chunks) > 1, "the recital must be split"
    for chunk in chunks:
        body = (chunk.content or chunk.text).strip()
        body = body.split("]", 1)[-1].strip() if body.startswith("[Source") else body
        assert body.startswith(("considerant", "Article")), f"piece opens mid-clause: {body[:60]!r}"


def test_small_caption_does_not_break_the_merge_chain():
    # Slide shape: heading, one-line label, tiny caption, one-line label. The
    # atomic caption used to sit between the two under-min labels and block
    # merging, leaving three tiny chunks per slide.
    md = "## Slide One\n\nSales by brand\n\n<image_description>RG</image_description>\n\nIn percent\n"
    chunks = _chunker(chunk_size=60).chunk(_doc(md))
    assert len(chunks) == 1, f"slide should collapse into one chunk, got {len(chunks)}"
    assert "Sales by brand" in chunks[0].text
    assert "In percent" in chunks[0].text


def test_same_page_slide_collapses_across_atomic_types():
    # A slide is page-atomic: label + table + label belong in one chunk. The
    # structural route refuses tables, so only the same-page route can do this.
    rows = "\n".join(f"| D{i} | {' '.join(['x'] * 12)} |" for i in range(8))
    md = f"## Slide One\n\nSales by brand\n\n| Domain | Value |\n|---|---|\n{rows}\n\nIn percent\n"
    chunks = _chunker(chunk_size=512).chunk(_doc(md, page=3))
    assert len(chunks) == 1, f"one slide should be one chunk, got {len(chunks)}"
    assert "Sales by brand" in chunks[0].text
    assert "In percent" in chunks[0].text


def test_headingless_unit_does_not_chain_unrelated_sections():
    # ``_compatible([], X)`` used to be True, so a path-less cover block could
    # absorb content from an unrelated deep section on another page.
    body = " ".join(["alpha"] * 60)
    doc = ProcessedDocument(
        document_id="d1",
        text_blocks=[
            TextBlock(text="COVER PAGE 2025", page_number=1),
            TextBlock(text=f"# Book One\n\n## Chapter A\n\n{body}", page_number=9),
        ],
        metadata={"filename": "code.pdf"},
    )
    chunks = _chunker(chunk_size=512).chunk(doc)
    cover = next(c for c in chunks if "COVER PAGE 2025" in c.text)
    assert "alpha" not in cover.text, "cover block absorbed an unrelated section"


def test_table_does_not_absorb_prose_from_another_page():
    # Off-page, only the structural route applies and it excludes tables, so a
    # stray label cannot be glued to a table it does not belong to. (On the same
    # page it may — see test_same_page_slide_collapses_across_atomic_types.)
    # Large enough that the whole document does not collapse into one chunk —
    # this exercises the structural merge route, not the short-document path.
    rows = "\n".join(f"| D{i} | {' '.join(['x'] * 12)} |" for i in range(8))
    filler = " ".join(f"sentence{i} of ordinary prose." for i in range(400))
    doc = ProcessedDocument(
        document_id="d1",
        text_blocks=[
            TextBlock(text=f"## Slide One\n\n| Domain | Value |\n|---|---|\n{rows}\n\n{filler}\n", page_number=2),
            TextBlock(text="## Slide One\n\nStray label", page_number=7),
        ],
        metadata={"filename": "code.pdf"},
    )
    tables = [c for c in _chunker(chunk_size=512).chunk(doc) if c.chunk_type == ChunkType.TABLE]
    assert tables, "the table must stay its own chunk(s)"
    for table in tables:
        assert "Stray label" not in table.text, "table absorbed prose from another page"


def test_csv_units_never_merge_and_keep_row_metadata():
    chunker = _chunker(chunk_size=100, min_tokens=50)
    units = [
        _Unit([], "first row", 2, pages={1}, metadata={"csv_row_start": 2, "csv_row_end": 2}),
        _Unit([], "second row", 2, pages={1}, metadata={"csv_row_start": 3, "csv_row_end": 3}),
    ]

    merged = chunker._merge_small(units, "people.csv")

    assert [unit.metadata["csv_row_start"] for unit in merged] == [2, 3]
    assert [unit.text for unit in merged] == ["first row", "second row"]


def test_oversize_table_row_is_never_sentence_split():
    # Tables are exempt from ``_enforce_ceiling``: a row over the ceiling is
    # indivisible, and slicing it mid-sentence yields a fragment that is neither
    # a valid row nor carries its column headers. Measured on the marker corpus,
    # a row-level fallback doubled total excess tokens — see _enforce_ceiling.
    doc = _doc(f"Article L1\nIntro.\n\n| Ref | Text |\n|---|---|\n| R1 | {' '.join(['word'] * 200)} |\n")
    tables = [c for c in _chunker(chunk_size=30, max_tokens=45).chunk(doc) if c.chunk_type == ChunkType.TABLE]
    assert len(tables) == 1
    assert _words(tables[0].text) > 45, "the row is kept whole rather than mangled"


def test_markdown_headings_also_detected():
    # Bodies are kept above min_tokens so the two sibling chapters don't pack
    # together — this isolates heading *detection*, not sibling merging.
    body_a = " ".join(["alpha"] * 20)
    body_b = " ".join(["beta"] * 20)
    md = f"# Book One\n\n## Chapter A\n\nArticle L1\n{body_a}\n\n## Chapter B\n\nArticle L2\n{body_b}"
    chunks = _chunker(chunk_size=25).chunk(_doc(md))
    l2 = next(c for c in chunks if "Article L2" in (c.content or ""))
    assert "Chapter B" in l2.metadata["hierarchy_path"]
    assert "Chapter A" not in l2.metadata["hierarchy_path"]


def test_flat_markdown_hierarchy_keeps_all_ancestors():
    # Marker emits an entire legal hierarchy at a single ``#`` level. Taking the
    # flat markdown depth would let these same-level headings pop one another off
    # the stack, collapsing the breadcrumb to just the innermost heading and
    # dropping every ancestor — including the document title. Structural keywords
    # must re-establish the nesting so the whole path survives.
    md = (
        "# Code de l'entrée et du séjour\n\n"
        "# Partie législative\n\n"
        "# Livre I : Dispositions générales\n\n"
        "# Titre I : Champ d'application\n\n"
        "Article L110-1\n"
        "Le présent code régit l'entrée et le séjour des étrangers en France.\n"
    )
    chunk = _chunker(chunk_size=40).chunk(_doc(md))[0]
    path = chunk.metadata["hierarchy_path"]
    assert path == [
        "Code de l'entrée et du séjour",
        "Partie législative",
        "Livre I : Dispositions générales",
        "Titre I : Champ d'application",
    ]


def test_escaped_emphasis_marker_is_a_leaf_not_a_heading():
    # Marker escapes emphasis inside a marker (``Article R\*352-1*`` for an
    # italic ``R*352-1*``). The stray backslash must not push the marker off the
    # leaf test and into the heading stack, or it pollutes the breadcrumb of
    # every chunk beneath it.
    md = (
        "# Livre I : Dispositions\n\n"
        r"Article R\*352-1*"
        "\nL'autorité administrative statue sur la demande dans les conditions prévues.\n"
    )
    chunk = _chunker(chunk_size=40).chunk(_doc(md))[0]
    assert chunk.metadata["hierarchy_path"] == ["Livre I : Dispositions"]
    assert not any("352-1" in h for h in chunk.metadata["hierarchy_path"])


def test_non_structural_headings_stay_out_of_breadcrumb():
    # Parsers mark captions, TOC leaders, image credits, bare page numbers,
    # amendment enumerations, and stray sentences as `#` headings. None should
    # become a section label; the real heading must remain the breadcrumb, and
    # the rejected line stays as body content.
    body = " ".join(["lorem"] * 30)
    md = (
        "## Real Section\n\n"
        "# Figure 2 - Examples of computing services\n\n"
        "# SUMMARY INTRODUCTION .......... 17\n\n"
        "# photo © oticki - stock.adobe.com\n\n"
        "# 1\n\n"
        "# 11° L'article L. 413-3 est ainsi rédigé :\n\n"
        "# The strategy implemented since 2018 has produced measurable and lasting national results\n\n"
        f"Article L1\n{body}\n"
    )
    chunks = _chunker(chunk_size=60).chunk(_doc(md))
    l1 = next(c for c in chunks if "Article L1" in (c.content or ""))
    assert l1.metadata["hierarchy_path"] == ["Real Section"]
    # None of the rejected lines became a section label anywhere.
    labels = {h for c in chunks for h in c.metadata["hierarchy_path"]}
    assert labels == {"Real Section"}
    # The rejected lines are preserved as body somewhere, not lost.
    alltext = "\n".join(c.text for c in chunks)
    assert "Figure 2" in alltext
    assert "The strategy implemented since 2018" in alltext


def test_keyword_sentence_is_not_taken_as_heading():
    # A body sentence opening with a structural keyword (common in pymupdf output,
    # which emits no `#` headings) must not be mistaken for a `Partie` heading.
    md = "# Livre I : Dispositions\n\npartie de ce total doit être expliquée par la hausse observée cette année.\n"
    chunk = _chunker(chunk_size=60).chunk(_doc(md))[0]
    assert chunk.metadata["hierarchy_path"] == ["Livre I : Dispositions"]


def test_annexe_heading_is_structural():
    md = (
        "# Annexe 1 - Suivi de la mise en œuvre des propositions pour 2024 et années suivantes\n\n"
        "Article L1\nLe contenu de l'annexe figure ci-après pour information du lecteur.\n"
    )
    chunk = _chunker(chunk_size=60).chunk(_doc(md))[0]
    assert any("Annexe 1" in h for h in chunk.metadata["hierarchy_path"])


def test_span_anchor_stripped_from_heading():
    md = '# <span id="page-46-0"></span>Dispositions générales\n\nArticle L1\nLe présent article régit les conditions applicables.\n'
    chunk = _chunker(chunk_size=60).chunk(_doc(md))[0]
    assert chunk.metadata["hierarchy_path"] == ["Dispositions générales"]


def test_empty_document_returns_no_chunks():
    assert _chunker().chunk(ProcessedDocument(document_id="d1", text_blocks=[])) == []
    assert _chunker().chunk(_doc("   \n  \n")) == []


def test_hard_max_tokens_derived_from_embedder_window():
    # The bound tracks the embedder the partition actually uses, not chunk_size:
    # a partition on a small-context embedder must get a tighter bound.
    from types import SimpleNamespace

    from core.chunking.factory import resolve_hard_max_tokens

    cfg = SimpleNamespace(hard_max_tokens=None)
    assert resolve_hard_max_tokens(cfg, 2047) == 1023
    assert resolve_hard_max_tokens(cfg, 8192) == 4096
    # No known window => no invented bound (chunk_size says nothing about it).
    assert resolve_hard_max_tokens(cfg, None) is None
    # An explicit setting always wins.
    assert resolve_hard_max_tokens(SimpleNamespace(hard_max_tokens=777), 8192) == 777


def test_hard_wrap_respects_target_for_token_dense_words():
    """Word count only estimates token count. A slice of token-dense words
    (URLs, long identifiers) tokenises far above the average, so slicing purely
    on ceil(tokens/target) could emit a piece over the ceiling."""
    from core.chunking.structured_section import _hard_wrap

    # 4 tokens per "word", so a word-uniform slice overshoots a token budget.
    def dense(text: str) -> int:
        return len(text.split()) * 4

    words = " ".join(f"w{i}" for i in range(40))
    for piece in _hard_wrap(words, 20, dense):
        assert dense(piece) <= 20, f"piece over target: {dense(piece)}"


def test_hard_wrap_emits_an_oversize_single_word_alone():
    from core.chunking.structured_section import _hard_wrap

    pieces = _hard_wrap("short " + "x" * 400, 5, _words)
    assert pieces, "must not drop the text"
    assert any("x" * 400 in p for p in pieces), "the long word survives intact"


def test_invalid_leaf_pattern_fails_at_config_load():
    import pytest
    from core.config.chunking import ChunkerConfig

    ChunkerConfig(leaf_patterns=[r"^\s*Article\s+\d"])  # valid: no raise
    with pytest.raises(ValueError, match="invalid leaf_patterns regex"):
        ChunkerConfig(leaf_patterns=["^(unclosed"])


def test_non_positive_token_bounds_fail_at_config_load():
    import pytest
    from core.config.chunking import ChunkerConfig

    for field in ("min_tokens", "max_tokens", "hard_max_tokens"):
        with pytest.raises(ValueError):
            ChunkerConfig(**{field: 0})
        with pytest.raises(ValueError):
            ChunkerConfig(**{field: -1})


def test_hard_max_survives_the_small_merge_pass():
    """_pack enforced the bound and _merge_small immediately undid it: the split
    pieces land under min_tokens, share a page, take the permissive same-page
    route, and fold back under the (larger) max_tokens ceiling. The band must
    collapse under the bound so every downstream budget respects it."""
    caption = " ".join(f"word{i}" for i in range(300))
    doc = _doc(f"Article L1\nIntro.\n\n<image_description>{caption}</image_description>\n")
    chunks = _chunker(chunk_size=512, hard_max_tokens=60).chunk(doc)
    assert len(chunks) > 1, "the caption must stay split"
    assert all(c.token_count <= 60 for c in chunks), [c.token_count for c in chunks]


def test_hard_max_bounds_prose_not_just_atomic_units():
    """_enforce_ceiling only runs on atomic units, so prose was bounded solely
    by max_tokens (derived from chunk_size) and could overflow a small
    embedder window untouched."""
    prose = " ".join(f"clause{i}." for i in range(600))
    chunks = _chunker(chunk_size=512, hard_max_tokens=60).chunk(_doc(f"Article L1\n{prose}"))
    assert all(c.token_count <= 60 for c in chunks), max(c.token_count for c in chunks)


def test_hard_max_above_the_band_changes_nothing():
    """The normal case: a 2047-token window gives a 1023 bound, well above the
    768 packing ceiling, so the band is untouched."""
    prose = " ".join(f"clause{i}." for i in range(600))
    doc = _doc(f"Article L1\n{prose}")
    with_bound = _chunker(chunk_size=512, hard_max_tokens=1023).chunk(doc)
    without = _chunker(chunk_size=512).chunk(doc)
    assert [c.token_count for c in with_bound] == [c.token_count for c in without]


@pytest.mark.parametrize("layout", ["flowing", "paginated"])
@pytest.mark.parametrize("limit", [1, 8, 20])
def test_long_header_respects_hard_max_without_losing_body(layout, limit):
    heading = "Titre " + " ".join(f"mot{i}" for i in range(12))
    body = "un deux trois quatre cinq six sept huit neuf dix onze douze"
    chunks = _chunker(chunk_size=32, hard_max_tokens=limit, layout=layout).chunk(_doc(f"{heading}\n\n{body}"))
    assert chunks
    assert all(c.token_count <= limit for c in chunks), [c.text for c in chunks]
    assert " ".join(c.content for c in chunks).split() == f"{heading} {body}".split()
    assert all(c.metadata["hierarchy_path"] == [heading] for c in chunks)


def test_long_filename_and_deep_heading_path_leave_room_for_body():
    heading = "Titre " + " ".join(f"section{i}" for i in range(20))
    filename = " ".join(f"name{i}" for i in range(30)) + ".pdf"
    doc = _doc(f"# Outer\n\n## Inner\n\n{heading}\n\nSome body text.", filename=filename)
    chunks = _chunker(chunk_size=32, hard_max_tokens=16).chunk(doc)
    assert chunks
    assert all(c.token_count <= 16 for c in chunks), [c.text for c in chunks]
    assert all(c.metadata["filename"] == filename for c in chunks)
    joined = " ".join(c.content for c in chunks)
    for text in ("Outer", "Inner", heading, "Some body text."):
        assert text in joined


def test_header_sanitizes_control_characters_in_headings():
    chunks = _chunker().chunk(_doc("Titre Hello\x07world\n\nSome body text."))
    assert chunks[0].header
    assert "\x07" not in chunks[0].header
    assert "Helloworld" in chunks[0].header


@pytest.mark.parametrize(
    "length_function", [len, lambda text: len(text) // 4], ids=["characters", "quarter-characters"]
)
def test_header_budget_uses_the_injected_token_counter(length_function):
    heading = "Titre " + " ".join(f"mot{i}" for i in range(20))
    body = "un deux trois quatre cinq six sept huit neuf dix onze douze"
    chunks = _chunker(chunk_size=28, max_tokens=28, hard_max_tokens=14, length_function=length_function).chunk(
        _doc(f"{heading}\n\n{body}", page=9, filename="")
    )
    assert chunks
    assert all(length_function(c.text) <= 14 for c in chunks), [c.text for c in chunks]
    assert all(c.token_count == length_function(c.text) for c in chunks)
    assert " ".join(c.content for c in chunks).split() == f"{heading} {body}".split()


def test_bounded_header_keeps_the_innermost_heading():
    doc = _doc("# Outer\n\n## Middle\n\n### Inner\n\nSome body text.")
    chunks = _chunker(chunk_size=20, hard_max_tokens=20).chunk(doc)
    assert chunks
    assert all("Section: Middle > Inner]" in c.header for c in chunks)
    assert all("Outer" not in c.header for c in chunks)
    assert all(c.metadata["hierarchy_path"] == ["Outer", "Middle", "Inner"] for c in chunks)


def test_small_header_keeps_its_existing_format():
    chunk = _chunker().chunk(_doc("# Title\n\nSome body text.", page=9))[0]
    assert chunk.header == "[Source: code.pdf | Page: 9 | Section: Title]"
    assert chunk.text == f"{chunk.header}\n\n{chunk.content}"


def test_every_chunk_of_a_named_file_has_a_source_header():
    doc = ProcessedDocument(
        document_id="d",
        text_blocks=[TextBlock(text="# Titre I\n\nArticle L1\nSome body text here.")],
        metadata={"filename": "report.pdf"},
    )
    chunks = _chunker(chunk_size=512).chunk(doc)
    assert chunks
    assert all(c.header.startswith("[Source: report.pdf") for c in chunks)
    assert all(c.text.startswith(f"{c.header}\n\n") for c in chunks)


def test_a_document_without_a_name_gets_a_header_without_source():
    doc = ProcessedDocument(document_id="d", text_blocks=[TextBlock(text="Some body text here.")], metadata={})
    chunk = _chunker(chunk_size=512).chunk(doc)[0]
    assert chunk.header == "[Page: 1]"
    assert chunk.text == "[Page: 1]\n\nSome body text here."


_MULTI_SECTION_PAGE = """Titre Ier : Dispositions fiscales

Chapitre Ier : Taux

Article L110-1
Le taux normal de la taxe sur la valeur ajoutée est fixé à 20 %.

Titre II : Dispositions sanitaires

Chapitre Ier : Vaccination

Article L210-1
La vaccination antidiphtérique est obligatoire pour les mineurs.

Titre III : Dispositions relatives au travail

Article L310-1
La durée légale du travail effectif est fixée à trente-cinq heures.
"""


def test_same_page_merge_does_not_span_unrelated_sections():
    """A slide is a section, so merging on a shared page is safe there. Dense
    text puts several short units per page under different headings — merging
    on page alone produced one chunk holding a tax, health and labour article
    with hierarchy_path=[], erasing every Titre from the header AND metadata.
    """
    chunks = _chunker(chunk_size=512).chunk(_doc(_MULTI_SECTION_PAGE))
    assert len(chunks) > 1, "articles from different Titres must not merge"
    for chunk in chunks:
        assert chunk.metadata["hierarchy_path"], f"breadcrumb erased: {chunk.text[:60]!r}"
    titres = {c.metadata["hierarchy_path"][0] for c in chunks}
    assert len(titres) == 3, f"expected one chunk per Titre, got {titres}"


def test_merge_never_leaves_a_chunk_without_a_breadcrumb():
    """Independent of the route taken: if either side had a path, the merged
    unit keeps one. Losing it entirely puts the heading beyond both dense and
    sparse retrieval, since BM25 is declared over ``text`` alone."""
    md = "## Chapter A\n\nShort intro.\n\nSome trailing note.\n"
    for chunk in _chunker(chunk_size=512).chunk(_doc(md)):
        assert chunk.metadata["hierarchy_path"], f"no breadcrumb on {chunk.text[:60]!r}"


def test_headings_stay_in_the_body_not_only_in_the_header():
    """Path-shortening steps can drop a heading from the header's breadcrumb, so
    the body has to keep its own copy for it to reach the index."""
    doc = _doc("# Livre Ier\n\n## Titre Ier\n\nArticle L110-1\nLe present code regit le sejour.")
    joined = "\n".join(c.content for c in _chunker(chunk_size=512).chunk(doc))
    for heading in ("Livre Ier", "Titre Ier"):
        assert heading in joined, f"{heading!r} absent from every chunk's body"


def test_split_pieces_report_the_pages_they_actually_cover():
    """Copying the parent's page set into every piece made page_number the
    unit's first page for all of them and page_range its full span — the
    citation UI then points at page 1 of a four-page document."""
    doc = ProcessedDocument(
        document_id="d1",
        text_blocks=[
            TextBlock(text=" ".join(f"Page {p} sentence {i} about policy." for i in range(40)), page_number=p)
            for p in (1, 2, 3, 4)
        ],
        metadata={"filename": "code.pdf"},
    )
    chunks = _chunker(chunk_size=120).chunk(doc)
    assert len(chunks) > 1, "a four-page unit must split"
    for chunk in chunks:
        body = chunk.content or ""
        opening_page = int(body.split()[1])  # "Page N sentence ..."
        assert chunk.page_number == opening_page, f"page={chunk.page_number} for text on page {opening_page}"
        assert chunk.metadata["page_range"] == str(opening_page)


def test_paragraph_breaks_survive_into_the_body():
    """Blank lines were dropped and the body joined with single newlines, so
    _greedy_split's paragraph rung never matched: every oversize unit fell
    through to the sentence ladder, which rejoins with ' ' and welds headings
    into the middle of prose lines."""
    src = "\n\n".join(
        ["Intro sentence here."]
        + [f"**Section {i}**\n\nBody {i} " + " ".join(f"filler{j}." for j in range(60)) for i in range(4)]
    )
    chunks = _chunker(chunk_size=120).chunk(_doc(src))
    joined = "\n".join(c.content or "" for c in chunks)
    assert "\n\n" in joined, "paragraph breaks erased"
    # Same-line only: ".\n\n**Section**" is the correct shape, ". **Section**" is not.
    welded = re.findall(r"\.[ \t]+\*\*[^*]+\*\*", joined)
    assert not welded, f"headings welded into prose lines: {welded[:3]}"


def test_heading_markdown_survives_into_the_body():
    """The body copy of a heading keeps its ``#`` markers: the depth is the
    cheapest signal of nesting, the chunk is markdown-rendered downstream, and
    recursive_splitter keeps heading lines verbatim — a flattened copy would
    silently degrade every chunk of a partition that switched."""
    doc = _doc(
        "### List of Figures\n\nFigure 1.1: Approaches ... 10\n\n### Acknowledgements\n\nThe authors thank the policymakers."
    )
    body = "\n".join(c.content or "" for c in _chunker(chunk_size=512).chunk(doc))
    assert "### List of Figures" in body
    assert "### Acknowledgements" in body


def test_heading_body_copy_drops_parser_html_anchors():
    """Marker leaves ``<span id="page-46-0">`` anchors in heading lines; those
    are parser noise, unlike the markdown itself."""
    doc = _doc('## <span id="page-5-0"></span>Corporate Responsibility\n\nWe have chosen to act.')
    body = "\n".join(c.content or "" for c in _chunker(chunk_size=512).chunk(doc))
    assert "## Corporate Responsibility" in body
    assert "<span" not in body


def test_image_placeholder_marker_never_reaches_the_chunk_text():
    caption = "[Image Placeholder]\n\n92 000 COLLABORATEURS 27 000 AVTOVAZ " + " ".join(f"detail{i}" for i in range(60))
    doc = _doc(f"Article L1\nIntro.\n\n<image_description>\n\n{caption}\n\n</image_description>\n")
    joined = "\n".join(c.text for c in _chunker(chunk_size=512).chunk(doc))
    assert "92 000 COLLABORATEURS" in joined
    assert "[Image Placeholder]" not in joined


def _paged(pages: list[str]) -> ProcessedDocument:
    return ProcessedDocument(
        document_id="d1",
        text_blocks=[TextBlock(text=t, page_number=i + 1) for i, t in enumerate(pages)],
        metadata={"filename": "deck.pdf"},
    )


_SLIDES = [f"## Slide {i}\n\nHeadline {i} for this slide.\n\nA short supporting line." for i in range(12)]


def test_paginated_document_is_chunked_one_per_page():
    """A page in a deck IS a section, so the page is the right boundary there.
    Opt-in: the default is "flowing" until this path carries the same contract
    as the main one (table typing, chunk_table, dewrap_paragraphs)."""
    chunks = _chunker(chunk_size=512, layout="auto").chunk(_paged(_SLIDES))
    assert len(chunks) == len(_SLIDES), f"expected one chunk per slide, got {len(chunks)}"
    assert [c.page_number for c in chunks] == list(range(1, len(_SLIDES) + 1))


def test_dense_document_is_not_detected_as_paginated():
    """Conservative on purpose: chunking a report per page is worse than not
    firing on a real deck."""
    dense = [f"## Section {i}\n\n" + " ".join(f"word{j}" for j in range(600)) for i in range(12)]
    assert not _chunker(chunk_size=512)._looks_paginated(_paged(dense))
    # …and a real deck is detected.
    assert _chunker(chunk_size=512)._looks_paginated(_paged(_SLIDES))
    # Too few pages to judge.
    assert not _chunker(chunk_size=512)._looks_paginated(_paged(_SLIDES[:4]))


def test_layout_can_be_forced_either_way():
    forced_off = _chunker(chunk_size=512, layout="flowing").chunk(_paged(_SLIDES))
    assert len(forced_off) < len(_SLIDES), "layout='flowing' must bypass detection"
    # And "flowing" is the default, so a deck is NOT page-chunked unless asked.
    assert len(_chunker(chunk_size=512).chunk(_paged(_SLIDES))) == len(forced_off)
    dense = [f"## Section {i}\n\n" + " ".join(f"word{j}" for j in range(300)) for i in range(10)]
    forced_on = _chunker(chunk_size=512, layout="paginated").chunk(_paged(dense))
    assert len(forced_on) == len(dense), "layout='paginated' must force page boundaries"


def test_short_document_is_not_split():
    """Nothing to gain from splitting a document that already fits: the reader
    loses the surrounding context and retrieval gains no precision."""
    doc = _doc("# Note\n\n## Contexte\n\n" + " ".join(f"mot{i}" for i in range(120)) + "\n\n## Conclusion\n\nVoila.")
    chunks = _chunker(chunk_size=512).chunk(doc)
    assert len(chunks) == 1, f"a short document should stay whole, got {len(chunks)}"
    assert "Contexte" in chunks[0].text and "Conclusion" in chunks[0].text


def test_short_document_still_splits_when_sections_share_no_ancestor():
    """The collapse must not erase breadcrumbs — four Titres sharing no ancestor
    would land in one vector with hierarchy_path empty."""
    chunks = _chunker(chunk_size=512).chunk(_doc(_MULTI_SECTION_PAGE))
    assert len(chunks) > 1
    assert all(c.metadata["hierarchy_path"] for c in chunks)


def test_heading_before_a_figure_travels_with_it():
    """A heading opens a unit with no body yet; a figure right after it used to
    force-flush that heading-only unit, which _merge_small then folded BACKWARD
    into the previous chunk — stranding the heading at the end of a section it
    does not introduce, with its content in the next chunk."""
    caption = " ".join(f"detail{i} of the figure" for i in range(80))
    doc = _doc(
        "## Section A\n\nBody of section A here.\n\n"
        f"### 3.1.4 Interface conversationnelle\n\n<image_description>{caption}</image_description>\n"
    )
    chunks = _chunker(chunk_size=512).chunk(doc)
    for chunk in chunks:
        lines = [ln for ln in (chunk.content or "").splitlines() if ln.strip()]
        assert not lines[-1].lstrip().startswith("#"), f"chunk ends on a heading: {lines[-1]!r}"
    figure = next(c for c in chunks if "detail0" in (c.content or ""))
    assert "3.1.4 Interface conversationnelle" in figure.content, "heading left its figure behind"


def test_headings_only_unit_never_merges_backward():
    from core.chunking.structured_section import _is_headings_only, _Unit

    is_heading = _chunker()._is_heading_line
    assert _is_headings_only(_Unit(heading_path=[], text="## Title\n\n### Sub", tokens=4), is_heading)
    assert _is_headings_only(_Unit(heading_path=[], text="## Title\n\nParagraphe 2 : Objet", tokens=6), is_heading)
    assert not _is_headings_only(_Unit(heading_path=[], text="## Title\n\nBody line.", tokens=5), is_heading)


def test_split_table_keeps_its_column_header_on_every_piece():
    """chunk_table replays the block's leading lines as the column header. Once
    a heading travelled into the atomic unit, the heading was replayed instead
    and every continuation piece became unlabelled numbers."""
    rows = "\n".join(f"| Region {i} | {i * 11} | {i * 12} | {i * 13} |" for i in range(60))
    doc = _doc(f"## Regional breakdown\n\n| Region | Q1 | Q2 | Q3 |\n|---|---|---|---|\n{rows}\n")
    tables = [c for c in _chunker(chunk_size=200).chunk(doc) if c.chunk_type == ChunkType.TABLE]
    assert len(tables) > 1, "the table must split"
    for piece in tables:
        assert "| Region | Q1 | Q2 | Q3 |" in piece.text, f"column header missing: {piece.text[:70]!r}"
    assert "Regional breakdown" in tables[0].text, "the heading should lead the first piece"


def test_split_table_under_an_anchored_article_heading_keeps_its_column_header():
    """Marker anchors a heading with a page ``<span>``. The chunk keeps the line
    without it, where the article test then reads ``Article L110-5`` as content,
    not a heading: the line must still be recognised in front of the table."""
    rows = "\n".join(f"| Region {i} | {i * 11} | {i * 12} | {i * 13} |" for i in range(60))
    heading = '## <span id="page-1-0"></span>Article L110-5'
    doc = _doc(f"{heading}\n\n| Region | Q1 | Q2 | Q3 |\n|---|---|---|---|\n{rows}\n")
    tables = [c for c in _chunker(chunk_size=200).chunk(doc) if c.chunk_type == ChunkType.TABLE]
    assert len(tables) > 1, "the table must split"
    for piece in tables:
        assert "| Region | Q1 | Q2 | Q3 |" in piece.text, f"column header missing: {piece.text[:70]!r}"
    assert "## Article L110-5" in tables[0].content, "the heading should lead the first piece"
    assert all("Article L110-5" not in piece.content for piece in tables[1:]), "the heading must not be replayed"


# The heading in front of a split table is recognised the way the chunker
# recognised it when it opened the section: every default keyword, including
# ``Paragraphe``, and a deployment's own ``heading_keywords``. Otherwise the
# heading is replayed as the column header of every piece (#1375).
@pytest.mark.parametrize(
    ("heading", "keywords"),
    [
        ("Paragraphe 3 : Ventilation régionale", None),
        ("Rubrique 4 : Ventilation régionale", ["rubrique"]),
    ],
)
def test_split_table_under_a_keyword_heading_keeps_its_column_header(heading, keywords):
    rows = "\n".join(f"| Region {i} | {i * 11} | {i * 12} | {i * 13} |" for i in range(60))
    doc = _doc(f"{heading}\n\n| Region | Q1 | Q2 | Q3 |\n|---|---|---|---|\n{rows}\n")
    chunker = _chunker(chunk_size=200, heading_keywords=keywords)
    tables = [c for c in chunker.chunk(doc) if c.chunk_type == ChunkType.TABLE]
    assert len(tables) > 1, "the table must split"
    for piece in tables:
        assert "| Region | Q1 | Q2 | Q3 |" in piece.text, f"column header missing: {piece.text[:70]!r}"
    assert heading in tables[0].text, "the heading should lead the first piece"
    assert all(heading not in piece.content for piece in tables[1:]), "the heading must not be replayed"


# A lone ``\r`` and the other characters ``str.splitlines()`` breaks on
# (vertical tab, form feed, record separator, Unicode line separator) can sit
# inside a table cell of converted documents. Splitting an oversize table must
# not cut the row there, or the table parser drops the half-rows' text (#1375).
@pytest.mark.parametrize("sep", ["\r", "\x0b", "\x0c", "\x1e", " "])
def test_oversize_table_keeps_cell_text_around_a_line_break_character(sep):
    rows = "\n".join(f"| r{i} | v{i} |" for i in range(20))
    table = f"## Results\n\n| Name | Value |\n| --- | --- |\n| alpha{sep}beta | gamma |\n{rows}\n"
    chunks = _chunker(chunk_size=8, inline_threshold=0, layout="flowing").chunk(_doc(table))
    tables = [c for c in chunks if c.chunk_type == ChunkType.TABLE]
    assert len(tables) > 1, "the table must split"
    body = " ".join(c.content for c in chunks)
    for word in ("alpha", "beta", "gamma", "r0", "v19"):
        assert word in body, word


_CRLF_DOC = """# Rapport annuel

Introduction paragraph describing the scope of the report in a few words.

## Contexte

- first point of the list
- second point of the list
- third point of the list

Chapitre 2 : Budget

| Poste | Montant |
| --- | --- |
| Personnel | 120 |
| Loyer | 40 |

## Annexe détaillée

{big}

Closing paragraph after the large table.
"""


def test_crlf_document_chunks_like_the_lf_document():
    big = "| Region | Q1 | Q2 |\n| --- | --- | --- |\n" + "\n".join(f"| R{i} | {i} | {i * 2} |" for i in range(60))
    lf = _CRLF_DOC.format(big=big)
    crlf = lf.replace("\n", "\r\n")
    chunker = _chunker(chunk_size=60)
    lf_chunks = chunker.chunk(_doc(lf))
    crlf_chunks = chunker.chunk(_doc(crlf))
    assert sum(c.chunk_type == ChunkType.TABLE for c in lf_chunks) > 1, "the big table must split"

    def norm(text: str) -> str:
        return text.replace("\r\n", "\n")

    assert [norm(c.text) for c in crlf_chunks] == [c.text for c in lf_chunks]
    assert [c.chunk_type for c in crlf_chunks] == [c.chunk_type for c in lf_chunks]


def test_chart_pieces_fit_the_ceiling_lowered_by_hard_max_tokens():
    """A chart is split like a packed chunk: the source header included, under
    a ceiling a small-context embedder lowered below ``chunk_size``."""
    rows = "\n".join(f"| 2026-{month:02d} | {100 + month} | {90 + month} |" for month in range(1, 13)) * 5
    text = (
        "Chart: Actual vs target\nType: clustered column chart + line chart\nWorksheet: Sales\n\n"
        f"| Month | Actual | Target |\n| --- | --- | --- |\n{rows}"
    )
    doc = _doc(
        text,
        filename="book.xlsx",
        tabular_format="xlsx",
        xlsx_content_kind="chart",
        chart_context="Chart: Actual vs target (clustered column chart + line chart), worksheet Sales",
    )
    chunker = _chunker(chunk_size=400, hard_max_tokens=80)
    chunks = chunker.chunk(doc)

    assert len(chunks) > 1
    assert all(_words(chunk.text) <= 80 for chunk in chunks)
    assert all("| Month | Actual | Target |" in chunk.text for chunk in chunks)


YAML_BLOCK = "```yaml\nservices:\n  api:\n    image: openrag\n    environment:\n      - RETRIEVER_TOP_K=50\n```"


def test_split_section_keeps_code_block_indentation():
    """A section over the ceiling is sanitized before it is split, and that
    stripped the indentation of every code line in it, whatever the size of
    the code block: YAML lost its nesting and Python its blocks."""
    prose = " ".join(f"Sentence number {i} explains the deployment." for i in range(200))
    chunker = _chunker(chunk_size=512)

    chunks = chunker.chunk(_doc(f"# Guide\n\n{prose}\n\n{YAML_BLOCK}\n"))

    assert len(chunks) > 1
    assert [YAML_BLOCK in chunk.text for chunk in chunks].count(True) == 1


def test_code_block_with_a_blank_line_is_not_cut_at_it():
    """The blank line of a listing is not a paragraph break: cut there, the
    second half opened a chunk as bare code, with no fence above it."""
    listing = "```python\ndef first():\n    return 1\n\ndef second():\n    return 2\n```"
    before = " ".join(f"b{i}" for i in range(30))
    after = " ".join(f"a{i}" for i in range(30))

    pieces = _greedy_split(f"{before}\n\n{listing}\n\n{after}", 36, 60, _words)

    assert [listing in piece for piece in pieces].count(True) == 1


def test_oversize_code_block_is_cut_between_two_lines():
    """A listing over the ceiling went down the sentence and clause ladder,
    whose separators match the line break after a ``:``: ``api:`` and
    ``image: openrag`` came back joined on one line."""
    lines = [f"{'  ' * (i % 3)}key{i}: value{i}" for i in range(40)]
    listing = "```yaml\n" + "\n".join(lines) + "\n```"

    pieces = _greedy_split(listing, 20, 30, _words)

    assert len(pieces) > 1
    assert all(_words(piece) <= 30 for piece in pieces)
    assert "\n".join(pieces) == listing


def test_code_line_over_the_ceiling_keeps_its_inner_spaces():
    """One code line over the ceiling by itself fell back to the word wrap of
    prose, which joins words with one space: a string literal lost its spaces."""
    long_line = 'message = "one  two"  # ' + " ".join(f"w{i}" for i in range(40))
    listing = f"```python\nx = 1\n{long_line}\ny = 2\n```"

    pieces = _greedy_split(listing, 10, 12, _words)

    assert any('message = "one  two"  #' in piece for piece in pieces)
    assert all(_words(piece) <= 12 for piece in pieces)
    # Nothing is lost or reordered: only line breaks were added inside the long line.
    assert " ".join(pieces).split() == listing.split()


def test_code_line_that_looks_like_a_heading_stays_in_its_listing():
    """A line of a listing that starts with ``#`` is no heading: taken for one
    at the end of a piece, it was moved to the next piece with a blank line."""
    listing = '```python\ntext = """\n### title\nliteral\n"""\n```'

    pieces = _greedy_split(listing, 6, 8, _words)

    assert len(pieces) > 1
    assert "\n".join(pieces) == listing


def test_block_that_shows_a_block_with_a_blank_line_is_one_paragraph():
    """The inner ``` of a four-backtick block does not close it, so the blank
    line after it is still inside the listing, not a paragraph break."""
    first = " ".join(f"f{i}" for i in range(20))
    second = " ".join(f"s{i}" for i in range(20))
    listing = f"````markdown\n```python\n{first}\n\n{second}\n```\n````"
    before = " ".join(f"b{i}" for i in range(30))
    after = " ".join(f"a{i}" for i in range(30))

    # The two halves do not fit one piece of 36 words: a cut at the blank line would show.
    pieces = _greedy_split(f"{before}\n\n{listing}\n\n{after}", 36, 60, _words)

    assert [listing in piece for piece in pieces].count(True) == 1


def test_chunk_that_starts_inside_a_listing_keeps_its_first_indentation():
    """A listing over the ceiling is cut between two lines. The piece after the
    cut was stripped like prose, so its first line moved to column zero: in
    YAML, a key at another level than the keys under it."""
    lines = [f"    key{i}: value{i}" for i in range(120)]
    listing = "```yaml\nservices:\n" + "\n".join(lines) + "\n```"
    chunker = _chunker(chunk_size=60)

    chunks = chunker.chunk(_doc(f"# Guide\n\n{listing}\n"))

    bodies = [chunk.content for chunk in chunks]
    assert len(bodies) > 1
    emitted = [line for body in bodies for line in body.split("\n") if "key" in line]
    assert emitted == lines


def test_prose_piece_is_still_stripped():
    """Only a piece that starts inside a listing keeps leading spaces."""
    prose = " ".join(f"Sentence {i} of the section goes on for a few words." for i in range(60))
    chunker = _chunker(chunk_size=60)

    chunks = chunker.chunk(_doc(f"# Guide\n\n{prose}\n"))

    assert len(chunks) > 1
    assert all(chunk.content == chunk.content.strip() for chunk in chunks)


def test_listing_pieces_merged_back_get_no_blank_line():
    """The short last piece of a cut listing is merged into the piece before
    it. Joined like two paragraphs, they came back with a blank line that the
    listing does not have."""
    lines = [f"    key{i}: value{i}" for i in range(297)]
    listing = "```yaml\nservices:\n" + "\n".join(lines) + "\n```"
    chunker = _chunker(chunk_size=200)

    chunks = chunker.chunk(_doc(f"# Guide\n\n{listing}\n"))

    assert len(chunks) > 1
    # Put end to end, the chunks are the listing, line for line.
    emitted = "\n".join(chunk.content for chunk in chunks)
    assert emitted[emitted.index("```yaml") :] == listing


def test_first_indentation_is_dropped_rather_than_break_the_hard_bound():
    """One word cut out of a long code line can fill the ceiling by itself:
    kept with its indentation, the chunk went one character over the hard
    bound. The bound wins, and the line is stripped as it was before."""
    chunker = StructuredSectionChunker(chunk_size=8, max_tokens=8, hard_max_tokens=8, length_function=len)
    doc = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="```\n    abcde x\n```", page_number=1)])

    chunks = chunker.chunk(doc)

    assert all(len(chunk.text) <= 8 for chunk in chunks)
    assert any(chunk.text.startswith("abcde") for chunk in chunks)


def test_comment_line_of_a_listing_is_not_read_as_a_heading():
    """``# source: config`` in a Python listing is a comment. Read as a
    markdown heading that the structure rejects, it lost its ``#``; read as one
    the structure accepts, it would have opened a section inside the listing."""
    listing = "```python\n# source: config\nvalue = 1\n    # nested comment\n# Installation\nother = 2\n```"
    chunker = _chunker(chunk_size=200)

    chunks = chunker.chunk(_doc(f"# Guide\n\nIntro paragraph.\n\n{listing}\n\nEnd."))

    assert listing in "\n".join(chunk.content for chunk in chunks)
    assert all("Installation" not in chunk.metadata["hierarchy_path"] for chunk in chunks)


@pytest.mark.parametrize(
    ("text", "pieces"),
    [
        ("alpha — beta", ["alpha", "— beta"]),
        ("alpha – beta", ["alpha", "– beta"]),
        ("alpha \t\n — beta", ["alpha", "— beta"]),
        ("  — beta", ["", "— beta"]),
        ("alpha—beta", ["alpha—beta"]),
        ("alpha — beta — gamma", ["alpha", "— beta", "— gamma"]),
        ("alpha\u00a0— beta", ["alpha", "— beta"]),
        ("alpha —\tbeta", ["alpha", "—\tbeta"]),
        ("alpha beta", ["alpha beta"]),
    ],
)
def test_the_dash_clause_splits_before_a_spaced_dash(text, pieces):
    assert _CLAUSE_RES[2].split(text) == pieces


@pytest.mark.parametrize("blank", [" \t", "\u00a0", "\u2003"])
def test_greedy_split_is_linear_on_a_long_blank_run(blank):
    # A paragraph over the limit with no separator descends the whole ladder,
    # down to the dash clause: each splitter must scan the run once, not once per
    # position. Plain space runs are collapsed before it, but tabs become spaces
    # after that collapse, and other Unicode spaces are never collapsed: each
    # reaches the ladder as one long run.
    text = "a" + blank * (40_000 // len(blank)) + "x"
    start = time.perf_counter()
    _greedy_split(text, 512, 1024, len)
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize(
    ("line", "heading"),
    [
        ("# Title", ("#", "Title")),
        ("## Title ##", ("##", "Title")),
        ("## Title##", ("##", "Title")),
        ("# C#", ("#", "C")),
        ("## Title ## ", ("##", "Title ##")),
        ("## ###", ("##", "#")),
        ("#\tTitle\t#", ("#", "Title")),
        ("###### six", ("######", "six")),
        ("####### seven", None),
        ("#nospace", None),
        ("# ", None),
        ("   # indented", None),
        ("# a  b  ##  ", ("#", "a  b  ##")),
        ("#\u00a0Title\u00a0##", ("#", "Title")),
    ],
)
def test_a_markdown_heading_line_gives_its_hashes_and_text(line, heading):
    assert _md_heading(line) == heading


@pytest.mark.parametrize("blank", [" \t", "\u00a0", "\u2003"])
def test_chunking_is_linear_on_a_long_blank_run_in_a_heading_line(blank):
    # The heading line is read before any split: a trailing match retried from
    # each character of the run would take quadratic time on it.
    text = "# a" + blank * (40_000 // len(blank)) + "x\n\nbody text.\n"
    document = ProcessedDocument(
        document_id="d", text_blocks=[TextBlock(text=text, page_number=1)], metadata={"filename": "f.md"}
    )
    start = time.perf_counter()
    StructuredSectionChunker(length_function=len).chunk(document)
    assert time.perf_counter() - start < 1.0


def test_paragraphs_stay_linear_in_a_code_fence_that_is_never_closed():
    """A stray ``` that is never closed makes the rest of the text one listing:
    each blank line in it copied the whole listing so far, so a few megabytes
    of a heading-less document took seconds."""
    body = "\n\n".join(f"line {i} of a document whose stray fence is never closed" for i in range(60_000))
    text = f"```\n{body}"
    start = time.perf_counter()
    paragraphs = _paragraphs_keeping_code_blocks(text)
    assert time.perf_counter() - start < 1.0
    assert paragraphs == [text]


def test_table_shown_in_a_listing_does_not_turn_the_next_sections_into_code():
    """split_md_elements cuts a table out of the listing that shows it. Read
    anew after the table, the closing fence opened a block over the rest of the
    document, and the next sections lost their headings."""
    table = "| Name | Value |\n|---|---|\n" + "\n".join(f"| key{i} | value{i} |" for i in range(40))
    prose = " ".join(f"Sentence {i} of this section." for i in range(40))
    text = (
        f"# Guide\n\n## Tables\n\nA table as Markdown source:\n\n```markdown\n{table}\n```\n\n"
        f"## Deployment\n\n{prose}\n\n## Monitoring\n\n{prose}\n"
    )

    chunks = _chunker(chunk_size=256).chunk(_doc(text))

    paths = [chunk.metadata["hierarchy_path"] for chunk in chunks]
    assert ["Guide", "Deployment"] in paths
    assert ["Guide", "Monitoring"] in paths
    assert any(f"```markdown\n{table}\n```" in chunk.text for chunk in chunks)
