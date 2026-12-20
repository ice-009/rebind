"""Shared data contract between the pipeline stages.

    ingest (pdf/epub)  ->  RawBook
    ai.structure       ->  BookStructure     (RawBook in)
    metadata.lookup    ->  BookMetadata      (RawBook + structure guesses in)
    cover              ->  BookMetadata.cover_path filled
    build.epub         ->  .epub file        (RawBook + BookStructure + BookMetadata + BuildOptions)

Every stage only talks to the others through these models. Do not change a field's
meaning without updating every stage.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------- ingest


class Block(BaseModel):
    """One unit of content in reading order: a paragraph-ish run of text, or an image."""

    id: int  # dense, 0..n-1, in reading order
    kind: Literal["text", "image"] = "text"
    text: str = ""  # plain text, whitespace-normalised, hyphenation already joined
    # Same content as `text` but with inline formatting kept, as a SAFE XHTML fragment:
    # only <em>, <strong>, <sup>, <sub>, <br/>, <a href="..."> (escaped text otherwise).
    # Empty string means "use text".
    html: str = ""
    # Font size relative to the book's body text size (1.0 = body). None if unknown.
    font_ratio: float | None = None
    bold: bool = False
    italic: bool = False
    align: Literal["left", "center", "right", "justify"] | None = None
    page: int | None = None  # 1-based page (PDF) or spine index (EPUB)
    source_tag: str | None = None  # original tag for EPUB input (h1, p, div, ...)
    image: str | None = None  # key into RawBook.images when kind == "image"
    alt: str = ""


class TocEntry(BaseModel):
    title: str
    block_id: int  # first block of the entry
    level: int = 1


class RawBook(BaseModel):
    source_format: Literal["pdf", "epub"]
    source_name: str  # original filename
    blocks: list[Block]
    images: dict[str, str] = Field(default_factory=dict)  # key -> absolute path on disk
    embedded_title: str | None = None  # from file metadata, often junk ("Microsoft Word - x.doc")
    embedded_authors: list[str] = Field(default_factory=list)
    embedded_language: str | None = None
    embedded_isbn: str | None = None
    embedded_cover: str | None = None  # absolute path of cover image found in the file
    source_toc: list[TocEntry] = Field(default_factory=list)  # PDF outline / EPUB nav if present
    warnings: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- structure

SectionKind = Literal[
    "cover",  # never emitted by the AI; builder adds its own
    "halftitle",
    "titlepage",
    "copyright",
    "dedication",
    "epigraph",
    "toc",  # the book's own printed TOC -> normally dropped, we generate a new one
    "foreword",
    "preface",
    "introduction",
    "prologue",
    "part",
    "chapter",
    "epilogue",
    "afterword",
    "acknowledgments",
    "appendix",
    "notes",
    "glossary",
    "bibliography",
    "index",
    "about-author",
    "other",
]

FRONT_MATTER: set[str] = {
    "halftitle", "titlepage", "copyright", "dedication", "epigraph", "toc",
    "foreword", "preface", "introduction", "prologue",
}
BACK_MATTER: set[str] = {
    "epilogue", "afterword", "acknowledgments", "appendix", "notes", "glossary",
    "bibliography", "index", "about-author",
}


class Subheading(BaseModel):
    block_id: int
    level: int = 2  # 2 = h2 inside a chapter, 3 = h3


class Section(BaseModel):
    kind: SectionKind
    title: str  # clean display title, e.g. "The Boy Who Lived"
    label: str | None = None  # e.g. "Chapter 1", "Part Two" (shown above title); None if none
    level: int = 1  # 1 = top level in the TOC; chapters inside a part are level 2
    start_block: int  # inclusive
    end_block: int  # inclusive
    # Blocks inside [start, end] that ARE the heading in the source (e.g. "CHAPTER 1", "The Boy Who
    # Lived"). The builder renders `label`/`title` itself and skips these.
    heading_blocks: list[int] = Field(default_factory=list)
    subheadings: list[Subheading] = Field(default_factory=list)


class BookStructure(BaseModel):
    sections: list[Section]  # ordered, non-overlapping, cover all kept blocks
    # Junk to remove everywhere: running headers/footers that survived ingest, page numbers,
    # watermarks ("OceanofPDF.com"), scanner notes, the old printed TOC's lines, etc.
    drop_blocks: list[int] = Field(default_factory=list)
    title_guess: str | None = None
    authors_guess: list[str] = Field(default_factory=list)
    language_guess: str | None = None  # BCP-47, e.g. "en"
    method: Literal["ai", "heuristic", "source_toc"] = "heuristic"
    notes: list[str] = Field(default_factory=list)  # human-readable remarks for the review UI


# --------------------------------------------------------------------------- metadata


class BookMetadata(BaseModel):
    title: str
    subtitle: str | None = None
    authors: list[str] = Field(default_factory=list)
    publisher: str | None = None
    published_date: str | None = None  # "1997" or "1997-06-26"
    isbn: str | None = None
    language: str = "en"
    description: str | None = None  # plain text blurb
    subjects: list[str] = Field(default_factory=list)
    series: str | None = None
    series_index: float | None = None
    cover_path: str | None = None  # absolute path to a JPEG/PNG to use as cover
    cover_source: Literal["openlibrary", "googlebooks", "embedded", "generated", "user"] | None = None
    source: Literal["openlibrary", "googlebooks", "ai", "embedded", "user"] = "embedded"
    confidence: float = 0.0  # 0..1, how sure we are the lookup matched the right book


class MetadataCandidate(BaseModel):
    """One possible match from an online lookup, shown to the user to pick from."""

    metadata: BookMetadata
    cover_url: str | None = None
    score: float = 0.0


# --------------------------------------------------------------------------- build


class BuildOptions(BaseModel):
    theme: Literal["classic", "modern", "minimal"] = "classic"
    drop_caps: bool = True
    justify: bool = True
    include_titlepage: bool = True
    include_toc_page: bool = True  # inline "Contents" page in addition to the nav
