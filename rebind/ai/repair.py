"""Validate and repair a BookStructure (from the AI or the heuristic) so the builder can trust it.

Guarantees on return:
  * sections sorted, non-overlapping, contiguous: end_block = next.start_block - 1, last ends at n-1
  * every non-dropped block is inside exactly one section (front region gets its own section)
  * ids clamped to the book, heading_blocks/subheadings inside their section, no 'cover' kind
  * titles cleaned, levels sane (first is 1, never jumps by more than one)
"""

from __future__ import annotations

from typing import get_args

from rebind.models import BookStructure, RawBook, Section, SectionKind, Subheading
from rebind.ai.text import clean_display_title

VALID_KINDS = set(get_args(SectionKind)) - {"cover"}
# Kinds whose text the builder does not emit (it writes its own title page and contents).
REBUILT_KINDS = {"toc", "titlepage", "halftitle"}
MAX_SECTIONS = 500

DEFAULT_TITLES = {
    "halftitle": "Half Title", "titlepage": "Title Page", "copyright": "Copyright",
    "dedication": "Dedication", "epigraph": "Epigraph", "toc": "Contents", "foreword": "Foreword",
    "preface": "Preface", "introduction": "Introduction", "prologue": "Prologue", "part": "Part",
    "chapter": "Chapter", "epilogue": "Epilogue", "afterword": "Afterword",
    "acknowledgments": "Acknowledgments", "appendix": "Appendix", "notes": "Notes",
    "glossary": "Glossary", "bibliography": "Bibliography", "index": "Index",
    "about-author": "About the Author", "other": "Front Matter",
}


class StructureRejected(ValueError):
    """The structure is too broken to repair (caller should fall back to the heuristic)."""


def repair_structure(raw: RawBook, st: BookStructure,
                     max_sections: int | None = MAX_SECTIONS) -> BookStructure:
    n = len(raw.blocks)
    st = st.model_copy(deep=True)
    if n == 0:
        st.sections, st.drop_blocks = [], []
        return st
    if max_sections is not None and len(st.sections) > max_sections:
        raise StructureRejected(f"{len(st.sections)} sections is implausible")

    drop = {d for d in st.drop_blocks if 0 <= d < n}  # out-of-range ids are ignored, not clamped
    # never drop images; never drop everything
    drop = {d for d in drop if raw.blocks[d].kind != "image"}
    kept = [i for i in range(n) if i not in drop]
    if not kept:
        drop, kept = set(), list(range(n))

    sections = _normalise_starts(st.sections, n, drop)
    sections = _add_front_section(raw, sections, kept, drop, st.title_guess)
    if not sections:
        sections = [Section(kind="chapter", title=st.title_guess or "Text", start_block=kept[0],
                            end_block=n - 1)]
    _set_ends(sections, n)
    for s in sections:
        _clean_section(s, drop)
    _fix_levels(sections)
    st.sections = sections
    st.drop_blocks = sorted(drop)
    return st


def _normalise_starts(sections: list[Section], n: int, drop: set[int]) -> list[Section]:
    """Clamp starts, move starts off dropped blocks, sort, dedupe identical starts."""
    out: list[tuple[Section, bool]] = []  # (section, start had to move off dropped blocks)
    for s in sections:
        s = s.model_copy(deep=True)
        start = min(max(s.start_block, 0), n - 1)
        while start < n and start in drop:
            start += 1
        if start >= n:
            continue
        moved = start != min(max(s.start_block, 0), n - 1)
        if moved and s.kind == "toc":
            continue  # the printed contents was dropped; don't let its label claim real text
        s.start_block = start
        out.append((s, moved))
    out.sort(key=lambda sm: sm[0].start_block)
    deduped: list[tuple[Section, bool]] = []
    for s, moved in out:
        if deduped and deduped[-1][0].start_block == s.start_block:
            prev, prev_moved = deduped[-1]
            heads = sorted(set(prev.heading_blocks) | set(s.heading_blocks))
            # Two sections on one block ("Part One" and its first chapter, or a "Title Page"
            # entry and the dedication it really points at): normally keep the first. Yield to
            # the later one when the first was only pushed here by dropped blocks, or when the
            # first is a kind whose text the builder would not emit (the text would vanish).
            if (prev_moved and not moved) or (prev.kind in REBUILT_KINDS
                                              and s.kind not in REBUILT_KINDS):
                s.heading_blocks = heads
                deduped[-1] = (s, moved)
            else:
                prev.heading_blocks = heads
            continue
        deduped.append((s, moved))
    return [s for s, _ in deduped]


def _add_front_section(raw: RawBook, sections: list[Section], kept: list[int], drop: set[int],
                       title_guess: str | None) -> list[Section]:
    first = sections[0].start_block if sections else None
    if first is None or first <= kept[0]:
        return sections
    pre = [i for i in kept if i < first]
    has_content = any(raw.blocks[i].kind == "image" or raw.blocks[i].text.strip() for i in pre)
    if not has_content:
        drop.update(pre)
        return sections
    kind = "titlepage" if len(pre) <= 40 else "other"
    title = (title_guess or "Title Page") if kind == "titlepage" else "Front Matter"
    return [Section(kind=kind, title=title, start_block=pre[0], end_block=pre[0])] + sections


def _set_ends(sections: list[Section], n: int) -> None:
    for i, s in enumerate(sections):
        s.end_block = sections[i + 1].start_block - 1 if i + 1 < len(sections) else n - 1


def _clean_section(s: Section, drop: set[int]) -> None:
    if s.kind not in VALID_KINDS:
        s.kind = "other"
    in_range = lambda b: s.start_block <= b <= s.end_block and b not in drop  # noqa: E731
    s.heading_blocks = sorted({b for b in s.heading_blocks if in_range(b)})
    heads = set(s.heading_blocks)
    subs: dict[int, Subheading] = {}
    for sub in s.subheadings:
        if in_range(sub.block_id) and sub.block_id not in heads and sub.block_id != s.start_block:
            subs[sub.block_id] = Subheading(block_id=sub.block_id, level=min(max(sub.level, 2), 3))
    s.subheadings = [subs[k] for k in sorted(subs)]
    s.title = clean_display_title(s.title or "") or (s.label or DEFAULT_TITLES.get(s.kind, "Untitled"))
    s.label = clean_display_title(s.label) if s.label else None
    if s.label and s.label.casefold() == s.title.casefold():
        s.label = None


def _fix_levels(sections: list[Section]) -> None:
    prev = 0
    for s in sections:
        lvl = min(max(s.level, 1), 3)
        lvl = min(lvl, prev + 1)
        s.level = lvl
        prev = lvl
