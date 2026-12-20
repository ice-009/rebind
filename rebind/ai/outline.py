"""Compact, line-per-block "outline view" of a book for the AI structure detector.

Each block becomes `id|flags|text[:90]`. In long books, runs of ordinary body paragraphs are
collapsed to `1200-1388|body x189` so a whole novel fits in one request.
"""

from __future__ import annotations

import re

from rebind.models import Block, RawBook
from rebind.ai.heuristic import JUNK_RE, PAGE_NUM_RE, Analysis

TEXT_WIDTH = 90
FULL_HEAD = 40  # first blocks always shown in full (title page, copyright...)
COLLAPSE_ABOVE = 400  # books with more blocks get body runs collapsed
CHARS_PER_TOKEN = 3.2
MAX_CHUNK_TOKENS = 150_000


def block_flags(b: Block) -> str:
    f = []
    if b.font_ratio is not None and abs(b.font_ratio - 1.0) >= 0.05:
        f.append(f"f{b.font_ratio:.1f}")
    if b.bold:
        f.append("B")
    if b.italic:
        f.append("I")
    if b.align == "center":
        f.append("C")
    elif b.align == "right":
        f.append("R")
    tag = (b.source_tag or "").lower()
    if tag and tag not in ("p", "div", "span", "body", "section"):
        f.append(tag)
    if b.page is not None:
        f.append(f"p{b.page}")
    return " ".join(f)


def block_line(b: Block) -> str:
    if b.kind == "image":
        return f"{b.id}|{block_flags(b)}|[image{': ' + b.alt[:60] if b.alt else ''}]"
    text = re.sub(r"\s+", " ", b.text).strip().replace("|", "/")
    if len(text) > TEXT_WIDTH:
        text = text[:TEXT_WIDTH] + "…"
    return f"{b.id}|{block_flags(b)}|{text}"


def _interesting(raw: RawBook, an: Analysis) -> list[bool]:
    n = len(raw.blocks)
    keep = [False] * n
    for b in raw.blocks:
        t = b.text.strip()
        if (b.id < FULL_HEAD or b.kind == "image" or an.scores.get(b.id, 0) >= 2
                or b.id in an.junk or JUNK_RE.search(t) or PAGE_NUM_RE.match(t)
                or (len(t) < 40 and not re.search(r"[.!?,;\"”’]$", t))):
            keep[b.id] = True
    if an.toc_range:
        for i in range(an.toc_range[0], an.toc_range[1] + 1):
            keep[i] = True
    # context: one block on each side of a likely heading
    for bid, s in an.scores.items():
        if s >= 3:
            for j in (bid - 1, bid + 1, bid + 2):
                if 0 <= j < n:
                    keep[j] = True
    return keep


def outline_lines(raw: RawBook, an: Analysis) -> list[str]:
    """One line per block (or per collapsed run of body paragraphs)."""
    if len(raw.blocks) <= COLLAPSE_ABOVE:
        return [block_line(b) for b in raw.blocks]
    keep = _interesting(raw, an)
    lines: list[str] = []
    run: list[Block] = []

    def flush():
        if len(run) >= 3:
            lines.append(f"{run[0].id}-{run[-1].id}|body x{len(run)}|")
        else:
            lines.extend(block_line(b) for b in run)
        run.clear()

    for b in raw.blocks:
        if keep[b.id]:
            flush()
            lines.append(block_line(b))
        else:
            run.append(b)
    flush()
    return lines


def estimate_tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN) + 1


def chunk_lines(lines: list[str], max_tokens: int = MAX_CHUNK_TOKENS,
                overlap: int = 40) -> list[list[str]]:
    """Split outline lines into chunks under max_tokens, each sharing `overlap` lines with the
    previous chunk so headings at a boundary are seen with context."""
    budget = int(max_tokens * CHARS_PER_TOKEN)
    chunks: list[list[str]] = []
    cur: list[str] = []
    size = 0
    for line in lines:
        if cur and size + len(line) + 1 > budget:
            chunks.append(cur)
            cur = cur[-overlap:] if overlap < len(cur) else []
            size = sum(len(x) + 1 for x in cur)
        cur.append(line)
        size += len(line) + 1
    if cur:
        chunks.append(cur)
    return chunks


def first_block_id(line: str) -> int:
    return int(re.match(r"(\d+)", line).group(1))


def last_block_id(line: str) -> int:
    m = re.match(r"(\d+)(?:-(\d+))?", line)
    return int(m.group(2) or m.group(1))
