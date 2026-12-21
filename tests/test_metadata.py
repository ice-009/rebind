"""Metadata resolution with mocked Open Library / Google Books (httpx.MockTransport)."""

from __future__ import annotations

import io
import json
import random
import types

import httpx
import pytest
from PIL import Image

from rebind.models import Block, BookStructure, RawBook
from rebind.metadata import resolve
from rebind.metadata.query import (
    build_query, clean_title_string, isbn_valid, title_from_filename, to_isbn13,
)
from rebind.metadata.scoring import GOOD_MATCH, score_candidate, title_similarity
from rebind.metadata.query import LookupQuery
from rebind.metadata.sources import googlebooks_cover_url, strip_html
from rebind.models import BookMetadata
from rebind.ai.text import looks_like_junk_title


def image_bytes(w=400, h=600, fmt="JPEG", noisy=True) -> bytes:
    img = Image.new("RGB", (w, h), (120, 30, 40))
    if noisy:
        rnd = random.Random(1)
        px = img.load()
        for _ in range(4000):
            px[rnd.randrange(w), rnd.randrange(h)] = (rnd.randrange(256),) * 3
    buf = io.BytesIO()
    img.save(buf, fmt)
    return buf.getvalue()


OL_SEARCH = {"numFound": 2, "docs": [
    {"key": "/works/OL17930368W", "title": "Atomic Habits",
     "subtitle": "An Easy & Proven Way to Build Good Habits & Break Bad Ones",
     "author_name": ["James Clear"], "first_publish_year": 2016,
     "isbn": ["0735211299", "9780735211292", "9781847941831", "1847941834"],
     "cover_i": 12539702, "language": ["eng"],
     "subject": ["Habit", "Accessible book", "Protected DAISY", "Behavior modification",
                 "nyt:advice=2019-01-06", "Self-help"],
     "publisher": ["Avery", "Random House Business"], "edition_count": 40},
    {"key": "/works/OL1W", "title": "Atomic Habits Journal", "author_name": ["Some Body"],
     "first_publish_year": 2021, "cover_i": 1},
]}
OL_WORK = {"description": {"type": "/type/text",
                           "value": "Tiny changes, remarkable results.\n----------\nSee also: [x](y)"}}
GB_SEARCH = {"totalItems": 1, "items": [{"id": "XfFvDwAAQBAJ", "volumeInfo": {
    "title": "Atomic Habits", "subtitle": "An Easy & Proven Way to Build Good Habits & Break Bad Ones",
    "authors": ["James Clear"], "publisher": "Penguin", "publishedDate": "2018-10-16",
    "description": "<p><b>The #1 bestseller.</b> No matter your goals,<br>Atomic Habits &amp; more.</p>",
    "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9780735211292"},
                            {"type": "ISBN_10", "identifier": "0735211299"}],
    "categories": ["Self-Help"], "language": "en",
    "imageLinks": {"thumbnail": "http://books.google.com/books/content?id=XfFvDwAAQBAJ&printsec="
                                "frontcover&img=1&zoom=1&edge=curl&source=gbs_api"}}}]}


class Recorder:
    """MockTransport handler that records requests and serves canned responses."""

    def __init__(self, *, google=GB_SEARCH, ol=OL_SEARCH, cover_ok=True):
        self.requests: list[httpx.Request] = []
        self.google, self.ol, self.cover_ok = google, ol, cover_ok

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        url = str(req.url)
        if "openlibrary.org/search.json" in url:
            return httpx.Response(200, json=self.ol)
        if "openlibrary.org/works/" in url:
            return httpx.Response(200, json=OL_WORK)
        if "googleapis.com/books" in url:
            return httpx.Response(200, json=self.google)
        if "covers.openlibrary.org" in url or "books.google.com" in url:
            if not self.cover_ok:
                return httpx.Response(404)
            return httpx.Response(200, content=image_bytes(), headers={"content-type": "image/jpeg"})
        return httpx.Response(404)


