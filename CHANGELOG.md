# Changelog

## 0.1.1 — 2026-12-21

- **New:** `rebind serve` opens the web app in your browser (`--no-open` to skip).

- **Fixed:** with AI off (`--no-ai` / the web toggle) the metadata step no longer asks the AI to
  pick a match or write a blurb (it used to send text to the provider and wait on its rate limit).
- **Fixed:** a printed contents page followed by "About the author" / "Also by" pages swallowed
  them, and the dropped contents section could take over the first chapter, which then vanished.
- **Fixed:** TOC entries with converter-added footnote anchors at the end, "1 Title" numbering,
  illustrated-Gutenberg captions ("… CHAPTER II."), "Title Page" / "Also by" / "Follow …" kinds.
- **Fixed:** repeated web-page junk ("Show table of contents", per-chapter copyright footers) is
  removed, also in AI mode; the title guess no longer picks the printed contents list.
- **Fixed:** metadata keeps the book's own authors when a catalogue record leaves out the lead
  author; one-word titles with no known author are no longer trusted as matches; the copyright
  line is used to guess the author.
- **Web:** long "Other matches" titles no longer widen the page on phones; the preview only shows
  drop caps where the book will have them; progress names the real AI provider; uploads are stored
  as `input.pdf|epub` with the original name passed through (`analyze(..., source_name=)`).
- **CLI:** `rebind serve` reports a busy port instead of claiming it is running.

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
