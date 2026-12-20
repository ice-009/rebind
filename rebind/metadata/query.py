"""Work out what to search for: clean junk titles/filenames, find ISBNs."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from rebind.models import BookStructure, RawBook
from rebind.ai.text import (
    clean_display_title, looks_like_junk_author, looks_like_junk_title, name_case, normalize_space,
)

_JUNK_PATTERNS = [
    r"^\s*microsoft\s*(word|powerpoint)\s*[-–:]\s*",
    r"\((z-?lib(rary)?(\.\w+)?|libgen(\.\w+)?|anna.?s archive|oceanofpdf(\.com)?|dokumen\.pub)\)",
    r"\b(z-?lib(rary)?\.\w+|oceanofpdf(\.com)?|libgen(\.\w+)?|anna.?s archive|dokumen\.pub|"
    r"ebook3000|www\.\S+)\b",
    r"\[[^\]]*\]",
    r"\((19|20)\d{2}\)",
    r"\(\d\)",  # "(1)" duplicate-download markers
    r"\.(docx?|pdf|indd|qxd|rtf|odt|pages|txt|epub|mobi|azw3?|html?)\b",
    r"\b(e-?book|epub|pdf|mobi|azw3|retail|scan(ned)?|ocr|converted|kindle|"
    r"final|draft|copy|print|proof|layout|v\d+(\.\d+)*|rev\d*|edited|clean)\b",
]
_JUNK_RE = [re.compile(p, re.I) for p in _JUNK_PATTERNS]

ISBN_RE = re.compile(r"\b(?:ISBN(?:-1[03])?:?\s*)?((?:97[89][-\s]?)?(?:\d[-\s]?){9}[\dXx])\b")


@dataclass
class LookupQuery:
    title: str | None
    authors: list[str] = field(default_factory=list)
    isbn: str | None = None
    title_from: str = "none"  # 'structure' | 'embedded' | 'filename' | 'none'


# --------------------------------------------------------------------------- cleaning


def clean_title_string(s: str | None) -> str:
    """'Microsoft Word - atomic_habits FINAL v2.docx' -> 'Atomic Habits'."""
    if not s:
        return ""
    s = re.sub(r"[_+]+", " ", os.path.basename(s.strip()))
    for rx in _JUNK_RE[:3]:
        s = rx.sub(" ", s)
    if " " not in s.strip() and s.count(".") >= 2:  # Atomic.Habits.James.Clear
        s = s.replace(".", " ")
    for rx in _JUNK_RE[3:]:
        s = rx.sub(" ", s)
    s = re.sub(r"\s*[-–,]\s*(19|20)\d{2}\s*$", "", s)  # trailing ", 2018"
    s = normalize_space(re.sub(r"\s*[-–]\s*$|^\s*[-–]\s*", "", normalize_space(s)))
    s = s.strip(" -–_.,;:")
    if not s or not re.search(r"[A-Za-z]", s):
        return ""
    return clean_display_title(s) if (s.islower() or s.isupper()) else s


def title_from_filename(name: str) -> str:
    base = os.path.splitext(os.path.basename(name or ""))[0]
    return clean_title_string(base)


def split_subtitle(title: str) -> tuple[str, str | None]:
    m = re.match(r"^(.{3,}?)\s*[:–—]\s+(.{3,})$", title)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return title, None


# --------------------------------------------------------------------------- ISBN


def isbn_valid(isbn: str) -> bool:
    d = re.sub(r"[^0-9Xx]", "", isbn or "").upper()
    if len(d) == 10 and d[:9].isdigit():
        total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(d))
        return total % 11 == 0
    if len(d) == 13 and d.isdigit():
        total = sum((1 if i % 2 == 0 else 3) * int(c) for i, c in enumerate(d[:12]))
        return (10 - total % 10) % 10 == int(d[12])
    return False


def to_isbn13(isbn: str | None) -> str | None:
    if not isbn or not isbn_valid(isbn):
        return None
    d = re.sub(r"[^0-9Xx]", "", isbn).upper()
    if len(d) == 13:
        return d
    core = "978" + d[:9]
    total = sum((1 if i % 2 == 0 else 3) * int(c) for i, c in enumerate(core))
    return core + str((10 - total % 10) % 10)


def find_isbn(raw: RawBook) -> str | None:
    """Embedded ISBN, else the first valid ISBN printed near the start/end (copyright page)."""
    if raw.embedded_isbn and to_isbn13(raw.embedded_isbn):
        return to_isbn13(raw.embedded_isbn)
    blocks = raw.blocks[:150] + raw.blocks[-40:]
    for b in blocks:
        if "isbn" not in b.text.lower() and not re.search(r"97[89]", b.text):
            continue
        for m in ISBN_RE.finditer(b.text):
            isbn = to_isbn13(m.group(1))
            if isbn:
                return isbn
    return None


# --------------------------------------------------------------------------- query


def build_query(raw: RawBook, structure: BookStructure | None) -> LookupQuery:
    title, src = None, "none"
    options = [
        ((structure.title_guess if structure else None), "structure"),
        (raw.embedded_title, "embedded"),
        (raw.source_name, "filename"),
    ]
    for value, where in options:  # first pass: clean, non-junk values only
        if value and not looks_like_junk_title(value) and where != "filename":
            title, src = clean_display_title(value), where
            break
    if not title:
        for value, where in options:  # second pass: salvage junk ("Microsoft Word - x")
            cleaned = title_from_filename(value) if where == "filename" else clean_title_string(value)
            if cleaned and not looks_like_junk_title(cleaned):
                title, src = cleaned, where
                break
    authors = [name_case(a) for a in (structure.authors_guess if structure else [])
               if not looks_like_junk_author(a)]
    if not authors:
        authors = [name_case(a) for a in raw.embedded_authors if not looks_like_junk_author(a)]
    return LookupQuery(title=title, authors=authors, isbn=find_isbn(raw), title_from=src)
