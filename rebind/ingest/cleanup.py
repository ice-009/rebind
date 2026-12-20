"""Format-independent helpers shared by the PDF and EPUB readers.

Both readers first build a list of `Para` objects (runs of styled text plus layout hints),
then run the same clean-up passes over it and finally turn it into `Block`s with
`finalize`. Keeping the intermediate form mutable and run-based means joining two
paragraphs, or a hyphenated line break, never has to splice HTML strings.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Callable, Iterable

from rebind.models import Block

# --------------------------------------------------------------------------- data


@dataclass
class Run:
    """A piece of inline text sharing one style. text == "\\n" is a hard line break."""

    text: str
    bold: bool = False
    italic: bool = False
    sup: bool = False
    sub: bool = False
    href: str | None = None
    size: float | None = None  # font size in the source unit (pt for PDF, px for EPUB)

    @property
    def is_break(self) -> bool:
        return self.text == "\n"

    def same_style(self, other: "Run") -> bool:
        return (self.bold, self.italic, self.sup, self.sub, self.href) == (
            other.bold, other.italic, other.sup, other.sub, other.href)


@dataclass
class Para:
    """A paragraph (or image) under construction."""

    runs: list[Run] = field(default_factory=list)
    kind: str = "text"
    page: int | None = None
    source_tag: str | None = None
    align: str | None = None
    image: str | None = None
    alt: str = ""
    anchors: list[str] = field(default_factory=list)  # EPUB "file#frag" targets landing here
    indent: bool = False  # first line indented (PDF geometry / EPUB text-indent)
    last_full: bool = False  # last visual line is full width (text may run on)
    last_free: float | None = None  # PDF: empty space after the last line (pt)
    first_word_w: float | None = None  # PDF: width of the first word (pt)
    bbox: tuple[float, float, float, float] | None = None
    group: int = 0  # EPUB spine document index (merges across groups are stricter)

    @property
    def text(self) -> str:
        return runs_to_text(self.runs)

    @property
    def size(self) -> float | None:
        return dominant_size(self.runs)

    @property
    def is_text(self) -> bool:
        return self.kind == "text"


# --------------------------------------------------------------------------- characters

_LIGATURES = {
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl",
    "ﬅ": "st", "ﬆ": "st", "Ĳ": "IJ", "ĳ": "ij",
}
_SPACES = dict.fromkeys(map(ord, "         "
                                 "     　\t\r\n\f\v"), " ")
_DELETE = dict.fromkeys(map(ord, "​‌‍⁠﻿�"), None)
SOFT_HYPHEN = "­"
HYPHENS = "-‐‑" + SOFT_HYPHEN


def normalize_text(s: str) -> str:
    """Expand ligatures, unify odd spaces, drop invisible chars and inner soft hyphens.

    A soft hyphen at the very end is kept: it marks a line-break hyphenation that
    `join_runs` must undo. Smart quotes are left alone.
    """
    if not s:
        return s
    for lig, rep in _LIGATURES.items():
        if lig in s:
            s = s.replace(lig, rep)
    s = s.translate(_SPACES).translate(_DELETE)
    s = "".join(c for c in s if c == " " or unicodedata.category(c)[0] != "C" or c == SOFT_HYPHEN)
    tail_soft = s.endswith(SOFT_HYPHEN)
    s = s.replace(SOFT_HYPHEN, "")
    return s + SOFT_HYPHEN if tail_soft else s


def collapse_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


# --------------------------------------------------------------------------- line classifiers

_ROMAN = re.compile(r"^(?=[ivxlc]+$)c{0,3}(xc|xl|l?x{0,3})(ix|iv|v?i{0,3})$", re.I)  # up to 399
_PAGE_NUM = re.compile(r"^[\[\(\-–—|\s]*(?:page|pg\.?|p\.)?\s*(\d{1,4})(?:\s*(?:of|/)\s*\d{1,4})?[\]\)\-–—|\s]*$", re.I)
HEADING_WORDS = re.compile(
    r"^\s*(chapter|part|book|section|volume|act|scene|prologue|epilogue|appendix|"
    r"interlude|canto|letter|lesson|unit)\b", re.I)
_URL = re.compile(r"^(?:https?://)?(?:www\.)?[\w-]+(?:\.[\w-]+)*\.(?:com|net|org|info|io|co|in|me|ru|to|pub|site|xyz|uk)(?:/\S*)?$", re.I)
WATERMARKS = re.compile(r"oceanofpdf|pdfdrive|z-?lib(?:rary)?\.|libgen|dokumen\.pub|epubpub|"
                        r"freebookspot|ebook3000|vk\.com/|t\.me/", re.I)


def is_page_number(text: str) -> bool:
    t = text.strip()
    if not t or len(t) > 16:
        return False
    if _PAGE_NUM.match(t):
        return True
    core = t.strip("[]()-–—| ")
    return bool(core) and len(core) <= 7 and bool(_ROMAN.match(core))


def is_url_line(text: str) -> bool:
    t = text.strip().rstrip("/")
    return bool(t) and " " not in t and bool(_URL.match(t))


def is_watermark(text: str) -> bool:
    t = text.strip()
    return len(t) <= 80 and bool(WATERMARKS.search(t))


def junk_key(text: str) -> str:
    """Key for spotting repeated lines: case-folded, digits/roman page numbers normalised."""
    t = collapse_ws(text).lower()
    t = re.sub(r"\d+", "#", t)
    t = re.sub(r"[^\w#]+", " ", t).strip()
    if " " in t:  # roman page number glued to a running header: "xii the title"
        t = re.sub(r"^[ivxlc]{1,6} |(?<= )[ivxlc]{1,6}$", "# ", t)
    return collapse_ws(t)


def looks_like_heading_label(text: str) -> bool:
    return bool(HEADING_WORDS.match(text))


# --------------------------------------------------------------------------- sentence shape

_CLOSERS = "\"'”’»)]}*_ "
_ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "st", "mt", "jr", "sr", "prof", "rev", "gen", "col",
                  "capt", "lt", "sgt", "no", "vs", "etc", "e.g", "i.e", "fig", "vol", "ch"}


def ends_terminal(text: str) -> bool:
    """True if the text ends like a finished sentence/paragraph."""
    t = text.rstrip(_CLOSERS)
    if not t:
        return True
    last = t[-1]
    if last in ".!?…:;":
        if last == ".":
            word = re.findall(r"([\w.]+)\.$", t)
            if word and word[0].lower() in _ABBREVIATIONS:
                return False
        return True
    return False


def starts_lowercase(text: str) -> bool:
    t = text.lstrip(" \"'“‘(«[")
    if re.match(r"(www\.|https?:)", t):
        return False
    return bool(t) and t[0].islower()


def ends_with_hyphen_break(text: str) -> bool:
    return len(text) >= 2 and text[-1] in HYPHENS and text[-2].isalpha()


# --------------------------------------------------------------------------- hyphenation


class Vocab:
    """Word list built from the book itself, used to decide whether "exam-|ple" was a
    typesetter's hyphenation (-> "example") or a real compound (-> "well-known")."""

    def __init__(self, texts: Iterable[str] = ()):
        self.words: Counter[str] = Counter()
        for t in texts:
            self.add(t)

    def add(self, text: str) -> None:
        for token in re.findall(r"[^\W\d_]+(?:-[^\W\d_]+)*", text.lower()):
            self.words[token] += 1
            parts = token.split("-")
            for a, b in zip(parts, parts[1:]):  # "twenty-year-old" also vouches for "twenty-year"
                self.words[f"{a}-{b}"] += 1

    def keep_hyphen(self, left: str, right: str) -> bool:
        if not right or not right[0].isalpha():
            return True
        if right[0].isupper():
            return True  # "Anglo-|Saxon"
        lw, rw = left.lower(), right.lower()
        joined, hyph = self.words[lw + rw], self.words[f"{lw}-{rw}"]
        if joined or hyph:
            return hyph > joined
        # Unknown either way: a split of two real words is a compound ("twenty-|year"),
        # anything else a typesetter's break ("exam-|ple").
        return self.words[lw] >= 2 and self.words[rw] >= 2 and len(lw) > 2 and len(rw) > 2


