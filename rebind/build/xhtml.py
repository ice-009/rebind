"""XHTML generation: inline-HTML sanitising, escaping and per-section rendering."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from html import escape as _html_escape

import lxml.etree as etree
import lxml.html

from rebind.models import Block, Section

XHTML_NS = "http://www.w3.org/1999/xhtml"
EPUB_NS = "http://www.idpf.org/2007/ops"

# Characters that are illegal in XML 1.0 (C0 controls except tab/newline/CR, plus noncharacters).
_BAD_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f￾￿\ud800-\udfff]")


def clean_text(s: str) -> str:
    return _BAD_XML.sub("", s or "")


def esc(s: str) -> str:
    """Escape for XML text nodes."""
    return _html_escape(clean_text(s), quote=False).replace("\xa0", "&#160;")


def attr(s: str) -> str:
    """Escape for double-quoted XML attribute values."""
    return _html_escape(clean_text(s), quote=True).replace("&#x27;", "'")


# --------------------------------------------------------------------------- inline sanitiser

_ALLOWED = {"em", "strong", "i", "b", "sup", "sub", "br", "a"}
_RENAME = {"cite": "em", "dfn": "em", "var": "em"}
_DROP_WITH_CONTENT = {"script", "style", "head", "title", "noscript", "template", "object",
                      "iframe", "svg", "math", "img", "video", "audio", "canvas"}
# Real HTML element names. Anything else that looks like a tag ("<grin>") is literal text.
_KNOWN_HTML = _ALLOWED | set(_RENAME) | _DROP_WITH_CONTENT | {
    "html", "body", "span", "div", "p", "font", "u", "s", "strike", "del", "ins", "small", "big",
    "code", "tt", "kbd", "samp", "q", "abbr", "acronym", "mark", "blockquote", "center", "h1",
    "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "dl", "dt", "dd", "table", "thead", "tbody",
    "tr", "td", "th", "section", "article", "aside", "header", "footer", "nav", "figure",
    "figcaption", "pre", "hr", "wbr", "label", "bdi", "bdo", "ruby", "rt", "rp", "time", "nobr",
    "meta", "link", "link", "main", "address", "caption", "col", "colgroup", "picture", "source",
}
_TAG_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9:_-]*)([^<>]*)>")
_LT_RE = re.compile(r"<(?![A-Za-z/!?])")
_SAFE_HREF = re.compile(r"^(https?://|mailto:)", re.I)


def _escape_unknown_tags(s: str) -> str:
    s = _LT_RE.sub("&lt;", s)

    def repl(m: re.Match) -> str:
        if m.group(2).lower() in _KNOWN_HTML:
            return m.group(0)
        return "&lt;" + m.group(0)[1:-1] + "&gt;"

    return _TAG_RE.sub(repl, s)


def _serialize(el, out: list[str]) -> None:
    if el.text:
        out.append(esc(el.text))
    for child in el:
        tag = child.tag if isinstance(child.tag, str) else None
        if tag is not None:
            tag = tag.lower().split("}")[-1]
            if tag in _DROP_WITH_CONTENT:
                pass
            else:
                tag = _RENAME.get(tag, tag)
                if tag == "br":
                    out.append("<br/>")
                elif tag == "a":
                    href = (child.get("href") or "").strip()
                    if _SAFE_HREF.match(href):
                        out.append(f'<a href="{attr(href)}">')
                        _serialize(child, out)
                        out.append("</a>")
                    else:
                        _serialize(child, out)
                elif tag in _ALLOWED:
                    inner: list[str] = []
                    _serialize(child, inner)
                    if "".join(inner).strip():
                        out.append(f"<{tag}>{''.join(inner)}</{tag}>")
                    else:
                        out.append("".join(inner))
                else:  # known but disallowed element: keep its text, drop the tag
                    _serialize(child, out)
        if child.tail:
            out.append(esc(child.tail))


def sanitize_inline(html: str) -> str:
    """Turn an untrusted inline-HTML fragment into safe, well-formed XHTML.

    Keeps em/strong/i/b/sup/sub/br/a[href http(s)/mailto]; unwraps other real HTML tags
    (keeping their text); drops script/style & co; escapes anything that only looks like a tag;
    resolves HTML entities (&nbsp; -> &#160;).
    """
    html = clean_text(html).strip()
    if not html:
        return ""
    prepared = _escape_unknown_tags(html)
    try:
        root = lxml.html.fragment_fromstring(prepared, create_parent="div")
    except Exception:  # pragma: no cover - lxml is very lenient; last-resort fallback
        return esc(re.sub(r"<[^>]*>", "", html))
    out: list[str] = []
    _serialize(root, out)
    result = re.sub(r"\s+", " ", "".join(out)).strip()
    result = re.sub(r"(<br/>\s*)+$", "", result)
    # Final guard: must parse as XML.
    try:
        etree.fromstring(f"<p>{result}</p>".encode())
    except etree.XMLSyntaxError:  # pragma: no cover
        return esc(root.text_content())
    return result


def block_html(b: Block) -> str:
    if b.html and b.html.strip():
        return sanitize_inline(b.html)
    text = esc(re.sub(r"\s+", " ", b.text).strip())
    return text


def plain(b: Block) -> str:
    return re.sub(r"\s+", " ", b.text or "").strip()


# --------------------------------------------------------------------------- helpers

def slugify(s: str, maxlen: int = 40) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = re.sub(r"[^A-Za-z0-9]+", "-", s.lower()).strip("-")
    if len(s) > maxlen:
        s = s[:maxlen].rsplit("-", 1)[0] or s[:maxlen]
    return s.strip("-")


_SCENE_BREAK = re.compile(r"^[\s*#~•·∙◆◇◊❧❦⁂✻✱✦✧○◦●=_\-–—]+$")


def is_scene_break(text: str) -> bool:
    t = (text or "").strip()
    if not t or len(t) > 20:
        return False
    if not _SCENE_BREAK.match(t):
        return False
    # A lone hyphen/dash is a scene break only if spaced or repeated ("- - -", "———").
    if re.fullmatch(r"[\-–—_=]", t):
        return False
    return True


def _norm(s: str) -> str:
    return re.sub(r"[^\w]+", " ", unicodedata.normalize("NFKC", s or "").casefold()).strip()


# --------------------------------------------------------------------------- semantics

EPUB_TYPE = {
    "halftitle": "halftitlepage", "titlepage": "titlepage", "copyright": "copyright-page",
    "dedication": "dedication", "epigraph": "epigraph", "foreword": "foreword",
    "preface": "preface", "introduction": "introduction", "prologue": "prologue",
    "part": "part", "chapter": "chapter", "epilogue": "epilogue", "afterword": "afterword",
    "acknowledgments": "acknowledgments", "appendix": "appendix", "notes": "endnotes",
    "glossary": "glossary", "bibliography": "bibliography", "index": "index",
}
ROLE = {
    "dedication": "doc-dedication", "epigraph": "doc-epigraph", "foreword": "doc-foreword",
    "preface": "doc-preface", "introduction": "doc-introduction", "prologue": "doc-prologue",
    "part": "doc-part", "chapter": "doc-chapter", "epilogue": "doc-epilogue",
    "afterword": "doc-afterword", "acknowledgments": "doc-acknowledgments",
    "appendix": "doc-appendix", "notes": "doc-endnotes", "glossary": "doc-glossary",
    "bibliography": "doc-bibliography", "index": "doc-index",
}
# Sections whose printed books carry no visible heading.
HEADLESS = {"dedication", "epigraph", "copyright", "halftitle", "titlepage"}
# Prose sections that open with a drop cap / small-caps lead-in.
PROSE = {"chapter", "prologue", "epilogue", "introduction", "preface", "foreword", "afterword",
         "other"}


def body_matter(kind: str) -> str:
    if kind in {"halftitle", "titlepage", "copyright", "dedication", "epigraph", "toc",
                "foreword", "preface", "introduction"}:
        return "frontmatter"
    if kind in {"afterword", "acknowledgments", "appendix", "notes", "glossary",
                "bibliography", "index", "about-author"}:
        return "backmatter"
    return "bodymatter"


def display_title(sec: Section) -> str:
    title = (sec.title or "").strip()
    label = (sec.label or "").strip()
    if not title and not label:
        return sec.kind.replace("-", " ").title()
    return title or label


def toc_text(sec: Section) -> str:
    title = (sec.title or "").strip()
    label = (sec.label or "").strip()
    if not title or re.fullmatch(r"[\dIVXLCDMivxlcdm.\s]+", title):
        return label or title or display_title(sec)
    if sec.kind == "part" and label and _norm(label) != _norm(title):
        return f"{label}: {title}"
    return title


# --------------------------------------------------------------------------- page shell

def page(title: str, body: str, lang: str, *, body_type: str | None = None,
         css: str | None = "../css/style.css", head_extra: str = "", body_class: str = "") -> str:
    battrs = ""
    if body_type:
        battrs += f' epub:type="{body_type}"'
    if body_class:
        battrs += f' class="{body_class}"'
    link = f'\n<link rel="stylesheet" type="text/css" href="{css}"/>' if css else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!DOCTYPE html>\n"
        f'<html xmlns="{XHTML_NS}" xmlns:epub="{EPUB_NS}" xml:lang="{attr(lang)}" lang="{attr(lang)}">\n'
        f"<head>\n<title>{esc(title)}</title>{link}{head_extra}\n</head>\n"
        f"<body{battrs}>\n{body}\n</body>\n</html>\n"
    )


# --------------------------------------------------------------------------- section rendering

_OPEN_QUOTES = "\"'“‘«‹„‚"


def _lead_in(html: str, dropcap: bool) -> str:
    """Wrap the first letter in span.dropcap and the first few words in span.lead."""
    m = re.match(r"[^<&]+", html)
    if not m:
        return html
    head, rest = m.group(0), html[m.end():]
    if dropcap:
        dm = re.match(rf"([{_OPEN_QUOTES}]?)(\w)", head)
        if not dm or not dm.group(2).isalpha():
            dropcap = False
    words = head.split(" ")
    n = 0
    for i, w in enumerate(words):
        n = i + 1
        if n >= 4 or re.search(r"[.,;:!?—–)]$", w):
            break
    lead_words, tail_words = words[:n], words[n:]
    lead = " ".join(lead_words)
    tail = (" " + " ".join(tail_words)) if tail_words else ""
    letters = re.sub(r"[^A-Za-z]", "", lead)
    if len(letters) > 2 and letters.isupper():
        lead = lead[:1] + lead[1:].lower()  # all-caps source -> true small caps
    out = ""
    if dropcap:
        k = dm.end()
        cap, lead = lead[:k], lead[k:]
        out += f'<span class="dropcap">{cap}</span>'
    if lead.strip():
        out += f'<span class="lead">{lead}</span>'
    elif lead:
        out += lead
    return out + tail + rest


_ATTRIBUTION = re.compile(r"^\s*(—|–|-{1,2}|~)\s*\S")


@dataclass
class RenderContext:
    blocks: dict[int, Block]
    drop: set[int]
    image_href: dict[str, str]  # RawBook.images key -> href relative to text/ dir
    drop_caps: bool = True
    warnings: list[str] = field(default_factory=list)


def render_section(sec: Section, ctx: RenderContext) -> str:
    """Return the <section> element markup for one Section."""
    kind = sec.kind
    etype = EPUB_TYPE.get(kind)
    role = ROLE.get(kind)
    title = (sec.title or "").strip()
    label = (sec.label or "").strip()
    attrs = []
    if etype:
        attrs.append(f'epub:type="{etype}"')
    if role:
        attrs.append(f'role="{role}"')
    attrs.append(f'class="{kind}"')
    parts: list[str] = []

    if kind in HEADLESS:
        attrs.append(f'aria-label="{attr(display_title(sec))}"')
    else:
        h = ['<header>']
        if label and title and _norm(label) != _norm(title):
            h.append(f'<p class="label">{esc(label)}</p>')
            h.append(f"<h1>{esc(title)}</h1>")
        else:
            h.append(f"<h1>{esc(title or label or display_title(sec))}</h1>")
        h.append("</header>")
        parts.append("".join(h))

    sub_levels = {s.block_id: max(2, min(4, s.level)) for s in sec.subheadings}
    skip = ctx.drop | set(sec.heading_blocks)
    heading_norms = {_norm(title), _norm(label), _norm(f"{label} {title}"), _norm(f"{label}: {title}")}
    heading_norms.discard("")

    need_first = True
    opening = True  # first paragraph of the section (drop cap candidate)
    seen_content = False
    in_quote: list[str] = []  # buffered epigraph paragraphs

    def flush_quote():
        if in_quote:
            parts.append("<blockquote>" + "".join(in_quote) + "</blockquote>")
            in_quote.clear()

    for bid in range(sec.start_block, sec.end_block + 1):
        if bid in skip:
            continue
        b = ctx.blocks.get(bid)
        if b is None:
            continue
        if b.kind == "image":
            href = ctx.image_href.get(b.image or "")
            if not href:
                continue
            flush_quote()
            alt = attr(b.alt or "")
            parts.append(f'<figure class="image"><img src="{href}" alt="{alt}"/></figure>')
            seen_content = True
            continue
        text = plain(b)
        if not text:
            continue
        if not seen_content and kind not in HEADLESS and _norm(text) in heading_norms:
            continue  # duplicate of the heading the structure stage didn't flag
        if bid in sub_levels:
            flush_quote()
            lvl = sub_levels[bid]
            parts.append(f"<h{lvl}>{block_html(b)}</h{lvl}>")
            need_first, opening, seen_content = True, False, True
            continue
        if is_scene_break(text):
            flush_quote()
            if seen_content:
                parts.append('<hr class="scene-break"/>')
                need_first, opening = True, False
            continue
        html = block_html(b)
        if not html:
            continue
        if b.italic and not b.html and kind not in {"dedication", "epigraph"}:
            html = f"<em>{html}</em>"
        classes: list[str] = []
        seen_content = True

        if kind == "dedication":
            parts.append(f'<p class="dedication">{html}</p>')
            continue
        if kind == "epigraph":
            cls = "attribution" if _ATTRIBUTION.match(text) else ("quote" if len(text) > 80 else "")
            in_quote.append(f'<p class="{cls}">{html}</p>' if cls else f"<p>{html}</p>")
            continue
        if kind == "copyright":
            parts.append(f"<p>{html}</p>")
            continue

        if b.align == "center" and len(text) <= 120:
            classes.append("centered")
        elif b.align == "right" and len(text) <= 120:
            classes.append("right")
        elif need_first:
            classes.append("first")
            if opening and ctx.drop_caps and kind in PROSE:
                html = _lead_in(html, dropcap=len(text) >= 150)
            need_first = False
            opening = False
        cls = f' class="{" ".join(classes)}"' if classes else ""
        parts.append(f"<p{cls}>{html}</p>")
    flush_quote()
    return f"<section {' '.join(attrs)}>\n" + "\n".join(parts) + "\n</section>"
