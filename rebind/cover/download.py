"""Download and normalise cover images (validated, RGB JPEG, at most 2560px tall)."""

from __future__ import annotations

import hashlib
import io
import logging
import os

import httpx
from PIL import Image, ImageStat

log = logging.getLogger(__name__)

USER_AGENT = "Rebind/0.1 (ebook tidy tool)"
MAX_HEIGHT = 2560
MIN_HEIGHT = 300


def download_cover(url: str, workdir: str, *, http: httpx.Client | None = None,
                   min_height: int = MIN_HEIGHT, min_aspect: float = 1.05) -> str | None:
    """Fetch `url`, check it is a real (non-placeholder) image, save as JPEG. None on failure."""
    own = http is None
    http = http or httpx.Client(timeout=8.0, follow_redirects=True,
                                headers={"User-Agent": USER_AGENT})
    try:
        r = http.get(url, headers={"User-Agent": USER_AGENT})
        if r.status_code != 200 or len(r.content) < 1000:
            return None
        return save_cover_bytes(r.content, workdir, min_height=min_height, min_aspect=min_aspect,
                                tag=url)
    except httpx.HTTPError as e:
        log.info("cover download failed for %s: %s", url, e)
        return None
    finally:
        if own:
            http.close()


def normalize_cover_file(path: str, workdir: str, *, min_height: int = 250,
                         min_aspect: float = 1.2) -> str | None:
    """Validate a local cover (e.g. embedded) and convert it to RGB JPEG in workdir.

    Book covers are portrait; a squarish small image is usually a publisher logo that the
    source file mislabelled as its cover, so it is rejected."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    return save_cover_bytes(data, workdir, min_height=min_height, min_aspect=min_aspect, tag=path)


def save_cover_bytes(data: bytes, workdir: str, *, min_height: int = MIN_HEIGHT,
                     min_aspect: float = 0.0, tag: str = "") -> str | None:
    """Validate image bytes (size, portrait aspect h/w, not a blank placeholder) and save
    them as an RGB JPEG no taller than 2560px. Returns the path, or None if rejected."""
    img = _open_image(data)
    if img is None or img.height < min_height or img.width < min_height // 3:
        return None
    if img.height / img.width < min_aspect:
        return None
    if is_placeholder(img):
        return None
    img = to_rgb(img)
    if img.height > MAX_HEIGHT:
        w = round(img.width * MAX_HEIGHT / img.height)
        img = img.resize((w, MAX_HEIGHT), Image.LANCZOS)
    os.makedirs(workdir, exist_ok=True)
    name = "cover-" + hashlib.sha1((tag or "").encode() + data[:4096]).hexdigest()[:10] + ".jpg"
    out = os.path.join(workdir, name)
    img.save(out, "JPEG", quality=90, optimize=True)
    return os.path.abspath(out)


def _open_image(data: bytes) -> Image.Image | None:
    try:
        probe = Image.open(io.BytesIO(data))
        probe.verify()  # catches truncated / non-image payloads
        img = Image.open(io.BytesIO(data))
        img.load()
        return img
    except Exception:
        return None


def to_rgb(img: Image.Image) -> Image.Image:
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        return bg
    return img.convert("RGB")


def is_placeholder(img: Image.Image) -> bool:
    """Near-uniform images ('no cover available' tiles, blank 1x1 gifs scaled up)."""
    small = img.convert("L").resize((128, 192), Image.NEAREST)  # sample, don't average away
    return ImageStat.Stat(small).stddev[0] < 3.0
