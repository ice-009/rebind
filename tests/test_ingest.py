"""Ingest stage: messy PDF/EPUB -> clean RawBook blocks."""

from __future__ import annotations

import os
import re

import pytest

from rebind.ingest import cleanup as C
from rebind.ingest import detect_format, load
from tests import make_fixtures as F

FIX = F.FIXTURES
PDF = os.path.join(FIX, "messy.pdf")
EPUB = os.path.join(FIX, "messy.epub")
JUNK_LINE = re.compile(r"oceanofpdf|^\d+$|^[ivxlc]+$|^the lantern keeper( \d+)?$|^\d+ mira okonkwo", re.I)


@pytest.fixture(scope="module", autouse=True)
def fixtures():
    if not (os.path.exists(PDF) and os.path.exists(EPUB)):
        F.main()


@pytest.fixture(scope="module")
def pdf_book(tmp_path_factory):
    return load(PDF, str(tmp_path_factory.mktemp("pdf")))


@pytest.fixture(scope="module")
def epub_book(tmp_path_factory):
    return load(EPUB, str(tmp_path_factory.mktemp("epub")))


def expected_paragraphs() -> list[str]:
    return [F.plain(p) for _, _, paras in F.chapters() for p in paras]


def texts(book) -> list[str]:
    return [b.text for b in book.blocks if b.kind == "text"]


# --------------------------------------------------------------------------- shared checks


@pytest.mark.parametrize("which", ["pdf_book", "epub_book"])
def test_ids_dense_and_ordered(which, request):
    book = request.getfixturevalue(which)
    assert [b.id for b in book.blocks] == list(range(len(book.blocks)))


@pytest.mark.parametrize("which", ["pdf_book", "epub_book"])
def test_junk_removed(which, request):
    book = request.getfixturevalue(which)
    bad = [t for t in texts(book) if JUNK_LINE.search(t.strip())
           and not (which == "pdf_book" and t == F.BOOK_TITLE.upper())]
    assert bad == []
    assert not any("oceanofpdf" in t.lower() for t in texts(book))


@pytest.mark.parametrize("which", ["pdf_book", "epub_book"])
def test_every_paragraph_rebuilt_exactly(which, request):
    """Covers hyphenation joins, per-line <p>/<br> rejoining and cross-page merges."""
    got = set(texts(request.getfixturevalue(which)))
    missing = [p for p in expected_paragraphs() if p not in got]
    assert missing == []


@pytest.mark.parametrize("which", ["pdf_book", "epub_book"])
def test_headings_are_big_and_bold(which, request):
    book = request.getfixturevalue(which)
    labels = {"pdf_book": ["CHAPTER ONE", "Chapter 2", "CHAPTER THREE"],
              "epub_book": ["CHAPTER 1", "CHAPTER 2", "CHAPTER 3"]}[which]
    for label in labels:
        block = next(b for b in book.blocks if b.text == label)
        assert block.font_ratio and block.font_ratio > 1.2, label
        assert block.bold, label
    body = [b for b in book.blocks if b.text in set(expected_paragraphs())]
    assert all(abs((b.font_ratio or 0) - 1.0) < 0.05 for b in body)


@pytest.mark.parametrize("which", ["pdf_book", "epub_book"])
def test_italics_kept_as_em(which, request):
    book = request.getfixturevalue(which)
    with_meridian = [b for b in book.blocks if "lights of Meridian" in b.text]
    assert with_meridian and all("<em>Meridian</em>" in b.html for b in with_meridian)
    assert any("<em>indifferent</em>" in b.html for b in book.blocks)


@pytest.mark.parametrize("which", ["pdf_book", "epub_book"])
def test_metadata(which, request):
    book = request.getfixturevalue(which)
    assert book.embedded_title is None  # "Microsoft Word - final_v3.docx" is junk
    assert book.embedded_authors == [F.AUTHOR]


# --------------------------------------------------------------------------- PDF specifics


def test_pdf_cross_page_paragraphs_merged(pdf_book):
    crossing = [i for i, pages in F.pdf_layout().para_pages.items() if len(pages) > 1]
    assert crossing, "fixture should have paragraphs spanning pages"
    got = set(texts(pdf_book))
    expected = expected_paragraphs()
    for i in crossing:
        assert expected[i] in got


def test_pdf_hyphenation_joined(pdf_book):
    joined = " ".join(texts(pdf_book))
    assert not re.search(r"[a-z]- [a-z]", joined)  # no "exam- ple" leftovers
    assert "well-known" in joined and "Anglo-Saxon" in joined


