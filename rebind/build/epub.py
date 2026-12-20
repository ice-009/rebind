"""EPUB 3.3 writer (with EPUB 2 NCX fallback). The zip is written by hand for full control."""

from __future__ import annotations

import logging
import os
import re
import tempfile
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone

import lxml.etree as etree

from rebind.models import BookMetadata, BookStructure, BuildOptions, RawBook, Section
from rebind.build.css import stylesheet
from rebind.build.images import prepare_image
from rebind.build.xhtml import (
    RenderContext, attr, body_matter, display_title, esc, page, render_section, slugify,
    toc_text,
)

log = logging.getLogger(__name__)

ZIP_DATE = (1980, 1, 1, 0, 0, 0)
CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

CONTENTS = {"en": "Contents", "fr": "Table des matières", "de": "Inhalt", "es": "Índice",
            "it": "Indice", "pt": "Sumário", "nl": "Inhoud"}
BODY_START = {"prologue", "part", "chapter"}


@dataclass
class _Item:
    id: str
    href: str  # relative to OEBPS/
    media_type: str
    data: bytes
    properties: str = ""


@dataclass
class _NavEntry:
    level: int
    text: str
    href: str  # relative to OEBPS/text/
    kind: str
    children: list["_NavEntry"] = field(default_factory=list)


# --------------------------------------------------------------------------- metadata helpers

_PARTICLES = {"de", "da", "di", "du", "del", "della", "van", "von", "der", "den", "le", "la",
              "ter", "dos", "das", "st.", "bin", "al", "ibn", "mac"}
_SUFFIXES = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "phd", "ph.d.", "md"}


def file_as(name: str) -> str:
    """'Ursula K. Le Guin' -> 'Le Guin, Ursula K.'; 'Gabriel García Márquez' -> 'Márquez, ...'."""
    name = " ".join(name.split())
    if not name or "," in name:
        return name
    words = name.split(" ")
    suffix = ""
    if len(words) > 2 and words[-1].lower().rstrip(",") in _SUFFIXES:
        suffix = ", " + words.pop()
    if len(words) < 2:
        return name
    i = len(words) - 1
    while i > 1 and words[i - 1].lower() in _PARTICLES:
        i -= 1
    return f"{' '.join(words[i:])}, {' '.join(words[:i])}{suffix}"


def normalize_isbn(isbn: str | None) -> str | None:
    if not isbn:
        return None
    s = re.sub(r"[^0-9Xx]", "", isbn).upper()
    if len(s) == 13 and s.isdigit():
        return s
    if len(s) == 10 and s[:9].isdigit():
        return s
    return None


def book_identifier(meta: BookMetadata) -> str:
    isbn = normalize_isbn(meta.isbn)
    if isbn:
        return f"urn:isbn:{isbn}"
    key = "rebind:" + (meta.title or "").strip().casefold() + "|" + "|".join(
        a.strip().casefold() for a in meta.authors)
    return f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, key)}"


def _w3c_date(s: str | None) -> str | None:
    if not s:
        return None
    s = s.strip()
    if re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", s):
        return s
    m = re.search(r"\b(1[5-9]\d\d|20\d\d)\b", s)
    return m.group(1) if m else None


def _lang(s: str | None) -> str:
    s = (s or "en").strip().replace("_", "-")
    return s if re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*", s) else "en"


def _modified(value: datetime | str | None) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        sde = os.environ.get("SOURCE_DATE_EPOCH")
        value = (datetime.fromtimestamp(int(sde), tz=timezone.utc) if sde and sde.isdigit()
                 else datetime.now(timezone.utc))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_index(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:g}"


# --------------------------------------------------------------------------- builder


