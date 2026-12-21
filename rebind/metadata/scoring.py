"""Fuzzy title/author matching between what we guessed and what a lookup returned."""

from __future__ import annotations

from difflib import SequenceMatcher

from rebind.models import BookMetadata
from rebind.ai.text import fold
from rebind.metadata.query import LookupQuery

GOOD_MATCH = 0.72  # at or above: trust the online record's title/authors/cover

_STOP = {"the", "a", "an", "of", "and", "novel", "book"}


def _tokens(s: str) -> set[str]:
    return {t for t in fold(s).split() if t not in _STOP} or set(fold(s).split())


def title_similarity(query: str, title: str, subtitle: str | None = None) -> float:
    q = fold(query)
    if not q or not title:
        return 0.0
    full = f"{title} {subtitle}" if subtitle else title
    ratio = max(SequenceMatcher(None, q, fold(title)).ratio(),
                SequenceMatcher(None, q, fold(full)).ratio())
    qt, tt = _tokens(query), _tokens(title)
    if qt and tt:
        recall = len(qt & _tokens(full)) / len(qt)  # query words found in title+subtitle
        precision = len(qt & tt) / len(tt)  # main-title words that the query explains
        ratio = max(ratio, 0.5 * recall + 0.5 * precision)
    return round(ratio, 3)


def _author_pair(a: str, b: str) -> float:
    fa, fb = fold(a).split(), fold(b).split()
    if not fa or not fb:
        return 0.0
    if fa[-1] == fb[-1]:  # same surname
        return 1.0 if fa[0][:1] == fb[0][:1] else 0.85
    return SequenceMatcher(None, " ".join(fa), " ".join(fb)).ratio()


def author_similarity(query: list[str], authors: list[str]) -> float | None:
    """None when we have no author to compare against."""
    if not query:
        return None
    if not authors:
        return 0.0
    return max(_author_pair(a, b) for a in query for b in authors)


def score_candidate(q: LookupQuery, meta: BookMetadata) -> float:
    if q.isbn and meta.isbn and q.isbn == meta.isbn:
        return 0.98
    t = title_similarity(q.title or "", meta.title, meta.subtitle)
    a = author_similarity(q.authors, meta.authors)
    score = t * 0.85 if a is None else 0.6 * t + 0.4 * a
    if a is None and len(_tokens(meta.title)) <= 1:
        score = min(score, 0.6)  # "Changes" with no author to check could be any book
    if t < 0.5:
        score = min(score, t)
    return round(score, 3)
