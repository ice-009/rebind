"""Open Library and Google Books lookups (public, keyless). Every function degrades to [] / None."""

from __future__ import annotations

import html
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

from rebind.models import BookMetadata, MetadataCandidate
from rebind.ai.text import name_case
from rebind.metadata.query import LookupQuery, to_isbn13

log = logging.getLogger(__name__)

USER_AGENT = "Rebind/0.1 (ebook tidy tool)"
TIMEOUT = 8.0
OL_SEARCH = "https://openlibrary.org/search.json"
OL_FIELDS = ("key,title,subtitle,author_name,publisher,first_publish_year,isbn,cover_i,language,"
             "subject,edition_count")
GB_SEARCH = "https://www.googleapis.com/books/v1/volumes"

_LANG3 = {"eng": "en", "fre": "fr", "fra": "fr", "ger": "de", "deu": "de", "spa": "es",
          "ita": "it", "por": "pt", "dut": "nl", "nld": "nl", "rus": "ru", "jpn": "ja",
          "chi": "zh", "zho": "zh", "hin": "hi", "ben": "bn", "swe": "sv", "pol": "pl"}
_BAD_SUBJECT = re.compile(r"accessible|daisy|in library|large type|nyt:|=|lending|overdrive|"
                          r"open library|reading level|award|staff picks|^\d", re.I)


@dataclass
class Hit:
    """A candidate plus source-specific extras that are not part of the shared model."""

    cand: MetadataCandidate
    work_key: str | None = None  # Open Library work key, for a later description fetch
    language_known: bool = False