def build_epub(raw: RawBook, structure: BookStructure, meta: BookMetadata,
               options: BuildOptions | None, out_path: str, *,
               modified: datetime | str | None = None) -> str:
    """Write a clean EPUB 3 file to `out_path` and return its absolute path.

    `modified` fixes dcterms:modified (datetime or 'YYYY-MM-DDTHH:MM:SSZ') for reproducible
    output; otherwise SOURCE_DATE_EPOCH or the current time is used.
    """
    options = options or BuildOptions()
    lang = _lang(meta.language)
    title = (meta.title or "").strip() or "Untitled"
    items: list[_Item] = []
    spine: list[tuple[str, bool]] = []  # (item id, linear)

    def add(item: _Item, in_spine: bool = False, linear: bool = True) -> _Item:
        items.append(item)
        if in_spine:
            spine.append((item.id, linear))
        return item

    # ---- images used by the text
    blocks = {b.id: b for b in raw.blocks}
    image_href: dict[str, str] = {}
    by_source: dict[str, str] = {}
    n_img = 0
    used_keys: list[str] = []
    for b in raw.blocks:
        if b.kind == "image" and b.image and b.image not in used_keys:
            used_keys.append(b.image)
    for key in used_keys:
        src = raw.images.get(key)
        if not src or not os.path.isfile(src):
            log.warning("image %r missing: %s", key, src)
            continue
        real = os.path.realpath(src)
        if real in by_source:
            image_href[key] = by_source[real]
            continue
        try:
            img = prepare_image(src)
        except Exception as e:  # unreadable image: skip it rather than fail the book
            log.warning("cannot read image %s: %s", src, e)
            continue
        n_img += 1
        name = f"images/img-{n_img:03d}.{img.ext}"
        add(_Item(f"img-{n_img:03d}", name, img.media_type, img.data))
        image_href[key] = by_source[real] = "../" + name

    # ---- stylesheet
    add(_Item("css", "css/style.css", "text/css", stylesheet(options).encode()))

    # ---- cover
    cover_src = meta.cover_path or raw.embedded_cover
    cover_page_href = None
    cover_image_id = None
    if cover_src and os.path.isfile(cover_src):
        try:
            cimg = prepare_image(cover_src, max_side=2560)
            if cimg.ext == "svg" or not cimg.width:
                raise ValueError("vector cover not supported")
        except Exception as e:
            log.warning("cannot use cover %s: %s", cover_src, e)
            cimg = None
        if cimg:
            cover_image_id = "cover-image"
            add(_Item(cover_image_id, f"images/cover.{cimg.ext}", cimg.media_type, cimg.data,
                      "cover-image"))
            w, h = cimg.width, cimg.height
            svg = (
                f'<div class="cover">\n<svg xmlns="http://www.w3.org/2000/svg" '
                f'xmlns:xlink="http://www.w3.org/1999/xlink" version="1.1" width="100%" '
                f'height="100%" viewBox="0 0 {w} {h}" preserveAspectRatio="xMidYMid meet">'
                f'<image width="{w}" height="{h}" xlink:href="../images/cover.{cimg.ext}"/>'
                f"<title>{esc(title)}</title></svg>\n</div>"
            )
            style = ("\n<style>@page{margin:0} html,body{margin:0;padding:0;height:100%;"
                     "text-align:center;overflow:hidden} div.cover{height:100%;margin:0;padding:0}"
                     " svg{display:block;margin:0 auto;height:100%;width:100%}</style>")
            cover_page_href = "text/cover.xhtml"
            add(_Item("cover", cover_page_href, "application/xhtml+xml",
                      page("Cover", svg, lang, body_type="cover", css=None,
                           head_extra=style).encode(), "svg"), in_spine=True)

    # ---- title page
    titlepage_href = None
    if options.include_titlepage:
        tp = ['<section epub:type="titlepage" class="titlepage">', f"<h1>{esc(title)}</h1>"]
        if meta.subtitle:
            tp.append(f'<p class="subtitle">{esc(meta.subtitle)}</p>')
        tp.append('<hr class="ornament"/>')
        if meta.authors:
            tp.append(f'<p class="author">{esc(_join_names(meta.authors))}</p>')
        year = (_w3c_date(meta.published_date) or "")[:4]
        imprint = " · ".join(x for x in [(meta.publisher or "").strip(), year] if x)
        if imprint:
            tp.append(f'<p class="imprint">{esc(imprint)}</p>')
        tp.append("</section>")
        titlepage_href = "text/titlepage.xhtml"
        add(_Item("titlepage", titlepage_href, "application/xhtml+xml",
                  page(title, "\n".join(tp), lang, body_type="frontmatter").encode()),
            in_spine=True)

    # ---- sections
    skip_kinds = {"cover", "toc"}
    if options.include_titlepage:
        skip_kinds |= {"titlepage", "halftitle"}
    ctx = RenderContext(blocks=blocks, drop=set(structure.drop_blocks), image_href=image_href,
                        drop_caps=options.drop_caps)
    emitted: list[tuple[Section, _Item]] = []
    toc_slot: int | None = None  # index into `emitted` where the Contents page goes
    for sec in structure.sections:
        if sec.kind == "toc" and toc_slot is None:
            toc_slot = len(emitted)
        if sec.kind in skip_kinds:
            continue
        body = render_section(sec, ctx)
        if (sec.kind not in {"part"} and not (sec.title or sec.label)
                and "<p" not in body and "<figure" not in body):
            continue  # nothing to show
        n = len(emitted) + 1
        slug = slugify(sec.label or sec.title or "") or slugify(sec.kind) or "section"
        href = f"text/s{n:03d}-{slug}.xhtml"
        xhtml = page(display_title(sec), body, lang, body_type=body_matter(sec.kind))
        emitted.append((sec, _Item(f"s{n:03d}", href, "application/xhtml+xml", xhtml.encode())))
    if toc_slot is None:
        toc_slot = 0
        while (toc_slot < len(emitted)
               and emitted[toc_slot][0].kind in {"halftitle", "titlepage", "copyright",
                                                 "dedication", "epigraph"}):
            toc_slot += 1

    # ---- navigation entries
    entries = [_NavEntry(max(1, s.level), toc_text(s), it.href[len("text/"):], s.kind)
               for s, it in emitted]
    tree = _nest(entries)
    contents_title = CONTENTS.get(lang.split("-")[0].lower(), "Contents")

    toc_page_href = None
    toc_item = None
    if options.include_toc_page and entries:
        toc_body = (f'<section epub:type="toc" role="doc-toc" class="contents">\n'
                    f"<header><h1>{esc(contents_title)}</h1></header>\n"
                    f'{_ol(tree, cls="toc")}\n</section>')
        toc_page_href = "text/toc.xhtml"
        toc_item = _Item("toc", toc_page_href, "application/xhtml+xml",
                         page(contents_title, toc_body, lang, body_type="frontmatter").encode())

    for i, (sec, it) in enumerate(emitted):
        if i == toc_slot and toc_item:
            add(toc_item, in_spine=True)
        add(it, in_spine=True)
    if toc_item and toc_slot >= len(emitted):
        add(toc_item, in_spine=True)

    # ---- landmarks
    landmarks: list[tuple[str, str, str]] = []  # (epub:type, href rel to text/, label)
    if cover_page_href:
        landmarks.append(("cover", "cover.xhtml", "Cover"))
    if titlepage_href:
        landmarks.append(("titlepage", "titlepage.xhtml", "Title Page"))
    elif emitted and body_matter(emitted[0][0].kind) == "frontmatter":
        landmarks.append(("frontmatter", emitted[0][1].href[5:], "Front Matter"))
    landmarks.append(("toc", "toc.xhtml" if toc_page_href else "nav.xhtml#toc", contents_title))
    body_start = next((it for s, it in emitted if s.kind in BODY_START), None)
    if body_start is None:
        body_start = next((it for s, it in emitted if body_matter(s.kind) == "bodymatter"), None)
    if body_start is None and emitted:
        body_start = emitted[0][1]
    if body_start:
        landmarks.append(("bodymatter", body_start.href[5:], "Start of Content"))
    back = next((it for s, it in emitted if body_matter(s.kind) == "backmatter"), None)
    if back:
        landmarks.append(("backmatter", back.href[5:], "Back Matter"))

    nav_body = (f'<nav epub:type="toc" id="toc" role="doc-toc">\n<h1>{esc(contents_title)}</h1>\n'
                f"{_ol(tree) if tree else _ol([_NavEntry(1, title, _first_href(items), 'other')])}"
                f"\n</nav>\n"
                '<nav epub:type="landmarks" id="landmarks" hidden="">\n<h2>Landmarks</h2>\n<ol>\n'
                + "\n".join(f'<li><a epub:type="{t}" href="{attr(h)}">{esc(lbl)}</a></li>'
                            for t, h, lbl in landmarks)
                + "\n</ol>\n</nav>")
    # Without an inline Contents page the nav doc is the TOC landmark target, so it must be a
    # (non-linear) spine item.
    add(_Item("nav", "text/nav.xhtml", "application/xhtml+xml",
              page(contents_title, nav_body, lang).encode(), "nav"),
        in_spine=not toc_page_href, linear=False)

    # ---- NCX
    identifier = book_identifier(meta)
    add(_Item("ncx", "toc.ncx", "application/x-dtbncx+xml",
              _ncx(identifier, title, meta.authors, tree, lang, items).encode()))

    # ---- OPF
    guide_map = {"cover": "cover", "titlepage": "title-page", "toc": "toc", "bodymatter": "text"}
    guide_refs = [(guide_map[t], lbl, "text/" + h) for t, h, lbl in landmarks
                  if t in guide_map and "#" not in h]
    opf = _opf(meta, title, lang, identifier, _modified(modified), items, spine, cover_image_id,
               guide_refs)

    files: list[tuple[str, bytes]] = [
        ("META-INF/container.xml", CONTAINER_XML.encode()),
        ("OEBPS/content.opf", opf.encode()),
    ]
    files += [("OEBPS/" + it.href, it.data) for it in sorted(items, key=_file_order)]

    # every XML document must be well-formed before it goes in the zip
    for name, data in files:
        if name.endswith((".xhtml", ".opf", ".ncx", ".xml")):
            try:
                etree.fromstring(data)
            except etree.XMLSyntaxError as e:
                raise ValueError(f"internal error: {name} is not well-formed: {e}") from e

    out_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".rebind-", suffix=".epub", dir=os.path.dirname(out_path))
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp, "w") as zf:
            _write(zf, "mimetype", b"application/epub+zip", zipfile.ZIP_STORED)
            for name, data in files:
                _write(zf, name, data, zipfile.ZIP_DEFLATED)
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return out_path