def test_pdf_outline_and_image(pdf_book):
    titles = [(e.title, pdf_book.blocks[e.block_id].text) for e in pdf_book.source_toc]
    assert titles == [("Chapter One", "CHAPTER ONE"), ("Chapter 2", "Chapter 2"),
                      ("Chapter Three", "CHAPTER THREE")]
    images = [b for b in pdf_book.blocks if b.kind == "image"]
    assert len(images) == 1
    assert os.path.isfile(pdf_book.images[images[0].image])
    assert pdf_book.embedded_cover is None
    centered = next(b for b in pdf_book.blocks if b.text == "CHAPTER ONE")
    assert centered.align == "center"


# --------------------------------------------------------------------------- EPUB specifics


def test_epub_metadata_and_cover(epub_book):
    assert epub_book.embedded_isbn == F.ISBN
    assert epub_book.embedded_language == "en"
    assert epub_book.embedded_cover and os.path.isfile(epub_book.embedded_cover)
    assert not any(b.kind == "image" for b in epub_book.blocks)  # cover is not a block


def test_epub_toc_points_at_headings(epub_book):
    assert [epub_book.blocks[e.block_id].text for e in epub_book.source_toc] == \
        ["CHAPTER 1", "CHAPTER 2", "CHAPTER 3"]


def test_epub_scene_break(epub_book):
    hr = [b for b in epub_book.blocks if b.source_tag == "hr"]
    assert len(hr) == 1 and hr[0].text == "* * *"


# --------------------------------------------------------------------------- units


def test_detect_format(tmp_path):
    assert detect_format(PDF) == "pdf"
    assert detect_format(EPUB) == "epub"
    junk = tmp_path / "x.txt"
    junk.write_text("hello")
    with pytest.raises(ValueError):
        detect_format(str(junk))


def test_scanned_pdf_rejected(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    for _ in range(3):
        page = doc.new_page()
        page.draw_rect(pymupdf.Rect(50, 50, 300, 300), color=(0, 0, 0), fill=(0.5, 0.5, 0.5))
    path = tmp_path / "scan.pdf"
    doc.save(str(path))
    with pytest.raises(ValueError, match="scanned"):
        load(str(path), str(tmp_path / "wd"))


@pytest.mark.parametrize("text,expected", [
    ("12", True), ("- 12 -", True), ("Page 7", True), ("xiv", True), ("[3]", True),
    ("I", True), ("12 Angry Men", False), ("Chapter 1", False), ("mix", False),
])
def test_is_page_number(text, expected):
    assert C.is_page_number(text) is expected


@pytest.mark.parametrize("title,expected", [
    ("Microsoft Word - final_v3.docx", None), ("untitled", None), ("book.pdf", None),
    ("final_v3", None), ("The Lantern Keeper", "The Lantern Keeper"),
])
def test_clean_title(title, expected):
    assert C.clean_title(title, "book.pdf") == expected


def test_isbn_helpers():
    assert C.normalize_isbn("urn:isbn:978-0-306-40615-7") == "9780306406157"
    assert C.normalize_isbn("9780306406158") is None
    assert C.find_isbn_in_text(["ISBN: 978-81-982661-5-6"]) == "9788198266156"


def test_normalize_text_ligatures_and_spaces():
    assert C.collapse_ws(C.normalize_text("ﬁne ﬂow​  “q”")) == "fine flow “q”"


def test_join_runs_hyphenation():
    vocab = C.Vocab(["a well-known example", "twenty-year-old"])
    join = lambda a, b: C.runs_to_text(C.join_runs([C.Run(a)], [C.Run(b)], vocab))  # noqa: E731
    assert join("an exam-", "ple here") == "an example here"
    assert join("the well-", "known one") == "the well-known one"
    assert join("Anglo-", "Saxon") == "Anglo-Saxon"
    assert join("soft­", "ware") == "software"
    assert join("end.", "Next") == "end. Next"


def test_runs_to_html_is_safe():
    runs = [C.Run("a < b "), C.Run("& c", italic=True), C.Run(" x", bold=True),
            C.Run("1", sup=True), C.Run(" link", href="https://e.com/?a=1&b=2")]
    assert C.runs_to_html(runs) == ('a &lt; b <em>&amp; c</em> <strong>x</strong><sup>1</sup> '
                                    '<a href="https://e.com/?a=1&amp;b=2">link</a>')


def test_source_name_overrides_file_name(tmp_path):
    """Uploads are stored as input.pdf/epub; the original name must still reach the RawBook."""
    import shutil

    for src, ext in ((PDF, ".pdf"), (EPUB, ".epub")):
        copy = tmp_path / f"input{ext}"
        shutil.copy(src, copy)
        book = load(str(copy), str(tmp_path / f"wd{ext}"), source_name=f"My Book{ext}")
        assert book.source_name == f"My Book{ext}"
        assert load(str(copy), str(tmp_path / f"wd2{ext}")).source_name == f"input{ext}"
