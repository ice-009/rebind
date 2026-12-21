"""Structure detection: heuristic, repair, AI path with a mocked client."""

from __future__ import annotations

import types

import anthropic
import httpx2
import pytest

from rebind.models import Block, BookStructure, RawBook, Section, TocEntry
from rebind.ai import structure as S
from rebind.ai.heuristic import source_toc_trustworthy
from rebind.ai.outline import chunk_lines, outline_lines
from rebind.ai.heuristic import analyze_blocks, group_headings
from rebind.ai.repair import StructureRejected, repair_structure
from rebind.ai.text import clean_display_title, name_case

LOREM = ("The rain had not stopped for three days, and the river was rising faster than anyone "
         "in the village could remember, which worried the miller more than he would admit.")


class BookMaker:
    """Builds RawBook blocks with dense ids."""

    def __init__(self, fmt="pdf"):
        self.blocks: list[Block] = []
        self.page = 1
        self.fmt = fmt

    def add(self, text="", **kw) -> int:
        kw.setdefault("page", self.page)
        self.blocks.append(Block(id=len(self.blocks), text=text, **kw))
        return len(self.blocks) - 1

    def body(self, n: int) -> None:
        for _ in range(n):
            self.add(LOREM)

    def new_page(self) -> None:
        self.page += 1

    def raw(self, **kw) -> RawBook:
        return RawBook(source_format=self.fmt, source_name="book.pdf", blocks=self.blocks, **kw)


@pytest.mark.parametrize("fmt,page,title,later,expected", [
    ("pdf", 282, "Forever And Always 282", None, "Forever And Always"),
    ("epub", 3, "Forever And Always 282", "Forever And Always", "Forever And Always"),
    ("epub", 3, "Route 3", None, "Route 3"),
    ("pdf", 8, "Route 66", None, "Route 66"),
    ("pdf", 8, "Chapter 8", None, "Chapter 8"),
])
def test_heading_page_suffix_needs_evidence(fmt, page, title, later, expected):
    m = BookMaker(fmt)
    m.add(title, page=page, font_ratio=1.8, bold=True)
    m.body(4)
    if later:
        m.add(later, page=page + 1, font_ratio=1.8, bold=True)
    raw = m.raw()
    groups = group_headings(raw, analyze_blocks(raw))
    assert groups[0].texts == [expected]
    assert raw.blocks[0].text == title


def messy_pdf() -> tuple[RawBook, dict]:
    """Title page, copyright, printed TOC, junk, Part + 3 chapters, epilogue, acknowledgments."""
    m, ids = BookMaker(), {}
    ids["title"] = m.add("THE SILENT RIVER", font_ratio=2.4, bold=True, align="center")
    m.add("A Novel", font_ratio=1.3, align="center", italic=True)
    m.add("by Ada Fairweather", font_ratio=1.2, align="center")
    m.new_page()
    ids["copyright"] = m.add("Copyright © 2019 Ada Fairweather. All rights reserved.")
    m.add("ISBN 978-0-306-40615-7")
    m.new_page()
    ids["toc"] = m.add("Contents", font_ratio=1.6, bold=True, align="center")
    m.add("Part One: The Flood ........ 5")
    m.add("Chapter One  The Beginning ........ 7")
    m.add("Chapter Two  Rising Water ........ 15")
    m.add("Chapter Three  T H E  E N D ........ 22")
    ids["toc_end"] = m.add("Epilogue ........ 30")
    m.new_page()
    ids["ocean"] = m.add("OceanofPDF.com")
    ids["part"] = m.add("PART ONE", font_ratio=1.8, bold=True, align="center")
    m.add("THE FLOOD", font_ratio=1.8, bold=True, align="center")
    m.new_page()
    ids["ch1"] = m.add("CHAPTER ONE", font_ratio=1.5, bold=True, align="center")
    m.add("THE BEGINNING", font_ratio=1.3, align="center")
    m.body(6)
    ids["pagenum"] = m.add("12")
    m.add("Down by the Mill", font_ratio=1.15, bold=True)  # subheading
    m.body(4)
    m.new_page()
    ids["ch2"] = m.add("CHAPTER TWO", font_ratio=1.5, bold=True, align="center")
    m.add("Rising Water", font_ratio=1.3, align="center")
    m.body(8)
    m.add("This page intentionally left blank")
    m.new_page()
    ids["ch3"] = m.add("CHAPTER THREE", font_ratio=1.5, bold=True, align="center")
    m.add("T H E  E N D", font_ratio=1.3, align="center")
    m.body(5)
    m.new_page()
    ids["epi"] = m.add("EPILOGUE", font_ratio=1.5, bold=True, align="center")
    m.body(3)
    m.new_page()
    ids["ack"] = m.add("Acknowledgments", font_ratio=1.5, bold=True, align="center")
    m.body(2)
    return m.raw(embedded_title="Microsoft Word - silent_river_FINAL.docx",
                 embedded_authors=["Administrator"]), ids


