"""EPUB -> RawBook.

Walk the spine, turn every block-level element into a paragraph (keeping inline
em/strong/sup/sub/links and CSS-derived size/weight/alignment), then undo the damage
typical converters do: page-number and running-header paragraphs, a <p> per visual line,
<br> line breaks inside one giant <p>, paragraphs cut in two by a page break.
"""

from __future__ import annotations

import io
import os
import posixpath
import re
import warnings
from collections import Counter
from dataclasses import dataclass, field, replace
from html.entities import name2codepoint
from urllib.parse import unquote

import ebooklib
from ebooklib import epub
from lxml import etree
from lxml import html as lxml_html

from rebind.ingest import cleanup as C
from rebind.ingest.cleanup import Para, Run
from rebind.ingest.css import Style, Stylesheet
from rebind.models import RawBook, TocEntry

MIN_IMAGE_PX = 80
SKIP_TAGS = {"head", "script", "style", "title", "meta", "link", "noscript", "template",
             "object", "iframe", "audio", "video", "math", "button", "input", "select", "textarea"}
BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "li", "pre", "dt",
              "dd", "figcaption", "caption", "td", "th", "section", "article", "body", "header",
              "footer", "aside", "nav", "figure", "ul", "ol", "dl", "table", "tbody", "thead",
              "tfoot", "tr", "main", "address", "center", "hgroup"}
HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_CONTAINER_TAG = {"body": "div", "section": "div", "article": "div", "main": "div",
                  "header": "div", "footer": "div", "aside": "div", "center": "div"}
_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"


def load_epub(path: str, workdir: str, source_name: str | None = None) -> RawBook:
    book = _read_book(path)
    images_dir = os.path.join(workdir, "images")
    os.makedirs(images_dir, exist_ok=True)
    images = _ImageStore(book, images_dir)
    sheet = Stylesheet()
    for item in book.get_items_of_type(ebooklib.ITEM_STYLE):
        sheet.add_css(_decode(item.get_content()))

    paras: list[Para] = []
    carry: list[str] = []  # anchors waiting for the next emitted paragraph
    for spine_index, item in _spine_documents(book):
        paras.extend(_DocWalker(item, spine_index, sheet, images, carry).run())

    body = C.body_size(paras)
    paras = _drop_junk(paras, body)
    paras = _unwrap_line_breaks(paras, C.Vocab(p.text for p in paras))
    cover = _extract_cover(book, workdir, paras, images)
    paras = [p for p in paras if not (p.kind == "image" and p.image in cover.dropped_keys)]
    vocab = C.Vocab(p.text for p in paras)
    paras = C.merge_paragraphs(paras, _continuation_rule(paras), vocab)

    blocks, anchors = C.finalize(paras, C.body_size(paras) or body)
    used = {b.image for b in blocks if b.kind == "image"}
    dc = lambda name: [v for v, _ in book.get_metadata("DC", name) if v]  # noqa: E731
    isbn = next((i for i in map(C.normalize_isbn, dc("identifier")) if i), None)
    language = (dc("language") or [None])[0]
    name = source_name or os.path.basename(path)
    return RawBook(
        source_format="epub",
        source_name=name,
        blocks=blocks,
        images={k: v for k, v in images.saved.items() if k in used},
        embedded_title=C.clean_title((dc("title") or [None])[0], name),
        embedded_authors=C.clean_authors(dc("creator")),
        embedded_language=language.strip() if language else None,
        embedded_isbn=isbn or C.find_isbn_in_text(b.text for b in blocks[:200] + blocks[-60:]),
        embedded_cover=cover.path,
        source_toc=_map_toc(book.toc, anchors),
    )


# --------------------------------------------------------------------------- book access


def _read_book(path: str) -> epub.EpubBook:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return epub.read_epub(path, {"ignore_ncx": False})
    except Exception as e:  # noqa: BLE001 - ebooklib raises many kinds
        raise ValueError(f"Could not read this EPUB: {e}") from e


def _spine_documents(book: epub.EpubBook) -> list[tuple[int, object]]:
    """(1-based spine position, item) for every content document in reading order."""
    docs = []
    for index, (idref, _linear) in enumerate(book.spine, start=1):
        item = book.get_item_with_id(idref)
        if item is None or isinstance(item, epub.EpubNav):
            continue  # the generated nav document is not content
        if item.get_type() == ebooklib.ITEM_DOCUMENT or (item.media_type or "").endswith(("html", "xml")):
            docs.append((index, item))
    return docs


