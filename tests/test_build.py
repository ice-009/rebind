"""Tests for the EPUB output stage (rebind.build)."""

from __future__ import annotations

import os
import re
import zipfile

import lxml.etree as etree
import pytest
from PIL import Image

from rebind.build import build_epub, ensure_epubcheck, file_as, structural_check, validate
from rebind.build.validate import run_epubcheck
from rebind.build.xhtml import is_scene_break, sanitize_inline
from rebind.models import (
    Block, BookMetadata, BookStructure, BuildOptions, RawBook, Section, Subheading,
)

NS = {"opf": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/",
      "x": "http://www.w3.org/1999/xhtml", "epub": "http://www.idpf.org/2007/ops",
      "ncx": "http://www.daisy.org/z3986/2005/ncx/"}
EPUB_TYPE = "{http://www.idpf.org/2007/ops}type"
FIXED = "2024-01-02T03:04:05Z"

LONG = ("The lighthouse stood at the end of the spit like a finger raised in warning, and for "
        "forty years Ezra Hale had climbed its hundred and twelve steps each evening at dusk, "
        "trimming the wick and polishing the great lens until it threw its beam far out to sea.")


def make_book(tmp_path):
    img_png = tmp_path / "map.png"
    Image.new("RGB", (640, 400), (200, 180, 150)).save(img_png)
    img_webp = tmp_path / "lens.webp"
    Image.new("RGBA", (300, 300), (10, 20, 30, 128)).save(img_webp)
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (1200, 1800), (30, 60, 90)).save(cover, quality=80)

    texts = [
        "OceanofPDF.com",                                   # 0 drop
        "THE LANTERN KEEPER",                               # 1 source title page
        "For Mira, who kept the light on.",                 # 2 dedication
        "Contents",                                         # 3 old printed toc
        "Part One: The Shore ........ 3",                   # 4 old printed toc
        "PART ONE",                                         # 5 heading
        "The Shore",                                        # 6 heading
        "CHAPTER 1",                                        # 7 heading
        "Salt",                                             # 8 heading
        LONG,                                               # 9 first paragraph (html below)
        "42",                                               # 10 page number -> drop
        "He did not think of himself as lonely.",           # 11
        "* * *",                                            # 12 scene break
        "Morning came grey and slow.",                      # 13
        "The Ledger",                                       # 14 subheading
        "Every ship was written down.",                     # 15
        "",                                                 # 16 image
        "CHAPTER 2",                                        # 17 heading
        "Tide",                                             # 18 heading
        "The water rose.",                                  # 19
        "London, 1885",                                     # 20 centered
        "Nobody came & nobody left <quietly>.",             # 21 needs escaping
        "Epilogue",                                         # 22 heading
        "Years later the light still turned.",              # 23
        "Acknowledgments",                                  # 24 heading
        "",                                                 # 25 webp image
        "Thanks to everyone at the harbour.",               # 26
    ]
    blocks = [Block(id=i, text=t) for i, t in enumerate(texts)]
    blocks[9].html = ("The lighthouse stood at the end of the spit like a <em>finger</em> raised in "
                      "warning,&nbsp;and for forty years <span class=\"x\">Ezra Hale</span> had "
                      "climbed its hundred and twelve steps each evening at dusk, trimming the wick "
                      "and polishing the great lens until it threw its beam far out to sea."
                      "<script>alert(1)</script>")
    blocks[16] = Block(id=16, kind="image", image="map", alt="A map of the spit")
    blocks[25] = Block(id=25, kind="image", image="lens")
    blocks[20].align = "center"
    raw = RawBook(source_format="pdf", source_name="lantern.pdf", blocks=blocks,
                  images={"map": str(img_png), "lens": str(img_webp)})
    sections = [
        Section(kind="titlepage", title="The Lantern Keeper", start_block=1, end_block=1),
        Section(kind="dedication", title="Dedication", start_block=2, end_block=2),
        Section(kind="toc", title="Contents", start_block=3, end_block=4, heading_blocks=[3]),
        Section(kind="part", title="The Shore", label="Part One", start_block=5, end_block=6,
                heading_blocks=[5, 6]),
        Section(kind="chapter", title="Salt", label="Chapter 1", level=2, start_block=7,
                end_block=16, heading_blocks=[7, 8], subheadings=[Subheading(block_id=14)]),
        Section(kind="chapter", title="Tide", label="Chapter 2", level=2, start_block=17,
                end_block=21, heading_blocks=[17, 18]),
        Section(kind="epilogue", title="Epilogue", start_block=22, end_block=23,
                heading_blocks=[22]),
        Section(kind="acknowledgments", title="Acknowledgments", start_block=24, end_block=26,
                heading_blocks=[24]),
    ]
    structure = BookStructure(sections=sections, drop_blocks=[0, 10])
    meta = BookMetadata(
        title="The Lantern Keeper", subtitle="A Novel", authors=["Ursula K. Le Guin", "Ann Smith"],
        publisher="Harbour Press", published_date="1997-06-26", isbn="978-0-306-40615-7",
        language="en", description="A keeper & his light.", subjects=["Fiction", "Sea stories"],
        series="Coast Trilogy", series_index=2, cover_path=str(cover),
    )
    return raw, structure, meta