def make_http(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """httpx client with a generic UA and short timeouts. No personal data in requests."""
    return httpx.Client(timeout=TIMEOUT, follow_redirects=True, transport=transport,
                        headers={"User-Agent": USER_AGENT, "Accept": "application/json"})


class RateLimited(Exception):
    """The service said 429; stop querying it for this book."""


def _get_json(http: httpx.Client, url: str, params: dict | None = None) -> Any | None:
    try:
        r = http.get(url, params=params, headers={"User-Agent": USER_AGENT})
        if r.status_code == 429:
            raise RateLimited(url)
        if r.status_code != 200:
            log.info("lookup %s -> HTTP %s", url, r.status_code)
            return None
        return r.json()
    except (httpx.HTTPError, ValueError) as e:
        log.info("lookup %s failed: %s", url, e)
        return None


def strip_html(s: str | None) -> str | None:
    if not s:
        return None
    s = re.sub(r"(?i)<br\s*/?>|</p>\s*<p[^>]*>", "\n\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s).strip()
    return s or None


def clean_subjects(subjects: list[str], limit: int = 5) -> list[str]:
    out: list[str] = []
    for s in subjects:
        s = s.strip()
        if not s or len(s) > 40 or _BAD_SUBJECT.search(s):
            continue
        s = s[0].upper() + s[1:]
        if s.casefold() not in {x.casefold() for x in out}:
            out.append(s)
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- Open Library


def openlibrary_search(http: httpx.Client, q: LookupQuery) -> list[Hit]:
    try:
        return _openlibrary_search(http, q)
    except RateLimited:
        log.info("openlibrary_search: rate limited")
        return []


def _openlibrary_search(http: httpx.Client, q: LookupQuery) -> list[Hit]:
    attempts: list[dict] = []
    if q.isbn:
        attempts.append({"isbn": q.isbn})
    if q.title:
        if q.authors:
            attempts.append({"title": q.title, "author": q.authors[0]})
        attempts.append({"q": q.title})
    for params in attempts:
        data = _get_json(http, OL_SEARCH, {**params, "fields": OL_FIELDS, "limit": 5})
        docs = (data or {}).get("docs") or []
        if docs:
            return [_ol_candidate(d, from_isbn="isbn" in params, isbn=q.isbn) for d in docs if d.get("title")]
    return []


def _ol_candidate(d: dict, *, from_isbn: bool, isbn: str | None) -> Hit:
    isbns = [to_isbn13(x) for x in d.get("isbn", [])[:200]]
    isbns = [x for x in isbns if x]
    langs = d.get("language") or []
    pubs = d.get("publisher") or []
    meta = BookMetadata(
        title=d["title"],
        subtitle=d.get("subtitle"),
        authors=[name_case(a) for a in d.get("author_name", [])[:6]],
        publisher=pubs[0] if len(pubs) == 1 else None,
        published_date=str(d["first_publish_year"]) if d.get("first_publish_year") else None,
        # a work with hundreds of editions has no single ISBN worth claiming
        isbn=isbn if from_isbn else (isbns[0] if 0 < len(isbns) <= 3 else None),
        language=_LANG3.get(langs[0], "en") if len(langs) == 1 else "en",
        subjects=clean_subjects(d.get("subject") or []),
        source="openlibrary",
    )
    cover = (f"https://covers.openlibrary.org/b/id/{d['cover_i']}-L.jpg?default=false"
             if d.get("cover_i") else None)
    return Hit(MetadataCandidate(metadata=meta, cover_url=cover), work_key=d.get("key"),
               language_known=len(langs) == 1)


def openlibrary_description(http: httpx.Client, work_key: str | None) -> str | None:
    if not work_key or not work_key.startswith("/works/"):
        return None
    try:
        data = _get_json(http, f"https://openlibrary.org{work_key}.json")
    except RateLimited:
        return None
    if not data:
        return None
    desc = data.get("description")
    if isinstance(desc, dict):
        desc = desc.get("value")
    if not isinstance(desc, str):
        return None
    desc = re.split(r"\n-{3,}|\n\*\*\*|\(\[source\]", desc)[0]  # drop OL's trailing link lists
    return strip_html(desc)


# --------------------------------------------------------------------------- Google Books


def googlebooks_search(http: httpx.Client, q: LookupQuery) -> list[Hit]:
    try:
        return _googlebooks_search(http, q)
    except RateLimited:
        log.info("googlebooks_search: rate limited")
        return []


def _googlebooks_search(http: httpx.Client, q: LookupQuery) -> list[Hit]:
    attempts: list[str] = []
    if q.isbn:
        attempts.append(f"isbn:{q.isbn}")
    if q.title:
        if q.authors:
            attempts.append(f"intitle:{q.title} inauthor:{q.authors[0]}")
        attempts.append(q.title)
    for query in attempts:
        params = {"q": query, "maxResults": 8, "printType": "books"}
        if os.environ.get("GOOGLE_BOOKS_API_KEY"):  # optional: the keyless quota is shared
            params["key"] = os.environ["GOOGLE_BOOKS_API_KEY"]
        data = _get_json(http, GB_SEARCH, params)
        items = (data or {}).get("items") or []
        out = [_gb_candidate(it) for it in items if (it.get("volumeInfo") or {}).get("title")]
        if out:
            return out
    return []


def _gb_candidate(item: dict) -> Hit:
    v = item.get("volumeInfo") or {}
    ids = {i.get("type"): i.get("identifier") for i in v.get("industryIdentifiers") or []}
    isbn = to_isbn13(ids.get("ISBN_13")) or to_isbn13(ids.get("ISBN_10"))
    meta = BookMetadata(
        title=v["title"],
        subtitle=v.get("subtitle"),
        authors=[name_case(a) for a in v.get("authors", [])[:6]],
        publisher=v.get("publisher"),
        published_date=v.get("publishedDate"),
        isbn=isbn,
        language=(v.get("language") or "en").split("-")[0] if v.get("language") else "en",
        description=strip_html(v.get("description")),
        subjects=clean_subjects(v.get("categories") or []),
        source="googlebooks",
    )
    cand = MetadataCandidate(metadata=meta, cover_url=googlebooks_cover_url(v.get("imageLinks") or {}))
    return Hit(cand, language_known=bool(v.get("language")))


def googlebooks_cover_url(links: dict) -> str | None:
    """Pick the largest image link and ask for a bigger zoom when only a thumbnail exists."""
    for key in ("extraLarge", "large", "medium", "small", "thumbnail", "smallThumbnail"):
        url = links.get(key)
        if url:
            url = url.replace("http://", "https://").replace("&edge=curl", "")
            if key in ("thumbnail", "smallThumbnail"):
                url = re.sub(r"zoom=\d", "zoom=0", url)  # tried first; download falls back
            return url
    return None


def cover_url_variants(url: str) -> list[str]:
    """Google cover URLs to try, biggest first (zoom=0 sometimes 404s or is a placeholder)."""
    if "books.google" not in url and "googleapis" not in url and "googleusercontent" not in url:
        return [url]
    out = [url]
    for z in ("zoom=0", "zoom=3", "zoom=2", "zoom=1"):
        alt = re.sub(r"zoom=\d", z, url)
        if alt not in out:
            out.append(alt)
    return out
