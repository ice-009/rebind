"""Applying the review screen's edits to a stored Analysis.

The client sends the *desired* section list. Each entry names the original sections it is made
of (`src`, ascending indices into the current list): one index for a plain section, several when
the user merged sections together. Original sections that no entry mentions were deleted: their
blocks are dropped from the book. `drop` is a reversible "leave this out" toggle kept beside the
structure, so the section stays visible in the review list but is not built.
"""

from __future__ import annotations

import logging
import os
from typing import get_args

from pydantic import BaseModel, Field, field_validator

from rebind.models import BookMetadata, BookStructure, Section, SectionKind, Subheading
from rebind.pipeline import Analysis

log = logging.getLogger(__name__)

SECTION_KINDS: list[str] = [k for k in get_args(SectionKind) if k != "cover"]


class EditError(ValueError):
    pass


def _blank_to_none(v):
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


class MetadataEdit(BaseModel):
    title: str | None = None
    subtitle: str | None = None
    authors: list[str] | None = None
    series: str | None = None
    series_index: float | None = None
    publisher: str | None = None
    published_date: str | None = None
    isbn: str | None = None
    language: str | None = None
    description: str | None = None

    @field_validator("subtitle", "series", "publisher", "published_date", "isbn", "language",
                     "description", "title", mode="before")
    @classmethod
    def _strip(cls, v):
        return _blank_to_none(v)

    @field_validator("series_index", mode="before")
    @classmethod
    def _index(cls, v):
        return None if v == "" else v

    @field_validator("authors", mode="before")
    @classmethod
    def _authors(cls, v):
        if isinstance(v, str):
            v = [a for a in v.replace(";", ",").split(",")]
        if isinstance(v, list):
            v = [a.strip() for a in v if isinstance(a, str) and a.strip()]
        return v


class SectionEdit(BaseModel):
    src: list[int] = Field(min_length=1)
    kind: SectionKind
    title: str = ""
    label: str | None = None
    level: int = Field(default=1, ge=1, le=3)
    drop: bool = False

    @field_validator("label", mode="before")
    @classmethod
    def _label(cls, v):
        return _blank_to_none(v)


class AnalysisEdit(BaseModel):
    candidate: int | None = None  # index into Analysis.candidates; applied before `metadata`
    metadata: MetadataEdit | None = None
    sections: list[SectionEdit] | None = None


# --------------------------------------------------------------------------- metadata


def apply_candidate(analysis: Analysis, index: int, workdir: str) -> None:
    if not 0 <= index < len(analysis.candidates):
        raise EditError(f"No candidate #{index}")
    cand = analysis.candidates[index]
    old = analysis.metadata
    meta = cand.metadata.model_copy(deep=True)
    cover = meta.cover_path if meta.cover_path and os.path.isfile(meta.cover_path) else None
    if not cover and cand.cover_url:
        try:
            from rebind.cover import download_cover

            cover = download_cover(cand.cover_url, workdir)
        except Exception as exc:  # network / missing stage: keep the current cover
            log.warning("cover download failed: %s", exc)
            cover = None
        if cover:
            meta.cover_source = meta.cover_source or (
                "googlebooks" if meta.source == "googlebooks" else "openlibrary")
    if cover:
        meta.cover_path = cover
    else:
        meta.cover_path, meta.cover_source = old.cover_path, old.cover_source
    if not meta.language and old.language:
        meta.language = old.language
    analysis.metadata = meta


def apply_metadata(analysis: Analysis, edit: MetadataEdit) -> None:
    data = analysis.metadata.model_dump()
    for name in edit.model_fields_set:
        value = getattr(edit, name)
        if name == "title":
            if not value:
                raise EditError("Title cannot be empty")
        if name == "language":
            value = value or "en"
            if len(value) > 35:
                raise EditError("Language should be a code like 'en' or 'pt-BR'")
        if name == "authors":
            value = value or []
        if name == "isbn" and value:
            digits = value.replace("-", "").replace(" ", "")
            if not (len(digits) in (10, 13) and digits[:-1].isdigit()
                    and (digits[-1].isdigit() or digits[-1] in "xX")):
                raise EditError("ISBN should have 10 or 13 digits")
            value = digits.upper()
        data[name] = value
    meta = BookMetadata.model_validate(data)
    if meta.model_dump() != analysis.metadata.model_dump():
        meta.source = "user"
    analysis.metadata = meta


# --------------------------------------------------------------------------- sections


def apply_sections(analysis: Analysis, edits: list[SectionEdit],
                   dropped: list[bool]) -> list[bool]:
    """Rewrite analysis.structure from `edits`. Returns the new per-section drop flags."""
    old = analysis.structure.sections
    seen: list[int] = []
    for e in edits:
        for i in e.src:
            if not 0 <= i < len(old):
                raise EditError(f"Section #{i} does not exist")
            if seen and i <= seen[-1]:
                raise EditError("Sections must stay in reading order and appear once")
            seen.append(i)

    drop_blocks = set(analysis.structure.drop_blocks)
    used = set(seen)
    for i, sec in enumerate(old):
        if i not in used:  # deleted -> its content leaves the book
            drop_blocks.update(range(sec.start_block, sec.end_block + 1))

    new_sections: list[Section] = []
    new_dropped: list[bool] = []
    for e in edits:
        parts = [old[i] for i in e.src]
        first, last = parts[0], parts[-1]
        subheadings = list(first.subheadings)
        for extra in parts[1:]:
            # The merged-in section's heading lines now read as a subheading in the body.
            subheadings += [Subheading(block_id=b, level=2) for b in extra.heading_blocks]
            subheadings += extra.subheadings
        # Blocks of deleted sections sitting between merged parts are dropped already.
        title = e.title.strip() or e.label or first.title or "Untitled"
        new_sections.append(Section(
            kind=e.kind, title=title, label=e.label, level=e.level,
            start_block=first.start_block, end_block=last.end_block,
            heading_blocks=list(first.heading_blocks),
            subheadings=sorted(subheadings, key=lambda s: s.block_id),
        ))
        new_dropped.append(bool(e.drop))

    analysis.structure = analysis.structure.model_copy(update={
        "sections": new_sections,
        "drop_blocks": sorted(drop_blocks),
    })
    return new_dropped


def apply_edit(analysis: Analysis, edit: AnalysisEdit, dropped: list[bool],
               workdir: str) -> list[bool]:
    if edit.candidate is not None:
        apply_candidate(analysis, edit.candidate, workdir)
    if edit.metadata is not None:
        apply_metadata(analysis, edit.metadata)
    if edit.sections is not None:
        if not edit.sections:
            raise EditError("The book needs at least one section")
        dropped = apply_sections(analysis, edit.sections, dropped)
        if all(dropped):
            raise EditError("Every section is left out; keep at least one")
    return dropped


def effective_structure(structure: BookStructure, dropped: list[bool]) -> BookStructure:
    """The structure the builder sees: sections toggled off removed, their blocks dropped."""
    if not any(dropped):
        return structure
    keep, drop_blocks = [], set(structure.drop_blocks)
    for i, sec in enumerate(structure.sections):
        if i < len(dropped) and dropped[i]:
            drop_blocks.update(range(sec.start_block, sec.end_block + 1))
        else:
            keep.append(sec)
    return structure.model_copy(update={"sections": keep, "drop_blocks": sorted(drop_blocks)})
