"""PDF -> RawBook.

Pipeline: read every page's lines (with font size/bold/italic) -> mark running headers,
footers, page numbers and watermarks as junk -> rebuild paragraphs per block using layout
(indents, vertical gaps, short last lines) -> glue paragraphs split by page/block breaks
-> interleave images -> Blocks.
"""

from __future__ import annotations

import os
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import pymupdf

from rebind.ingest import cleanup as C
from rebind.ingest.cleanup import Para, Run
from rebind.models import RawBook, TocEntry

_TEXT_FLAGS = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP  # ligatures expanded
_BOLD_FONT = re.compile(r"bold|black|heavy|semibold|demi|extrabold", re.I)
_ITALIC_FONT = re.compile(r"italic|oblique|slanted", re.I)
MIN_IMAGE_PX = 80
SCANNED_MSG = "This PDF looks scanned (no text layer). OCR isn't supported yet."


# --------------------------------------------------------------------------- page model


@dataclass(eq=False)
class Line:
    runs: list[Run]
    bbox: tuple[float, float, float, float]
    page: int  # 1-based
    junk: bool = False

    @property
    def text(self) -> str:
        return C.collapse_ws("".join(r.text for r in self.runs))

    @property
    def size(self) -> float:
        return C.dominant_size(self.runs) or 0.0

    @property
    def x0(self) -> float:
        return self.bbox[0]

    @property
    def x1(self) -> float:
        return self.bbox[2]

    @property
    def bold_frac(self) -> float:
        return C.styled_fraction(self.runs, "bold")


@dataclass
class PageText:
    number: int  # 1-based
    width: float
    height: float
    blocks: list[list[Line]] = field(default_factory=list)
    halves: tuple["Column", "Column"] | None = None  # set on two-column pages

    @property
    def lines(self) -> list[Line]:
        return [ln for b in self.blocks for ln in b]


@dataclass
class Column:
    left: float
    right: float

    @property
    def width(self) -> float:
        return max(self.right - self.left, 1.0)

    @property
    def center(self) -> float:
        return (self.left + self.right) / 2


@dataclass
class Ctx:
    body: float
    vocab: C.Vocab
    columns: dict[int, Column]  # page parity -> text column
    line_gap: float

    def column(self, page: int) -> Column:
        return self.columns[page % 2]


# --------------------------------------------------------------------------- entry point


def load_pdf(path: str, workdir: str, source_name: str | None = None) -> RawBook:
    try:
        doc = pymupdf.open(path)
    except Exception as e:  # noqa: BLE001 - mupdf raises its own error types
        raise ValueError(f"Could not open this PDF: {e}") from e
    try:
        if doc.needs_pass and not doc.authenticate(""):
            raise ValueError("This PDF is password-protected.")
        return _load(doc, path, workdir, source_name)
    finally:
        doc.close()


def _load(doc: pymupdf.Document, path: str, workdir: str,
          source_name: str | None = None) -> RawBook:
    pages = [_read_page(doc[i], i + 1) for i in range(doc.page_count)]
    total_chars = sum(len(ln.text) for p in pages for ln in p.lines)
    if total_chars < 20 * max(doc.page_count, 1):
        raise ValueError(SCANNED_MSG)

    all_lines = [ln for p in pages for ln in p.lines]
    body = _body_size(all_lines)
    _mark_junk(pages, body)
    good = [ln for ln in all_lines if not ln.junk]
    ctx = Ctx(body=body, vocab=C.Vocab(ln.text for ln in good),
              columns=_columns(pages, body), line_gap=_typical_line_gap(pages, body))

    images_dir = os.path.join(workdir, "images")
    os.makedirs(images_dir, exist_ok=True)
    cover = _detect_cover(doc, pages, workdir)
    images = _ImageExtractor(doc, images_dir, skip_pages={1} if cover else set())

    paras: list[Para] = []
    for page in pages:
        if cover and page.number == 1:
            continue
        paras.extend(_place_images(_page_paras(page, ctx), images.for_page(page)))

    uses_indent = _book_uses_indent(paras)
    paras = C.merge_paragraphs(paras, lambda a, b: _continues(a, b, uses_indent), ctx.vocab)
    paras = _attach_drop_caps(paras, body)

    blocks, _ = C.finalize(paras, C.body_size(paras) or body)
    meta = doc.metadata or {}
    name = source_name or os.path.basename(path)
    return RawBook(
        source_format="pdf",
        source_name=name,
        blocks=blocks,
        images=images.saved,
        embedded_title=C.clean_title(meta.get("title"), name),
        embedded_authors=C.clean_authors([meta.get("author") or ""]),
        embedded_isbn=C.find_isbn_in_text(b.text for b in blocks[:150] + blocks[-60:]),
        embedded_cover=cover,
        source_toc=_map_outline(doc.get_toc(simple=True), blocks),
        warnings=_textless_page_warning(pages, cover is not None),
    )


