# Changelog

## 0.1.0 — 2026-12-21

First release.

- **Ingest** PDFs and EPUBs: removes running headers/footers, page numbers, converter
  watermarks and PDF-viewer junk; joins hyphenated and page-split paragraphs; extracts images
  and covers; reads the file's own outline/TOC.
- **Structure**: finds front matter, parts, chapters (label + title), back matter and junk with
  an AI model (Gemini — free key works — or Claude) reading a compact outline of the book, or
  with heuristics when no key is set.
- **Official metadata**: title, authors, publisher, year, ISBN, description, subjects and cover
  from Open Library / Google Books; generates a typographic cover when none is found.
- **EPUB 3 output** with EPUB 2 NCX fallback, cover + title page + Contents page, landmarks,
  semantic markup, three reader-friendly themes; validated with epubcheck.
- **Web app** (`rebind serve`): upload, live progress, review and edit chapters/metadata/cover,
  choose a theme, download. **CLI** (`rebind convert`).