def assert_well_formed(raw: RawBook, st: BookStructure) -> None:
    secs = st.sections
    assert secs, "no sections"
    assert secs[-1].end_block == len(raw.blocks) - 1
    for a, b in zip(secs, secs[1:]):
        assert a.end_block == b.start_block - 1
    covered = {i for s in secs for i in range(s.start_block, s.end_block + 1)}
    kept = set(range(len(raw.blocks))) - set(st.drop_blocks)
    assert kept <= covered
    for s in secs:
        assert all(s.start_block <= h <= s.end_block for h in s.heading_blocks)
        assert s.kind != "cover"


# --------------------------------------------------------------------------- heuristic


def test_heuristic_messy_pdf():
    raw, ids = messy_pdf()
    st = S.detect_structure(raw, use_ai=False)
    assert st.method == "heuristic"
    assert_well_formed(raw, st)
    by_start = {s.start_block: s for s in st.sections}
    ch1 = by_start[ids["ch1"]]
    assert (ch1.kind, ch1.label, ch1.title, ch1.level) == ("chapter", "Chapter One", "The Beginning", 2)
    assert ch1.heading_blocks == [ids["ch1"], ids["ch1"] + 1]
    assert [x.level for x in ch1.subheadings] == [2]
    assert by_start[ids["ch2"]].title == "Rising Water"
    assert by_start[ids["ch3"]].title == "The End"
    part = by_start[ids["part"]]
    assert (part.kind, part.label, part.title, part.level) == ("part", "Part One", "The Flood", 1)
    assert by_start[ids["epi"]].kind == "epilogue" and by_start[ids["epi"]].level == 1
    assert by_start[ids["ack"]].kind == "acknowledgments"
    assert by_start[0].kind == "titlepage"
    assert [s.kind for s in st.sections][:3] == ["titlepage", "copyright", "part"]
    assert by_start[ids["copyright"]].kind == "copyright"
    # printed TOC + junk dropped
    for i in range(ids["toc"], ids["toc_end"] + 1):
        assert i in st.drop_blocks
    assert ids["ocean"] in st.drop_blocks and ids["pagenum"] in st.drop_blocks
    assert any("intentionally" in raw.blocks[i].text for i in st.drop_blocks)
    assert st.title_guess == "The Silent River"
    assert st.authors_guess == ["Ada Fairweather"]
    assert st.language_guess == "en"


def love_like_epub() -> tuple[RawBook, dict]:
    """Mirrors the real-world sample: split title lines, number + title headings in h3/h4."""
    m, ids = BookMaker("epub"), {}
    m.page = 2
    for _ in range(2):
        m.add("THIS THING", source_tag="h3", bold=True, font_ratio=1.25)
        m.add("CALLED", source_tag="h3", bold=True, font_ratio=1.25)
        m.add("LOVE", source_tag="h3", bold=True, font_ratio=1.25, align="center")
    m.add("DEBLINA BHATTACHARYYA", source_tag="h4", bold=True, font_ratio=1.09)
    ids["copyright"] = m.add("First published by NU VOICE PRESS 2024", source_tag="p")
    ids["url"] = m.add("www.nuvoicepress.com", source_tag="p")
    m.add("Copyright © Deblina Bhattacharyya 2024", source_tag="p")
    m.add("All rights reserved. ISBN: 978-81-982661-5-6", source_tag="p")
    ids["epigraph"] = m.add("Love is a journey, not a destination.", source_tag="p")
    m.page = 3
    ids["prologue"] = m.add("Prologue", source_tag="h3", bold=True, align="center", font_ratio=1.25)
    m.body(5)
    for n, title in [(1, "The Archer"), (2, "A Place in this World"), (3, "Delicate")]:
        ids[n] = m.add(str(n), source_tag="h3", bold=True, align="center", font_ratio=1.25)
        m.add(title, source_tag="h4", bold=True, align="center", font_ratio=1.09)
        m.body(6)
    m.page = 4
    ids["epilogue"] = m.add("Epilogue", source_tag="h2", bold=True, align="center", font_ratio=1.5)
    m.body(3)
    ids["about"] = m.add("About the Author", source_tag="h2", bold=True, align="center", font_ratio=1.5)
    m.body(1)
    toc = [TocEntry(title="This Thing Called Love Garamond.indd", block_id=0),
           TocEntry(title="Prologue", block_id=ids["prologue"]),
           TocEntry(title="Epilogue", block_id=ids["epilogue"])]
    return m.raw(embedded_title="This Thing Called Love", embedded_authors=["Deblina bhattacharyya"],
                 source_toc=toc), ids