def _decode(data: bytes | str) -> str:
    if isinstance(data, str):
        return data
    m = re.search(rb"^\s*<\?xml[^>]*encoding=[\"']([\w-]+)", data[:200])
    for enc in ([m.group(1).decode()] if m else []) + ["utf-8", "cp1252"]:
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")


def parse_document(content: bytes | str):
    """Parse (X)HTML leniently. XML first (so `<div/>` stays empty), HTML as a fallback."""
    text = _decode(content)
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    text = re.sub(r"&([a-zA-Z][a-zA-Z0-9]*);", _entity_to_numeric, text)
    parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=True)
    try:
        root = etree.fromstring(text.encode("utf-8"), parser)
    except etree.XMLSyntaxError:
        root = None
    if root is None or _find(root, "body") is None:
        root = lxml_html.document_fromstring(text or "<html/>")
    return root


def _entity_to_numeric(m: re.Match) -> str:
    name = m.group(1)
    if name in _XML_ENTITIES or name not in name2codepoint:
        return m.group(0)
    return f"&#{name2codepoint[name]};"


def localname(el) -> str | None:
    if not isinstance(el.tag, str):
        return None
    return etree.QName(el).localname.lower() if "}" in el.tag else el.tag.lower()


def _find(root, tag: str):
    for el in root.iter():
        if localname(el) == tag:
            return el
    return None


# --------------------------------------------------------------------------- images


class _ImageStore:
    def __init__(self, book: epub.EpubBook, out_dir: str):
        self.book, self.out_dir = book, out_dir
        self.saved: dict[str, str] = {}  # key -> abs path
        self.key_by_href: dict[str, str | None] = {}
        self.item_by_key: dict[str, object] = {}

    def resolve(self, doc_name: str, src: str | None):
        if not src or src.startswith(("data:", "http:", "https:")):
            return None
        href = posixpath.normpath(posixpath.join(posixpath.dirname(doc_name), unquote(src.split("#")[0])))
        item = self.book.get_item_with_href(href)
        if item is None:  # broken relative paths are common: fall back to the file name
            base = posixpath.basename(href)
            item = next((i for i in self.book.get_items()
                         if posixpath.basename(i.get_name()) == base), None)
        return item

    def add(self, doc_name: str, src: str | None) -> str | None:
        item = self.resolve(doc_name, src)
        if item is None:
            return None
        href = item.get_name()
        if href in self.key_by_href:
            return self.key_by_href[href]
        key = self._save(item)
        self.key_by_href[href] = key
        if key:
            self.item_by_key[key] = item
        return key

    def _save(self, item) -> str | None:
        data = item.get_content()
        if not data or not _big_enough(data):
            return None
        base = re.sub(r"[^\w.-]+", "_", posixpath.basename(item.get_name())) or "image"
        key = f"epub-{base}"
        n = 1
        while key in self.saved:
            n += 1
            key = f"epub-{n}-{base}"
        path = os.path.abspath(os.path.join(self.out_dir, key))
        with open(path, "wb") as f:
            f.write(data)
        self.saved[key] = path
        return key


def _big_enough(data: bytes) -> bool:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            return max(im.size) >= MIN_IMAGE_PX
    except Exception:  # noqa: BLE001 - SVG or unknown format: keep it
        return True


# --------------------------------------------------------------------------- walking a document


