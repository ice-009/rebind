"""Ingest against real-world books that can't live in the repo (copyrighted).
Each test is skipped when its file isn't present on this machine."""

from __future__ import annotations

import os
import re

import pytest

from rebind.ingest import load

# Put local, never-committed sample books in tests/samples/ (git-ignored) or point REBIND_SAMPLES
# at another folder.
SAMPLES = os.environ.get("REBIND_SAMPLES", os.path.join(os.path.dirname(__file__), "samples"))
LOVE = os.path.join(SAMPLES, "love.epub")


@pytest.fixture(scope="module")
def love(tmp_path_factory):
    if not os.path.exists(LOVE):
        pytest.skip(f"{LOVE} not available")
    return load(LOVE, str(tmp_path_factory.mktemp("love")))


def test_love_junk_gone(love):
    junk = re.compile(r"oceanofpdf|^\d+ DEBLINA BHATTACHARYYA$|^THIS THING CALLED LOVE \d+$|"
                      r"\d+ DEBLINA BHATTACHARYYA$", re.I)
    bad = [b.text for b in love.blocks if b.kind == "text" and junk.search(b.text)]
    assert bad == []
    page_numbers = [b.text for b in love.blocks
                    if re.fullmatch(r"\d+", b.text) and b.source_tag not in ("h3", "h4")]
    assert page_numbers == []
    assert not any(re.search(r"\d+ DEBLINA BHATTACHARYYA", b.text) for b in love.blocks)


def test_love_page_split_paragraph_merged(love):
    hits = [b.text for b in love.blocks if "The old man perked up" in b.text]
    assert len(hits) == 1
    assert "The old man had clearly instructed him to go to work" in hits[0]


def test_love_metadata(love):
    assert love.embedded_isbn == "9788198266156"
    assert love.embedded_title == "This Thing Called Love"
    assert love.embedded_authors == ["Deblina bhattacharyya"]
    assert love.embedded_cover and os.path.isfile(love.embedded_cover)
    assert not any(t.title.endswith(".indd") for t in love.source_toc)


def test_love_headings(love):
    headings = [b for b in love.blocks if b.source_tag in ("h3", "h4")]
    assert len(headings) >= 23
    numbers = [b.text for b in headings if b.source_tag == "h3" and b.text.isdigit()]
    assert numbers == [str(i) for i in range(1, 23)]
    assert all(b.bold and not b.italic for b in headings)
    assert all((b.font_ratio or 0) > 1.0 for b in headings)