# --------------------------------------------------------------------------- pieces


def _join_names(names: list[str]) -> str:
    names = [n.strip() for n in names if n.strip()]
    if len(names) <= 2:
        return " and ".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _first_href(items: list[_Item]) -> str:
    for it in items:
        if it.href.startswith("text/") and it.id != "nav":
            return it.href[5:]
    return "nav.xhtml"


def _file_order(it: _Item) -> tuple:
    rank = {"text/cover.xhtml": 0, "text/titlepage.xhtml": 1, "text/toc.xhtml": 2,
            "text/nav.xhtml": 3, "toc.ncx": 4, "css/style.css": 5}
    return (0 if it.href.startswith("text/") or it.href in rank else 1,
            rank.get(it.href, 10), it.href)


def _write(zf: zipfile.ZipFile, name: str, data: bytes, compress: int) -> None:
    zi = zipfile.ZipInfo(name, date_time=ZIP_DATE)
    zi.compress_type = compress
    zi.external_attr = 0o644 << 16
    zi.create_system = 3
    zf.writestr(zi, data)


def _nest(entries: list[_NavEntry]) -> list[_NavEntry]:
    root: list[_NavEntry] = []
    stack: list[tuple[int, list[_NavEntry]]] = [(0, root)]
    for e in entries:
        while len(stack) > 1 and stack[-1][0] >= e.level:
            stack.pop()
        e.children = []
        stack[-1][1].append(e)
        stack.append((e.level, e.children))
    return root