def _textless_page_warning(pages: list[PageText], has_cover: bool) -> list[str]:
    empty = [p.number for p in pages if not p.lines and not (has_cover and p.number == 1)]
    if not empty:
        return []
    shown = ", ".join(map(str, empty[:15])) + (" ..." if len(empty) > 15 else "")
    return [f"{len(empty)} page(s) have no text layer (images only, text not extracted): {shown}"]


# --------------------------------------------------------------------------- reading pages


def _read_page(page: pymupdf.Page, number: int) -> PageText:
    data = page.get_text("dict", flags=_TEXT_FLAGS)
    blocks: list[list[Line]] = []
    for b in data["blocks"]:
        if b.get("type") != 0:
            continue
        lines = []
        for ln in b["lines"]:
            if abs(ln.get("dir", (1, 0))[1]) > 0.1:  # rotated / vertical text: decorations
                continue
            runs = [_span_run(s) for s in ln["spans"] if s["text"]]
            if any(r.text.strip() for r in runs):
                lines.append(Line(runs, tuple(ln["bbox"]), number))
        lines = _merge_same_baseline(lines)
        if lines:
            blocks.append(lines)
    width = page.rect.width
    halves = _two_columns(blocks, width)
    return PageText(number, width, page.rect.height, _reading_order(blocks, width, halves is not None), halves)


def _span_run(span: dict) -> Run:
    flags, font = span.get("flags", 0), span.get("font", "")
    text = C.normalize_text(span["text"])
    return Run(
        text=text,
        bold=bool(flags & 16 or _BOLD_FONT.search(font)),
        italic=bool(flags & 2 or _ITALIC_FONT.search(font)),
        sup=bool(flags & 1) and len(text.strip()) <= 4 and text.strip().isalnum(),
        size=float(span["size"]),
    )


def _merge_same_baseline(lines: list[Line]) -> list[Line]:
    """PyMuPDF sometimes splits one visual line (drop cap, justified gaps) into several."""
    out: list[Line] = []
    for ln in lines:
        prev = out[-1] if out else None
        if prev and _same_row(prev, ln) and ln.x0 >= prev.x1 - 1:
            gap = ln.x0 - prev.x1
            runs = prev.runs[:]
            if gap > 0.15 * max(ln.size, 1) and not runs[-1].text.endswith(" ") \
                    and not ln.runs[0].text.startswith(" "):
                runs.append(Run(" ", size=prev.runs[-1].size))
            box = (prev.bbox[0], min(prev.bbox[1], ln.bbox[1]), ln.bbox[2], max(prev.bbox[3], ln.bbox[3]))
            out[-1] = Line(runs + ln.runs, box, ln.page)
        else:
            out.append(ln)
    return out


def _same_row(a: Line, b: Line) -> bool:
    overlap = min(a.bbox[3], b.bbox[3]) - max(a.bbox[1], b.bbox[1])
    return overlap > 0.5 * min(a.bbox[3] - a.bbox[1], b.bbox[3] - b.bbox[1])


def _bbox(lines: list[Line]) -> tuple[float, float, float, float]:
    return (min(ln.bbox[0] for ln in lines), min(ln.bbox[1] for ln in lines),
            max(ln.bbox[2] for ln in lines), max(ln.bbox[3] for ln in lines))


def _two_columns(blocks: list[list[Line]], width: float) -> tuple[Column, Column] | None:
    """Left/right text columns when a good share of the text sits wholly in each half."""
    mid = width / 2
    left = [ln for b in blocks if _bbox(b)[2] <= mid + 5 for ln in b]
    right = [ln for b in blocks if _bbox(b)[0] >= mid - 5 for ln in b]
    chars = lambda lines: sum(len(ln.text) for ln in lines)  # noqa: E731
    total = sum(len(ln.text) for b in blocks for ln in b) or 1
    if chars(left) < 0.15 * total or chars(right) < 0.15 * total:
        return None
    return (Column(min(ln.x0 for ln in left), max(ln.x1 for ln in left)),
            Column(min(ln.x0 for ln in right), max(ln.x1 for ln in right)))