class _DocWalker:
    def __init__(self, item, group: int, sheet: Stylesheet, images: _ImageStore, carry: list[str]):
        self.item, self.group, self.images = item, group, images
        self.name = item.get_name()
        self.sheet = sheet
        self.carry = carry
        self.paras: list[Para] = []
        self.buf: list[Run] = []
        self.blocks: list[tuple[str, Style]] = [("div", Style())]

    def run(self) -> list[Para]:
        root = parse_document(self.item.content)  # get_content() rebuilds <head>, losing <style>
        sheet = self.sheet
        local_css = [el.text or "" for el in root.iter() if localname(el) == "style"]
        if local_css:
            sheet = Stylesheet()
            sheet.rules = list(self.sheet.rules)
            for css in local_css:
                sheet.add_css(css)
        self.sheet = sheet
        self.carry.append(self.name)
        body = _find(root, "body")
        if body is not None:
            self._walk(body, Style())
        self._flush()
        return self.paras

    # -- tree walk

    def _walk(self, el, parent: Style) -> None:
        tag = localname(el)
        if tag is None or tag in SKIP_TAGS:
            return
        attrs = {k.split("}")[-1].lower(): v for k, v in el.attrib.items()}
        classes = set((attrs.get("class") or "").split())
        st = self.sheet.compute(tag, classes, attrs.get("style"), attrs, parent)
        if tag == "a":
            st = replace(st, href=C.safe_href(attrs.get("href")))
        if st.hidden:
            return
        for key in ("id", "name"):
            if attrs.get(key) and (key == "id" or tag == "a"):
                self.carry.append(f"{self.name}#{attrs[key]}")

        if tag == "br":
            self.buf.append(Run("\n"))
        elif tag == "hr":
            self._flush()
            self._emit(Para(runs=[Run("* * *", size=parent.size)], source_tag="hr", align="center"))
        elif tag in ("img", "image"):
            src = attrs.get("src") or el.get(_XLINK_HREF) or attrs.get("href")
            self._image(src, attrs.get("alt", ""))
        elif tag == "svg":
            for sub in el.iter():
                if localname(sub) == "image":
                    self._image(sub.get(_XLINK_HREF) or sub.get("href"), "")
        else:
            self._walk_children(el, tag, st)

    def _walk_children(self, el, tag: str, st: Style) -> None:
        block = tag in BLOCK_TAGS
        if block:
            self._flush()
            self.blocks.append((_CONTAINER_TAG.get(tag, tag), st))
        self._text(el.text, st)
        for child in el:
            self._walk(child, st)
            self._text(child.tail, st)
        if block:
            self._flush()
            self.blocks.pop()

    # -- buffer

    def _text(self, text: str | None, st: Style) -> None:
        if not text:
            return
        if st.pre:
            for i, line in enumerate(text.split("\n")):
                if i:
                    self.buf.append(Run("\n"))
                self.buf.append(self._run(line, st))
            return
        if self.buf and self.buf[-1].is_break and re.match(r"^[ \t\r\n]*[   　]{2,}", text):
            self.buf.append(Run("\n"))  # line indented with nbsp after <br>: new paragraph
        self.buf.append(self._run(text, st))

    @staticmethod
    def _run(text: str, st: Style) -> Run:
        return Run(C.normalize_text(text), st.bold, st.italic, st.sup, st.sub, st.href, st.size)

    def _flush(self) -> None:
        runs, self.buf = self.buf, []
        tag, st = self.blocks[-1]
        for chunk in _split_at_blank_lines(runs):
            self._emit(Para(runs=chunk, source_tag=tag, align=st.align, indent=st.indent))

    def _emit(self, para: Para) -> None:
        para.page = para.group = self.group
        para.anchors = self.carry[:]
        self.carry.clear()
        self.paras.append(para)

    def _image(self, src: str | None, alt: str) -> None:
        key = self.images.add(self.name, src)
        if key:
            self._flush()
            self._emit(Para(kind="image", image=key, alt=C.collapse_ws(alt), source_tag="img"))


def _split_at_blank_lines(runs: list[Run]) -> list[list[Run]]:
    """Split a block's runs at double line breaks (<br/><br/>); drop empty pieces."""
    chunks: list[list[Run]] = [[]]
    breaks = 0
    for r in runs:
        if r.is_break:
            breaks += 1
            if breaks == 2:
                chunks.append([])
                continue
        elif r.text.strip():
            breaks = 0
        if breaks < 2:
            chunks[-1].append(r)
    return [c for c in chunks if any(r.text.strip() for r in c if not r.is_break)]


# --------------------------------------------------------------------------- clean-up passes


def _drop_junk(paras: list[Para], body: float | None) -> list[Para]:
    """Page numbers, watermarks and running headers a PDF->EPUB converter left behind."""
    text_paras = [p for p in paras if p.is_text]
    keys = Counter(C.junk_key(p.text) for p in text_paras if len(p.text) <= 100)
    many = max(8, int(0.02 * len(text_paras)))
    header_keys: set[str] = set()

    def plain(p: Para) -> bool:
        ratio = (p.size or 0) / body if body else 1.0
        return p.source_tag not in HEADING_TAGS and not C.is_bold(p) and ratio <= 1.15

    page_nums = [i for i, p in enumerate(paras) if p.is_text and C.is_page_number(p.text) and plain(p)]
    beside_page_num = {id(paras[j]) for i in page_nums for j in (i - 1, i + 1) if 0 <= j < len(paras)}

    def junk(p: Para) -> bool:
        if not p.is_text or p.source_tag == "hr":
            return False
        text = p.text
        if C.is_watermark(text):
            return True
        if C.is_page_number(text):
            return plain(p)
        key = C.junk_key(text)
        if not key or len(text) > 100 or C.looks_like_heading_label(text) or not plain(p):
            return False
        n = keys[key]
        repeated = n >= 3 or (n >= 2 and id(p) in beside_page_num)
        if "#" in key and repeated and len(text) <= 80:  # "12 THE BOOK TITLE", "AUTHOR 13"
            header_keys.add(key)
            return True
        if C.is_url_line(text) and n >= 2:
            return True
        return n >= many and not C.ends_terminal(text) and not re.search(r"[\"“”‘’']", text)

    paras = C.drop_paragraphs(paras, junk)
    _strip_glued_headers(paras, header_keys)
    return paras


