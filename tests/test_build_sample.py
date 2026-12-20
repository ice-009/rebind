"""Writes tests/out/sample.epub (+ an unzipped copy) for eyeballing in Apple Books / calibre.

Also renders the first chapter to tests/out/chapter.png when headless Chrome is available.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import zipfile

from PIL import Image, ImageDraw

from rebind.build import build_epub, validate
from rebind.models import (
    Block, BookMetadata, BookStructure, BuildOptions, RawBook, Section, Subheading,
)

OUT = os.path.join(os.path.dirname(__file__), "out")
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

CH1 = [
    "IT WAS THE LAST of the long evenings, the kind that come only once or twice at the end of "
    "summer, when the light seems reluctant to leave and the sea holds the colour of the sky "
    "long after the sun has gone. Ezra Hale stood at the gallery rail with his hands in his "
    "pockets and watched the boats come in.",
    "He had kept the light for forty years. In that time he had seen the harbour silt up and "
    "be dredged again, had seen the fishing fleet dwindle from sixty boats to eleven, had "
    "buried a wife and raised a daughter who now lived in a city he had visited only once and "
    "had not cared for.",
    "“You’ll come down for supper,” Mira had said that morning, not quite a "
    "question.",
    "“I’ll come down,” he had said, and they had both known he would not.",
    "* * *",
    "The lamp was lit at seven. He trimmed the wick by feel, the way his father had taught him, "
    "and polished the lens with the chamois until it gave back his own face in a hundred "
    "fractured pieces. Then he sat in the wooden chair by the door and wrote the day into the "
    "ledger: <em>Wind SW, moderate. Sea slight. Visibility good.</em> Eleven boats in.",
    "Below him the town settled into its evening noises—a dog, a door, a radio playing "
    "something with a lot of brass in it—and the beam went round and round above it all "
    "like a slow, patient thought.",
    "The Ledger",
    "Every ship that passed was written down. It was not required; nobody had asked to see the "
    "ledger in thirty years. But Ezra believed that a thing seen and not recorded was a thing "
    "half lost, and he did not like to lose things.",
]


def _sample_book(tmp: str):
    cover = os.path.join(tmp, "cover.jpg")
    im = Image.new("RGB", (1600, 2400), (24, 52, 74))
    d = ImageDraw.Draw(im)
    d.rectangle([120, 120, 1480, 2280], outline=(220, 200, 150), width=8)
    d.ellipse([600, 700, 1000, 1100], fill=(240, 210, 120))
    im.save(cover, quality=85)

    texts = ["THE LANTERN KEEPER", "For Mira,\nwho kept the light on.", "PART ONE", "The Shore",
             "CHAPTER 1", "The Last Long Evening"] + CH1 + [
        "CHAPTER 2", "Tide", "The water rose in the night.", "Epilogue",
        "Years later the light still turned."]
    blocks = []
    for i, t in enumerate(texts):
        html = t if "<em>" in t else ""
        blocks.append(Block(id=i, text=t.replace("<em>", "").replace("</em>", ""), html=html))
    n = len(texts)
    sub = 6 + CH1.index("The Ledger")
    sections = [
        Section(kind="titlepage", title="The Lantern Keeper", start_block=0, end_block=0),
        Section(kind="dedication", title="Dedication", start_block=1, end_block=1),
        Section(kind="part", title="The Shore", label="Part One", start_block=2, end_block=3,
                heading_blocks=[2, 3]),
        Section(kind="chapter", title="The Last Long Evening", label="Chapter 1", level=2,
                start_block=4, end_block=5 + len(CH1), heading_blocks=[4, 5],
                subheadings=[Subheading(block_id=sub)]),
        Section(kind="chapter", title="Tide", label="Chapter 2", level=2,
                start_block=6 + len(CH1), end_block=8 + len(CH1),
                heading_blocks=[6 + len(CH1), 7 + len(CH1)]),
        Section(kind="epilogue", title="Epilogue", start_block=n - 2, end_block=n - 1,
                heading_blocks=[n - 2]),
    ]
    raw = RawBook(source_format="pdf", source_name="sample.pdf", blocks=blocks)
    meta = BookMetadata(title="The Lantern Keeper", subtitle="A Novel", authors=["Ann Smith"],
                        publisher="Harbour Press", published_date="1997", language="en",
                        description="A keeper and his light.", series="Coast Trilogy",
                        series_index=1, cover_path=cover)
    return raw, BookStructure(sections=sections), meta


def test_write_sample(tmp_path):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, ".gitignore"), "w") as f:
        f.write("*\n")
    raw, structure, meta = _sample_book(str(tmp_path))
    out = build_epub(raw, structure, meta, BuildOptions(), os.path.join(OUT, "sample.epub"),
                     modified="2024-01-01T00:00:00Z")
    assert validate(out) == []
    unz = os.path.join(OUT, "sample")
    shutil.rmtree(unz, ignore_errors=True)
    with zipfile.ZipFile(out) as z:
        z.extractall(unz)
    if os.path.exists(CHROME) and os.environ.get("REBIND_RENDER", "1") == "1":
        page = os.path.join(unz, "OEBPS", "text", "s003-chapter-1.xhtml")
        try:
            subprocess.run([CHROME, "--headless", "--disable-gpu", "--hide-scrollbars",
                            f"--screenshot={os.path.join(OUT, 'chapter.png')}",
                            "--window-size=620,1000", "file://" + page],
                           capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            pass