def _reading_order(blocks: list[list[Line]], width: float, two_columns: bool) -> list[list[Line]]:
    """Top-to-bottom; on two-column pages, left column before right between full-width rows."""
    blocks = sorted(blocks, key=lambda b: (round(_bbox(b)[1]), _bbox(b)[0]))
    if not two_columns:
        return blocks
    mid = width / 2
    by_column = lambda c: (_bbox(c)[0] >= mid - 5, _bbox(c)[1])  # noqa: E731
    ordered: list[list[Line]] = []
    band: list[list[Line]] = []
    for b in blocks:
        x0, _, x1, _ = _bbox(b)
        if x0 < mid - 5 and x1 > mid + 5:  # full width: flush the band before it
            ordered += sorted(band, key=by_column)
            ordered.append(b)
            band = []
        else:
            band.append(b)
    return ordered + sorted(band, key=by_column)


# --------------------------------------------------------------------------- statistics


def _body_size(lines: list[Line]) -> float:
    sizes: Counter[float] = Counter()
    for ln in lines:
        for r in ln.runs:
            sizes[round((r.size or 0) * 2) / 2] += len(r.text.strip())
    return sizes.most_common(1)[0][0] if sizes else 10.0


def _is_body(ln: Line, body: float) -> bool:
    return abs(ln.size - body) <= 0.1 * body


def _columns(pages: list[PageText], body: float) -> dict[int, Column]:
    """Text column per page parity (mirrored margins), from long body-size lines."""
    lefts: dict[int, list[float]] = defaultdict(list)
    rights: dict[int, list[float]] = defaultdict(list)
    for p in pages:
        lines = [ln for ln in p.lines if not ln.junk and _is_body(ln, body) and len(ln.text) >= 25]
        if lines:
            lefts[p.number % 2].append(min(ln.x0 for ln in lines))
            rights[p.number % 2].append(max(ln.x1 for ln in lines))
    width = pages[0].width if pages else 600
    default = Column(width * 0.1, width * 0.9)
    cols = {}
    for parity in (0, 1):
        if lefts[parity]:
            cols[parity] = Column(statistics.median(lefts[parity]), statistics.median(rights[parity]))
        elif lefts[1 - parity]:
            cols[parity] = Column(statistics.median(lefts[1 - parity]), statistics.median(rights[1 - parity]))
        else:
            cols[parity] = default
    return cols


def _typical_line_gap(pages: list[PageText], body: float) -> float:
    gaps = []
    for p in pages:
        for blk in p.blocks:
            for a, b in zip(blk, blk[1:]):
                if _is_body(a, body) and _is_body(b, body):
                    gaps.append(b.bbox[1] - a.bbox[3])
    return statistics.median(gaps) if gaps else 0.2 * body


# --------------------------------------------------------------------------- junk lines


def _edge_lines(page: PageText) -> set[Line]:
    """Lines that could be running headers/footers: the first/last two rows of (not yet
    junk) text on the page, or anything in the top/bottom 9% of the page."""
    lines = sorted((ln for ln in page.lines if not ln.junk), key=lambda ln: ln.bbox[1])
    if not lines:
        return set()
    rows = sorted({round(ln.bbox[1]) for ln in lines})
    edge_rows = rows[:2] + rows[-2:]
    band = 0.09 * page.height
    return {ln for ln in lines
            if any(abs(ln.bbox[1] - y) <= 2 for y in edge_rows)
            or ln.bbox[3] <= band or ln.bbox[1] >= page.height - band}


def _mark_junk(pages: list[PageText], body: float) -> None:
    """Flag watermarks, running headers/footers and page numbers (Line.junk = True)."""
    _mark_watermarks(pages)
    edge_occ: dict[str, list[Line]] = defaultdict(list)
    for page in pages:
        for ln in _edge_lines(page):
            text = ln.text
            if C.is_page_number(text) and ln.size <= 1.3 * body:
                ln.junk = True
            elif not C.looks_like_heading_label(text) and C.junk_key(text):
                edge_occ[C.junk_key(text)].append(ln)

    for occ in edge_occ.values():  # running headers/footers: same text, same y, many pages
        ymode = Counter(round(ln.bbox[1] / 4) for ln in occ).most_common(1)[0][0] * 4
        same_place = [ln for ln in occ if abs(ln.bbox[1] - ymode) <= 6
                      and ln.size <= 1.15 * body and len(ln.text) <= 100]
        if len({ln.page for ln in same_place}) >= 3:
            for ln in same_place:
                ln.junk = True