def http_for(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def junk_raw(**kw) -> RawBook:
    blocks = [Block(id=0, text="Introduction", font_ratio=1.6),
              Block(id=1, text="The fate of British Cycling changed one day in 2003.")]
    base = dict(source_format="pdf", source_name="Microsoft Word - atomic habits final.pdf",
                blocks=blocks, embedded_title="Microsoft Word - atomic habits final",
                embedded_authors=["Administrator"])
    base.update(kw)
    return RawBook(**base)


def structure(**kw) -> BookStructure:
    return BookStructure(sections=[], **kw)


# --------------------------------------------------------------------------- cleaning


@pytest.mark.parametrize("raw_title,expected", [
    ("Microsoft Word - atomic habits final", "Atomic Habits"),
    ("Microsoft Word - final.docx", ""),
    ("Atomic_Habits_James_Clear (z-lib.org)", "Atomic Habits James Clear"),
    ("OceanofPDF.com_The_Hobbit", "The Hobbit"),
    ("The Hobbit (2012) [retail epub]", "The Hobbit"),
    ("Sapiens.A.Brief.History", "Sapiens A Brief History"),
    ("1984", ""),  # digits only: no letters, treated as junk by the cleaner
])
def test_clean_title_string(raw_title, expected):
    assert clean_title_string(raw_title) == expected


def test_title_from_filename_and_junk_detection():
    assert title_from_filename("/x/y/Dune_-_Frank_Herbert (Z-Library).pdf") == "Dune - Frank Herbert"
    assert looks_like_junk_title("Microsoft Word - x.doc")
    assert looks_like_junk_title("untitled")
    assert not looks_like_junk_title("Pride and Prejudice")


def test_isbn_helpers():
    assert isbn_valid("978-0-306-40615-7") and not isbn_valid("978-0-306-40615-8")
    assert to_isbn13("0-306-40615-2") == "9780306406157"
    assert to_isbn13("080442957X") == "9780804429573"


def test_query_prefers_good_guess_then_salvages_junk():
    q = build_query(junk_raw(), structure())
    assert (q.title, q.authors, q.title_from) == ("Atomic Habits", [], "embedded")
    q = build_query(junk_raw(), structure(title_guess="Atomic Habits", authors_guess=["james clear"]))
    assert (q.title, q.authors, q.title_from) == ("Atomic Habits", ["James Clear"], "structure")
    raw = junk_raw(blocks=[Block(id=0, text="ISBN: 978-0-306-40615-7")])
    assert build_query(raw, structure()).isbn == "9780306406157"


# --------------------------------------------------------------------------- scoring


def test_scoring():
    q = LookupQuery(title="atomic habits", authors=["James Clear"])
    good = BookMetadata(title="Atomic Habits", subtitle="An Easy Way", authors=["James Clear"])
    other = BookMetadata(title="Atomic Habits Journal", authors=["Some Body"])
    wrong = BookMetadata(title="The Power of Habit", authors=["Charles Duhigg"])
    assert score_candidate(q, good) >= 0.95
    assert score_candidate(q, other) < GOOD_MATCH
    assert score_candidate(q, wrong) < 0.5
    assert title_similarity("pride and prejudice", "Pride & Prejudice") > 0.9
    q_isbn = LookupQuery(title="x", isbn="9780735211292")
    assert score_candidate(q_isbn, BookMetadata(title="Atomic Habits", isbn="9780735211292")) > 0.95


def test_html_and_cover_url_helpers():
    assert strip_html("<p>A &amp; B<br>C</p>") == "A & B\n\nC"
    url = googlebooks_cover_url({"thumbnail": "http://books.google.com/x?id=1&zoom=1&edge=curl"})
    assert url == "https://books.google.com/x?id=1&zoom=0"


# --------------------------------------------------------------------------- resolve


def test_resolve_online_merges_sources(tmp_path):
    rec = Recorder()
    meta, cands = resolve(junk_raw(), structure(), str(tmp_path), http=http_for(rec), client=None)
    assert meta.title == "Atomic Habits"
    assert meta.subtitle.startswith("An Easy & Proven Way")
    assert meta.authors == ["James Clear"]
    assert meta.publisher == "Penguin"  # Google preferred (OL lists many)
    assert meta.published_date == "2016"  # first publication from OL
    assert meta.isbn == "9780735211292"
    assert meta.description == "The #1 bestseller. No matter your goals,\n\nAtomic Habits & more."
    assert "Accessible book" not in meta.subjects and "Habit" in meta.subjects
    assert meta.source in ("openlibrary", "googlebooks") and meta.confidence >= GOOD_MATCH
    assert meta.cover_source in ("openlibrary", "googlebooks")
    assert Image.open(meta.cover_path).size == (400, 600)
    assert cands[0].score >= cands[-1].score and len(cands) == 3
    # generic UA, no personal data
    for r in rec.requests:
        assert r.headers["user-agent"] == "Rebind/0.1 (ebook tidy tool)"


def test_resolve_uses_ol_description_when_google_has_none(tmp_path):
    rec = Recorder(google={"totalItems": 0})
    meta, _ = resolve(junk_raw(), structure(), str(tmp_path), http=http_for(rec))
    assert meta.description == "Tiny changes, remarkable results."
    assert meta.cover_source == "openlibrary"


def test_offline_makes_no_requests(tmp_path):
    def boom(req):
        raise AssertionError(f"network call in offline mode: {req.url}")

    meta, cands = resolve(junk_raw(), structure(authors_guess=["james clear"]), str(tmp_path),
                          online=False, http=http_for(boom), client=object())
    assert cands == []
    assert (meta.title, meta.authors, meta.source) == ("Atomic Habits", ["James Clear"], "embedded")
    assert meta.cover_source == "generated"
    assert Image.open(meta.cover_path).size == (1600, 2560)


def test_network_failure_degrades(tmp_path):
    def down(req):
        raise httpx.ConnectError("no route", request=req)

    meta, cands = resolve(junk_raw(), structure(), str(tmp_path), http=http_for(down))
    assert cands == [] and meta.title == "Atomic Habits" and meta.cover_source == "generated"


def test_rate_limited_google_is_skipped(tmp_path):
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if "googleapis" in str(req.url):
            return httpx.Response(429, json={"error": {"code": 429}})
        return Recorder()(req)

    meta, _ = resolve(junk_raw(), structure(), str(tmp_path), http=http_for(handler))
    assert sum("googleapis" in c for c in calls) == 1
    assert meta.title == "Atomic Habits" and meta.source == "openlibrary"


def test_poor_match_keeps_guess_and_ai_source(tmp_path):
    ol = {"docs": [{"key": "/works/X", "title": "Something Else Entirely", "author_name": ["Z"],
                    "cover_i": 5}]}
    st = structure(title_guess="The Silent River", authors_guess=["Ada Fairweather"], method="ai")
    raw = junk_raw(embedded_title=None)
    meta, cands = resolve(raw, st, str(tmp_path), http=http_for(Recorder(ol=ol, google={})))
    assert meta.title == "The Silent River" and meta.source == "ai" and meta.confidence == 0.0
    assert meta.cover_source == "generated"  # never use a cover from a non-matching record
    assert cands and cands[0].score < GOOD_MATCH


def test_embedded_cover_used_when_no_match_and_logo_rejected(tmp_path):
    cover = tmp_path / "c.png"
    cover.write_bytes(image_bytes(500, 800, "PNG"))
    logo = tmp_path / "logo.png"
    logo.write_bytes(image_bytes(202, 225, "PNG"))
    meta, _ = resolve(junk_raw(embedded_cover=str(cover)), structure(), str(tmp_path), online=False)
    assert meta.cover_source == "embedded" and Image.open(meta.cover_path).mode == "RGB"
    meta, _ = resolve(junk_raw(embedded_cover=str(logo)), structure(), str(tmp_path), online=False)
    assert meta.cover_source == "generated"


def test_placeholder_online_cover_falls_back(tmp_path):
    class Blank(Recorder):
        def __call__(self, req):
            if "covers.openlibrary.org" in str(req.url) or "books.google.com" in str(req.url):
                return httpx.Response(200, content=image_bytes(noisy=False))
            return super().__call__(req)

    meta, _ = resolve(junk_raw(), structure(), str(tmp_path), http=http_for(Blank()))
    assert meta.title == "Atomic Habits" and meta.cover_source == "generated"


def test_ai_picks_ambiguous_candidate_and_writes_blurb(tmp_path):
    from rebind.metadata import resolve as R

    ol = {"docs": [{"key": "X", "title": "River of Silence", "author_name": ["A. Fairweather"]}]}
    calls = []

    def parse(**kw):
        calls.append(kw)
        fmt = kw["output_format"]
        parsed = fmt(choice=0, reason="same author") if fmt.__name__ == "AIPick" else fmt(
            description="A miller watches a river rise.")
        return types.SimpleNamespace(stop_reason="end_turn", parsed_output=parsed)

    client = types.SimpleNamespace(messages=types.SimpleNamespace(parse=parse))
    st = structure(title_guess="The Silent River", authors_guess=["Ada Fairweather"])
    meta, _ = R(junk_raw(embedded_title=None), st, str(tmp_path),
                http=http_for(Recorder(ol=ol, google={}, cover_ok=False)), client=client)
    assert meta.title == "River of Silence" and meta.confidence >= GOOD_MATCH
    assert meta.description == "A miller watches a river rise."
    assert [c["output_format"].__name__ for c in calls] == ["AIPick", "AIBlurb"]
    assert all("temperature" not in c for c in calls)
    assert "River of Silence" in json.dumps(calls[0]["messages"])


def test_no_ai_never_asks_the_ai(tmp_path, monkeypatch):
    """--no-ai / the web's AI toggle must keep the AI out of the metadata stage too."""
    import sys

    R = sys.modules["rebind.metadata.resolve"]  # the package re-exports the function by this name

    def boom(*a, **k):
        raise AssertionError("AI used although use_ai=False")

    monkeypatch.setattr(R, "get_client", boom)
    monkeypatch.setattr(R, "parse_call", boom)
    rec = Recorder(google={"totalItems": 0})
    meta, cands = resolve(junk_raw(), structure(), str(tmp_path), http=http_for(rec),
                          use_ai=False)
    assert meta.title == "Atomic Habits" and cands  # the online lookup still ran


def test_pipeline_passes_use_ai_to_metadata(tmp_path, monkeypatch):
    from rebind import ingest, metadata, pipeline
    from rebind.ai import structure as S

    seen = {}
    monkeypatch.setattr(ingest, "load", lambda path, wd, source_name=None: junk_raw())
    monkeypatch.setattr(S, "detect_structure", lambda raw, use_ai=True, progress=None: structure())
    monkeypatch.setattr(metadata, "resolve",
                        lambda raw, st, wd, online=True, use_ai=True: seen.update(use_ai=use_ai)
                        or (BookMetadata(title="x"), []))
    pipeline.analyze("x.pdf", str(tmp_path), use_ai=False, online=True)
    assert seen == {"use_ai": False}


def test_exact_isbn_record_with_wrong_lead_author_keeps_file_authors(tmp_path):
    """A catalogue record found by the book's own ISBN once credited a different lead author."""
    ol = {"numFound": 1, "docs": [{"key": "/works/OL2W", "title": "Atomic Habits",
                                   "author_name": ["Someone Else", "Ann Coauthor"],
                                   "isbn": ["9780735211292"]}]}
    raw = junk_raw(embedded_authors=["James Clear", "Ann Coauthor"], embedded_isbn="9780735211292")
    meta, _ = resolve(raw, structure(), str(tmp_path), use_ai=False,
                      http=http_for(Recorder(ol=ol, google={"totalItems": 0})))
    assert meta.source == "openlibrary" and meta.isbn == "9780735211292"
    assert meta.authors == ["James Clear", "Ann Coauthor"]


def test_one_word_title_without_author_is_not_a_good_match():
    q = LookupQuery(title="Changes", authors=[], isbn=None, title_from="structure")
    assert score_candidate(q, BookMetadata(title="Changes", authors=["Jim Butcher"])) < GOOD_MATCH
    q2 = LookupQuery(title="Atomic Habits", authors=[], isbn=None, title_from="structure")
    assert score_candidate(q2, BookMetadata(title="Atomic Habits")) >= GOOD_MATCH


def test_inverted_file_author_still_matches_record(tmp_path):
    ol = {"numFound": 1, "docs": [{"key": "/works/OL3W", "title": "Atomic Habits",
                                   "author_name": ["James Clear"], "isbn": ["9780735211292"]}]}
    raw = junk_raw(embedded_authors=["Clear, James"], embedded_isbn="9780735211292")
    meta, _ = resolve(raw, structure(), str(tmp_path), use_ai=False,
                      http=http_for(Recorder(ol=ol, google={"totalItems": 0})))
    assert meta.authors == ["James Clear"]
