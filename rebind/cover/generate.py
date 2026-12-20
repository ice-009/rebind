"""Typographic cover generator: 1600x2560 JPEG with title, subtitle and author."""

from __future__ import annotations

import glob
import hashlib
import os
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from rebind.models import BookMetadata

W, H = 1600, 2560
ASSET_FONTS = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "fonts")


@dataclass(frozen=True)
class Palette:
    top: tuple[int, int, int]
    bottom: tuple[int, int, int]
    ink: tuple[int, int, int]
    accent: tuple[int, int, int]


PALETTES = [
    Palette((24, 36, 66), (11, 17, 37), (242, 235, 219), (204, 165, 96)),     # midnight & gold
    Palette((112, 30, 38), (66, 15, 21), (246, 237, 221), (216, 180, 112)),   # oxblood
    Palette((30, 66, 54), (15, 39, 31), (241, 235, 215), (198, 172, 106)),    # forest
    Palette((46, 46, 50), (22, 22, 26), (239, 233, 221), (208, 142, 74)),     # charcoal & ochre
    Palette((21, 80, 92), (9, 46, 56), (243, 239, 227), (228, 192, 122)),     # deep teal
    Palette((72, 38, 76), (40, 19, 44), (244, 236, 229), (214, 178, 142)),    # plum
    Palette((54, 74, 100), (29, 43, 63), (246, 243, 236), (232, 202, 142)),   # slate
    Palette((166, 84, 58), (118, 54, 37), (251, 243, 229), (251, 224, 172)),  # terracotta
    Palette((245, 239, 226), (229, 219, 197), (38, 34, 30), (152, 58, 46)),   # paper
]

# (path, ttc index) per style, best first; first existing one wins
FONT_CANDIDATES = {
    "regular": [("/System/Library/Fonts/Supplemental/Baskerville.ttc", 0),
                ("/System/Library/Fonts/NewYork.ttf", 0),
                ("/System/Library/Fonts/Supplemental/Georgia.ttf", 0),
                ("/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf", 0),
                ("/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf", 0),
                ("C:/Windows/Fonts/georgia.ttf", 0)],
    "bold": [("/System/Library/Fonts/Supplemental/Baskerville.ttc", 4),
             ("/System/Library/Fonts/Supplemental/Georgia Bold.ttf", 0),
             ("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf", 0),
             ("/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf", 0),
             ("C:/Windows/Fonts/georgiab.ttf", 0)],
    "italic": [("/System/Library/Fonts/Supplemental/Baskerville.ttc", 2),
               ("/System/Library/Fonts/NewYorkItalic.ttf", 0),
               ("/System/Library/Fonts/Supplemental/Georgia Italic.ttf", 0),
               ("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf", 0),
               ("/usr/share/fonts/truetype/liberation/LiberationSerif-Italic.ttf", 0),
               ("C:/Windows/Fonts/georgiai.ttf", 0)],
}


# --------------------------------------------------------------------------- fonts


@lru_cache(maxsize=None)
def _font_source(style: str) -> tuple[str, int] | None:
    bundled = sorted(glob.glob(os.path.join(ASSET_FONTS, f"*{style.capitalize()}*.[ot]tf")))
    for path, idx in [(p, 0) for p in bundled] + FONT_CANDIDATES[style]:
        if os.path.exists(path):
            try:
                ImageFont.truetype(path, 20, index=idx)
                return path, idx
            except OSError:
                continue
    return None