def _mark_watermarks(pages: list[PageText]) -> None:
    """Known watermark sites, and any short line repeated on >30% of pages (any position)."""
    n = len(pages)
    anywhere: dict[str, list[Line]] = defaultdict(list)
    for page in pages:
        for ln in page.lines:
            if C.is_watermark(ln.text):
                ln.junk = True
            elif C.junk_key(ln.text) and not C.looks_like_heading_label(ln.text):
                anywhere[C.junk_key(ln.text)].append(ln)
    for key, occ in anywhere.items():
        pages_with = {ln.page for ln in occ}
        if (n >= 4 and len(pages_with) > 0.3 * n and len(key) <= 60) or \
                (len(pages_with) >= 3 and C.is_url_line(occ[0].text)):
            typical = statistics.median(ln.size for ln in occ)
            for ln in occ:  # same size as the repeats: the big title on the title page stays
                if abs(ln.size - typical) <= 0.15 * typical:
                    ln.junk = True


# --------------------------------------------------------------------------- paragraphs


def _page_paras(page: PageText, ctx: Ctx) -> list[Para]:
    paras = []
    for blk in page.blocks:
        lines = [ln for ln in blk if not ln.junk]
        if lines:
            col = _block_column(page, lines, ctx)
            paras.extend(_make_para(group, ctx, col) for group in _split_block(lines, ctx, col))
    return paras


def _block_column(page: PageText, lines: list[Line], ctx: Ctx) -> Column:
    if page.halves:
        x0, _, x1, _ = _bbox(lines)
        if x1 <= page.width / 2 + 5:
            return page.halves[0]
        if x0 >= page.width / 2 - 5:
            return page.halves[1]
    return ctx.column(page.number)


def _split_block(lines: list[Line], ctx: Ctx, col: Column) -> list[list[Line]]:
    """Split a PyMuPDF block into paragraphs at indents, gaps, font changes and short lines."""
    left = min(ln.x0 for ln in lines) if len(lines) > 1 else col.left
    right = max(max(ln.x1 for ln in lines), col.right if len(lines) > 2 else 0)
    groups = [[lines[0]]]
    for a, b in zip(lines, lines[1:]):
        if _breaks_between(a, b, left, right, ctx):
            groups.append([b])
        else:
            groups[-1].append(b)
    return groups


def _breaks_between(a: Line, b: Line, left: float, right: float, ctx: Ctx) -> bool:
    size = max(a.size, b.size, 1.0)
    if abs(a.size - b.size) > 0.12 * size:
        return True
    fa, fb = a.bold_frac, b.bold_frac
    if (fa >= 0.9 and fb <= 0.1) or (fb >= 0.9 and fa <= 0.1):
        return True
    if b.bbox[1] - a.bbox[3] > ctx.line_gap + 0.5 * size:
        return True
    if _centered_pair(a, b, left, size):
        return False
    if b.x0 - left > 0.6 * size and a.x0 - left < 0.6 * size and b.x0 - left < 0.3 * (right - left):
        return True  # first-line indent of a new paragraph
    if right - left > 10 * size and not C.ends_with_hyphen_break(a.text):
        first_word = b.text.split(" ", 1)[0]
        word_w = (b.x1 - b.x0) * len(first_word) / max(len(b.text), 1)
        if right - a.x1 > word_w + 0.6 * size:  # next word would have fit -> paragraph ended
            return True
    return False


def _centered_pair(a: Line, b: Line, left: float, size: float) -> bool:
    ca, cb = (a.x0 + a.x1) / 2, (b.x0 + b.x1) / 2
    return abs(ca - cb) < 0.6 * size and a.x0 - left > size and b.x0 - left > size


def _make_para(lines: list[Line], ctx: Ctx, col: Column) -> Para:
    runs: list[Run] = []
    for ln in lines:
        runs = C.join_runs(runs, ln.runs, ctx.vocab)
    first, last = lines[0], lines[-1]
    size = first.size or ctx.body
    if len(lines) > 1:
        indent = first.x0 - min(ln.x0 for ln in lines[1:]) > 0.6 * size
    else:
        indent = 0.6 * size < first.x0 - col.left < 4 * size
    right = max(col.right, max(ln.x1 for ln in lines))
    last_free = right - last.x1
    return Para(runs=runs, page=first.page, align=_align(lines, col), indent=indent,
                last_free=last_free, first_word_w=_first_word_width(first),
                last_full=last_free < 2 * size, bbox=_bbox(lines))


