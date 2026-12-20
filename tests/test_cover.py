"""Cover generation and download validation."""

from __future__ import annotations

import io
import random

import httpx
from PIL import Image

from rebind.models import BookMetadata
from rebind.cover import download_cover, generate_cover
from rebind.cover.generate import THEMES, fit_text, pick_palette


def noisy(w, h) -> bytes:
    img = Image.new("RGB", (w, h), (20, 60, 90))
    rnd = random.Random(0)
    px = img.load()
    for _ in range(3000):
        px[rnd.randrange(w), rnd.randrange(h)] = (rnd.randrange(256),) * 3
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def test_generated_cover_size_and_themes(tmp_path):
    meta = BookMetadata(title="Pride and Prejudice", authors=["Jane Austen"])
    for theme in THEMES:
        path = generate_cover(meta, str(tmp_path), theme=theme)
        img = Image.open(path)
        assert img.size == (1600, 2560) and img.format == "JPEG"
    assert pick_palette(meta) == pick_palette(meta.model_copy())  # deterministic


def test_long_title_wraps(tmp_path):
    title = ("The Extraordinarily Long and Winding Chronicle of a Lighthouse Keeper Who Counted "
             "Every Wave Between Two Wars")
    meta = BookMetadata(title=title, subtitle="Being a True Account", authors=["A", "B", "C", "D"])
    _, lines, _ = fit_text(title, "regular", 1200, 1000, max_size=240, min_size=96, max_lines=6)
    assert 2 <= len(lines) <= 6
    assert " ".join(lines).replace("…", "") in title or lines[-1].endswith("…")
    assert Image.open(generate_cover(meta, str(tmp_path))).size == (1600, 2560)


def test_download_cover_validates(tmp_path):
    big = noisy(1000, 3000)
    tiny = noisy(100, 150)
    blank = io.BytesIO()
    Image.new("RGB", (400, 600), (200, 200, 200)).save(blank, "JPEG")

    def handler(req):
        return {
            "/big": httpx.Response(200, content=big),
            "/tiny": httpx.Response(200, content=tiny),
            "/blank": httpx.Response(200, content=blank.getvalue()),
            "/html": httpx.Response(200, content=b"<html>" + b"x" * 2000),
        }.get(req.url.path, httpx.Response(404))

    http = httpx.Client(transport=httpx.MockTransport(handler))
    path = download_cover("https://img.example/big", str(tmp_path), http=http)
    img = Image.open(path)
    assert img.mode == "RGB" and img.height == 2560 and img.format == "JPEG"
    for bad in ("tiny", "blank", "html", "missing"):
        assert download_cover(f"https://img.example/{bad}", str(tmp_path), http=http) is None