def _strip_glued_headers(paras: list[Para], keys: set[str]) -> None:
    """Remove running headers glued onto the end/start of a paragraph by the converter:
    "...a single word. 38 DEBLINA BHATTACHARYYA"."""
    if not keys:
        return
    pats = []
    for key in keys:
        tokens = [r"(?:\d+|[ivxlcdm]+)" if t == "#" else re.escape(t) for t in key.split()]
        pats.append(r"[\W_]+".join(tokens))
    alt = "|".join(sorted(pats, key=len, reverse=True))
    tail = re.compile(rf"(?:\s+|(?<=[-‐]))(?:{alt})\s*$", re.I)
    head = re.compile(rf"^\s*(?:{alt})\s+(?=\S)", re.I)
    for p in paras:
        if not p.is_text or not p.runs:
            continue
        last, first = p.runs[-1], p.runs[0]
        if not last.is_break:
            last.text = tail.sub("", last.text)
        if not first.is_break:
            first.text = head.sub("", first.text)


def _unwrap_line_breaks(paras: list[Para], vocab: C.Vocab) -> list[Para]:
    """<br/> inside a paragraph: rejoin wrapped prose, keep real line breaks (verse, addresses)."""
    for p in paras:
        if not p.is_text or p.source_tag == "pre" or not any(r.is_break for r in p.runs):
            continue
        lines = _split_lines(p.runs)
        lines = [ln for ln in lines if C.runs_to_text(ln)]
        if not lines:
            continue
        texts = [C.runs_to_text(ln) for ln in lines]
        prose = len(lines) >= 3 and sum(not C.ends_terminal(t) for t in texts[:-1]) >= 0.4 * (len(lines) - 1)
        runs = lines[0]
        for prev_text, line, text in zip(texts, lines[1:], texts[1:]):
            if prose or (not C.ends_terminal(prev_text) and C.starts_lowercase(text)):
                runs = C.join_runs(runs, line, vocab)
            else:
                runs = runs + [Run("\n")] + line
        p.runs = runs
    return paras


def _split_lines(runs: list[Run]) -> list[list[Run]]:
    lines: list[list[Run]] = [[]]
    for r in runs:
        if r.is_break:
            lines.append([])
        else:
            lines[-1].append(r)
    return lines


def _continuation_rule(paras: list[Para]):
    """Build should_merge(prev, next).

    Per spine document we detect 'line mode' (a converter's <p> per visual line: most
    paragraphs are long-ish and don't end a sentence) and whether text-indent marks
    paragraph starts. Outside line mode only the strict rule applies: the previous
    paragraph doesn't end a sentence and the next one starts lowercase."""
    modes = {}
    for g in {p.group for p in paras}:
        modes[g] = _doc_mode([p for p in paras if p.group == g])
    no_merge = HEADING_TAGS | {"hr", "pre", "img", "td", "th", "li"}

    def should_merge(prev: Para, nxt: Para) -> bool:
        if prev.source_tag in no_merge or nxt.source_tag in no_merge:
            return False
        if not C.similar_size(prev, nxt) or C.is_bold(prev) != C.is_bold(nxt):
            return False
        ptext, ntext = prev.text, nxt.text
        strict = not C.ends_terminal(ptext) and C.starts_lowercase(ntext)
        line_mode, uses_indent = modes.get(prev.group, (False, False))
        if strict or prev.group != nxt.group or not line_mode or not prev.last_full:
            return strict
        if (prev.align or "left") not in ("left", "justify") or (nxt.align or "left") not in ("left", "justify"):
            return False
        if uses_indent:
            return not nxt.indent
        return not C.ends_terminal(ptext)

    return should_merge