@pytest.fixture
def built(tmp_path):
    raw, structure, meta = make_book(tmp_path)
    out = build_epub(raw, structure, meta, BuildOptions(), str(tmp_path / "book.epub"),
                     modified=FIXED)
    zf = zipfile.ZipFile(out)
    yield out, zf
    zf.close()


def _xml(zf, name):
    return etree.fromstring(zf.read(name))


def _text_files(zf):
    return sorted(n for n in zf.namelist() if n.startswith("OEBPS/text/s"))


def _all_text(zf):
    return "\n".join(zf.read(n).decode() for n in _text_files(zf))


# --------------------------------------------------------------------------- container


def test_zip_layout(built):
    out, zf = built
    infos = zf.infolist()
    assert infos[0].filename == "mimetype"
    assert infos[0].compress_type == zipfile.ZIP_STORED
    assert zf.read("mimetype") == b"application/epub+zip"
    assert infos[0].extra == b""
    names = zf.namelist()
    for n in ["META-INF/container.xml", "OEBPS/content.opf", "OEBPS/toc.ncx",
              "OEBPS/text/nav.xhtml", "OEBPS/text/cover.xhtml", "OEBPS/text/titlepage.xhtml",
              "OEBPS/text/toc.xhtml", "OEBPS/css/style.css", "OEBPS/images/cover.jpg"]:
        assert n in names
    assert structural_check(out) == []


def test_file_names(built):
    _, zf = built
    files = _text_files(zf)
    assert files == [
        "OEBPS/text/s001-dedication.xhtml",
        "OEBPS/text/s002-part-one.xhtml",
        "OEBPS/text/s003-chapter-1.xhtml",
        "OEBPS/text/s004-chapter-2.xhtml",
        "OEBPS/text/s005-epilogue.xhtml",
        "OEBPS/text/s006-acknowledgments.xhtml",
    ]


def test_all_xml_well_formed(built):
    _, zf = built
    for n in zf.namelist():
        if n.endswith((".xhtml", ".opf", ".ncx", ".xml")):
            etree.fromstring(zf.read(n))
        if n.endswith(".xhtml"):
            root = _xml(zf, n)
            assert root.get("{http://www.w3.org/XML/1998/namespace}lang") == "en"
            assert root.get("lang") == "en"


# --------------------------------------------------------------------------- OPF