def test_heuristic_epub_number_title_headings():
    raw, ids = love_like_epub()
    assert not source_toc_trustworthy(raw)
    st = S.detect_structure(raw, use_ai=False)
    assert_well_formed(raw, st)
    kinds = [s.kind for s in st.sections]
    assert kinds == ["halftitle", "titlepage", "copyright", "epigraph", "prologue",
                     "chapter", "chapter", "chapter", "epilogue", "about-author"]
    chapters = [s for s in st.sections if s.kind == "chapter"]
    assert [(c.label, c.title) for c in chapters] == [
        ("Chapter 1", "The Archer"), ("Chapter 2", "A Place in this World"), ("Chapter 3", "Delicate")]
    assert chapters[0].heading_blocks == [ids[1], ids[1] + 1]
    assert st.sections[1].title == "This Thing Called Love"
    assert st.authors_guess == ["Deblina Bhattacharyya"]
    assert any("unreliable" in n for n in st.notes)
    assert ids["url"] not in st.drop_blocks  # a publisher URL on the copyright page is content


def test_source_toc_used_when_trustworthy():
    m = BookMaker("epub")
    starts = []
    for i, t in enumerate(["Foreword", "Chapter 1: Loomings", "Chapter 2: The Carpet-Bag",
                           "Chapter 3: The Spouter-Inn"]):
        starts.append(m.add(t, source_tag="p"))
        m.body(20)
    raw = m.raw(source_toc=[TocEntry(title=t, block_id=b) for t, b in zip(
        ["Foreword", "Chapter 1: Loomings", "Chapter 2: The Carpet-Bag", "Chapter 3: The Spouter-Inn"],
        starts)])
    st = S.detect_structure(raw, use_ai=False)
    assert st.method == "source_toc"
    assert [(s.kind, s.label, s.title) for s in st.sections] == [
        ("foreword", None, "Foreword"), ("chapter", "Chapter 1", "Loomings"),
        ("chapter", "Chapter 2", "The Carpet-Bag"), ("chapter", "Chapter 3", "The Spouter-Inn")]
    assert st.sections[1].heading_blocks == [starts[1]]


def test_no_headings_gives_single_section():
    m = BookMaker()
    m.body(30)
    raw = m.raw()
    st = S.detect_structure(raw, use_ai=False)
    assert_well_formed(raw, st)
    assert len(st.sections) == 1


def test_empty_book():
    raw = RawBook(source_format="pdf", source_name="x.pdf", blocks=[])
    st = S.detect_structure(raw, use_ai=True, client=object())
    assert st.sections == []


# --------------------------------------------------------------------------- text helpers


@pytest.mark.parametrize("raw_title,expected", [
    ("T H E  E N D", "The End"),
    ("THE BOY WHO LIVED", "The Boy Who Lived"),
    ("Loomings ......... 12", "Loomings"),
    ("PART II: THE WAR OF THE RINGS", "Part II: The War of the Rings"),
    ("A Place in this World", "A Place in this World"),
])
def test_clean_display_title(raw_title, expected):
    assert clean_display_title(raw_title) == expected


@pytest.mark.parametrize("name,expected", [
    ("Deblina bhattacharyya", "Deblina Bhattacharyya"),
    ("JANE AUSTEN", "Jane Austen"),
    ("ludwig van beethoven", "Ludwig van Beethoven"),
    ("J.R.R. Tolkien", "J.R.R. Tolkien"),
    ("flannery o'connor", "Flannery O'Connor"),
])
def test_name_case(name, expected):
    assert name_case(name) == expected


