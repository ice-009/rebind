"""Generate the messy test books in tests/fixtures/ (deterministic).

    .venv/bin/python tests/make_fixtures.py

messy.pdf  - a 12-page "novel" typeset like a bad scan-free PDF: running header, page
             numbers, an OceanofPDF watermark on every page, hyphenated line breaks,
             paragraphs crossing pages, italic words, larger bold chapter headings,
             a printed contents page, an outline, junk metadata title.
messy.epub - the same novel as a badly converted EPUB: one giant spine document with a
             <p> per visual line (or <br/> per line in chapter 3), page-number and
             running-header paragraphs, headings as <p class="c5"><b>, junk dc:title.

The text uses a tiny markup: *word* is italic.
"""

from __future__ import annotations

import os
import random
import zipfile
from dataclasses import dataclass, field

import pymupdf

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
BOOK_TITLE = "The Lantern Keeper"
AUTHOR = "Mira Okonkwo-Hale"
JUNK_TITLE = "Microsoft Word - final_v3.docx"
ISBN = "9780306406157"

# --------------------------------------------------------------------------- the novel

_SENTENCES = [
    "The lighthouse stood at the edge of the world, white and patient against the weather.",
    "Every evening Ada climbed the hundred and twelve steps with a can of oil and a rag.",
    "Her grandfather had kept the light for forty years, and his grandfather before him.",
    "Nobody in the village remembered a night when the lamp had failed to burn.",
    "The harbourmaster said the sea had a memory, and that it never forgave a careless keeper.",
    "She did not believe him, but she polished the brass twice anyway.",
    "Gulls wheeled above the rocks, complaining about everything and nothing.",
    "On clear nights she could see the lights of *Meridian* across the water, faint as a rumour.",
    "The well-known storms of October arrived early that year, black and enormous.",
    "Rain hammered the windows until the whole tower seemed to hum like a struck bell.",
    "Ada wrote the weather in the logbook in her careful, slanting handwriting.",
    "Somewhere below, a shutter banged loose and would not be quieted.",
    "The supply boat was late, and the flour in the larder was running low.",
    "She rationed the candles and told herself that the boat would come tomorrow.",
    "Her brother Tomas had left for the mainland in spring, promising to write.",
    "His letters arrived irregularly, smelling of coal smoke and city streets.",
    "In the last one he described an extraordinary machine that could print a thousand pages an hour.",
    "Ada read it three times and then folded it into the back of the logbook.",
    "The fog came in thick and quiet, swallowing the rocks one by one.",
    "When the foghorn sounded, the windows trembled in their frames.",
    "She thought of the sailors out there, counting seconds between the flashes.",
    "It was a responsibility she had never asked for and could not imagine refusing.",
    "The old Anglo-Saxon chronicle on the shelf mentioned a beacon on this very headland.",
    "Ada liked to imagine the first keeper, wrapped in furs, feeding a fire of driftwood.",
    "Her hands were always cold, no matter how many pairs of gloves she wore.",
    "The kettle sang on the stove, the only cheerful voice for miles.",
    "At midnight the wind changed direction and the whole sea seemed to turn over in its sleep.",
    "She heard, or thought she heard, a bell ringing somewhere beyond the reef.",
    "The sound was unmistakable, and yet there was no bell for twenty miles in any direction.",
    "Her heart beat absurdly fast as she pressed her face against the cold glass.",
    "A small boat was drifting towards the rocks, its single lantern swinging wildly.",
    "Without thinking, she pulled on her oilskin and ran for the stairs.",
    "The steps were slick with condensation, and twice she nearly fell.",
    "By the time she reached the jetty, the boat had already struck the outer rocks.",
    "A figure was clinging to the overturned hull, shouting something she could not hear.",
    "Ada untied the rowing boat with numb fingers and pushed off into the black water.",
    "The waves lifted her and dropped her, again and again, with *indifferent* violence.",
    "Somehow she reached the wreck and hauled the stranger over the side.",
    "He was soaked and shivering, and he clutched a leather satchel to his chest.",
    "Back in the tower she wrapped him in blankets and set the kettle on again.",
    "His name, he said eventually, was Bertrand, and he had come from Meridian.",
    "He had been carrying letters, and among them was one addressed to her.",
    "The envelope was stained with seawater, but the handwriting was Tomas's.",
    "She opened it slowly, afraid of what the careful pages might contain.",
]

_DIALOGUE = [
    '"Who is there?" she called.',
    '"Only the wind," said the harbourmaster.',
    '"The boat will come," she told the gulls.',
    '"I am sorry," Bertrand whispered.',
]

