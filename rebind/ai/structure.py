"""Stage 2: find a book's real structure (chapters, parts, front/back matter, junk).

`detect_structure` asks the AI provider (Gemini or Claude) when credentials are available and otherwise (or on any AI
failure) uses the rule-based detector in `heuristic.py`. Both results go through
`repair.repair_structure`, so callers always get a well-formed BookStructure.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Literal, get_args

from pydantic import BaseModel, ValidationError

from rebind.models import BookStructure, RawBook, Section, SectionKind, Subheading
from rebind.ai.client import AIError, AIOutputTooLong, get_client, parse_call, provider_name
from rebind.ai.heuristic import (
    analyze_blocks, detect_heuristic, find_junk, guess_language,
)
from rebind.ai.outline import chunk_lines, estimate_tokens, first_block_id, last_block_id, outline_lines
from rebind.ai.repair import StructureRejected, repair_structure
from rebind.ai.text import name_case

log = logging.getLogger(__name__)
Progress = Callable[[str, float, str], None]

AIKind = Literal[tuple(k for k in get_args(SectionKind) if k != "cover")]  # type: ignore[valid-type]
MAX_CHUNKS = 8

# --------------------------------------------------------------------------- AI output schema


class AISubheading(BaseModel):
    block_id: int
    level: int


class AISection(BaseModel):
    kind: AIKind
    title: str
    label: str | None
    level: int
    start_block: int
    heading_blocks: list[int]
    subheadings: list[AISubheading]


class AIStructure(BaseModel):
    sections: list[AISection]
    drop_blocks: list[int]
    title_guess: str | None
    authors_guess: list[str]
    language_guess: str | None
    notes: list[str]


SYSTEM_PROMPT = """\
You are an expert ebook production editor. You receive a compact outline of a book that was \
extracted from a messy PDF or a badly converted EPUB, and you reconstruct its real structure so \
it can be rebuilt as a clean, publisher-quality EPUB.

## Outline format
Each line is `id|flags|text`, one per content block in reading order (text cut at 90 chars).
Flags: `f1.6` = font size relative to body text (omitted when ~1.0); `B` bold; `I` italic; \
`C` centred; `R` right-aligned; `h1`..`h6` = original HTML tag (EPUB input); `p12` = page \
(PDF) or spine file (EPUB). `[image]` marks an image block.
A line like `1200-1388|body x189|` stands for 189 ordinary body paragraphs that were collapsed; \
they are real text - never drop them and never start a section inside such a run.

## What to return
- `sections`: every structural division in reading order, each with:
  - `start_block`: id of its first block (normally its first heading line). Sections are \