def _ol(nodes: list[_NavEntry], cls: str = "") -> str:
    c = f' class="{cls}"' if cls else ""
    out = [f"<ol{c}>"]
    for n in nodes:
        li = ' class="part"' if n.kind == "part" else ""
        out.append(f'<li{li}><a href="{attr(n.href)}">{esc(n.text)}</a>')
        if n.children:
            out.append(_ol(n.children))
        out.append("</li>")
    out.append("</ol>")
    return "".join(out)


def _ncx(uid: str, title: str, authors: list[str], tree: list[_NavEntry], lang: str,
         items: list[_Item]) -> str:
    counter = [0]

    def depth(nodes, d=1):
        return max([d] + [depth(n.children, d + 1) for n in nodes if n.children])

    def points(nodes, indent="    "):
        out = []
        for n in nodes:
            counter[0] += 1
            k = counter[0]
            out.append(f'{indent}<navPoint id="np-{k}" playOrder="{k}">\n'
                       f"{indent}  <navLabel><text>{esc(n.text)}</text></navLabel>\n"
                       f'{indent}  <content src="text/{attr(n.href)}"/>')
            if n.children:
                out.append(points(n.children, indent + "  "))
            out.append(f"{indent}</navPoint>")
        return "\n".join(out)

    if not tree:
        tree = [_NavEntry(1, title, _first_href(items), "other")]
    nav_points = points(tree)
    author = f"\n  <docAuthor><text>{esc(_join_names(authors))}</text></docAuthor>" if authors else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="{attr(lang)}">\n'
        "  <head>\n"
        f'    <meta name="dtb:uid" content="{attr(uid)}"/>\n'
        f'    <meta name="dtb:depth" content="{depth(tree)}"/>\n'
        '    <meta name="dtb:totalPageCount" content="0"/>\n'
        '    <meta name="dtb:maxPageNumber" content="0"/>\n'
        "  </head>\n"
        f"  <docTitle><text>{esc(title)}</text></docTitle>{author}\n"
        f"  <navMap>\n{nav_points}\n  </navMap>\n</ncx>\n"
    )