def test_opf_metadata(built):
    _, zf = built
    opf = _xml(zf, "OEBPS/content.opf")
    md = opf.find("opf:metadata", NS)
    assert opf.get("version") == "3.0"
    assert md.findtext("dc:identifier", namespaces=NS) == "urn:isbn:9780306406157"
    titles = md.findall("dc:title", NS)
    assert [t.text for t in titles] == ["The Lantern Keeper", "A Novel"]
    assert md.xpath("opf:meta[@refines='#subtitle'][@property='title-type']/text()",
                    namespaces=NS) == ["subtitle"]
    creators = md.findall("dc:creator", NS)
    assert [c.text for c in creators] == ["Ursula K. Le Guin", "Ann Smith"]
    cid = creators[0].get("id")
    assert md.xpath(f"opf:meta[@refines='#{cid}'][@property='role']/text()", namespaces=NS) == ["aut"]
    assert md.xpath(f"opf:meta[@refines='#{cid}'][@property='file-as']/text()",
                    namespaces=NS) == ["Le Guin, Ursula K."]
    assert md.findtext("dc:language", namespaces=NS) == "en"
    assert md.findtext("dc:publisher", namespaces=NS) == "Harbour Press"
    assert md.findtext("dc:date", namespaces=NS) == "1997-06-26"
    assert md.findtext("dc:description", namespaces=NS) == "A keeper & his light."
    assert [s.text for s in md.findall("dc:subject", NS)] == ["Fiction", "Sea stories"]
    assert md.xpath("opf:meta[@property='dcterms:modified']/text()", namespaces=NS) == [FIXED]
    assert md.xpath("opf:meta[@property='belongs-to-collection']/text()",
                    namespaces=NS) == ["Coast Trilogy"]
    assert md.xpath("opf:meta[@property='group-position']/text()", namespaces=NS) == ["2"]
    assert md.xpath("opf:meta[@name='calibre:series']/@content", namespaces=NS) == ["Coast Trilogy"]
    assert md.xpath("opf:meta[@name='calibre:series_index']/@content", namespaces=NS) == ["2"]
    assert md.xpath("opf:meta[@name='cover']/@content", namespaces=NS) == ["cover-image"]
    assert md.xpath("opf:meta[@property='rendition:layout']/text()",
                    namespaces=NS) == ["reflowable"]
    man = {i.get("id"): i for i in opf.find("opf:manifest", NS)}
    assert man["cover-image"].get("properties") == "cover-image"
    assert man["nav"].get("properties") == "nav"
    assert man["cover"].get("properties") == "svg"
    spine = opf.find("opf:spine", NS)
    assert spine.get("toc") == "ncx"
    order = [r.get("idref") for r in spine]
    # cover first, then title page, dedication, generated Contents where the old TOC was, ...
    assert order == ["cover", "titlepage", "s001", "toc", "s002", "s003", "s004", "s005", "s006"]
    assert all(r.get("linear") in (None, "yes") for r in spine)
    guide = {r.get("type"): r.get("href") for r in opf.find("opf:guide", NS)}
    assert guide["text"] == "text/s002-part-one.xhtml"


def test_uuid_identifier_is_deterministic(tmp_path):
    raw, structure, meta = make_book(tmp_path)
    meta.isbn = None
    a = build_epub(raw, structure, meta, None, str(tmp_path / "a.epub"), modified=FIXED)
    b = build_epub(raw, structure, meta, None, str(tmp_path / "b.epub"), modified=FIXED)
    ida = _xml(zipfile.ZipFile(a), "OEBPS/content.opf").find(".//dc:identifier", NS).text
    assert ida.startswith("urn:uuid:")
    assert open(a, "rb").read() == open(b, "rb").read()


# --------------------------------------------------------------------------- navigation


def test_nav_nesting_and_landmarks(built):
    _, zf = built
    nav = _xml(zf, "OEBPS/text/nav.xhtml")
    toc = nav.xpath("//x:nav[@epub:type='toc']", namespaces=NS)[0]
    top = toc.xpath("x:ol/x:li", namespaces=NS)
    assert [li.xpath("string(x:a)", namespaces=NS) for li in top] == [
        "Dedication", "Part One: The Shore", "Epilogue", "Acknowledgments"]
    part_children = top[1].xpath("x:ol/x:li/x:a", namespaces=NS)
    assert [a.text for a in part_children] == ["Salt", "Tide"]
    assert part_children[0].get("href") == "s003-chapter-1.xhtml"
    # no printed-TOC entry
    assert "s000" not in etree.tostring(toc).decode()
    lm = nav.xpath("//x:nav[@epub:type='landmarks']//x:a", namespaces=NS)
    got = {a.get(EPUB_TYPE): a.get("href") for a in lm}
    assert got == {"cover": "cover.xhtml", "titlepage": "titlepage.xhtml", "toc": "toc.xhtml",
                   "bodymatter": "s002-part-one.xhtml", "backmatter": "s006-acknowledgments.xhtml"}


def test_ncx(built):
    _, zf = built
    ncx = _xml(zf, "OEBPS/toc.ncx")
    opf = _xml(zf, "OEBPS/content.opf")
    assert ncx.xpath("//ncx:meta[@name='dtb:uid']/@content", namespaces=NS) == [
        opf.find(".//dc:identifier", NS).text]
    assert ncx.xpath("//ncx:meta[@name='dtb:depth']/@content", namespaces=NS) == ["2"]
    pts = ncx.xpath("//ncx:navPoint", namespaces=NS)
    assert [int(p.get("playOrder")) for p in pts] == list(range(1, 7))
    part = pts[1]
    assert [t for t in part.xpath("ncx:navPoint/ncx:navLabel/ncx:text/text()", namespaces=NS)] == [
        "Salt", "Tide"]


