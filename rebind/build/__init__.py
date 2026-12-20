"""Output stage: write a clean, retail-quality EPUB 3 (with NCX fallback) and validate it."""

from rebind.build.epub import build_epub, book_identifier, file_as
from rebind.build.validate import ensure_epubcheck, structural_check, validate

__all__ = ["build_epub", "validate", "structural_check", "ensure_epubcheck", "book_identifier",
           "file_as"]