def _opf(meta: BookMetadata, title: str, lang: str, identifier: str, modified: str,
         items: list[_Item], spine: list[tuple[str, bool]], cover_image_id: str | None,
         guide_refs: list[tuple[str, str, str]]) -> str:
    m: list[str] = [f'<dc:identifier id="bookid">{esc(identifier)}</dc:identifier>']
    if identifier.startswith("urn:isbn:"):
        code = "15" if len(identifier) == len("urn:isbn:") + 13 else "02"
        m.append(f'<meta refines="#bookid" property="identifier-type" '
                 f'scheme="onix:codelist5">{code}</meta>')
    m.append(f'<dc:title id="title">{esc(title)}</dc:title>')
    m.append('<meta refines="#title" property="title-type">main</meta>')
    m.append('<meta refines="#title" property="display-seq">1</meta>')
    if meta.subtitle and meta.subtitle.strip():
        m.append(f'<dc:title id="subtitle">{esc(meta.subtitle.strip())}</dc:title>')
        m.append('<meta refines="#subtitle" property="title-type">subtitle</meta>')
        m.append('<meta refines="#subtitle" property="display-seq">2</meta>')
    for i, a in enumerate([a for a in meta.authors if a.strip()], 1):
        cid = f"creator{i:02d}"
        m.append(f'<dc:creator id="{cid}">{esc(a.strip())}</dc:creator>')
        m.append(f'<meta refines="#{cid}" property="role" scheme="marc:relators">aut</meta>')
        m.append(f'<meta refines="#{cid}" property="file-as">{esc(file_as(a))}</meta>')
        m.append(f'<meta refines="#{cid}" property="display-seq">{i}</meta>')
    m.append(f"<dc:language>{esc(lang)}</dc:language>")
    if meta.publisher and meta.publisher.strip():
        m.append(f"<dc:publisher>{esc(meta.publisher.strip())}</dc:publisher>")
    date = _w3c_date(meta.published_date)
    if date:
        m.append(f"<dc:date>{esc(date)}</dc:date>")
    if meta.description and meta.description.strip():
        m.append(f"<dc:description>{esc(meta.description.strip())}</dc:description>")
    for s in meta.subjects:
        if s.strip():
            m.append(f"<dc:subject>{esc(s.strip())}</dc:subject>")
    m.append(f'<meta property="dcterms:modified">{esc(modified)}</meta>')
    if meta.series and meta.series.strip():
        m.append(f'<meta property="belongs-to-collection" id="series">{esc(meta.series.strip())}</meta>')
        m.append('<meta refines="#series" property="collection-type">series</meta>')
        if meta.series_index is not None:
            m.append(f'<meta refines="#series" property="group-position">'
                     f"{_fmt_index(meta.series_index)}</meta>")
        m.append(f'<meta name="calibre:series" content="{attr(meta.series.strip())}"/>')
        if meta.series_index is not None:
            m.append(f'<meta name="calibre:series_index" content="{_fmt_index(meta.series_index)}"/>')
    if cover_image_id:
        m.append(f'<meta name="cover" content="{cover_image_id}"/>')
    m.append('<meta property="rendition:layout">reflowable</meta>')
    m.append('<meta property="rendition:orientation">auto</meta>')
    m.append('<meta property="rendition:spread">auto</meta>')

    manifest = []
    for it in sorted(items, key=_file_order):
        props = f' properties="{it.properties}"' if it.properties else ""
        manifest.append(f'<item id="{it.id}" href="{attr(it.href)}" media-type="{it.media_type}"{props}/>')
    spine_xml = [f'<itemref idref="{i}"' + ("" if lin else ' linear="no"') + "/>"
                 for i, lin in spine]
    # EPUB 2 guide: Kindle still uses type="text" as its "start reading" location.
    guide = [f'<reference type="{t}" title="{attr(lbl)}" href="{attr(h)}"/>' for t, lbl, h in guide_refs]

    ind = "\n    "
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" '
        f'xml:lang="{attr(lang)}">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n    '
        + ind.join(m) + "\n  </metadata>\n"
        "  <manifest>\n    " + ind.join(manifest) + "\n  </manifest>\n"
        '  <spine toc="ncx">\n    ' + ind.join(spine_xml) + "\n  </spine>\n"
        + ("  <guide>\n    " + ind.join(guide) + "\n  </guide>\n" if guide else "")
        + "</package>\n"
    )
