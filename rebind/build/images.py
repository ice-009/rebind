"""Image preparation: keep JPEG/PNG/GIF as-is when sane, otherwise convert with Pillow."""

from __future__ import annotations

import io
import os
from dataclasses import dataclass

from PIL import Image

MEDIA = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "svg": "image/svg+xml",
         "webp": "image/webp"}
_PASS = {"JPEG": "jpg", "PNG": "png", "GIF": "gif"}
MAX_BYTES = 3 * 1024 * 1024


@dataclass
class PreparedImage:
    data: bytes
    ext: str
    width: int
    height: int

    @property
    def media_type(self) -> str:
        return MEDIA[self.ext]


def prepare_image(path: str, max_side: int = 2400, force_jpeg: bool = False) -> PreparedImage:
    """Read an image and return bytes in an EPUB core media type, downscaled if huge.

    Raises on unreadable files; callers decide whether to skip.
    """
    if path.lower().endswith(".svg"):
        with open(path, "rb") as f:
            return PreparedImage(f.read(), "svg", 0, 0)
    with Image.open(path) as im:
        im.load()
        fmt = im.format or ""
        w, h = im.size
        ok_mode = not (fmt == "JPEG" and im.mode == "CMYK")
        if (fmt in _PASS and ok_mode and max(w, h) <= max_side
                and os.path.getsize(path) <= MAX_BYTES and not (force_jpeg and fmt == "GIF")):
            with open(path, "rb") as f:
                return PreparedImage(f.read(), _PASS[fmt], w, h)
        if getattr(im, "n_frames", 1) > 1:
            im.seek(0)
        has_alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
        out = im.convert("RGBA" if has_alpha and not force_jpeg else "RGB")
        if max(w, h) > max_side:
            out.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = io.BytesIO()
        if has_alpha and not force_jpeg:
            out.save(buf, "PNG", optimize=True)
            ext = "png"
        else:
            out.save(buf, "JPEG", quality=88, optimize=True)
            ext = "jpg"
        return PreparedImage(buf.getvalue(), ext, out.size[0], out.size[1])