def test_contents_page(built):
    _, zf = built
    toc = zf.read("OEBPS/text/toc.xhtml").decode()
    assert "<h1>Contents</h1>" in toc
    assert 'href="s003-chapter-1.xhtml"' in toc
    assert "........" not in _all_text(zf) + toc


# --------------------------------------------------------------------------- content


def test_skipped_and_dropped_blocks(built):
    _, zf = built
    allt = _all_text(zf)
    assert "OceanofPDF" not in allt
    assert ">42<" not in allt
    assert "THE LANTERN KEEPER" not in allt  # source title page replaced by generated one
    assert "Part One: The Shore ...." not in allt
    assert not any("toc" in n and n.startswith("OEBPS/text/s") for n in zf.namelist())


def test_heading_blocks_not_duplicated(built):
    _, zf = built
    ch1 = zf.read("OEBPS/text/s003-chapter-1.xhtml").decode()
    assert ch1.count("Salt") == 2  # <title> + <h1>
    assert "CHAPTER 1" not in ch1
    assert ch1.count("Chapter 1") == 1
    part = zf.read("OEBPS/text/s002-part-one.xhtml").decode()
    assert "PART ONE" not in part and part.count("The Shore") == 2


def test_chapter_markup(built):
    _, zf = built
    doc = _xml(zf, "OEBPS/text/s003-chapter-1.xhtml")
    body = doc.find("x:body", NS)
    assert body.get(EPUB_TYPE) == "bodymatter"
    sec = body.find("x:section", NS)
    assert sec.get(EPUB_TYPE) == "chapter" and sec.get("role") == "doc-chapter"
    header = sec.find("x:header", NS)
    assert header.findtext("x:p[@class='label']", namespaces=NS) == "Chapter 1"
    assert header.findtext("x:h1", namespaces=NS) == "Salt"
    paras = sec.findall("x:p", NS)
    first = paras[0]
    assert first.get("class") == "first"
    assert first.find("x:span[@class='dropcap']", NS).text == "T"
    assert first.find("x:span[@class='lead']", NS) is not None
    assert first.find(".//x:em", NS).text == "finger"
    raw = etree.tostring(first, encoding="unicode")
    assert "span class=\"x\"" not in raw and "Ezra Hale" in raw
    assert "alert" not in raw and "script" not in raw
    assert "\xa0" in first.xpath("string()")  # &nbsp; became U+00A0 (&#160;)
    assert len(sec.findall("x:hr[@class='scene-break']", NS)) == 1
    after_break = sec.xpath("x:hr/following-sibling::x:p[1]", namespaces=NS)[0]
    assert after_break.get("class") == "first"
    assert sec.findtext("x:h2", namespaces=NS) == "The Ledger"
    assert sec.xpath("x:h2/following-sibling::x:p[1]/@class", namespaces=NS) == ["first"]
    assert sec.xpath("string(x:h2/following-sibling::x:p[1])", namespaces=NS) == \
        "Every ship was written down."
    img = sec.find("x:figure/x:img", NS)
    assert img.get("src") == "../images/img-001.png" and img.get("alt") == "A map of the spit"
    # plain paragraphs have no class (indented)
    assert paras[1].get("class") is None


def test_chapter_two_escaping_and_centered(built):
    _, zf = built
    doc = _xml(zf, "OEBPS/text/s004-chapter-2.xhtml")
    sec = doc.find(".//x:section", NS)
    assert sec.xpath("x:p[@class='centered']/text()", namespaces=NS) == ["London, 1885"]
    assert "Nobody came & nobody left <quietly>." in sec.xpath("string()")


def test_dedication_part_images(built):
    _, zf = built
    ded = _xml(zf, "OEBPS/text/s001-dedication.xhtml")
    sec = ded.find(".//x:section", NS)
    assert sec.get(EPUB_TYPE) == "dedication" and sec.find("x:header", NS) is None
    assert sec.find("x:p[@class='dedication']", NS) is not None
    assert ded.find("x:body", NS).get(EPUB_TYPE) == "frontmatter"
    part = _xml(zf, "OEBPS/text/s002-part-one.xhtml").find(".//x:section", NS)
    assert part.get(EPUB_TYPE) == "part" and part.get("role") == "doc-part"
    # webp converted to png (has alpha)
    assert "OEBPS/images/img-002.png" in zf.namelist()
    ack = zf.read("OEBPS/text/s006-acknowledgments.xhtml").decode()
    assert 'epub:type="acknowledgments"' in ack and "img-002.png" in ack
    assert _xml(zf, "OEBPS/text/s006-acknowledgments.xhtml").find(
        "x:body", NS).get(EPUB_TYPE) == "backmatter"


