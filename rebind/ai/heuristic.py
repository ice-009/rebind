"""Rule-based structure detection. Always available; also the fallback when the AI fails.

Pipeline: find junk lines -> find the printed TOC -> score heading candidates -> group adjacent
heading lines (label + title) -> pick which tier is "section" vs "subheading" -> classify kinds
-> split front matter by page (copyright, dedication...). `repair.repair_structure` then makes
the ranges contiguous.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from rebind.models import Block, BookStructure, Section, Subheading, RawBook, TocEntry
from rebind.ai.text import (
    LABEL_RE, clean_display_title, fold, is_shouting, looks_like_junk_author,
    looks_like_junk_title, name_case, normalize_space, number_word_value, smart_title_case,
    strip_page_number,
)

# --------------------------------------------------------------------------- patterns

HEAD_KW_RE = re.compile(
    r"^(chapter|chap\.|part|book|prologue|epilogue|preface|introduction|foreword|afterword|"
    r"acknowledg|appendix|interlude|postscript|about the author)\b"
    # these only count when they are the whole line ("Copyright © 2019 ..." is not a heading)
    r"|^(contents|table of contents|dedication|glossary|bibliography|index|notes|endnotes|"
    r"copyright)\W*$",
    re.I,
)
JUNK_RE = re.compile(
    r"oceanofpdf|z-?lib(rary)?\b|\blibgen\b|anna.?s archive|dokumen\.pub|ebook3000|"
    r"this page (is )?(intentionally|deliberately) (left )?blank|"
    r"\b(scanned|digitized|digitised|converted|proofread|uploaded|ripped) by\b|"
    r"downloaded from|free ebooks?|for more ebooks|epub created by",
    re.I,
)
# Lines that are junk only when they keep coming back (web pages printed to PDF repeat their
# copyright footer and table-of-contents widget in every chapter).
REPEATED_JUNK_RE = re.compile(
    r"^(copyright\b|©)|^(skip|show|hide) (the )?(table of )?contents$|^back to top$", re.I)
PAGE_NUM_RE = re.compile(r"^[\-–—\s]*(page\s*)?(\d{1,4}|[ivxlc]{1,7})[\-–—\s]*$", re.I)
NUMERAL_RE = re.compile(r"^(\d{1,3}|[IVXLC]{1,7}|[A-Za-z]+(?:-[A-Za-z]+)?)\.?$")
CONTENTS_RE = re.compile(r"^(table of )?contents$|^contents$", re.I)
COPYRIGHT_RE = re.compile(
    r"©|\(c\)\s*\d{4}|\bcopyright\b|all rights reserved|\bisbn\b|first published|"
    r"printed (and bound )?in|published by|cataloguing|library of congress", re.I)
DEDICATION_RE = re.compile(r"^(for|to|in (loving )?memory|dedicated)\b", re.I)

KIND_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^(table of )?contents\.?$", re.I), "toc"),
    (re.compile(r"^title(\s*page)?$", re.I), "titlepage"),
    (re.compile(r"^half[\s-]*title(\s*page)?$", re.I), "halftitle"),
    # publisher pages that are neither front-matter pages we rebuild nor chapters
    (re.compile(r"^(cover\b|front matter\b|also by\b|(other )?books by\b|by the same author|"
                r"praise for\b|follow (penguin|us)\b|newsletter|sign up\b)", re.I), "other"),
    (re.compile(r"^copyright\b", re.I), "copyright"),
    (re.compile(r"^dedication\b", re.I), "dedication"),
    (re.compile(r"^epigraph\b", re.I), "epigraph"),
    (re.compile(r"^foreword\b|^forward$", re.I), "foreword"),
    (re.compile(r"^preface\b", re.I), "preface"),
    (re.compile(r"^(an )?introduction\b|^intro$", re.I), "introduction"),
    (re.compile(r"^prologue\b", re.I), "prologue"),
    (re.compile(r"^(part|book|volume)\s+[\w-]+\s*([.:—–-].*)?$", re.I), "part"),
    (re.compile(r"^(chapter|chap\.)\b", re.I), "chapter"),
    (re.compile(r"^epilogue\b", re.I), "epilogue"),
    (re.compile(r"^(afterword|postscript|author'?s note|a note from the author)\b", re.I), "afterword"),
    (re.compile(r"^acknowledg", re.I), "acknowledgments"),
    (re.compile(r"^appendi(x|ces)\b", re.I), "appendix"),
    (re.compile(r"^(notes|endnotes|end notes)\b", re.I), "notes"),
    (re.compile(r"^glossary\b", re.I), "glossary"),
    (re.compile(r"^(bibliography|references|works cited|further reading|sources)\b", re.I), "bibliography"),
    (re.compile(r"^index\b", re.I), "index"),
    (re.compile(r"^(about the authors?|meet the author|about the writer)\b", re.I), "about-author"),
]
BACK_KINDS = {"epilogue", "afterword", "acknowledgments", "appendix", "notes", "glossary",
              "bibliography", "index", "about-author"}
FRONT_PAGE_KINDS = {"halftitle", "titlepage", "copyright", "dedication", "epigraph", "other", "toc"}
TAG_STRENGTH = {"h1": 2.0, "h2": 1.7, "h3": 1.45, "h4": 1.3, "h5": 1.18, "h6": 1.12}

# --------------------------------------------------------------------------- data


@dataclass
class HeadingGroup:
    blocks: list[int]
    texts: list[str]
    strength: float
    label: str | None = None
    title: str = ""
    kind: str = "chapter"
    structural: bool = False  # has a chapter/part/... keyword or a numeric label
    level: int = 1


@dataclass
class Analysis:
    """Intermediate results, reused by the AI path for hints."""

    junk: set[int] = field(default_factory=set)
    toc_range: tuple[int, int] | None = None
    scores: dict[int, int] = field(default_factory=dict)


# --------------------------------------------------------------------------- entry point


def detect_heuristic(raw: RawBook) -> BookStructure:
    an = analyze_blocks(raw)
    notes: list[str] = []
    drop = set(an.junk)
    if an.toc_range:
        drop.update(range(an.toc_range[0], an.toc_range[1] + 1))
        notes.append(f"Removed the printed table of contents (blocks {an.toc_range[0]}-{an.toc_range[1]}).")

    title_guess = guess_title(raw, an)
    authors_guess = guess_authors(raw)

    if source_toc_trustworthy(raw):
        sections = sections_from_source_toc(raw, drop)
        method = "source_toc"
        notes.append(f"Used the file's own table of contents ({len(sections)} entries).")
        subs = []
    else:
        if raw.source_toc:
            notes.append("Ignored the file's built-in table of contents: it looked unreliable.")
        for threshold in (3, 4, 5, 6, 8):  # raise the bar if we found absurdly many headings
            groups = choose_tiers(group_headings(raw, an, threshold, authors_guess))
            sections, subs = groups_to_sections(raw, groups, title_guess, authors_guess)
            if len(sections) <= 400:
                break
        method = "heuristic"
    sections = split_front_matter(raw, sections, drop, title_guess)
    if method == "heuristic":
        subs += minor_subheadings(raw, an, sections)
    _attach_subheadings(sections, subs)
    if an.junk:
        notes.append(f"Flagged {len(an.junk)} junk lines (page numbers, watermarks, running headers).")
    return BookStructure(
        sections=sections, drop_blocks=sorted(drop), title_guess=title_guess,
        authors_guess=authors_guess, language_guess=guess_language(raw), method=method,
        notes=notes,
    )


# --------------------------------------------------------------------------- analysis


def analyze_blocks(raw: RawBook) -> Analysis:
    an = Analysis()
    an.junk = find_junk(raw)
    an.toc_range = find_printed_toc(raw, an.junk)
    for b in raw.blocks:
        if b.id in an.junk or (an.toc_range and an.toc_range[0] <= b.id <= an.toc_range[1]):
            continue
        s = heading_score(b)
        if s > 0:
            an.scores[b.id] = s
    # bare numerals ("1", "IV") are headings only with support; otherwise page numbers
    for bid, s in list(an.scores.items()):
        b = raw.blocks[bid]
        if PAGE_NUM_RE.match(b.text) and not _numeral_supported(raw, b, an.scores):
            an.scores.pop(bid)
            an.junk.add(bid)
    return an


def heading_score(b: Block) -> int:
    """Rough likelihood (0..~12) that a block is (part of) a heading."""
    if b.kind != "text":
        return 0
    t = normalize_space(b.text)
    if not t or len(t) > 150 or not re.search(r"\w", t):
        return 0
    words = len(t.split())
    if words > 18:
        return 0
    score = 0
    if HEAD_KW_RE.match(t) and len(t) <= 80:
        score += 3
    tag = (b.source_tag or "").lower()
    score += {"h1": 3, "h2": 3, "h3": 2, "h4": 2, "h5": 1, "h6": 1}.get(tag, 0)
    fr = b.font_ratio or 0
    score += 3 if fr >= 1.5 else 2 if fr >= 1.2 else 1 if fr >= 1.08 else 0
    score += int(b.bold) + int(b.align == "center")
    if is_shouting(t) and words <= 10:
        score += 1
    if NUMERAL_RE.match(t) and number_word_value(t) is not None:
        score += 1
    if (t.endswith((".", ",", ";")) and words > 6) or t.endswith(",") or t[0].islower():
        score -= 2
    if t[0] in "\"“‘'":
        score -= 1
    if fr and fr < 0.95:
        score -= 2
    return max(score, 0)


def _numeral_supported(raw: RawBook, b: Block, scores: dict[int, int]) -> bool:
    tag = (b.source_tag or "").lower()
    if tag in ("h1", "h2", "h3", "h4") or (b.font_ratio or 0) >= 1.3 or b.bold:
        return True
    nxt = raw.blocks[b.id + 1] if b.id + 1 < len(raw.blocks) else None
    return bool(nxt and scores.get(nxt.id, 0) >= 3 and nxt.page == b.page
                and not PAGE_NUM_RE.match(nxt.text))


def find_junk(raw: RawBook) -> set[int]:
    junk = set()
    for b in raw.blocks:
        if b.kind == "text" and JUNK_RE.search(b.text) and len(b.text) < 160:
            junk.add(b.id)
        elif b.kind == "text" and not b.text.strip():
            junk.add(b.id)
    repeats: dict[str, list[int]] = defaultdict(list)
    for b in raw.blocks:
        if b.kind == "text" and len(b.text) <= 80 and REPEATED_JUNK_RE.match(b.text.strip()):
            repeats[fold(b.text)].append(b.id)
    for ids in repeats.values():
        if len(ids) >= 3:
            junk.update(ids[1:])  # the first one may well be the real copyright page
    if raw.source_format == "pdf":
        junk |= _running_headers(raw)
    return junk


def _running_headers(raw: RawBook) -> set[int]:
    """Short lines repeated at the top/bottom of many pages (PDF only)."""
    by_page: dict[int, list[Block]] = defaultdict(list)
    for b in raw.blocks:
        if b.page is not None:
            by_page[b.page].append(b)
    if len(by_page) < 6:
        return set()
    edge: dict[str, list[int]] = defaultdict(list)
    for blocks in by_page.values():
        for b in {blocks[0].id: blocks[0], blocks[-1].id: blocks[-1]}.values():
            t = b.text.strip()
            if b.kind == "text" and 0 < len(t) <= 70 and (b.font_ratio or 1) < 1.15:
                key = re.sub(r"\d+", "", fold(t)).strip()
                if key:
                    edge[key].append(b.id)
    out = set()
    for key, ids in edge.items():
        if len(ids) >= 4:
            out.update(ids)
    return out


_TOC_LABEL_WORDS = {"chapter", "part", "book", "section", "volume", "page", "chapter page"}


def find_printed_toc(raw: RawBook, junk: set[int]) -> tuple[int, int] | None:
    """Locate the book's own printed contents page near the start (block range, inclusive)."""
    n = len(raw.blocks)
    limit = min(n, max(300, n // 5))
    later_short = {fold(b.text) for b in raw.blocks if b.kind == "text" and 0 < len(b.text) < 100}

    def toc_like(b: Block) -> bool:
        t = b.text.strip()
        if b.kind != "text" or not t or len(t) > 110:
            return False
        if (b.font_ratio or 1.0) >= 1.25 or heading_score(b) >= 5:
            return False  # a real heading, not a contents line
        if re.search(r"([.·…_]{2,}|\s)\s*(\d{1,4}|[ivxlc]{1,6})$", t, re.I) and len(t) > 3:
            return True
        if LABEL_RE.match(t):
            return True
        return fold(strip_page_number(t, aggressive=True)) in later_short and len(t) < 80

    for i in range(limit):
        b = raw.blocks[i]
        if b.kind == "text" and CONTENTS_RE.match(normalize_space(b.text).strip(" :.")):
            end, misses, hits = i, 0, 0
            listed: set[str] = set()
            for j in range(i + 1, min(n, i + 400)):
                if j in junk:
                    continue
                text = raw.blocks[j].text
                key = fold(strip_page_number(text, aggressive=True))
                if (key and key in listed) or len(text) > 200:
                    break  # a heading the contents already listed, or prose: the book has begun
                if not is_label_text(text) and key not in _TOC_LABEL_WORDS:
                    listed.add(key)  # bare labels ("Chapter", "One") may repeat inside a TOC
                if toc_like(raw.blocks[j]):
                    end, misses, hits = j, 0, hits + 1
                else:
                    misses += 1
                    if misses > 2:
                        break
            if hits >= 3:
                return (i, end)
    # no "Contents" header: a dense run of lines ending in page numbers
    run_start, hits = None, 0
    for i in range(limit):
        b = raw.blocks[i]
        ends_num = bool(re.search(r"\S.*([.·…_]{2,}|\s)\s*\d{1,4}$", b.text.strip()))
        if ends_num:
            run_start = i if run_start is None else run_start
            hits += 1
        elif i not in junk:
            if hits >= 5:
                return (run_start, i - 1)
            run_start, hits = None, 0
    return (run_start, limit - 1) if hits >= 5 else None


# --------------------------------------------------------------------------- grouping


def _strength(b: Block) -> float:
    s = b.font_ratio or 0.0
    s = max(s, TAG_STRENGTH.get((b.source_tag or "").lower(), 0.0))
    if s == 0.0:
        s = 1.0 + 0.04 * b.bold + 0.02 * (b.align == "center")
    return round(s, 2)


def is_label_text(t: str) -> bool:
    """'CHAPTER 1', 'Part Two', '1', 'IV', 'ONE' - a label with no title attached."""
    t = normalize_space(t).rstrip(".:")
    m = LABEL_RE.match(t)
    if m and m.end() >= len(t) - 1 and number_word_value(m.group(2)) is not None:
        return True
    return bool(NUMERAL_RE.match(t)) and number_word_value(t) is not None


def group_headings(raw: RawBook, an: Analysis, threshold: int = 3,
                   authors: list[str] | None = None) -> list[HeadingGroup]:
    """Merge adjacent heading lines into groups ('CHAPTER 1' + 'The Beginning')."""
    groups: list[HeadingGroup] = []
    author_keys = {fold(a) for a in authors or []}
    cur: list[Block] = []
    last_heading = {fold(b.text): b.id for b in raw.blocks
                    if an.scores.get(b.id, 0) >= threshold and len(b.text) < 80}

    def heading_text(b: Block) -> str:
        text = b.text.strip()
        if len(text) < 80 and text and text[-1].isdigit():
            title = strip_page_number(text, aggressive=True)
            if title != text:
                # EPUB page numbers are spine indices, not printed page numbers.
                on_page = raw.source_format == "pdf" and text.endswith(f" {b.page}")
                if on_page or last_heading.get(fold(title), -1) > b.id:
                    return clean_display_title(title)
        return clean_display_title(text)

    def flush():
        if cur:
            groups.append(_make_group(cur, [heading_text(b) for b in cur]))
            cur.clear()

    for b in raw.blocks:
        if b.id in an.junk:
            continue
        if an.scores.get(b.id, 0) < threshold:
            flush()
            continue
        if cur:
            prev = cur[-1]
            gap = [i for i in range(prev.id + 1, b.id) if i not in an.junk]
            same_page = prev.page == b.page or prev.page is None or b.page is None
            new_label = is_label_text(b.text) and any(is_label_text(c.text) for c in cur)
            repeat = fold(b.text) == fold(cur[0].text)  # half-title then title page
            grows = _strength(b) > _strength(prev) + 0.15 and not is_label_text(prev.text)
            grows = grows or _strength(b) < _strength(prev) * 0.7  # title then "A Novel"
            author = _is_author_line(b.text, author_keys) or _is_author_line(prev.text, author_keys)
            if gap or not same_page or new_label or repeat or grows or author or len(cur) >= 4:
                flush()
        cur.append(b)
    flush()
    return groups


def _is_author_line(text: str, author_keys: set[str]) -> bool:
    f = fold(text)
    return bool(author_keys) and (f in author_keys or (f.startswith("by ") and f[3:] in author_keys))


def _make_group(blocks: list[Block], texts: list[str]) -> HeadingGroup:
    g = HeadingGroup(blocks=[b.id for b in blocks], texts=texts,
                     strength=max(_strength(b) for b in blocks))
    label, title = split_label_title(texts)
    g.label, g.title = label, title
    g.kind = classify_kind(label or "", title)
    g.structural = bool(label) or g.kind not in ("chapter",) or bool(
        re.match(r"^(chapter|chap\.)", title, re.I))
    return g


def split_label_title(texts: list[str]) -> tuple[str | None, str]:
    """Turn heading lines into (label, title). ['CHAPTER 1', 'The Beginning'] -> ('Chapter 1', ...)."""
    texts = [t for t in texts if t]
    if not texts:
        return None, ""
    if len(texts) > 1 and is_label_text(texts[0]):
        return normalize_label(texts[0]), " ".join(texts[1:])
    if len(texts) == 1:
        t = texts[0]
        if is_label_text(t):
            return None, normalize_label(t)
        m = LABEL_RE.match(t)
        if m and number_word_value(m.group(2)) is not None:
            raw_rest = t[m.end():]
            rest = raw_rest.strip(" .:-–—|")
            separated = bool(re.match(r"^\s*[.:\-–—|]", raw_rest)) or t[:m.end()].isupper()
            if rest and (separated or rest[0].isupper() or rest[0] in "\"“‘'"):
                return normalize_label(t[:m.end()]), clean_display_title(rest)
        m = re.match(r"^(\d{1,3}|[IVXLC]{1,7})[.:)\-–—]\s+(\S.*)$", t)
        if m:
            return normalize_label(m.group(1)), clean_display_title(m.group(2))
    return None, " ".join(texts)


def normalize_label(t: str) -> str:
    t = normalize_space(t).rstrip(".:")
    m = LABEL_RE.match(t)
    if m:
        word = m.group(1).rstrip(".").lower()
        word = {"chap": "chapter", "vol": "volume"}.get(word, word).capitalize()
        num = m.group(2)
        num = num.upper() if re.fullmatch(r"[ivxlcdm]+", num, re.I) and len(num) > 1 or num.upper() == "I" else num
        if num.isalpha() and not re.fullmatch(r"[IVXLCDM]+", num):
            num = smart_title_case(num.lower())
        return f"{word} {num}"
    if t.isdigit() or re.fullmatch(r"[IVXLCivxlc]+", t):
        return f"Chapter {t.upper() if not t.isdigit() else t}"
    return f"Chapter {smart_title_case(t.lower())}"


def classify_kind(label: str, title: str) -> str:
    for text in (label, title):
        t = normalize_space(text)
        if not t:
            continue
        for rx, kind in KIND_RULES:
            if rx.match(t):
                return kind
    return "chapter"


def choose_tiers(groups: list[HeadingGroup]) -> list[HeadingGroup]:
    """Mark each group as a section (level>=1) or a subheading (level 0 => sub)."""
    if not groups:
        return groups
    structural = [g.strength for g in groups if g.structural]
    if structural:
        structural.sort()
        cutoff = structural[len(structural) // 2] - 0.12
    else:
        tiers = sorted({g.strength for g in groups}, reverse=True)
        cutoff, count = tiers[-1], 0
        for t in tiers:
            count += sum(1 for g in groups if g.strength == t)
            cutoff = t
            if count >= 3:
                break
    first_struct = next((i for i, g in enumerate(groups) if g.structural), len(groups))
    for i, g in enumerate(groups):
        is_section = g.structural or g.strength >= cutoff or i < first_struct
        g.level = 1 if is_section else 0
    return groups


def groups_to_sections(raw: RawBook, groups: list[HeadingGroup], title_guess: str | None,
                       authors: list[str] | None = None) -> tuple[list[Section], list[Subheading]]:
    sections: list[Section] = []
    subs: list[Subheading] = []
    sub_tiers = sorted({g.strength for g in groups if g.level == 0}, reverse=True)
    seen_main = seen_back = False
    in_part = False
    author_keys = {fold(a) for a in authors or []}
    tfold = fold(title_guess or "")
    title_hits = [g for g in groups if g.level and tfold and (
        _similar(fold(g.title), tfold) or _title_plus_genre(fold(g.title), tfold))]
    for g in groups:
        if _is_author_line(" ".join(g.texts), author_keys):
            continue  # author line on the title page: plain content
        if sections and sections[-1].kind in ("titlepage", "halftitle") and _GENRE_TAIL.match(
                fold(" ".join(g.texts))):
            continue  # "A Novel" under the title
        if g.level == 0:
            lvl = 2 if not sub_tiers or g.strength >= sub_tiers[0] else 3
            subs.extend(Subheading(block_id=b, level=lvl) for b in g.blocks[:1])
            continue
        kind = g.kind
        if g in title_hits and not seen_main:
            kind = "halftitle" if len(title_hits) > 1 and g is title_hits[0] else "titlepage"
        elif kind == "chapter" and not g.structural and (not seen_main or seen_back):
            kind = "other"
        if kind in BACK_KINDS:
            seen_back = True
        if kind in ("prologue", "part", "chapter", "introduction", "foreword", "preface"):
            seen_main = True
        if kind == "part":
            in_part, level = True, 1
        elif kind == "chapter" and in_part:
            level = 2
        else:
            if kind not in ("chapter",):
                in_part = False
            level = 1
        title = g.title or g.label or kind.replace("-", " ").title()
        sections.append(Section(kind=kind, title=title, label=g.label, level=level,
                                start_block=g.blocks[0], end_block=g.blocks[0],
                                heading_blocks=list(g.blocks)))
    return sections, subs


def minor_subheadings(raw: RawBook, an: Analysis, sections: list[Section]) -> list[Subheading]:
    """Bold, slightly larger stand-alone lines inside chapters (score 2: below the main bar)."""
    taken = {h for s in sections for h in s.heading_blocks} | {s.start_block for s in sections}
    first = min((s.start_block for s in sections if s.kind not in FRONT_PAGE_KINDS), default=None)
    out = []
    for bid, score in an.scores.items():
        b = raw.blocks[bid]
        if (score == 2 and bid not in taken and first is not None and bid > first and b.bold
                and ((b.font_ratio or 1) >= 1.08 or (b.source_tag or "") in ("h4", "h5", "h6"))
                and len(b.text) < 80 and not re.search(r"[.,;:!?\"”]$", b.text.strip())
                and not PAGE_NUM_RE.match(b.text)):
            out.append(Subheading(block_id=bid, level=2))
    return out


_GENRE_TAIL = re.compile(r"^(a |an )?(\w+ )?(novel|novella|memoir|story|stories|poems|play|"
                         r"thriller|romance|mystery|biography)$")


def _title_plus_genre(text: str, title: str) -> bool:
    """'the silent river a novel' is still the title page of 'The Silent River'."""
    return text.startswith(title + " ") and bool(_GENRE_TAIL.match(text[len(title) + 1:]))


def _attach_subheadings(sections: list[Section], subs: list[Subheading]) -> None:
    starts = [s.start_block for s in sections]
    for sub in subs:
        idx = max((i for i, st in enumerate(starts) if st < sub.block_id), default=None)
        if idx is not None:
            sections[idx].subheadings.append(sub)


def _similar(a: str, b: str) -> bool:
    if not a or not b:
        return False
    from difflib import SequenceMatcher
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.85


# --------------------------------------------------------------------------- front matter


def split_front_matter(raw: RawBook, sections: list[Section], drop: set[int],
                       title_guess: str | None) -> list[Section]:
    """Split page-level front matter (copyright, dedication, epigraph) out of front sections."""
    if not raw.blocks:
        return sections
    sections = sorted(sections, key=lambda s: s.start_block)
    first_main = next((s.start_block for s in sections if s.kind not in FRONT_PAGE_KINDS),
                      len(raw.blocks))
    first_main = min(first_main, max(60, len(raw.blocks) // 10))
    starts = [s.start_block for s in sections]
    new: list[Section] = []
    # region before the first detected section
    region_end = (starts[0] if starts else len(raw.blocks)) - 1
    if starts[:1] != [0] and region_end >= 0:
        new += _split_region(raw, 0, min(region_end, first_main - 1), drop, None, title_guess)
    for i, s in enumerate(sections):
        new.append(s)
        if s.kind in FRONT_PAGE_KINDS and s.start_block < first_main:
            end = (starts[i + 1] if i + 1 < len(starts) else len(raw.blocks)) - 1
            new += _split_region(raw, s.start_block, min(end, first_main - 1), drop, s, title_guess)
    return new


def _split_region(raw: RawBook, start: int, end: int, drop: set[int], owner: Section | None,
                  title_guess: str | None) -> list[Section]:
    """Group [start, end] by page; start a new section where a page's kind changes."""
    chunks: list[list[Block]] = []
    for b in raw.blocks[start:end + 1]:
        if b.id in drop:
            continue
        if chunks and (b.page == chunks[-1][-1].page) and b.page is not None:
            chunks[-1].append(b)
        else:
            chunks.append([b])
    chunks = [sub for c in chunks for sub in _split_copyright(c)]
    out: list[Section] = []
    current = owner.kind if owner else None
    for ci, chunk in enumerate(chunks):
        if owner and ci == 0 and chunk[0].id <= max(owner.heading_blocks or [owner.start_block]):
            continue
        kind = classify_front_chunk(chunk, title_guess)
        if kind is None and current == "copyright" and _short(chunk, 250, 3):
            kind = "epigraph"  # a lone line right after the copyright page
        if kind is None and owner is None and not out:
            kind = "titlepage" if _has_title(chunk, title_guess) else "other"
        if kind and kind != current:
            title = {"titlepage": title_guess or "Title Page", "halftitle": title_guess or "Half Title",
                     "other": "Front Matter"}.get(kind, kind.replace("-", " ").title())
            out.append(Section(kind=kind, title=title, start_block=chunk[0].id,
                               end_block=chunk[0].id))
            current = kind
    return out


def _short(chunk: list[Block], chars: int, blocks: int) -> bool:
    texts = [b.text for b in chunk if b.kind == "text" and b.text.strip()]
    return 0 < len(texts) <= blocks and sum(map(len, texts)) <= chars


def _split_copyright(chunk: list[Block]) -> list[list[Block]]:
    """Within one page/file: split before the first and after the last copyright-ish block."""
    hits = [i for i, b in enumerate(chunk) if b.kind == "text" and COPYRIGHT_RE.search(b.text)]
    if not hits:
        return [chunk]
    a, z = hits[0], hits[-1] + 1
    parts = [chunk[:a], chunk[a:z], chunk[z:]]
    return [p for p in parts if p]


def classify_front_chunk(chunk: list[Block], title_guess: str | None) -> str | None:
    texts = [b.text for b in chunk if b.kind == "text" and b.text.strip()]
    if not texts:
        return None
    joined = " ".join(texts)
    if COPYRIGHT_RE.search(joined):
        return "copyright"
    short = len(joined) < 400 and len(texts) <= 5
    if short and _has_title(chunk, title_guess):
        return None
    italic = sum(b.italic for b in chunk if b.kind == "text") >= max(1, len(texts) // 2)
    if short and (DEDICATION_RE.match(texts[0]) or italic):
        if any(re.match(r"^[—–-]\s*\w", t) for t in texts[1:]):
            return "epigraph"
        return "dedication"
    if len(joined) < 800 and any(re.match(r"^[—–-]\s*[A-Z]", t) for t in texts[1:]):
        return "epigraph"
    return None


def _has_title(chunk: list[Block], title_guess: str | None) -> bool:
    if not title_guess:
        return False
    joined = fold(" ".join(b.text for b in chunk if b.kind == "text"))
    return fold(title_guess) in joined


# --------------------------------------------------------------------------- source TOC


_JUNK_TOC_RE = re.compile(r"\.(indd|docx?|pdf|qxd|rtf|x?html?)\b|microsoft word|^untitled|^\s*$", re.I)


def usable_source_toc(raw: RawBook) -> list[TocEntry]:
    """The file's own TOC minus a short out-of-order tail: converters often append footnote
    anchors ("1", ", was published:1") after the real entries."""
    toc = raw.source_toc
    ids = [e.block_id for e in toc]
    k = next((i for i in range(1, len(ids)) if ids[i] < ids[i - 1]), len(ids))
    if k < len(toc) and len(toc) - k <= max(2, len(toc) // 4):
        return toc[:k]
    return toc


def source_toc_trustworthy(raw: RawBook) -> bool:
    toc, n = usable_source_toc(raw), len(raw.blocks)
    if len(toc) < 3 or n == 0:
        return False
    if any(_JUNK_TOC_RE.search(e.title or "") for e in toc):
        return False
    ids = [e.block_id for e in toc]
    if any(i < 0 or i >= n for i in ids) or ids != sorted(ids) or len(set(ids)) < 3:
        return False
    bounds = sorted(set(ids)) + [n]
    if n > 100 and max(b - a for a, b in zip(bounds, bounds[1:])) > n * 0.5:
        return False
    return ids[0] <= n * 0.35 and ids[-1] >= n * 0.5


_NUMBERED_TITLE_RE = re.compile(r"^(\d{1,3})\s+(\S.*)$")
# Illustrated Gutenberg editions link an illustration's caption: "He rode a black horse. CHAPTER III."
_CAPTIONED_LABEL_RE = re.compile(r"^.+[.!?’”]\s+((?:CHAPTER|PART|BOOK)\s+[IVXLC\d]+)\.?$")


def sections_from_source_toc(raw: RawBook, drop: set[int]) -> list[Section]:
    sections: list[Section] = []
    toc = usable_source_toc(raw)
    # "1 The Big Secret": a bare leading number is a chapter label when several entries do it
    numbered = sum(bool(_NUMBERED_TITLE_RE.match(e.title.strip())) for e in toc) >= 3
    for e in toc:
        label, title = split_label_title([clean_display_title(e.title)])
        m = _NUMBERED_TITLE_RE.match(title) if numbered and not label else None
        if m:
            label, title = f"Chapter {m.group(1)}", clean_display_title(m.group(2))
        m = _CAPTIONED_LABEL_RE.match(title) if not label else None
        if m:
            title = normalize_label(m.group(1))
        kind = classify_kind(label or "", title)
        heading_blocks = _matching_heading_blocks(raw, e.block_id, e.title, drop)
        sections.append(Section(kind=kind, title=title or label or "Untitled", label=label,
                                level=min(max(e.level, 1), 3), start_block=e.block_id,
                                end_block=e.block_id, heading_blocks=heading_blocks))
    return sections


def _matching_heading_blocks(raw: RawBook, start: int, title: str, drop: set[int]) -> list[int]:
    target = fold(title)
    out = []
    for b in raw.blocks[start:start + 4]:
        if b.id in drop:
            continue
        f = fold(b.text)
        if b.kind == "text" and f and len(b.text) < 120 and (f in target or target in f):
            out.append(b.id)
        else:
            break
    return out


# --------------------------------------------------------------------------- guesses


def guess_title(raw: RawBook, an: Analysis | None = None) -> str | None:
    if raw.embedded_title and not looks_like_junk_title(raw.embedded_title):
        return clean_display_title(raw.embedded_title)
    from rebind.metadata.query import title_from_filename  # local import: avoid cycle

    named = fold(title_from_filename(raw.source_name) or "")
    if len(named.split()) >= 2:  # a big line that repeats the file name is the title
        for b in raw.blocks[:60]:
            if b.kind == "text" and _strength(b) >= 1.3 and fold(b.text) == named:
                return clean_display_title(b.text)
    # biggest heading-ish group near the start
    best, best_s = None, 0.0
    lines: list[Block] = []
    for b in raw.blocks[:60]:
        if b.kind != "text" or not b.text.strip() or (an and b.id in an.junk):
            if lines:
                best, best_s = _better(lines, best, best_s)
            lines = []
            continue
        if _strength(b) >= 1.3 and len(b.text) < 80:
            starts_contents = bool(CONTENTS_RE.match(normalize_space(b.text).strip(" :.")))
            if lines and (starts_contents or abs(_strength(lines[-1]) - _strength(b)) > 0.3):
                best, best_s = _better(lines, best, best_s)
                lines = []
            lines.append(b)
        elif lines:
            best, best_s = _better(lines, best, best_s)
            lines = []
    if lines:
        best, best_s = _better(lines, best, best_s)
    if best:
        return best
    return title_from_filename(raw.source_name) or None


def _better(lines: list[Block], best: str | None, best_s: float) -> tuple[str | None, float]:
    text = clean_display_title(" ".join(b.text for b in lines))
    s = max(_strength(b) for b in lines)
    if is_label_text(text) or HEAD_KW_RE.match(text) or JUNK_RE.search(text):
        return best, best_s
    if CONTENTS_RE.match(normalize_space(lines[0].text).strip(" :.")) or len(text) > 150:
        return best, best_s  # the printed contents list, not the title
    return (text, s) if s > best_s else (best, best_s)


def guess_authors(raw: RawBook) -> list[str]:
    good = [name_case(a) for a in raw.embedded_authors if not looks_like_junk_author(a)]
    if good:
        return good
    for b in raw.blocks[:60]:
        m = re.match(r"^by\s+([A-Z][\w.'\- ]{2,60})$", normalize_space(b.text), re.I)
        if m:
            return [name_case(x) for x in re.split(r"\s+(?:and|&)\s+|,\s*", m.group(1)) if x]
    for b in raw.blocks[:60]:  # "Copyright © 2012 Jan Newmarch, jan@example.name"
        m = _COPYRIGHT_HOLDER_RE.match(normalize_space(b.text))
        if m and not _ORG_RE.search(m.group(1)):
            names = [x.strip() for x in re.split(r"\s+(?:and|&)\s+", m.group(1)) if x.strip()]
            if names and all(1 < len(x.split()) <= 4 and not looks_like_junk_author(x) for x in names):
                return [name_case(x) for x in names]
    return []


_COPYRIGHT_HOLDER_RE = re.compile(
    r"^(?:copyright\s*)?(?:©|\(c\))\s*(?:\d{4}(?:\s*[-–,]\s*\d{4})*\s*,?\s*)?(?:by\s+)?"
    r"([A-Z][\w.'\- ]+?(?:\s+(?:and|&)\s+[A-Z][\w.'\- ]+?)?)\s*(?:[,.;]|\d{4}|$)", re.I)
_ORG_RE = re.compile(r"\b(press|books?|publish\w*|inc|ltd|llc|limited|house|group|media|corp\w*|"
                     r"company|university|editions?|verlag|foundation|trust|estate)\b", re.I)


_STOPWORDS = {
    "en": {"the", "and", "of", "to", "a", "in", "is", "was", "he", "she", "that", "it"},
    "fr": {"le", "la", "les", "et", "de", "des", "un", "une", "est", "que", "il", "elle"},
    "de": {"der", "die", "das", "und", "ist", "nicht", "ein", "eine", "zu", "sie", "er", "mit"},
    "es": {"el", "la", "los", "las", "y", "de", "que", "un", "una", "es", "en", "por"},
    "it": {"il", "la", "e", "di", "che", "un", "una", "non", "per", "sono", "gli", "della"},
    "pt": {"o", "a", "os", "as", "e", "de", "que", "um", "uma", "não", "para", "com"},
}


def guess_language(raw: RawBook) -> str | None:
    if raw.embedded_language:
        return raw.embedded_language.strip().replace("_", "-")
    words = Counter()
    for b in raw.blocks[: min(len(raw.blocks), 600)]:
        words.update(w for w in re.findall(r"[a-zà-ÿ]+", b.text.lower()))
    if not words:
        return None
    scores = {lang: sum(words[w] for w in sw) for lang, sw in _STOPWORDS.items()}
    lang = max(scores, key=scores.get)
    return lang if scores[lang] > 0 else None
