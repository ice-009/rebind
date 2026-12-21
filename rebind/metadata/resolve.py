"""Stage 3: official metadata + cover. Guesses -> online lookup -> merge -> cover."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import httpx
from pydantic import BaseModel

from rebind.models import BookMetadata, BookStructure, MetadataCandidate, RawBook
from rebind.ai.client import AIError, get_client, parse_call
from rebind.ai.text import clean_display_title, fold, name_case
from rebind.cover import download_cover, generate_cover, normalize_cover_file
from rebind.metadata.query import LookupQuery, build_query, split_subtitle
from rebind.metadata.scoring import GOOD_MATCH, score_candidate, title_similarity
from rebind.metadata.sources import (
    Hit, cover_url_variants, googlebooks_search, make_http, openlibrary_description,
    openlibrary_search,
)

log = logging.getLogger(__name__)
AMBIGUOUS = 0.45  # between this and GOOD_MATCH, let the AI pick if available


def resolve(raw: RawBook, structure: BookStructure, workdir: str, *, online: bool = True,
            use_ai: bool = True, client: Any | None = None, http: httpx.Client | None = None,
            ) -> tuple[BookMetadata, list[MetadataCandidate]]:
    """Best metadata for the book plus all lookup candidates (best first). Never raises on
    network/AI trouble. `online=False` makes no network calls at all (incl. the AI);
    `use_ai=False` keeps the online lookup but never asks the AI (no candidate pick, no blurb)."""
    q = build_query(raw, structure)
    meta = base_metadata(raw, structure, q)
    hits: list[Hit] = []
    own_http = online and http is None
    if online:
        http = http or make_http()
    try:
        if online:
            hits = lookup(http, q)
            if not use_ai:
                client = None
            elif client is None:
                client = get_client()
            best = choose_best(hits, q, raw, client, meta)
            if best is not None:
                meta = merge(meta, best, hits, http)
            if not meta.description and client is not None:
                meta.description = ai_description(client, raw, meta)
        meta = attach_cover(meta, hits, raw, workdir, online=online, http=http)
    finally:
        if own_http and http is not None:
            http.close()
    return meta, [h.cand for h in hits]


# --------------------------------------------------------------------------- guesses


def base_metadata(raw: RawBook, structure: BookStructure, q: LookupQuery) -> BookMetadata:
    """What we know without going online."""
    title, subtitle = split_subtitle(q.title or "Untitled")
    from_ai = structure.method == "ai" and q.title_from == "structure"
    return BookMetadata(
        title=clean_display_title(title) or "Untitled",
        subtitle=subtitle,
        authors=[name_case(a) for a in q.authors],
        isbn=q.isbn,
        language=(structure.language_guess or raw.embedded_language or "en").replace("_", "-"),
        source="ai" if from_ai else "embedded",
        confidence=0.0,
    )


# --------------------------------------------------------------------------- lookup


def lookup(http: httpx.Client, q: LookupQuery) -> list[Hit]:
    """Query both services; score and sort candidates (best first)."""
    if not q.title and not q.isbn:
        return []
    hits: list[Hit] = []
    for search in (openlibrary_search, googlebooks_search):
        try:
            hits += search(http, q)
        except Exception as e:  # a service changing its JSON must not break the pipeline
            log.warning("%s failed: %s", search.__name__, e)
    for h in hits:
        h.cand.score = score_candidate(q, h.cand.metadata)
        h.cand.metadata.confidence = h.cand.score
    hits.sort(key=lambda h: (h.cand.score, bool(h.cand.cover_url),
                             bool(h.cand.metadata.description)), reverse=True)
    return hits


class AIPick(BaseModel):
    choice: int  # index into the candidate list, or -1 if none is this book
    reason: str


def choose_best(hits: list[Hit], q: LookupQuery, raw: RawBook, client: Any | None,
                meta: BookMetadata) -> Hit | None:
    if not hits:
        return None
    top = hits[0]
    if top.cand.score >= GOOD_MATCH:
        return top
    if client is None or top.cand.score < AMBIGUOUS:
        return None
    try:  # ambiguous: ask the AI which candidate (if any) is this book
        pick = parse_call(client, system=PICK_SYSTEM, user=_pick_prompt(hits[:8], raw, meta),
                          output_format=AIPick, max_tokens=2000, effort="low")
    except AIError as e:
        log.info("AI candidate pick failed: %s", e)
        return None
    if 0 <= pick.choice < min(len(hits), 8):
        chosen = hits[pick.choice]
        chosen.cand.score = max(chosen.cand.score, GOOD_MATCH)
        chosen.cand.metadata.confidence = chosen.cand.score
        return chosen
    return None


PICK_SYSTEM = (
    "You match an ebook to a library catalogue record. Given the book's opening text, its guessed "
    "title/author and numbered candidate records, return the index of the record describing the "
    "same work (any edition is fine), or -1 if none clearly does. Never guess: a wrong match is "
    "worse than none."
)


def _opening_text(raw: RawBook, limit: int = 4000) -> str:
    out, size = [], 0
    for b in raw.blocks:
        if b.kind == "text" and b.text.strip():
            out.append(b.text.strip())
            size += len(b.text)
            if size > limit:
                break
    return "\n".join(out)[:limit]


def _pick_prompt(hits: list[Hit], raw: RawBook, meta: BookMetadata) -> str:
    lines = [f"Guessed title: {meta.title}", f"Guessed authors: {', '.join(meta.authors) or '?'}",
             f"File name: {raw.source_name}", "", "Candidates:"]
    for i, h in enumerate(hits):
        m = h.cand.metadata
        lines.append(f"[{i}] {m.title}{': ' + m.subtitle if m.subtitle else ''} | "
                     f"{', '.join(m.authors)} | {m.published_date or ''} | {m.publisher or ''} | "
                     f"{(m.description or '')[:200]}")
    lines += ["", "Opening text of the ebook:", _opening_text(raw)]
    return "\n".join(lines)


# --------------------------------------------------------------------------- merge


def merge(base: BookMetadata, best: Hit, hits: list[Hit], http: httpx.Client | None) -> BookMetadata:
    """Official title/authors from `best`; other fields filled from records of the same work."""
    b = best.cand.metadata
    same = [h for h in hits if h is best or _same_work(b, h.cand.metadata)]
    meta = base.model_copy(deep=True)
    meta.title = clean_display_title(b.title) or b.title  # fixes all-lowercase records
    meta.subtitle = b.subtitle or (base.subtitle if title_similarity(base.title, b.title) > 0.9 else None)
    meta.authors = b.authors or base.authors
    if base.authors and b.authors and not _name_words(base.authors[:1]) & _name_words(b.authors):
        # Catalogue records (even exact-ISBN ones) sometimes credit the wrong lead author; the
        # file itself names its authors, so keep them when the record leaves out the first one.
        meta.authors = base.authors
    meta.source = b.source
    meta.confidence = best.cand.score
    ol = [h for h in same if h.cand.metadata.source == "openlibrary"]
    gb = [h for h in same if h.cand.metadata.source == "googlebooks"]
    meta.publisher = _first(h.cand.metadata.publisher for h in gb + ol)
    ol_year = _first(h.cand.metadata.published_date for h in ol)
    meta.published_date = ol_year or _first(h.cand.metadata.published_date for h in gb)
    meta.isbn = base.isbn or _first(h.cand.metadata.isbn for h in [best] + gb + ol)
    meta.description = _first(h.cand.metadata.description for h in gb)
    if not meta.description and http is not None:
        for h in ol[:2]:
            meta.description = openlibrary_description(http, h.work_key)
            if meta.description:
                break
    subjects: list[str] = []
    for h in gb + ol:
        for s in h.cand.metadata.subjects:
            if s.casefold() not in {x.casefold() for x in subjects}:
                subjects.append(s)
    meta.subjects = subjects[:5]
    if not base.language or base.language == "en":
        lang = _first(h.cand.metadata.language for h in same if h.language_known)
        meta.language = lang or base.language or "en"
    return meta


def _same_work(a: BookMetadata, b: BookMetadata) -> bool:
    if b.confidence < GOOD_MATCH - 0.1:
        return False
    return title_similarity(a.title, b.title) >= 0.8 and (
        not a.authors or not b.authors or bool(_surnames(a.authors) & _surnames(b.authors)))


def _surnames(authors: list[str]) -> set[str]:
    return {fold(x).split()[-1] for x in authors if fold(x)}


def _name_words(authors: list[str]) -> set[str]:
    """Every name word longer than an initial: 'Carnegie, Dale' and 'Dale Carnegie' overlap."""
    return {w for x in authors for w in re.split(r"[^\w]+", fold(x)) if len(w) > 2}


def _first(values):
    for v in values:
        if v:
            return v
    return None


# --------------------------------------------------------------------------- AI description


class AIBlurb(BaseModel):
    description: str | None


BLURB_SYSTEM = (
    "You write short, neutral back-cover descriptions for ebooks. Use ONLY what the supplied "
    "opening text shows: no invented plot points, awards, dates, publishers or ISBNs. 2-3 "
    "sentences, no spoilers. If the text is too thin to say anything true, return null."
)


def ai_description(client: Any, raw: RawBook, meta: BookMetadata) -> str | None:
    user = (f"Title: {meta.title}\nAuthors: {', '.join(meta.authors) or 'unknown'}\n\n"
            f"Opening text:\n{_opening_text(raw, 8000)}")
    try:
        out = parse_call(client, system=BLURB_SYSTEM, user=user, output_format=AIBlurb,
                         max_tokens=2000, effort="low")
    except AIError as e:
        log.info("AI description failed: %s", e)
        return None
    return (out.description or "").strip() or None


# --------------------------------------------------------------------------- cover


def attach_cover(meta: BookMetadata, hits: list[Hit], raw: RawBook, workdir: str, *,
                 online: bool, http: httpx.Client | None) -> BookMetadata:
    """Online cover of the matched work -> embedded cover -> generated cover."""
    if online and meta.confidence >= GOOD_MATCH:
        ref = BookMetadata(title=meta.title, authors=meta.authors, confidence=1.0)
        for h in hits:
            m = h.cand.metadata
            if not h.cand.cover_url or not (_same_work(ref, m) or m.confidence >= GOOD_MATCH and
                                            title_similarity(meta.title, m.title) >= 0.8):
                continue
            for url in cover_url_variants(h.cand.cover_url):
                path = download_cover(url, workdir, http=http)
                if path:
                    meta.cover_path, meta.cover_source = path, m.source
                    return meta
    if raw.embedded_cover and os.path.exists(raw.embedded_cover):
        path = normalize_cover_file(raw.embedded_cover, workdir)
        if path:
            meta.cover_path, meta.cover_source = path, "embedded"
            return meta
    meta.cover_path = generate_cover(meta, workdir)
    meta.cover_source = "generated"
    return meta
