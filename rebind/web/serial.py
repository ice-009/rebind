"""Small helpers shared by the web app and the CLI: (de)serialising an Analysis and naming files."""

from __future__ import annotations

import json
import os
import re
import unicodedata

from rebind.models import BookMetadata, BookStructure, MetadataCandidate, RawBook
from rebind.pipeline import Analysis


def analysis_to_dict(analysis: Analysis) -> dict:
    return {
        "raw": analysis.raw.model_dump(mode="json"),
        "structure": analysis.structure.model_dump(mode="json"),
        "metadata": analysis.metadata.model_dump(mode="json"),
        "candidates": [c.model_dump(mode="json") for c in analysis.candidates],
    }


def analysis_from_dict(data: dict) -> Analysis:
    return Analysis(
        raw=RawBook.model_validate(data["raw"]),
        structure=BookStructure.model_validate(data["structure"]),
        metadata=BookMetadata.model_validate(data["metadata"]),
        candidates=[MetadataCandidate.model_validate(c) for c in data.get("candidates", [])],
    )


def save_analysis(analysis: Analysis, path: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(analysis_to_dict(analysis), fh, ensure_ascii=False)
    os.replace(tmp, path)


def load_analysis(path: str) -> Analysis:
    with open(path, encoding="utf-8") as fh:
        return analysis_from_dict(json.load(fh))


_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def _clean(part: str) -> str:
    part = unicodedata.normalize("NFC", part)
    part = _UNSAFE.sub(" ", part)
    part = re.sub(r"\s+", " ", part).strip(" .")
    return part


def epub_filename(meta: BookMetadata) -> str:
    """'Author - Title.epub', safe on every common filesystem."""
    title = _clean(meta.title or "") or "Untitled"
    authors = [a for a in (_clean(a) for a in meta.authors) if a]
    author = authors[0] if authors else ""
    if len(authors) == 2:
        author = f"{authors[0]} & {authors[1]}"
    elif len(authors) > 2:
        author = f"{authors[0]} et al"
    name = f"{author} - {title}" if author else title
    if len(name) > 150:
        name = name[:150].rstrip(" .-")
    return name + ".epub"