# --------------------------------------------------------------------------- repair


def test_repair_fixes_overlaps_and_ranges():
    raw, _ = messy_pdf()
    n = len(raw.blocks)
    bad = BookStructure(sections=[
        Section(kind="chapter", title="B", start_block=20, end_block=5),
        Section(kind="cover", title="", start_block=-3, end_block=999, heading_blocks=[0, 500]),
        Section(kind="chapter", title="dup", start_block=20, end_block=20),
        Section(kind="chapter", title="X", start_block=9999, end_block=9999),
    ], drop_blocks=[-1, 2, 10_000])
    st = repair_structure(raw, bad)
    assert_well_formed(raw, st)
    assert [s.start_block for s in st.sections][:2] == [0, 20]
    assert st.sections[0].kind == "other"  # 'cover' is never allowed
    assert st.sections[0].title == "Front Matter"
    assert st.sections[-1].start_block == n - 1  # clamped
    assert st.drop_blocks == [2]


def test_repair_adds_front_section_and_rejects_absurd():
    raw, _ = messy_pdf()
    st = repair_structure(raw, BookStructure(sections=[
        Section(kind="chapter", title="One", start_block=5, end_block=5)], title_guess="T"))
    assert st.sections[0].kind == "titlepage" and st.sections[0].start_block == 0
    too_many = BookStructure(sections=[Section(kind="chapter", title="x", start_block=0, end_block=0)] * 501)
    with pytest.raises(StructureRejected):
        repair_structure(raw, too_many)


# --------------------------------------------------------------------------- AI path (mocked)


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def parse(self, **kw):
        self.calls.append(kw)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def fake_client(*responses):
    return types.SimpleNamespace(messages=FakeMessages(responses))


def reply(parsed, stop="end_turn"):
    return types.SimpleNamespace(stop_reason=stop, parsed_output=parsed)


def ai_answer(ids) -> S.AIStructure:
    sec = lambda start, kind, title, label=None, level=1, heads=None, subs=(): S.AISection(  # noqa
        kind=kind, title=title, label=label, level=level, start_block=start,
        heading_blocks=heads if heads is not None else [start],
        subheadings=[S.AISubheading(block_id=b, level=2) for b in subs])
    return S.AIStructure(
        sections=[
            sec(0, "titlepage", "The Silent River", heads=[]),
            sec(ids["copyright"], "copyright", "Copyright", heads=[]),
            sec(ids["toc"], "toc", "Contents"),
            sec(ids["part"], "part", "The Flood", "Part One", heads=[ids["part"], ids["part"] + 1]),
            sec(ids["ch1"], "chapter", "The Beginning", "Chapter One", 2,
                [ids["ch1"], ids["ch1"] + 1], subs=[ids["ch1"] + 9]),
            sec(ids["ch2"], "chapter", "Rising Water", "Chapter Two", 2),
            sec(ids["ch3"], "chapter", "The End", "Chapter Three", 2),
            sec(ids["epi"], "epilogue", "Epilogue"),
            sec(ids["ack"], "acknowledgments", "Acknowledgments"),
            sec(10_000, "chapter", "Hallucinated", None, 7),  # out of range: clamped/merged
        ],
        drop_blocks=[ids["ocean"], ids["pagenum"]],
        title_guess="The Silent River", authors_guess=["ada fairweather"], language_guess="en",
        notes=["Chapter headings were in ALL CAPS."])


def test_ai_path_uses_client_and_repairs():
    raw, ids = messy_pdf()
    client = fake_client(reply(ai_answer(ids)))
    progress = []
    st = S.detect_structure(raw, client=client, progress=lambda *a: progress.append(a))
    assert st.method == "ai"
    assert_well_formed(raw, st)
    assert st.authors_guess == ["Ada Fairweather"]
    assert [s.kind for s in st.sections][:4] == ["titlepage", "copyright", "toc", "part"]
    assert st.sections[-1].title != "Hallucinated" or st.sections[-1].level <= 2
    call = client.messages.calls[0]
    assert call["output_format"] is S.AIStructure
    assert call["output_config"] == {"effort": "medium"}
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    for banned in ("temperature", "budget_tokens", "thinking", "tool_choice"):
        assert banned not in call
    assert call["messages"][-1]["role"] == "user"
    assert "|f1.5 B C" in call["messages"][0]["content"]
    assert progress