_TRAIL_WORD = re.compile(r"([^\W\d_]+)[" + re.escape(HYPHENS) + r"]$")
_LEAD_WORD = re.compile(r"^([^\W_]+)")


def join_runs(left: list[Run], right: list[Run], vocab: Vocab | None) -> list[Run]:
    """Concatenate two run lists that were separated by a line/page/paragraph break,
    undoing end-of-line hyphenation and inserting a space where needed."""
    left = [r for r in left if r.text]
    right = [r for r in right if r.text]
    if not left:
        return right
    if not right:
        return left
    last = left[-1]
    first = right[0]
    ltext = last.text.rstrip()
    rtext = first.text.lstrip()
    sep = " "
    if ltext.endswith(SOFT_HYPHEN):
        last = _replace(last, ltext[:-1])
        sep = ""
    elif ends_with_hyphen_break(ltext) and rtext[:1].isalnum():
        m, n = _TRAIL_WORD.search(ltext), _LEAD_WORD.match(rtext)
        keep = vocab.keep_hyphen(m.group(1), n.group(1)) if (vocab and m and n) else (
            not rtext[:1].islower())
        last = _replace(last, ltext if keep else ltext[:-1])
        sep = ""
    elif ltext.endswith(("—", "/")) and rtext[:1].isalnum():
        last, sep = _replace(last, ltext), ""
    elif last.is_break or first.is_break:
        sep = ""
    else:
        last = _replace(last, ltext)
    first = _replace(first, rtext) if not first.is_break else first
    joined = left[:-1] + [last]
    if sep:
        joined.append(Run(sep, last.bold and first.bold, last.italic and first.italic,
                          size=last.size))
    return joined + [first] + right[1:]