def test_titlepage_and_cover(built):
    _, zf = built
    tp = zf.read("OEBPS/text/titlepage.xhtml").decode()
    for s in ["The Lantern Keeper", "A Novel", "Ursula K. Le Guin and Ann Smith",
              "Harbour Press · 1997"]:
        assert s in tp
    cover = zf.read("OEBPS/text/cover.xhtml").decode()
    assert "<svg" in cover and 'viewBox="0 0 1200 1800"' in cover
    assert 'xlink:href="../images/cover.jpg"' in cover


def test_css_is_reader_friendly(built):
    _, zf = built
    css = zf.read("OEBPS/css/style.css").decode()
    body_rules = re.findall(r"(?:^|\})\s*(?:html,\s*)?body\s*\{([^}]*)\}", css)
    assert all("font-size" not in r for r in body_rules)
    assert not re.search(r"(?<![-\w])(color|background(-color)?)\s*:(?!\s*inherit)", css)
    assert "hyphens: auto" in css and "break-before: page" in css
    assert "px" not in css.replace("1px solid", "")


@pytest.mark.parametrize("theme", ["classic", "modern", "minimal"])
def test_themes_and_options(tmp_path, theme):
    raw, structure, meta = make_book(tmp_path)
    opts = BuildOptions(theme=theme, drop_caps=False, justify=False, include_titlepage=False,
                        include_toc_page=False)
    out = build_epub(raw, structure, meta, opts, str(tmp_path / f"{theme}.epub"), modified=FIXED)
    zf = zipfile.ZipFile(out)
    names = zf.namelist()
    assert "OEBPS/text/titlepage.xhtml" not in names and "OEBPS/text/toc.xhtml" not in names
    css = zf.read("OEBPS/css/style.css").decode()
    assert f"Rebind: {theme}" in css and css.rstrip().endswith("p { text-align: left; }")
    assert "dropcap" not in _all_text(zf)
    nav = _xml(zf, "OEBPS/text/nav.xhtml")
    lm = {a.get(EPUB_TYPE): a.get("href")
          for a in nav.xpath("//x:nav[@epub:type='landmarks']//x:a", namespaces=NS)}
    assert lm["toc"] == "nav.xhtml#toc"
    assert structural_check(out) == []


def test_no_cover(tmp_path):
    raw, structure, meta = make_book(tmp_path)
    meta.cover_path = None
    out = build_epub(raw, structure, meta, None, str(tmp_path / "nc.epub"), modified=FIXED)
    zf = zipfile.ZipFile(out)
    assert "OEBPS/text/cover.xhtml" not in zf.namelist()
    assert b'name="cover"' not in zf.read("OEBPS/content.opf")
    assert structural_check(out) == []


# --------------------------------------------------------------------------- units


def test_sanitize_inline():
    assert sanitize_inline("a&nbsp;b") == "a&#160;b"
    assert sanitize_inline("<span>x</span> <b>y</b>") == "x <b>y</b>"
    assert sanitize_inline("<a href='javascript:x'>z</a>") == "z"
    assert sanitize_inline('<a href="https://e.org/?a=1&b=2">z</a>') == \
        '<a href="https://e.org/?a=1&amp;b=2">z</a>'
    assert sanitize_inline("1 < 2 & <grin>") == "1 &lt; 2 &amp; &lt;grin&gt;"
    assert sanitize_inline("<em>unclosed") == "<em>unclosed</em>"
    assert sanitize_inline("x<br>y<br/>") == "x<br/>y"
    assert sanitize_inline("&mdash;&hellip;&eacute;") == "—…é"
    assert sanitize_inline("<p style='x'>bad \x0c ctrl</p>") == "bad ctrl"


def test_scene_break_patterns():
    for t in ["* * *", "***", "#", "~", "⁂", "• • •", "- - -", "———"]:
        assert is_scene_break(t), t
    for t in ["-", "Yes.", "*Note*", "I", "1"]:
        assert not is_scene_break(t), t