def _first_word_width(line: Line) -> float:
    text = line.text
    word = text.split(" ", 1)[0]
    return (line.x1 - line.x0) * len(word) / max(len(text), 1)


def _align(lines: list[Line], col: Column) -> str:
    size = max(lines[0].size, 1.0)
    tol = max(0.04 * col.width, size)

    def centered(ln: Line) -> bool:
        lm, rm = ln.x0 - col.left, col.right - ln.x1
        return abs(lm - rm) < tol and lm > size and (lm > 3 * size or ln.x1 - ln.x0 < 0.7 * col.width)

    if all(centered(ln) for ln in lines):
        return "center"
    if all(abs(ln.x1 - col.right) < size for ln in lines) and lines[0].x0 > col.left + 0.2 * col.width:
        return "right"
    if len(lines) > 2 and all(ln.x1 >= col.right - size for ln in lines[:-1]):
        return "justify"
    return "left"


def _book_uses_indent(paras: list[Para]) -> bool:
    multi = [p for p in paras if p.is_text and p.align in ("left", "justify") and len(p.text) > 120]
    return bool(multi) and sum(p.indent for p in multi) >= 0.3 * len(multi)


def _continues(prev: Para, nxt: Para, uses_indent: bool) -> bool:
    """Is `nxt` the rest of `prev`, cut by a page or block break?"""
    if nxt.page is not None and prev.page is not None and nxt.page - prev.page > 1:
        return False
    if not C.similar_size(prev, nxt) or C.is_bold(prev) != C.is_bold(nxt):
        return False
    if prev.align in ("center", "right") or nxt.align in ("center", "right"):
        return False
    ptext, ntext = prev.text, nxt.text
    if not C.ends_terminal(ptext) and C.starts_lowercase(ntext):
        return True
    if not _last_line_full(prev, nxt):
        return False
    if C.ends_with_hyphen_break(ptext):
        return True
    if uses_indent:
        return not nxt.indent
    return not C.ends_terminal(ptext)


def _last_line_full(prev: Para, nxt: Para) -> bool:
    """True when the next paragraph's first word would not have fitted after prev's last
    line, i.e. nothing shows that prev really ended there."""
    if prev.last_free is None or nxt.first_word_w is None:
        return prev.last_full
    size = prev.size or 10.0
    return prev.last_free < nxt.first_word_w + 0.6 * size


def _attach_drop_caps(paras: list[Para], body: float) -> list[Para]:
    """A lone big capital ("T") followed by "he night was..." on the same page -> one paragraph."""
    out: list[Para] = []
    for p in paras:
        prev = out[-1] if out else None
        if (prev and prev.is_text and p.is_text and prev.page == p.page
                and re.fullmatch(r"[A-Z]", prev.text) and (prev.size or 0) >= 1.8 * body):
            p.runs = [Run(prev.text, size=p.size)] + p.runs
            p.anchors = prev.anchors + p.anchors
            out[-1] = p
        else:
            out.append(p)
    return out


# --------------------------------------------------------------------------- images


class _ImageExtractor:
    def __init__(self, doc: pymupdf.Document, out_dir: str, skip_pages: set[int]):
        self.doc, self.out_dir, self.skip_pages = doc, out_dir, skip_pages
        self.saved: dict[str, str] = {}
        self.done: set[int] = set()
        pages_per_xref: Counter[int] = Counter()
        for i in range(doc.page_count):
            for xref in {img[0] for img in doc[i].get_images(full=True)}:
                pages_per_xref[xref] += 1
        limit = max(3, 0.3 * doc.page_count)
        self.repeated = {x for x, n in pages_per_xref.items() if n >= limit}

    def for_page(self, page: PageText) -> list[tuple[float, Para]]:
        if page.number in self.skip_pages:
            return []
        pg = self.doc[page.number - 1]
        page_area = pg.rect.width * pg.rect.height
        text_chars = sum(len(ln.text) for ln in page.lines if not ln.junk)
        found = []
        for img in pg.get_images(full=True):
            xref, w, h = img[0], img[2], img[3]
            if xref in self.done or xref in self.repeated or min(w, h) < MIN_IMAGE_PX:
                continue
            rect = _image_rect(pg, img)
            if rect is None:
                continue
            if rect.width * rect.height > 0.85 * page_area and text_chars > 40:
                continue  # full-page background / scan behind a text layer
            key = self._save(xref)
            if key:
                self.done.add(xref)
                found.append((rect.y0, Para(kind="image", image=key, page=page.number)))
        return found

    def _save(self, xref: int) -> str | None:
        key = f"pdf-img-{xref}"
        try:
            path = save_xref_image(self.doc, xref, os.path.join(self.out_dir, key))
        except Exception:  # noqa: BLE001 - broken image streams are common; skip them
            return None
        self.saved[key] = path
        return key