@pytest.mark.parametrize("failure", [
    anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com")),
    anthropic.RateLimitError("slow down", response=httpx2.Response(
        429, request=httpx2.Request("POST", "https://api.anthropic.com")), body=None),
    reply(None, stop="refusal"),
    RuntimeError("boom"),
])
def test_ai_failure_falls_back_to_heuristic(failure):
    raw, ids = messy_pdf()
    st = S.detect_structure(raw, client=fake_client(failure))
    assert st.method == "heuristic"
    assert any("AI structure detection failed" in n for n in st.notes)
    assert_well_formed(raw, st)


def test_ai_max_tokens_retries_smaller_then_falls_back():
    raw, ids = messy_pdf()
    client = fake_client(*[reply(None, stop="max_tokens")] * 3)
    st = S.detect_structure(raw, client=client)
    assert st.method == "heuristic"
    assert 1 < len(client.messages.calls) <= 3


def test_ai_absurd_output_falls_back():
    raw, ids = messy_pdf()
    junk = S.AIStructure(sections=[S.AISection(kind="chapter", title="x", label=None, level=1,
                                               start_block=0, heading_blocks=[], subheadings=[])] * 600,
                         drop_blocks=[], title_guess=None, authors_guess=[], language_guess=None,
                         notes=[])
    st = S.detect_structure(raw, client=fake_client(reply(junk)))
    assert st.method == "heuristic"