def test_file_as():
    assert file_as("J. K. Rowling") == "Rowling, J. K."
    assert file_as("Ludwig van Beethoven") == "van Beethoven, Ludwig"
    assert file_as("Martin Luther King Jr.") == "King, Martin Luther, Jr."
    assert file_as("Homer") == "Homer"
    assert file_as("Tolkien, J. R. R.") == "Tolkien, J. R. R."


def test_validate_bad_zip(tmp_path):
    p = tmp_path / "bad.epub"
    p.write_bytes(b"not a zip")
    assert validate(str(p))[0].startswith("FATAL")
    p2 = tmp_path / "bad2.epub"
    with zipfile.ZipFile(p2, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("META-INF/container.xml", "<x/>")
        z.writestr("mimetype", "application/epub+zip")
    assert any("mimetype" in m for m in structural_check(str(p2)))


# --------------------------------------------------------------------------- epubcheck


def test_epubcheck_clean(built):
    out, _ = built
    jar = ensure_epubcheck(download=os.environ.get("REBIND_TEST_DOWNLOAD", "1") == "1")
    if not jar:
        pytest.skip("epubcheck unavailable")
    problems = run_epubcheck(out, jar)
    if problems is None:
        pytest.skip("java unavailable")
    assert problems == []
    assert validate(out) == []


def test_epubcheck_minimal_options(tmp_path):
    jar = ensure_epubcheck(download=False)
    if not jar:
        pytest.skip("epubcheck unavailable")
    raw, structure, meta = make_book(tmp_path)
    meta.cover_path = None
    meta.subtitle = meta.series = meta.isbn = meta.publisher = None
    opts = BuildOptions(theme="modern", include_titlepage=False, include_toc_page=False)
    out = build_epub(raw, structure, meta, opts, str(tmp_path / "m.epub"))
    assert run_epubcheck(out, jar) in ([], None)


def test_edge_cases_still_valid(tmp_path):
    blocks = [Block(id=0, text="« Rien n'est jamais perdu. »", italic=True),
              Block(id=1, text="— Victor Hugo"),
              Block(id=2, text="© 2001 Éditions Exemple. Tous droits réservés."),
              Block(id=3, text="Il était une fois."),
              Block(id=4, text="Note one."),
              Block(id=5, kind="image", image="missing")]
    raw = RawBook(source_format="epub", source_name="x.epub", blocks=blocks,
                  images={"missing": str(tmp_path / "nope.png")})
    st = BookStructure(sections=[
        Section(kind="epigraph", title="", start_block=0, end_block=1),
        Section(kind="copyright", title="Copyright", start_block=2, end_block=2),
        Section(kind="chapter", title="Été", start_block=3, end_block=3, level=3),
        Section(kind="notes", title="", start_block=4, end_block=5),
    ])
    meta = BookMetadata(title="Les Misérables & Co", language="fr", published_date="circa 1862")
    out = build_epub(raw, st, meta, None, str(tmp_path / "fr.epub"), modified=FIXED)
    zf = zipfile.ZipFile(out)
    names = _text_files(zf)
    assert names == ["OEBPS/text/s001-epigraph.xhtml", "OEBPS/text/s002-copyright.xhtml",
                     "OEBPS/text/s003-ete.xhtml", "OEBPS/text/s004-notes.xhtml"]
    epi = _xml(zf, names[0])
    assert epi.xpath("//x:blockquote/x:p[@class='attribution']/text()", namespaces=NS) == [
        "— Victor Hugo"]
    assert b"<h1>Contents</h1>" not in zf.read("OEBPS/text/toc.xhtml")
    assert "Table des matières" in zf.read("OEBPS/text/toc.xhtml").decode()
    opf = _xml(zf, "OEBPS/content.opf")
    assert opf.findtext(".//dc:date", namespaces=NS) == "1862"
    assert structural_check(out) == []
    jar = ensure_epubcheck(download=False)
    if jar:
        assert run_epubcheck(out, jar) in ([], None)


def test_empty_structure(tmp_path):
    raw = RawBook(source_format="pdf", source_name="e.pdf", blocks=[Block(id=0, text="Hi")])
    out = build_epub(raw, BookStructure(sections=[]), BookMetadata(title="Empty"), None,
                     str(tmp_path / "e.epub"), modified=FIXED)
    assert structural_check(out) == []
    jar = ensure_epubcheck(download=False)
    if jar:
        assert run_epubcheck(out, jar) in ([], None)
