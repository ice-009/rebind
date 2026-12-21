"""End-to-end orchestration. Each stage lives in its own package; this file only wires them.

Stage entry points (the contract every package must implement):

    rebind.ingest.load(path: str, workdir: str, source_name: str | None = None) -> RawBook
    rebind.ai.structure.detect_structure(raw: RawBook, *, use_ai: bool = True,
                                         progress: Progress | None = None) -> BookStructure
    rebind.metadata.resolve(raw: RawBook, structure: BookStructure, workdir: str, *,
                            online: bool = True, use_ai: bool = True)
        -> tuple[BookMetadata, list[MetadataCandidate]]
        (fills metadata.cover_path: official cover if found, else embedded, else generated)
    rebind.cover.generate_cover(meta: BookMetadata, workdir: str, theme: str = "classic") -> str
    rebind.cover.download_cover(url: str, workdir: str) -> str | None
    rebind.build.build_epub(raw, structure, meta, options, out_path: str) -> str
    rebind.build.validate(epub_path: str) -> list[str]   # [] when valid or epubcheck unavailable

Progress callbacks receive (stage, fraction 0..1, message). The stage names are a contract with
the web UI (rebind/web/jobs.py STAGE_LABELS, the progress steps in static/index.html) and the CLI:

    "ingest"     reading the file                     (analyze)
    "structure"  finding chapters (AI or heuristics)  (analyze; may report several times)
    "metadata"   online lookup + cover                (analyze)
    "build"      writing + validating the EPUB        (build)

Each stage reports fraction 0.0 when it starts and 1.0 when it ends.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Callable

from rebind.models import BookMetadata, BookStructure, BuildOptions, MetadataCandidate, RawBook

# progress(stage, fraction 0..1, message)
Progress = Callable[[str, float, str], None]


def _noop(stage: str, frac: float, msg: str) -> None:  # pragma: no cover
    pass


@dataclass
class Analysis:
    raw: RawBook
    structure: BookStructure
    metadata: BookMetadata
    candidates: list[MetadataCandidate] = field(default_factory=list)


def analyze(path: str, workdir: str, *, use_ai: bool = True, online: bool = True,
            progress: Progress | None = None, source_name: str | None = None) -> Analysis:
    """Stages 1-3: read the file, find its structure, look up official metadata + cover.

    `source_name` is the original file name when `path` is a renamed copy (web uploads); it
    becomes RawBook.source_name and feeds the title guess."""
    from rebind import ingest
    from rebind.ai.structure import detect_structure
    from rebind import metadata as md

    p = progress or _noop
    os.makedirs(workdir, exist_ok=True)
    p("ingest", 0.0, "Reading file")
    raw = ingest.load(path, workdir, source_name)
    p("ingest", 1.0, f"Read {len(raw.blocks)} blocks")
    p("structure", 0.0, "Finding chapters")
    structure = detect_structure(raw, use_ai=use_ai, progress=p)
    p("structure", 1.0, f"Found {len(structure.sections)} sections")
    p("metadata", 0.0, "Looking up official title, author and cover")
    meta, candidates = md.resolve(raw, structure, workdir, online=online, use_ai=use_ai)
    p("metadata", 1.0, f"{meta.title} by {', '.join(meta.authors) or 'unknown'}")
    return Analysis(raw, structure, meta, candidates)


def build(analysis: Analysis, out_path: str, options: BuildOptions | None = None,
          progress: Progress | None = None) -> tuple[str, list[str]]:
    """Stage 4: write the EPUB and validate it. Returns (path, validation problems)."""
    from rebind.build import build_epub, validate

    p = progress or _noop
    p("build", 0.0, "Building EPUB")
    out = build_epub(analysis.raw, analysis.structure, analysis.metadata,
                     options or BuildOptions(), out_path)
    p("build", 0.7, "Validating")
    problems = validate(out)
    p("build", 1.0, "Done" if not problems else f"{len(problems)} validation issue(s)")
    return out, problems