_FIXED = {  # make sure compounds occur (more than once, as in real books)
    (0, 1): "The old Anglo-Saxon chronicle on the shelf mentioned a beacon on this very headland.",
    (1, 3): "It was a well-known fact that keepers did not sleep in October.",
    (2, 2): "Even the well-known pilots of the coast respected the reef.",
}

CHAPTER_HEADINGS = [("CHAPTER ONE", "The Lighthouse"), ("Chapter 2", "Salt and Iron"),
                    ("CHAPTER THREE", "The Long Night")]


def chapters() -> list[tuple[str, str, list[str]]]:
    """(label, title, paragraphs-with-markup) for the three chapters."""
    rng = random.Random(1847)
    out = []
    for ci, (label, title) in enumerate(CHAPTER_HEADINGS):
        paras = []
        for pi in range(7):
            n = rng.randint(4, 6)
            sentences = rng.sample(_SENTENCES, n)
            if (ci, pi) in _FIXED:
                sentences.insert(1, _FIXED[(ci, pi)])
            paras.append(" ".join(sentences))
            if pi in (2, 5):
                paras.append(_DIALOGUE[(ci + pi) % len(_DIALOGUE)])
        out.append((label, title, paras))
    return out


def plain(markup: str) -> str:
    return markup.replace("*", "")


def words(markup: str) -> list[tuple[str, bool]]:
    """Split markup into (word, italic) tokens."""
    return [(w.replace("*", ""), w.startswith("*")) for w in markup.split()]


# --------------------------------------------------------------------------- line breaking


def wrap(tokens: list[tuple[str, bool]], width: float, measure, first_indent: float = 0.0):
    """Greedy line breaking with hyphenation. Returns lines of (text, italic) tokens,
    where a hyphenated fragment carries its trailing '-'."""
    lines: list[list[tuple[str, bool]]] = [[]]
    used = first_indent
    queue = list(tokens)
    while queue:
        word, it = queue.pop(0)
        space = measure(" ", False) if lines[-1] else 0.0
        w = measure(word, it)
        if used + space + w <= width:
            lines[-1].append((word, it))
            used += space + w
            continue
        split = _hyphen_split(word, it, width - used - space, measure)
        if split and lines[-1]:
            head, tail = split
            lines[-1].append((head, it))
            queue.insert(0, (tail, it))
        else:
            if not lines[-1]:  # word longer than the line: put it alone
                lines[-1].append((word, it))
                lines.append([])
                used = 0.0
                continue
            queue.insert(0, (word, it))
        lines.append([])
        used = 0.0
    return [ln for ln in lines if ln]


def _hyphen_split(word: str, it: bool, room: float, measure):
    if "-" in word.strip("-"):  # real compound: break after its own hyphen
        head, tail = word.split("-", 1)
        return (head + "-", tail) if measure(head + "-", it) <= room else None
    if len(word) < 8 or not word.isalpha():
        return None
    for cut in range(len(word) - 3, 2, -1):
        if measure(word[:cut] + "-", it) <= room:
            return word[:cut] + "-", word[cut:]
    return None


# --------------------------------------------------------------------------- PDF

PAGE_W, PAGE_H = 360, 540
MARGIN_X, TOP, BOTTOM = 50, 80, 470
BODY_PT, LEADING, INDENT = 11, 14.5, 18
TEXT_W = PAGE_W - 2 * MARGIN_X


def _font(italic: bool, bold: bool = False) -> str:
    return {(False, False): "tiro", (True, False): "tiit", (False, True): "tibo", (True, True): "tibi"}[(italic, bold)]


def _measure(text: str, italic: bool) -> float:
    return pymupdf.get_text_length(text, fontname=_font(italic), fontsize=BODY_PT)


@dataclass
class PdfLayout:
    pages: list[list[tuple]] = field(default_factory=list)  # draw ops per page
    para_pages: dict[int, set[int]] = field(default_factory=dict)  # global para idx -> pages
    chapter_pages: list[int] = field(default_factory=list)