def _image_rect(page: pymupdf.Page, item: tuple) -> pymupdf.Rect | None:
    """Where an image from page.get_images(full=True) is drawn (fast; no pixel hashing)."""
    try:
        rect = page.get_image_bbox(item)
    except Exception:  # noqa: BLE001 - malformed image references
        return None
    if rect.is_infinite or rect.is_empty:
        return None
    return rect


def save_xref_image(doc: pymupdf.Document, xref: int, stem: str) -> str:
    """Write an embedded image as JPEG/PNG (converting CMYK/JPX/masked images to PNG)."""
    info = doc.extract_image(xref) or {}
    ext = (info.get("ext") or "").lower()
    if ext in ("jpeg", "jpg", "png") and not info.get("smask") and info.get("colorspace", 3) in (1, 3):
        path = f"{stem}.{'jpg' if ext != 'png' else 'png'}"
        with open(path, "wb") as f:
            f.write(info["image"])
        return os.path.abspath(path)
    pix = pymupdf.Pixmap(doc, xref)
    if info.get("smask"):
        pix = pymupdf.Pixmap(pix, pymupdf.Pixmap(doc, info["smask"]))
    if pix.colorspace and pix.colorspace.n not in (1, 3):
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    path = f"{stem}.png"
    pix.save(path)
    return os.path.abspath(path)


def _place_images(paras: list[Para], images: list[tuple[float, Para]]) -> list[Para]:
    """Insert each image before the first paragraph that starts below it."""
    if not images:
        return paras
    out: list[Para] = []
    pending = sorted(images, key=lambda t: t[0])
    for p in paras:
        while pending and p.bbox and pending[0][0] <= p.bbox[1]:
            out.append(pending.pop(0)[1])
        out.append(p)
    return out + [para for _, para in pending]


def _detect_cover(doc: pymupdf.Document, pages: list[PageText], workdir: str) -> str | None:
    """If page 1 is essentially one big picture, save it as the cover."""
    if not pages:
        return None
    pg = doc[0]
    page_area = pg.rect.width * pg.rect.height
    text_chars = sum(len(ln.text) for ln in pages[0].lines if not ln.junk)
    best, best_cov = None, 0.0
    for img in pg.get_images(full=True):
        r = _image_rect(pg, img)
        cov = (r & pg.rect).get_area() / page_area if r is not None else 0.0
        if cov > best_cov:
            best, best_cov = img, cov
    if best is None or best_cov < 0.5 or text_chars > 300:
        return None
    stem = os.path.join(workdir, "embedded_cover")
    if best_cov > 0.85 and best[3] >= 1000 and text_chars < 20:
        try:
            return save_xref_image(doc, best[0], stem)
        except Exception:  # noqa: BLE001 - fall back to rendering
            pass
    zoom = 1600 / pg.rect.height
    pix = pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
    path = f"{stem}.jpg"
    pix.save(path, jpg_quality=90)
    return os.path.abspath(path)


# --------------------------------------------------------------------------- outline


def _map_outline(toc: list, blocks: list) -> list[TocEntry]:
    entries = []
    for item in toc:
        level, title, page = item[0], C.collapse_ws(str(item[1])), item[2]
        if page < 1 or C.is_junk_toc_title(title):
            continue
        bid = _find_block(blocks, title, page)
        if bid is not None:
            entries.append(TocEntry(title=title, block_id=bid, level=max(1, level)))
    return entries


def _find_block(blocks: list, title: str, page: int) -> int | None:
    texts = [b for b in blocks if b.kind == "text"]
    on_page = [b for b in texts if b.page == page]
    for b in on_page:
        if C.fuzzy_match(b.text, title) >= 0.8:
            return b.id
    later = [b for b in texts if b.page is not None and b.page >= page]
    return later[0].id if later else None
