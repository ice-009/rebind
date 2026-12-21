# Rebind

Rebind turns messy PDFs and badly converted EPUBs into clean EPUBs that read like they came
from the publisher. It fixes files with no chapters, cluttered formatting, junk titles such as
"Microsoft Word - final_v2.doc" and missing covers. The output has the official title, author
and cover, a real table of contents, and works with Kindle (Send to Kindle) and Apple Books.

## Features

- **Finds the structure.** Rebind detects chapters, parts, front matter (title page, copyright,
  dedication, preface) and back matter (acknowledgments, notes, index). It uses an AI model
  (Gemini, free key, or Claude) when an API key is set and falls back to heuristics otherwise. If the file has its own
  outline or TOC, Rebind uses that.
- **Cleans the text.** It removes running headers, page numbers, converter watermarks
  and the old printed contents page. It also joins hyphenated words and broken lines.
- **Uses the official metadata.** It looks up the title, subtitle, authors, publisher, year,
  ISBN, series, description and cover on Open Library and Google Books. If none of those
  sources has a cover, it generates a typographic one.
- **Lets you review before building.** You can edit every metadata field, pick a different
  match, upload your own cover, rename or reclassify sections, nest chapters under parts,
  merge or delete sections, and leave sections out. Each section has a live preview.
- **Builds a well-made book.** Choose from three themes (Classic, Modern, Minimal) and
  optionally turn on drop caps, justified text and an inline contents page. Rebind checks
  the finished EPUB with epubcheck when that tool is installed.
- **Runs from the web or the command line.** Use the calm web app (`rebind serve`) or a
  one-shot command (`rebind convert`).

## Quickstart