def pdf_layout() -> PdfLayout:
    lay = PdfLayout()
    lay.pages.append([("center", BOOK_TITLE.upper(), 200, 20, False, True),
                      ("center", "A Novel", 235, 12, True, False),
                      ("center", AUTHOR, 300, 14, False, False)])
    toc = [("left", "Contents", 110, 16, False, True)]
    for i, (label, title) in enumerate(CHAPTER_HEADINGS):
        toc.append(("left", f"{label.title()}: {title}", 150 + 22 * i, BODY_PT, False, False))
    lay.pages.append(toc)

    gidx = 0
    for ci, (label, title, paras) in enumerate(chapters()):
        page: list[tuple] = [("center", label, 140, 18, False, True),
                             ("center", title, 166, 14, False, True)]
        lay.pages.append(page)
        lay.chapter_pages.append(len(lay.pages))
        y = 215
        if ci == 1:
            page.append(("image", 190, 280))
            y = 300
        for pi, markup in enumerate(paras):
            indent = 0 if pi == 0 else INDENT
            for li, line in enumerate(wrap(words(markup), TEXT_W, _measure, indent)):
                if y > BOTTOM:
                    page = []
                    lay.pages.append(page)
                    y = TOP + 10
                x = MARGIN_X + (indent if li == 0 else 0)
                page.append(("line", line, x, y))
                lay.para_pages.setdefault(gidx, set()).add(len(lay.pages))
                y += LEADING
            gidx += 1
    return lay


def _test_png() -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 240, 120), False)
    for x in range(240):
        for yy in range(0, 120, 4):
            pix.set_pixel(x, yy, (x % 256, 80, 255 - x % 256))
    return pix.tobytes("png")


def build_pdf(path: str) -> None:
    pymupdf.g_unique_id_base = "fixture"  # inserted images get time-based names otherwise
    lay = pdf_layout()
    doc = pymupdf.open()
    png = _test_png()
    for number, ops in enumerate(lay.pages, start=1):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        _center(page, BOOK_TITLE.upper(), 42, 8, False, False)  # running header
        if number > 1:
            _center(page, str(number), 500, 9, False, False)  # page number
        _center(page, "OceanofPDF.com", 522, 7, False, False)  # watermark
        for op in ops:
            if op[0] == "center":
                _center(page, op[1], op[2], op[3], op[4], op[5])
            elif op[0] == "left":
                page.insert_text((MARGIN_X, op[2]), op[1], fontname=_font(op[4], op[5]), fontsize=op[3])
            elif op[0] == "image":
                page.insert_image(pymupdf.Rect(MARGIN_X + 20, op[1], PAGE_W - MARGIN_X - 20, op[2]), stream=png)
            else:
                _draw_line(page, op[1], op[2], op[3])
    doc.set_toc([[1, f"{label.title()}", p] for (label, _), p in zip(CHAPTER_HEADINGS, lay.chapter_pages)])
    doc.set_metadata({"title": JUNK_TITLE, "author": AUTHOR, "creator": "fixture",
                      "producer": "fixture", "creationDate": "D:20240101000000",
                      "modDate": "D:20240101000000"})
    doc.save(path, garbage=4, deflate=True, no_new_id=True)


def _center(page, text, y, size, italic, bold):
    font = _font(italic, bold)
    w = pymupdf.get_text_length(text, fontname=font, fontsize=size)
    page.insert_text(((PAGE_W - w) / 2, y), text, fontname=font, fontsize=size)


def _draw_line(page, tokens, x, y):
    """Write a line as runs of same-style text so extraction sees real spaces."""
    runs: list[list] = []
    for i, (word, it) in enumerate(tokens):
        text = word if i == 0 else " " + word
        if runs and runs[-1][1] == it:
            runs[-1][0] += text
        else:
            runs.append([text, it])
    for text, it in runs:
        page.insert_text((x, y), text, fontname=_font(it), fontsize=BODY_PT)
        x += _measure(text, it)


# --------------------------------------------------------------------------- EPUB

EPUB_LINE_CHARS = 62
_LINES_PER_PAGE = 14


def _char_measure(text: str, italic: bool) -> float:
    return float(len(text))


def _line_html(tokens) -> str:
    out = []
    for i, (word, it) in enumerate(tokens):
        w = word.replace("&", "&amp;").replace("<", "&lt;")
        out.append(("" if i == 0 else " ") + (f"<i>{w}</i>" if it else w))
    return "".join(out)


