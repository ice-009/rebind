"""Cover images: download/validate official covers, or generate a typographic one."""

from rebind.cover.download import download_cover, normalize_cover_file
from rebind.cover.generate import generate_cover

__all__ = ["download_cover", "generate_cover", "normalize_cover_file"]