def _replace(run: Run, text: str) -> Run:
    return Run(text, run.bold, run.italic, run.sup, run.sub, run.href, run.size)


# --------------------------------------------------------------------------- run statistics


def dominant_size(runs: Iterable[Run]) -> float | None:
    sizes: Counter[float] = Counter()
    for r in runs:
        if r.size and not r.is_break and not r.sup and not r.sub:
            n = len(r.text.strip())
            if n:
                sizes[round(r.size * 2) / 2] += n
    return sizes.most_common(1)[0][0] if sizes else None


def body_size(paras: Iterable[Para]) -> float | None:
    """Most common font size across the book, weighted by characters."""
    sizes: Counter[float] = Counter()
    for p in paras:
        for r in p.runs:
            if r.size and not r.is_break:
                sizes[round(r.size * 2) / 2] += len(r.text.strip())
    return sizes.most_common(1)[0][0] if sizes else None


def styled_fraction(runs: Iterable[Run], attr: str) -> float:
    total = styled = 0
    for r in runs:
        n = sum(1 for c in r.text if c.isalnum())
        total += n
        if getattr(r, attr):
            styled += n
    return styled / total if total else 0.0


def is_bold(p: Para) -> bool:
    return styled_fraction(p.runs, "bold") >= 0.9


def is_italic(p: Para) -> bool:
    return styled_fraction(p.runs, "italic") >= 0.9


# --------------------------------------------------------------------------- text / html output