def _doc_mode(paras: list[Para]) -> tuple[bool, bool]:
    """(line_mode, uses_indent) for one spine document; also marks Para.last_full
    (the paragraph is as long as a full visual line, so it may wrap into the next)."""
    body = [p for p in paras if p.is_text and p.source_tag in ("p", "div") and not C.is_bold(p)]
    if len(body) < 8:
        return False, False
    lengths = sorted(len(p.text) for p in body)
    full = lengths[int(0.75 * (len(lengths) - 1))]
    for p in body:  # a single visual line about as long as the typical full line
        p.last_full = 0.75 * full <= len(p.text) <= 1.3 * full
    median = lengths[len(lengths) // 2]
    unfinished = sum(not C.ends_terminal(p.text) for p in body) / len(body)
    indented = sum(p.indent for p in body) / len(body)
    full_share = sum(p.last_full for p in body) / len(body)  # wrapped text: most lines are full
    line_mode = (len(body) >= 40 and unfinished >= 0.35 and full_share >= 0.55
                 and median >= 30 and 45 <= full <= 140)
    return line_mode, 0.05 <= indented <= 0.9


# --------------------------------------------------------------------------- cover


@dataclass
class _Cover:
    path: str | None = None
    dropped_keys: set[str] = field(default_factory=set)  # image blocks that duplicate it


def _extract_cover(book: epub.EpubBook, workdir: str, paras: list[Para], images: _ImageStore) -> _Cover:
    """Save the cover image; drop its duplicate (a cover page) from the first documents."""
    groups = sorted({p.group for p in paras})
    first = [p for p in paras if groups and p.group == groups[0]]
    lone = first[0] if len(first) == 1 and first[0].kind == "image" else None
    declared = _cover_item(book)
    item = declared or (images.item_by_key.get(lone.image) if lone else None)
    if item is None:
        return _Cover()
    ext = posixpath.splitext(item.get_name())[1].lower() or ".jpg"
    path = os.path.abspath(os.path.join(workdir, f"embedded_cover{ext}"))
    with open(path, "wb") as f:
        f.write(item.get_content())
    cover_keys = {k for k, it in images.item_by_key.items() if it.get_name() == item.get_name()}
    dropped = {p.image for p in paras if p.kind == "image" and p.image in cover_keys
               and p.group in groups[:2]}
    if lone and (declared is None or lone.image in cover_keys):
        dropped.add(lone.image)
    return _Cover(path, dropped)


def _cover_item(book: epub.EpubBook):
    for item in book.get_items_of_type(ebooklib.ITEM_COVER):
        return item
    for _, attrs in book.get_metadata("OPF", "cover"):
        item = book.get_item_with_id((attrs or {}).get("content", ""))
        if item is not None and item.get_type() == ebooklib.ITEM_IMAGE:
            return item
    for item in book.get_items_of_type(ebooklib.ITEM_IMAGE):
        stem = posixpath.splitext(posixpath.basename(item.get_name()))[0].lower()
        if stem == "cover" or (item.id or "").lower() in ("cover", "cover-image", "coverimage"):
            return item
    return None


# --------------------------------------------------------------------------- toc


def _map_toc(toc, anchors: dict[str, int]) -> list[TocEntry]:
    entries: list[TocEntry] = []
    by_doc: dict[str, int] = {}
    for key, bid in anchors.items():
        doc = key.split("#", 1)[0]
        by_doc[doc] = min(bid, by_doc.get(doc, bid))
        by_doc.setdefault(posixpath.basename(doc), bid)

    def lookup(href: str) -> int | None:
        href = unquote(href or "")
        doc, _, frag = href.partition("#")
        doc = posixpath.normpath(doc) if doc else doc
        for cand in (f"{doc}#{frag}" if frag else doc, doc, posixpath.basename(doc)):
            if cand in anchors:
                return anchors[cand]
            if cand in by_doc and not frag:
                return by_doc[cand]
        for key, bid in anchors.items():  # nav hrefs relative to another folder
            if frag and key.endswith(f"{posixpath.basename(doc)}#{frag}"):
                return bid
        return by_doc.get(posixpath.basename(doc))

    def walk(nodes, level: int) -> None:
        for node in nodes:
            children = []
            if isinstance(node, tuple):
                node, children = node
            title = C.collapse_ws(C.normalize_text(getattr(node, "title", "") or ""))
            bid = lookup(getattr(node, "href", "") or "")
            if bid is not None and not C.is_junk_toc_title(title):
                entries.append(TocEntry(title=title, block_id=bid, level=level))
            walk(children, level + 1)

    walk(toc or [], 1)
    return entries
