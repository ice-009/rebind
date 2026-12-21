"""Stage 1: read a PDF or EPUB into a RawBook (flat, cleaned blocks in reading order).

    load(path, workdir, source_name=None) -> RawBook

`source_name` is the original file name to report (and to judge junk titles against) when the
file on disk has a different name, e.g. an upload saved under a fixed name.

Images are written to `workdir/images/`, an embedded cover to `workdir/embedded_cover.*`.
Raises ValueError for unsupported, unreadable, password-protected or scanned files.
"""

from __future__ import annotations

import os
import zipfile

from rebind.models import RawBook

__all__ = ["load", "detect_format"]


def detect_format(path: str) -> str:
    """'pdf' or 'epub', from magic bytes first and the extension second."""
    with open(path, "rb") as f:
        head = f.read(1024)
    if b"%PDF-" in head:
        return "pdf"
    if head.startswith(b"PK"):
        try:
            with zipfile.ZipFile(path) as z:
                names = set(z.namelist())
                if "META-INF/container.xml" in names or \
                        ("mimetype" in names and b"epub" in z.read("mimetype")):
                    return "epub"
        except zipfile.BadZipFile:
            pass
    ext = os.path.splitext(path)[1].lower()
    if ext in (".pdf", ".epub"):
        return ext[1:]
    raise ValueError(f"Unsupported file type: {os.path.basename(path)} (expected a PDF or EPUB)")


def load(path: str, workdir: str, source_name: str | None = None) -> RawBook:
    if not os.path.isfile(path):
        raise ValueError(f"File not found: {path}")
    os.makedirs(os.path.join(workdir, "images"), exist_ok=True)
    fmt = detect_format(path)
    if fmt == "pdf":
        from rebind.ingest.pdf import load_pdf

        return load_pdf(path, workdir, source_name)
    from rebind.ingest.epub import load_epub

    return load_epub(path, workdir, source_name)