def _normalised_runs(runs: list[Run]) -> list[Run]:
    """Collapse whitespace across run boundaries and trim the ends."""
    out: list[Run] = []
    prev_space = True  # trims leading space
    for r in runs:
        if r.is_break:
            if out and out[-1].text.endswith(" "):
                out[-1] = _replace(out[-1], out[-1].text.rstrip())
            out.append(r)
            prev_space = True
            continue
        t = re.sub(r"\s+", " ", r.text.replace(SOFT_HYPHEN, ""))
        if prev_space:
            t = t.lstrip(" ")
        if not t:
            continue
        out.append(_replace(r, t))
        prev_space = t.endswith(" ")
    while out and (out[-1].is_break or not out[-1].text.strip()):
        out.pop()
    if out:
        out[-1] = _replace(out[-1], out[-1].text.rstrip())
    while out and out[0].is_break:
        out.pop(0)
    return out


def runs_to_text(runs: list[Run]) -> str:
    return collapse_ws("".join(" " if r.is_break else r.text for r in _normalised_runs(runs)))


def runs_to_html(runs: list[Run]) -> str:
    """Safe XHTML fragment: only em/strong/sup/sub/br/a survive; everything is escaped."""
    parts: list[str] = []
    groups: list[Run] = []
    for r in _normalised_runs(runs):
        if groups and not r.is_break and not groups[-1].is_break and groups[-1].same_style(r):
            groups[-1] = _replace(groups[-1], groups[-1].text + r.text)
        else:
            groups.append(r)
    for g in groups:
        if g.is_break:
            parts.append("<br/>")
            continue
        core = g.text.strip(" ")
        lead = " " if g.text.startswith(" ") else ""
        trail = " " if g.text.endswith(" ") and core else ""
        s = html.escape(core, quote=False)
        if core:
            if g.sup:
                s = f"<sup>{s}</sup>"
            elif g.sub:
                s = f"<sub>{s}</sub>"
            if g.italic:
                s = f"<em>{s}</em>"
            if g.bold:
                s = f"<strong>{s}</strong>"
            if g.href:
                s = f'<a href="{html.escape(g.href, quote=True)}">{s}</a>'
        parts.append(lead + s + trail)
    return "".join(parts)


def safe_href(href: str | None) -> str | None:
    if href and re.match(r"^(https?://|mailto:)", href.strip(), re.I):
        return href.strip()
    return None


# --------------------------------------------------------------------------- passes


def merge_paragraphs(paras: list[Para], should_merge: Callable[[Para, Para], bool],
                     vocab: Vocab | None) -> list[Para]:
    """Glue each paragraph onto the previous one when `should_merge(prev, next)` says it
    is a continuation (split by a page break, a converter's <p> per line, ...)."""
    out: list[Para] = []
    for p in paras:
        if out and out[-1].is_text and p.is_text and should_merge(out[-1], p):
            prev = out[-1]
            prev.runs = join_runs(prev.runs, p.runs, vocab)
            prev.anchors.extend(p.anchors)
            prev.last_full, prev.last_free = p.last_full, p.last_free
        else:
            out.append(p)
    return out


def drop_paragraphs(paras: list[Para], drop: Callable[[Para], bool]) -> list[Para]:
    """Remove paragraphs, handing their anchors to the next survivor."""
    out: list[Para] = []
    pending: list[str] = []
    for p in paras:
        if drop(p):
            pending.extend(p.anchors)
            continue
        if pending:
            p.anchors = pending + p.anchors
            pending = []
        out.append(p)
    if pending and out:
        out[-1].anchors.extend(pending)
    return out


def similar_size(a: Para, b: Para, tol: float = 0.1) -> bool:
    sa, sb = a.size, b.size
    if not sa or not sb:
        return sa == sb
    return abs(sa - sb) <= tol * max(sa, sb)


def finalize(paras: list[Para], body: float | None) -> tuple[list[Block], dict[str, int]]:
    """Turn paragraphs into dense-id Blocks; return them plus anchor -> block id."""
    blocks: list[Block] = []
    anchors: dict[str, int] = {}
    for p in paras:
        bid = len(blocks)
        if p.kind == "image":
            blocks.append(Block(id=bid, kind="image", image=p.image, alt=p.alt, page=p.page,
                                source_tag=p.source_tag))
        else:
            text = p.text
            if not text:
                continue
            html_frag = runs_to_html(p.runs)
            size = p.size
            blocks.append(Block(
                id=bid, text=text, html="" if html_frag == html.escape(text, quote=False) else html_frag,
                font_ratio=round(size / body, 2) if size and body else None,
                bold=is_bold(p), italic=is_italic(p), align=p.align, page=p.page,
                source_tag=p.source_tag))
        for a in p.anchors:
            anchors.setdefault(a, bid)
    return blocks, anchors