contiguous: a section ends where the next begins, so do not leave gaps you mean to keep.
  - `kind`: one of halftitle, titlepage, copyright, dedication, epigraph, toc (the book's own \
printed contents page), foreword, preface, introduction, prologue, part, chapter, epilogue, \
afterword, acknowledgments, appendix, notes, glossary, bibliography, index, about-author, other. \
Never `cover`.
  - `label` + `title`: the heading split into a label shown above the title and a clean display \
title. "CHAPTER 1" + "THE BOY WHO LIVED" -> label "Chapter 1", title "The Boy Who Lived". A bare \
number heading ("1", "IV", "ONE") followed by a title line -> label "Chapter 1" etc. If a chapter \
has only a number, use title "Chapter 1" and label null. Prologue/Epilogue/etc. usually have \
label null.
  - `heading_blocks`: ids of the source lines that ARE the heading (label line, title line, \
decorative number). The builder prints label/title itself and skips these blocks.
  - `level`: 1 for top level; chapters inside a part are level 2 (parts are level 1).
  - `subheadings`: headings inside the section (block_id, level 2 or 3) - e.g. bold or larger \
lines that divide a chapter, never the chapter heading itself.
- Front matter pages without a heading (title page, copyright page, dedication, epigraph) are \
still their own sections; start them at their first block, with empty heading_blocks and a \
sensible title ("Copyright", "Dedication", or the book title for the title page). A book title \
appearing twice at the start is usually half-title then title page.
- `drop_blocks`: ids of junk to remove everywhere: watermarks and pirate-site credits \
("OceanofPDF.com", "z-lib.org"), scanner/converter notes, "This page intentionally left blank", \
stray page numbers, running headers/footers repeating the book or chapter title. Lines of the \
printed contents page may go either here or in a `toc` section. Never drop real prose.
- Display titles must be clean: fix ALL CAPS into proper title case (keep acronyms and roman \
numerals), join letter-spaced OCR ("T H E  E N D" -> "The End"), remove trailing page numbers and \
dot leaders, fix obvious OCR splits. Do not invent titles that are not in the book.
- `title_guess` / `authors_guess`: the book's real title and author(s) from the title page \
(properly cased), ignoring junk like "Microsoft Word - final.docx"; `language_guess` as BCP-47.
- `notes`: at most 5 short remarks a human reviewer should know (e.g. "chapter 7 heading was \
missing; inferred from text").
Hints from a rule-based detector may be given; they can be wrong - trust the outline.
"""


# --------------------------------------------------------------------------- public API


def detect_structure(raw: RawBook, *, use_ai: bool = True, progress: Progress | None = None,
                     client: Any | None = None) -> BookStructure:
    """Find sections, junk lines and title/author guesses for `raw`. Never raises on AI failure."""
    p = progress or (lambda *_: None)
    p("structure", 0.05, "Scanning headings")
    heur = repair_structure(raw, detect_heuristic(raw), max_sections=None)
    if not use_ai or not raw.blocks:
        return heur
    client = client or get_client()
    if client is None:
        heur.notes.append("AI unavailable (no API key); used rule-based detection.")
        return heur
    try:
        ai = _detect_ai(raw, client, heur, p)
        # Unambiguous junk (watermarks, repeated web footers, PDF running headers) goes even when
        # the model did not list it: the outline it reads may not show every occurrence.
        ai.drop_blocks = sorted(set(ai.drop_blocks) | find_junk(raw))
        result = repair_structure(raw, ai)
        _fill_missing_guesses(result, heur, raw)
        p("structure", 0.95, f"AI found {len(result.sections)} sections")
        return result
    except (AIError, StructureRejected, ValidationError) as e:
        reason = str(e)
    except Exception as e:  # never let the AI path crash the pipeline
        log.exception("AI structure detection crashed")
        reason = f"unexpected error: {e.__class__.__name__}"
    heur.notes.append(f"AI structure detection failed ({reason}); used rule-based detection.")
    return heur


# --------------------------------------------------------------------------- AI path


def _detect_ai(raw: RawBook, client: Any, heur: BookStructure, p: Progress) -> BookStructure:
    an = analyze_blocks(raw)
    lines = outline_lines(raw, an)
    header = build_header(raw, heur)
    total = estimate_tokens("\n".join(lines))
    budget = 150_000 - estimate_tokens(header)
    while True:
        chunks = chunk_lines(lines, max_tokens=budget)
        try:
            parts = [_ask_chunk(client, header, c, i, len(chunks), p) for i, c in enumerate(chunks)]
            break
        except AIOutputTooLong:
            smaller = max(4000, min(budget, total) // 2)
            if len(chunks) >= MAX_CHUNKS or smaller >= budget or len(lines) < 2:
                raise
            budget = smaller
            p("structure", 0.3, "Answer too long; retrying in smaller parts")
    return merge_chunk_results(parts, chunks)


_PROVIDER_LABELS = {"gemini": "Gemini", "anthropic": "Claude"}


def _ask_chunk(client: Any, header: str, lines: list[str], i: int, total: int,
               p: Progress) -> AIStructure:
    who = _PROVIDER_LABELS.get(provider_name() or "", "the AI")
    p("structure", 0.1 + 0.8 * i / max(total, 1), f"Asking {who} ({i + 1}/{total})"
      if total > 1 else f"Asking {who} to read the book's structure")
    scope = ""
    if total > 1:
        scope = (f"\nThis is part {i + 1} of {total} of the outline (blocks "
                 f"{first_block_id(lines[0])}-{last_block_id(lines[-1])}). Report only sections "
                 f"and junk inside this part; parts overlap slightly at the edges.\n")
    user = f"{header}{scope}\n## Outline\n" + "\n".join(lines)
    return parse_call(client, system=SYSTEM_PROMPT, user=user, output_format=AIStructure)


def build_header(raw: RawBook, heur: BookStructure) -> str:
    """Book facts + source TOC + heuristic hints, prepended to the outline."""
    out = [
        "## Book",
        f"file: {raw.source_name} ({raw.source_format}), {len(raw.blocks)} blocks",
        f"embedded title: {raw.embedded_title!r}; embedded authors: {raw.embedded_authors!r}; "
        f"language: {raw.embedded_language!r}",
    ]
    if raw.source_toc:
        out.append("\n## File's own TOC (may be junk)")
        out += [f"{e.block_id}|L{e.level}|{e.title[:80]}" for e in raw.source_toc[:300]]
    out.append("\n## Rule-based hints (may be wrong)")
    out += [f"{s.start_block}|{s.kind}|{s.label or ''}|{s.title[:60]}" for s in heur.sections[:300]]
    if heur.drop_blocks:
        out.append(f"junk candidates: {heur.drop_blocks[:200]}")
    return "\n".join(out) + "\n"


def merge_chunk_results(parts: list[AIStructure], chunks: list[list[str]]) -> BookStructure:
    """Combine per-chunk answers; each chunk owns blocks from its first non-overlap line on."""
    owned_from = [0] + [_own_start(chunks[k - 1], chunks[k]) for k in range(1, len(chunks))]
    sections: list[Section] = []
    drop: set[int] = set()
    notes: list[str] = []
    title = lang = None
    authors: list[str] = []
    for k, part in enumerate(parts):
        lo = owned_from[k]
        hi = owned_from[k + 1] if k + 1 < len(parts) else float("inf")
        for s in part.sections:
            if lo <= s.start_block < hi:
                sections.append(_to_section(s))
        drop.update(d for d in part.drop_blocks if lo <= d < hi)
        notes += part.notes[:5]
        title = title or part.title_guess
        authors = authors or part.authors_guess
        lang = lang or part.language_guess
    return BookStructure(sections=sections, drop_blocks=sorted(drop), title_guess=title,
                         authors_guess=[name_case(a) for a in authors], language_guess=lang,
                         method="ai", notes=notes)


def _own_start(prev: list[str], cur: list[str]) -> int:
    """First block id of `cur` that is not in `prev` (i.e. after the overlap)."""
    prev_last = last_block_id(prev[-1])
    for line in cur:
        if first_block_id(line) > prev_last:
            return first_block_id(line)
    return prev_last + 1


def _to_section(s: AISection) -> Section:
    return Section(kind=s.kind, title=s.title, label=s.label, level=s.level,
                   start_block=s.start_block, end_block=s.start_block,
                   heading_blocks=list(s.heading_blocks),
                   subheadings=[Subheading(block_id=x.block_id, level=x.level) for x in s.subheadings])


def _fill_missing_guesses(result: BookStructure, heur: BookStructure, raw: RawBook) -> None:
    result.title_guess = result.title_guess or heur.title_guess
    result.authors_guess = result.authors_guess or heur.authors_guess
    result.language_guess = result.language_guess or heur.language_guess or guess_language(raw)