No install needed if you have [uv](https://docs.astral.sh/uv/):

```sh
uvx rebind serve                         # opens http://127.0.0.1:8000 in your browser
uvx rebind convert "messy book.pdf"      # writes "Author - Title.epub" next to it
```

Or install it: `pipx install rebind` (or `pip install rebind`). Or run it with Docker:

```sh
docker run -p 8000:8000 -e GEMINI_API_KEY=... ghcr.io/ice-009/rebind
```

From source:

```sh
git clone https://github.com/ice-009/rebind && cd rebind
uv venv && uv pip install -e '.[dev]' && .venv/bin/rebind serve
```

`python -m rebind ...` works the same as `rebind ...`.

### AI (optional, free)

Rebind works without any AI key, using heuristics. With a key, a model reads a compact outline of
the book and finds chapters, junk lines and clean titles much more reliably.

- **Gemini (free):** create a key at <https://aistudio.google.com/apikey>, then put
  `GEMINI_API_KEY=...` in a `.env` file in the folder you run Rebind from (or in
  `~/.config/rebind/.env`). The free tier's rate limits are plenty for a few books a day; Rebind
  waits and retries when it hits one. Override the model with `REBIND_GEMINI_MODEL`.
  Note: on Google's free tier, prompts may be used to improve Google's products and may be read
  by human reviewers (see the [Gemini API terms](https://ai.google.dev/terms)). Use a paid key
  if that matters to you.
- **Claude:** `ANTHROPIC_API_KEY=...` (model via `REBIND_MODEL`, default `claude-opus-5-5`).

If both keys are set, Gemini is used; force one with `REBIND_AI_PROVIDER=gemini|anthropic|none`.

### `rebind convert`

```
rebind convert INPUT [-o OUT.epub] [--no-ai] [--offline]
               [--theme classic|modern|minimal]
               [--title TITLE] [--author NAME ...] [--cover IMAGE]
               [--json-analysis analysis.json]
```

The command prints its progress on one line. When it finishes, it prints a summary: the
detected title and author, where the metadata came from and how confident the match is, the
list of sections, the output path and any validation issues. `--author` can be repeated.
`--json-analysis` saves everything Rebind found (blocks, sections, metadata, other candidate
matches) so you can inspect it.

### `rebind serve`

```
rebind serve [--host 127.0.0.1] [--port 8000] [--workroot DIR] [--no-open]
```

Here is how to use the web app:

1. Drop a file onto the page.
2. Watch the progress steps: Reading, then Finding chapters, then Finding official title &
   cover.
3. Review the metadata, the cover and the contents.
4. Pick a theme, build, and download.

Jobs are stored in `~/.cache/rebind/jobs/`, so a restart does not lose your edits. Jobs older
than 24 hours are deleted when the server starts.

## How it works

```
 book.pdf / book.epub
        │
        ▼
 ┌──────────────┐   RawBook: text & image blocks in reading order, font sizes,
 │ 1. ingest    │   embedded title/author/cover, the file's own outline
 └──────┬───────┘
        ▼
 ┌──────────────┐   BookStructure: sections (kind, label, title, level, block range),
 │ 2. structure │   junk blocks to drop. The AI reads a compact outline of the text,
 └──────┬───────┘   or heuristics are used
        ▼
 ┌──────────────┐   BookMetadata + candidates: Open Library / Google Books lookup,
 │ 3. metadata  │   official cover downloaded, or embedded, or generated
 └──────┬───────┘
        ▼
   review (web UI)  ← you edit metadata, cover, sections
        │
        ▼
 ┌──────────────┐   EPUB 3: themed CSS, cover, title page, nav + NCX,
 │ 4. build     │   optional contents page, then epubcheck validation
 └──────┬───────┘
        ▼
 Author - Title.epub
```

Each stage talks to the others only through the models in `rebind/models.py`.
`rebind/pipeline.py` connects the stages: `analyze()` runs stages 1–3 and `build()` runs
stage 4.

### Web API

| Method & path | Purpose |
|---|---|
| `POST /api/jobs` | Upload `file` (.pdf/.epub, ≤200 MB) with optional `use_ai` and `online` form fields. Returns `{job_id}`. |
| `GET /api/jobs/{id}` | Job status (`queued`, `analyzing`, `review`, `building`, `done` or `error`), progress and error. |
| `GET /api/jobs/{id}/events` | Server-Sent Events stream of the same status. |
| `GET /api/jobs/{id}/analysis` | Metadata, candidate matches, sections with previews, notes and warnings. |
| `PUT /api/jobs/{id}/analysis` | Edits: `{candidate, metadata: {...}, sections: [{src: [i, ...], kind, title, label, level, drop}]}`. |
| `POST`/`GET /api/jobs/{id}/cover` | Upload a custom cover, or fetch the current cover. |
| `GET /api/jobs/{id}/preview/{n}` | HTML preview of section *n* (`?theme=&drop_caps=&justify=`). |
| `POST /api/jobs/{id}/build` | Build with `{theme, drop_caps, justify, include_toc_page}`. |
| `GET /api/jobs/{id}/download` | The finished EPUB, named `Author - Title.epub`. |

In `PUT .../analysis`, `src` lists the original sections that make up each new section. Use
several indices to merge sections. Any section that no entry mentions is deleted, and its
text is removed from the book. `drop: true` leaves a section out of the build but keeps it in
the list, so you can bring it back later.

## Privacy

Your files never leave your computer. Rebind sends only these things:

- **Open Library and Google Books** (only when the online lookup is on): the guessed title,
  author and ISBN, so it can find the official metadata and cover.
- **Your AI provider, Gemini or Claude** (only when AI is on and a key is set):
  a compact outline of the text (heading candidates and short excerpts) so it can find the
  chapters. The full book is not sent.

The web app listens on `127.0.0.1` by default and has no accounts or authentication. Do not
expose it to a network you do not trust.

## Limitations

- **No OCR yet.** Scanned PDFs that contain only page images have no text to work with.
- Complex layouts such as multi-column pages, heavy tables, footnotes mixed into the text and
  maths may not come out in the right reading order.
- The online lookup can pick the wrong edition. Check the "Other matches" list on the review
  screen.
- Validation runs only when `epubcheck` is installed.
- DRM-protected files are not supported.

## Development

```sh
uv pip install -e '.[dev]'
pytest
```