# --------------------------------------------------------------------------- metadata

_JUNK_TITLE = re.compile(
    r"^(microsoft\s+(word|powerpoint|excel)\b|untitled|unknown|document\d*$|doc\d*$|new document|"
    r"title$|book\d*$|none$|null$|adobe|pdf$|\d+$)", re.I)
_FILE_EXT = re.compile(r"\.(docx?|pdf|indd|qxd|qxp|rtf|txt|epub|mobi|azw3?|html?|xhtml|odt|pages|tex|dvi|ps)\b", re.I)
_JUNK_AUTHOR = re.compile(r"^(unknown|administrator|admin|user|owner|author|calibre.*|pc|hp|dell|"
                          r"microsoft.*|adobe.*|none|null|anonymous\s*user|\W*)$", re.I)


def clean_title(title: str | None, source_name: str = "") -> str | None:
    if not title:
        return None
    t = collapse_ws(normalize_text(title))
    stem = re.sub(r"\.[^.]+$", "", source_name or "").lower()
    if (not t or _JUNK_TITLE.match(t) or _FILE_EXT.search(t) or is_watermark(t)
            or t.lower() == stem or sum(c.isalpha() for c in t) < 2):
        return None
    if "_" in t and " " not in t:  # "final_v3", "my_book_2019"
        return None
    return t


def clean_authors(raw: Iterable[str]) -> list[str]:
    out: list[str] = []
    for item in raw:
        for name in re.split(r"\s*(?:;|&|\band\b)\s*", collapse_ws(normalize_text(item or ""))):
            name = name.strip(" ,")
            if (name and not _JUNK_AUTHOR.match(name) and not is_watermark(name)
                    and not re.search(r"[\d<>@]", name) and name not in out):
                out.append(name)
    return out


def normalize_isbn(value: str | None) -> str | None:
    """Return a checksum-valid ISBN-10/13 (digits only, X allowed) or None."""
    if not value:
        return None
    s = re.sub(r"^(urn:)?isbn:?", "", value.strip(), flags=re.I)
    s = re.sub(r"[\s\-‐–]", "", s).upper()
    if re.fullmatch(r"97[89]\d{10}", s):
        total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s[:12]))
        return s if (10 - total % 10) % 10 == int(s[12]) else None
    if re.fullmatch(r"\d{9}[\dX]", s):
        total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
        return s if total % 11 == 0 else None
    return None


_ISBN_IN_TEXT = re.compile(r"ISBN(?:-1[03])?[:\s]*((?:97[89][\s\-‐–]?)?(?:\d[\s\-‐–]?){9}[\dXx])")


def find_isbn_in_text(texts: Iterable[str]) -> str | None:
    """First valid ISBN printed in the text (copyright page), preferring ISBN-13."""
    found: list[str] = []
    for t in texts:
        for m in _ISBN_IN_TEXT.finditer(t):
            isbn = normalize_isbn(m.group(1))
            if isbn:
                found.append(isbn)
    for isbn in found:
        if len(isbn) == 13:
            return isbn
    return found[0] if found else None


def is_junk_toc_title(title: str) -> bool:
    t = collapse_ws(title)
    return not t or bool(_FILE_EXT.search(t)) or is_watermark(t)


def fuzzy_match(a: str, b: str) -> float:
    a, b = junk_key(a), junk_key(b)
    if not a or not b:
        return 0.0
    if a.startswith(b) or b.startswith(a):
        return 1.0
    return SequenceMatcher(None, a, b).ratio()