def epub_body() -> str:
    parts: list[str] = []
    page = [7]
    count = [0]

    def page_break():
        page[0] += 1
        parts.append(f'<p class="c2">{page[0]}</p>')
        header = f"{page[0] + 1} {AUTHOR.upper()}" if page[0] % 2 else f"{BOOK_TITLE.upper()} {page[0] + 1}"
        parts.append(f'<p class="c4">{header}</p>')

    def emit_line(html: str, cls: str):
        parts.append(f'<p class="{cls}">{html}</p>')
        count[0] += 1
        if count[0] % _LINES_PER_PAGE == 0:
            page_break()

    for ci, (label, title, paras) in enumerate(chapters()):
        num = label.split()[-1] if label[-1].isdigit() else str(ci + 1)
        parts.append(f'<p class="c5" id="ch{ci + 1}"><b>CHAPTER {num}</b></p>')
        parts.append(f'<p class="c6"><b>{title}</b></p>')
        if ci == 2:  # chapter 3: one giant <p>, a <br/> per visual line
            chunks = []
            for markup in paras:
                lines = wrap(words(markup), EPUB_LINE_CHARS, _char_measure)
                chunks.append("<br/>\n".join(_line_html(ln) for ln in lines))
            parts.append('<p class="c1">' + "<br/><br/>\n".join(chunks) + "</p>")
            continue
        for pi, markup in enumerate(paras):
            if ci == 1 and pi == 4:
                parts.append("<hr/>")
            for li, line in enumerate(wrap(words(markup), EPUB_LINE_CHARS, _char_measure)):
                emit_line(_line_html(line), "c3" if li == 0 else "c1")
    parts.append('<div class="wm"><p><a href="https://oceanofpdf.com"><i>OceanofPDF.com</i></a></p></div>')
    return "\n".join(parts)


_CSS = """
body { margin: 0; }
.c1 { text-indent: 0; margin: 0; }
.c2 { text-align: center; font-size: 0.8em; }
.c3 { text-indent: 1.5em; margin: 0; }
.c4 { text-align: right; font-size: 0.75em; }
.c5 { font-size: 1.6em; text-align: center; }
.c6 { font-size: 1.3em; text-align: center; }
"""

_XHTML = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>{title}</title>
<link rel="stylesheet" type="text/css" href="style.css"/></head>
<body>
{body}
</body></html>
"""

_OPF = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>{junk}</dc:title>
    <dc:creator opf:role="aut">{author}</dc:creator>
    <dc:language>en</dc:language>
    <dc:identifier id="bookid">urn:isbn:{isbn}</dc:identifier>
    <meta name="cover" content="cover-img"/>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="css" href="style.css" media-type="text/css"/>
    <item id="cover-img" href="images/cover.png" media-type="image/png"/>
    <item id="coverpage" href="cover.xhtml" media-type="application/xhtml+xml"/>
    <item id="text" href="index_split_000.html" media-type="application/xhtml+xml"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="coverpage"/>
    <itemref idref="text"/>
  </spine>
</package>
"""

_NCX_POINT = """    <navPoint id="np{n}" playOrder="{n}"><navLabel><text>{label}</text></navLabel><content src="{src}"/></navPoint>"""
_NCX = """<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="urn:isbn:{isbn}"/></head>
  <docTitle><text>{junk}</text></docTitle>
  <navMap>
{points}
  </navMap>
</ncx>
"""

_CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>
"""


def _cover_png() -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 300, 450), False)
    pix.clear_with(200)
    for y in range(0, 450, 3):
        for x in range(0, 300, 3):
            pix.set_pixel(x, y, (20, (x + y) % 256, 120))
    return pix.tobytes("png")


def build_epub(path: str) -> None:
    files = {
        "META-INF/container.xml": _CONTAINER,
        "OEBPS/content.opf": _OPF.format(junk=JUNK_TITLE, author=AUTHOR, isbn=ISBN),
        "OEBPS/toc.ncx": _NCX.format(isbn=ISBN, junk=JUNK_TITLE, points="\n".join(
            _NCX_POINT.format(n=i + 1, label=f"Chapter {i + 1}", src=f"index_split_000.html#ch{i + 1}")
            for i in range(3))),
        "OEBPS/style.css": _CSS,
        "OEBPS/cover.xhtml": _XHTML.format(title="Cover", body='<div><img src="images/cover.png" alt="cover"/></div>'),
        "OEBPS/index_split_000.html": _XHTML.format(title=JUNK_TITLE, body=epub_body()),
        "OEBPS/images/cover.png": _cover_png(),
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(_zinfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for name, data in files.items():
            z.writestr(_zinfo(name), data, compress_type=zipfile.ZIP_DEFLATED)


def _zinfo(name: str) -> zipfile.ZipInfo:
    return zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))


# --------------------------------------------------------------------------- main


def main() -> None:
    os.makedirs(FIXTURES, exist_ok=True)
    build_pdf(os.path.join(FIXTURES, "messy.pdf"))
    build_epub(os.path.join(FIXTURES, "messy.epub"))
    print(f"wrote {FIXTURES}/messy.pdf ({len(pdf_layout().pages)} pages) and messy.epub")


if __name__ == "__main__":
    main()