def test_no_credentials_means_heuristic(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    raw, _ = messy_pdf()
    st = S.detect_structure(raw, use_ai=True)
    assert st.method == "heuristic"
    assert any("AI unavailable" in n for n in st.notes)


def test_model_override(monkeypatch):
    monkeypatch.setenv("REBIND_MODEL", "claude-test-model")
    raw, ids = messy_pdf()
    client = fake_client(reply(ai_answer(ids)))
    S.detect_structure(raw, client=client)
    assert client.messages.calls[0]["model"] == "claude-test-model"


# --------------------------------------------------------------------------- outline / chunking


def long_book() -> RawBook:
    m = BookMaker()
    for c in range(1, 31):
        m.add(f"CHAPTER {c}", font_ratio=1.6, bold=True, align="center")
        m.body(40)
    return m.raw()


def test_outline_collapses_body_runs():
    raw = long_book()
    lines = outline_lines(raw, analyze_blocks(raw))
    assert len(lines) < len(raw.blocks) / 5
    assert any("|body x" in line for line in lines)
    assert any(line.startswith("41|f1.6 B C p1|CHAPTER 2") for line in lines)


def test_chunked_ai_results_are_merged(monkeypatch):
    raw = long_book()
    monkeypatch.setattr(S, "chunk_lines", lambda lines, max_tokens=0: chunk_lines(
        lines, max_tokens=60, overlap=3))
    chapter_starts = [b.id for b in raw.blocks if b.text.startswith("CHAPTER")]

    def answer_for(kw):
        content = kw["messages"][0]["content"]
        present = [s for s in chapter_starts if f"\n{s}|" in content]
        return reply(S.AIStructure(
            sections=[S.AISection(kind="chapter", title=f"Chapter {chapter_starts.index(s) + 1}",
                                  label=None, level=1, start_block=s, heading_blocks=[s],
                                  subheadings=[]) for s in present],
            drop_blocks=[], title_guess="Long", authors_guess=[], language_guess="en", notes=[]))

    class Msgs:
        calls = []

        def parse(self, **kw):
            self.calls.append(kw)
            return answer_for(kw)

    client = types.SimpleNamespace(messages=Msgs())
    st = S.detect_structure(raw, client=client)
    assert st.method == "ai"
    assert len(Msgs.calls) > 1
    assert [s.start_block for s in st.sections] == chapter_starts
    assert "part 1 of" in Msgs.calls[0]["messages"][0]["content"]


@pytest.mark.parametrize("env, who", [({"GEMINI_API_KEY": "x"}, "Gemini"),
                                      ({"ANTHROPIC_API_KEY": "x"}, "Claude"), ({}, "the AI")])
def test_progress_names_the_active_provider(monkeypatch, env, who):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    raw, ids = messy_pdf()
    progress = []
    S.detect_structure(raw, client=fake_client(reply(ai_answer(ids))),
                       progress=lambda *a: progress.append(a))
    asking = [m for _, _, m in progress if m.startswith("Asking")]
    assert asking and all(m.startswith(f"Asking {who} ") for m in asking)


# --------------------------------------------------------------------------- QA regressions


def test_printed_toc_stops_where_the_book_begins():
    """The contents run used to swallow the 'About the Author' / 'Also by' / dedication pages
    that follow it, and with them the first chapter."""
    from rebind.ai.heuristic import find_printed_toc

    m = BookMaker("epub")
    toc = m.add("Contents", font_ratio=1.6, source_tag="h2")
    for t in ("About the Author", "The Flood", "Rising Water", "Copyright"):
        m.add(t)
    about = m.add("About the Author", font_ratio=1.4, source_tag="h2")
    m.add("Ada Fairweather lives by a river. " * 8)  # prose: the book has begun
    also = m.add("Also by Ada Fairweather")
    m.add("The Silent Lake")
    m.add("For my mother")
    for t in ("The Flood", "Rising Water"):
        m.add(t, font_ratio=1.6, source_tag="h1")
        m.body(5)
    m.add("Copyright", font_ratio=1.4, source_tag="h2")
    raw = RawBook(source_format="epub", source_name="x.epub", blocks=m.blocks)
    start, end = find_printed_toc(raw, set())
    assert start == toc and end < about < also


def test_repair_never_lets_a_dropped_toc_claim_a_chapter():
    m = BookMaker()
    m.add("Title")
    toc_lines = [m.add("Contents"), m.add("The Flood 3"), m.add("Rising Water 9")]
    ch1 = m.add("The Flood", font_ratio=1.6)
    m.body(3)
    ch2 = m.add("Rising Water", font_ratio=1.6)
    m.body(3)
    raw = RawBook(source_format="pdf", source_name="x.pdf", blocks=m.blocks)
    st = repair_structure(raw, BookStructure(sections=[
        Section(kind="titlepage", title="T", start_block=0, end_block=0),
        Section(kind="toc", title="Contents", start_block=toc_lines[0], end_block=toc_lines[-1]),
        Section(kind="chapter", title="The Flood", start_block=ch1, end_block=ch1),
        Section(kind="chapter", title="Rising Water", start_block=ch2, end_block=ch2),
    ], drop_blocks=toc_lines))
    assert [(s.kind, s.start_block) for s in st.sections] == [
        ("titlepage", 0), ("chapter", ch1), ("chapter", ch2)]


def test_repair_collision_keeps_the_section_whose_text_is_built():
    m = BookMaker()
    m.add("For my mother")
    m.body(3)
    raw = RawBook(source_format="pdf", source_name="x.pdf", blocks=m.blocks)
    st = repair_structure(raw, BookStructure(sections=[
        Section(kind="titlepage", title="Title Page", start_block=0, end_block=0),
        Section(kind="dedication", title="Dedication", start_block=0, end_block=0),
    ]))
    assert [s.kind for s in st.sections] == ["dedication"]


def test_source_toc_tail_trimmed_and_numbered_titles_labelled():
    from rebind.ai.heuristic import classify_kind, sections_from_source_toc, usable_source_toc

    m = BookMaker("epub")
    starts = []
    for t in ("Title Page", "Also by Ada", "1 The Flood", "2 Rising Water", "3 The End"):
        starts.append(m.add(t, font_ratio=1.6, source_tag="h1"))
        m.body(4)
    toc = [TocEntry(title=t, block_id=b) for t, b in zip(
        ("Title Page", "Also by Ada", "1 The Flood", "2 Rising Water", "3 The End"), starts)]
    toc += [TocEntry(title="1", block_id=starts[2] + 2)]  # converter-added footnote anchor
    raw = RawBook(source_format="epub", source_name="x.epub", blocks=m.blocks, source_toc=toc)
    assert usable_source_toc(raw) == toc[:-1]
    assert source_toc_trustworthy(raw)
    secs = sections_from_source_toc(raw, set())
    assert [(s.kind, s.label, s.title) for s in secs] == [
        ("titlepage", None, "Title Page"), ("other", None, "Also by Ada"),
        ("chapter", "Chapter 1", "The Flood"), ("chapter", "Chapter 2", "Rising Water"),
        ("chapter", "Chapter 3", "The End")]
    assert classify_kind("", "Follow Penguin") == "other"
    assert classify_kind("", "Half Title") == "halftitle"


def test_repeated_web_footer_and_toc_widget_are_junk_and_title_skips_contents():
    from rebind.ai.heuristic import find_junk, guess_title

    m = BookMaker()
    m.add("Network Things", font_ratio=1.4)
    m.add("Contents", font_ratio=1.6, bold=True)
    for t in ("1. Architecture", "2. Sockets", "3. HTTP"):
        m.add(t, font_ratio=1.4, bold=True)
    m.add(LOREM)
    footers, widgets = [], []
    for t in ("Architecture", "Sockets", "HTTP"):
        m.add(f"Chapter {t}", font_ratio=2.0)
        widgets.append(m.add("Show table of contents"))
        m.body(3)
        footers.append(m.add("Copyright Jan Example, jan@example.name"))
    raw = RawBook(source_format="pdf", source_name="x.pdf", blocks=m.blocks)
    junk = find_junk(raw)
    assert set(widgets[1:] + footers[1:]) <= junk and footers[0] not in junk
    assert guess_title(raw) == "Network Things"


def test_captioned_gutenberg_entries_contents_dot_and_title_from_file_name():
    from rebind.ai.heuristic import (
        classify_kind, find_printed_toc, guess_title, sections_from_source_toc,
    )

    m = BookMaker("epub")
    starts = []
    for t in ("Chapter I", "He rode a black horse. CHAPTER II.", "Covering a screen. CHAPTER III."):
        starts.append(m.add(t, font_ratio=1.6, source_tag="h2"))
        m.body(3)
    toc = [TocEntry(title=m.blocks[b].text, block_id=b) for b in starts]
    raw = RawBook(source_format="epub", source_name="x.epub", blocks=m.blocks, source_toc=toc)
    assert [(s.kind, s.title) for s in sections_from_source_toc(raw, set())] == [
        ("chapter", "Chapter I"), ("chapter", "Chapter II"), ("chapter", "Chapter III")]
    assert classify_kind("", "Contents.") == "toc"

    m = BookMaker()
    m.add("Rivers of Code", font_ratio=1.33)
    m.add("CONTENTS.")
    for t in ("I. THE SOURCE . . . . 1", "II. THE DELTA . . . . 9", "III. THE SEA . . . . 20"):
        m.add(t)
    m.add("Changes", font_ratio=1.56, bold=True)
    m.body(3)
    raw = RawBook(source_format="pdf", source_name="Rivers of code.pdf", blocks=m.blocks)
    assert find_printed_toc(raw, set()) == (1, 4)
    assert guess_title(raw) == "Rivers of Code"  # not the bigger "Changes" heading


def test_authors_from_copyright_holder_line():
    from rebind.ai.heuristic import guess_authors

    def authors(line):
        raw = RawBook(source_format="pdf", source_name="x.pdf",
                      blocks=[Block(id=0, text="Some Title"), Block(id=1, text=line)])
        return guess_authors(raw)

    assert authors("Copyright © Jan Example, jan@example.name") == ["Jan Example"]
    assert authors("Copyright © Ann Lee and Bo Chan 2012") == ["Ann Lee", "Bo Chan"]
    assert authors("Copyright © 2016 Penguin Random House") == []


def test_printed_toc_with_repeating_label_lines_is_found_whole():
    from rebind.ai.heuristic import find_printed_toc

    m = BookMaker()
    toc = m.add("Contents", font_ratio=1.6)
    for part in ("Part One", "Part Two"):
        m.add(part)
        for n, t in (("Chapter One", "The Flood"), ("Chapter Two", "Rising Water")):
            m.add(n)
            m.add(f"{t} {part[-3:]}")
    last = len(m.blocks) - 1
    m.body(3)
    raw = RawBook(source_format="pdf", source_name="x.pdf", blocks=m.blocks)
    assert find_printed_toc(raw, set()) == (toc, last)


def test_ai_path_still_drops_unambiguous_junk_the_model_missed():
    raw, ids = messy_pdf()
    answer = ai_answer(ids)
    answer.drop_blocks = []  # the model forgot the watermark
    st = S.detect_structure(raw, client=fake_client(reply(answer)))
    assert st.method == "ai" and ids["ocean"] in st.drop_blocks