@lru_cache(maxsize=256)
def load_font(style: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    src = _font_source(style)
    if src:
        return ImageFont.truetype(src[0], size, index=src[1])
    try:
        return ImageFont.load_default(size=size)  # Pillow >= 10.1 ships a scalable default
    except TypeError:  # pragma: no cover - very old Pillow
        return ImageFont.load_default()


# --------------------------------------------------------------------------- text layout


def wrap(text: str, font, max_width: float) -> list[str]:
    """Greedy word wrap, then rebalance so centred lines have similar widths."""
    words = text.split()
    if not words:
        return []
    lines = _greedy(words, font, max_width)
    lo, hi = max(font.getlength(w) for w in words), max_width
    while hi - lo > 4:  # narrowest width giving the same line count
        mid = (lo + hi) / 2
        if len(_greedy(words, font, mid)) <= len(lines):
            hi = mid
        else:
            lo = mid
    return _greedy(words, font, hi)


def _greedy(words: list[str], font, width: float) -> list[str]:
    lines, cur = [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if cur and font.getlength(trial) > width:
            lines.append(cur)
            cur = w
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def fit_text(text: str, style: str, max_width: int, max_height: int, *, max_size: int,
             min_size: int, max_lines: int, leading: float = 1.12):
    """Largest font size whose wrapped text fits the box. Returns (font, lines, line_height)."""
    for size in range(max_size, min_size - 1, -4):
        font = load_font(style, size)
        lines = wrap(text, font, max_width)
        lh = int(size * leading)
        if (len(lines) <= max_lines and lh * len(lines) <= max_height
                and all(font.getlength(line) <= max_width for line in lines)):
            return font, lines, lh
    font = load_font(style, min_size)
    lines = wrap(text, font, max_width)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,;:") + "…"
    return font, lines, int(min_size * leading)


def draw_lines(draw: ImageDraw.ImageDraw, lines: list[str], font, lh: int, y: int, fill,
               *, align: str = "center", x: int = W // 2, tracking: int = 0) -> int:
    """Draw lines starting at y; returns the y just below the last line."""
    for line in lines:
        width = _tracked_length(line, font, tracking)
        x0 = x - width / 2 if align == "center" else x
        if tracking:
            cx = x0
            for ch in line:
                draw.text((cx, y), ch, font=font, fill=fill)
                cx += font.getlength(ch) + tracking
        else:
            draw.text((x0, y), line, font=font, fill=fill)
        y += lh
    return y


def _tracked_length(text: str, font, tracking: int) -> float:
    return font.getlength(text) + tracking * max(len(text) - 1, 0)


# --------------------------------------------------------------------------- backgrounds


def gradient(p: Palette) -> Image.Image:
    mask = Image.linear_gradient("L").resize((W, H))
    img = Image.composite(Image.new("RGB", (W, H), p.bottom), Image.new("RGB", (W, H), p.top), mask)
    return img


def pick_palette(meta: BookMetadata) -> Palette:
    key = (meta.title + "|" + ",".join(meta.authors)).encode("utf-8")
    return PALETTES[int(hashlib.sha1(key).hexdigest(), 16) % len(PALETTES)]


def _ornament(draw: ImageDraw.ImageDraw, y: int, color, span: int = 220) -> None:
    cx = W // 2
    draw.line([(cx - span, y), (cx - 46, y)], fill=color, width=4)
    draw.line([(cx + 46, y), (cx + span, y)], fill=color, width=4)
    d = 20
    draw.polygon([(cx, y - d), (cx + d, y), (cx, y + d), (cx - d, y)], fill=color)


# --------------------------------------------------------------------------- themes


def _classic(meta: BookMetadata, p: Palette) -> Image.Image:
    img = gradient(p)
    draw = ImageDraw.Draw(img)
    draw.rectangle([70, 70, W - 70, H - 70], outline=p.accent, width=5)
    draw.rectangle([96, 96, W - 96, H - 96], outline=p.accent, width=2)
    inner = W - 2 * 200

    font, lines, lh = fit_text(meta.title, "regular", inner, 1000, max_size=240, min_size=96,
                               max_lines=6, leading=1.1)
    sub = None
    if meta.subtitle:
        sub = fit_text(meta.subtitle, "italic", inner, 420, max_size=84, min_size=48,
                       max_lines=4, leading=1.2)
    block_h = lh * len(lines) + 160 + (sub[2] * len(sub[1]) if sub else 0)
    y = max(380, 1150 - block_h // 2)  # centre title + ornament + subtitle optically
    y = draw_lines(draw, lines, font, lh, y, p.ink)
    y += 70
    _ornament(draw, y, p.accent)
    y += 90
    if sub:
        draw_lines(draw, sub[1], sub[0], sub[2], y, p.ink)
    _author(draw, meta, p, y_bottom=H - 260)
    return img


def _modern(meta: BookMetadata, p: Palette) -> Image.Image:
    img = Image.new("RGB", (W, H), p.top)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, H - 620, W, H], fill=p.bottom)
    draw.rectangle([140, 300, 300, 318], fill=p.accent)
    font, lines, lh = fit_text(meta.title, "bold", W - 280, 1200, max_size=260, min_size=100,
                               max_lines=6, leading=1.05)
    y = draw_lines(draw, lines, font, lh, 400, p.ink, align="left", x=140)
    if meta.subtitle:
        sfont, slines, slh = fit_text(meta.subtitle, "italic", W - 280, 400, max_size=80,
                                      min_size=46, max_lines=4, leading=1.2)
        draw_lines(draw, slines, sfont, slh, y + 60, p.accent, align="left", x=140)
    if meta.authors:
        afont, alines, alh = fit_text(_author_text(meta).upper(), "regular", W - 280, 300,
                                      max_size=84, min_size=44, max_lines=3)
        draw_lines(draw, alines, afont, alh, H - 420, p.ink, align="left", x=140, tracking=6)
    return img


def _minimal(meta: BookMetadata, p: Palette) -> Image.Image:
    paper = PALETTES[-1]
    img = Image.new("RGB", (W, H), paper.top)
    draw = ImageDraw.Draw(img)
    font, lines, lh = fit_text(meta.title, "regular", W - 400, 1000, max_size=200, min_size=90,
                               max_lines=6, leading=1.12)
    y = draw_lines(draw, lines, font, lh, max(500, 1050 - lh * len(lines) // 2), paper.ink)
    draw.line([(W // 2 - 120, y + 60), (W // 2 + 120, y + 60)], fill=p.top, width=4)
    if meta.subtitle:
        sfont, slines, slh = fit_text(meta.subtitle, "italic", W - 400, 400, max_size=76,
                                      min_size=44, max_lines=4, leading=1.2)
        draw_lines(draw, slines, sfont, slh, y + 130, paper.ink)
    _author(draw, meta, paper, y_bottom=H - 300)
    return img


def _author_text(meta: BookMetadata) -> str:
    a = meta.authors
    if not a:
        return ""
    return a[0] if len(a) == 1 else (", ".join(a[:-1]) + " & " + a[-1] if len(a) <= 3
                                      else f"{a[0]} et al.")


def _author(draw: ImageDraw.ImageDraw, meta: BookMetadata, p: Palette, y_bottom: int) -> None:
    text = _author_text(meta).upper()
    if not text:
        return
    font, lines, lh = fit_text(text, "regular", W - 440, 320, max_size=88, min_size=44,
                               max_lines=3, leading=1.25)
    y = y_bottom - lh * len(lines)
    draw.line([(W // 2 - 90, y - 70), (W // 2 + 90, y - 70)], fill=p.accent, width=3)
    draw_lines(draw, lines, font, lh, y, p.ink, tracking=max(2, font.size // 14)
               if hasattr(font, "size") else 4)


THEMES = {"classic": _classic, "modern": _modern, "minimal": _minimal}


def generate_cover(meta: BookMetadata, workdir: str, theme: str = "classic") -> str:
    """Render a typographic cover for `meta` and return the absolute JPEG path."""
    p = pick_palette(meta)
    render = THEMES.get(theme, _classic)
    title = (meta.title or "Untitled").strip()
    img = render(meta.model_copy(update={"title": title}), p)
    os.makedirs(workdir, exist_ok=True)
    digest = hashlib.sha1(f"{title}|{meta.subtitle}|{meta.authors}|{theme}".encode()).hexdigest()[:10]
    out = os.path.join(workdir, f"cover-generated-{digest}.jpg")
    img.save(out, "JPEG", quality=92, optimize=True)
    return os.path.abspath(out)
