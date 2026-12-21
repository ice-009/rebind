"""Rough, standalone HTML preview of one section, styled like the finished book.

This deliberately does not use the EPUB builder: it only needs to show the user what a section
contains (and roughly how it will look) while they review the structure.
"""

from __future__ import annotations

import html
from urllib.parse import quote

from rebind.build.xhtml import PROSE
from rebind.models import RawBook, Section

MAX_BLOCKS = 400

_THEMES = {
    "classic": """
      body { font-family: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif; }
      h1 { font-weight: normal; font-size: 1.7em; font-style: italic; }
      .label { font-variant: small-caps; letter-spacing: .12em; font-size: .95em; }
      h1, .label { text-align: center; }
      p + p { text-indent: 1.5em; margin-top: 0; }
      .head { margin: 3em 0 2.5em; }
      .head::after { content: "\\2766"; display: block; text-align: center; margin-top: 1em;
                     color: #9a7b4f; }
    """,
    "modern": """
      body { font-family: "Charter", "Bitstream Charter", Georgia, serif; }
      h1, h2, h3, .label { font-family: "Avenir Next", "Segoe UI", Helvetica, Arial, sans-serif; }
      h1 { font-weight: 700; font-size: 1.9em; letter-spacing: -.01em; }
      .label { text-transform: uppercase; letter-spacing: .2em; font-size: .75em; color: #b0553a; }
      .head { margin: 2.5em 0 2em; border-bottom: 2px solid currentColor; padding-bottom: .6em; }
      p { margin: 0 0 .8em; }
    """,
    "minimal": """
      body { font-family: -apple-system, "Helvetica Neue", Helvetica, Arial, sans-serif;
             font-size: 17px; }
      h1 { font-weight: 300; font-size: 1.6em; }
      .label { font-size: .85em; color: #888; }
      .head { margin: 2em 0 1.5em; }
      p { margin: 0 0 1em; }
    """,
}

_BASE = """
  :root { color-scheme: light dark; }
  html { background: #fbf8f2; color: #2b2622; }
  @media (prefers-color-scheme: dark) { html { background: #1d1b19; color: #e8e0d4; } }
  body { max-width: 34em; margin: 0 auto; padding: 1.5em 1.6em 4em; line-height: 1.55;
         font-size: 18px; hyphens: auto; -webkit-hyphens: auto; }
  h1 { margin: .2em 0 0; line-height: 1.2; }
  h2 { font-size: 1.2em; margin: 1.8em 0 .8em; }
  h3 { font-size: 1.05em; margin: 1.5em 0 .6em; }
  p { margin: 0; }
  .label { display: block; margin-bottom: .4em; }
  .center { text-align: center; text-indent: 0 !important; }
  .right { text-align: right; text-indent: 0 !important; }
  figure { margin: 1.5em 0; text-align: center; }
  figure img { max-width: 100%; max-height: 70vh; }
  figcaption { font-size: .85em; opacity: .75; }
  .more { margin-top: 3em; text-align: center; font-style: italic; opacity: .6; }
  .empty { margin-top: 3em; text-align: center; opacity: .6; }
  .justify p { text-align: justify; }
  .dropcap .cap::first-letter { float: left; font-size: 3.4em; line-height: .85;
                                   padding: .05em .08em 0 0; }
  .dropcap .first { text-indent: 0 !important; }
  .dropped-note { background: #b0553a22; padding: .6em 1em; border-radius: 6px;
                  font-family: system-ui, sans-serif; font-size: .8em; }
"""


def _block_html(block) -> str:
    # Block.html is a safe XHTML fragment by contract; the preview is also served with a strict
    # CSP and shown in a sandboxed iframe, so a misbehaving ingest cannot run script here.
    return block.html or html.escape(block.text)


def render_section(raw: RawBook, section: Section, drop_blocks: set[int], *, image_url,
                   theme: str = "classic", drop_caps: bool = True, justify: bool = True,
                   dropped: bool = False) -> str:
    theme = theme if theme in _THEMES else "classic"
    heading = set(section.heading_blocks)
    subs = {s.block_id: s.level for s in section.subheadings}
    blocks = {b.id: b for b in raw.blocks}
    body: list[str] = []
    first_para_done = False
    shown = 0
    end = min(section.end_block, len(raw.blocks) - 1)
    for bid in range(section.start_block, end + 1):
        if bid in heading or bid in drop_blocks or bid not in blocks:
            continue
        if shown >= MAX_BLOCKS:
            body.append(f'<p class="more">… preview stops here '
                        f'({end - bid + 1} more blocks in this section)</p>')
            break
        b = blocks[bid]
        shown += 1
        if b.kind == "image":
            if b.image and b.image in raw.images:
                alt = html.escape(b.alt or "")
                cap = f"<figcaption>{alt}</figcaption>" if b.alt else ""
                body.append(f'<figure><img src="{html.escape(image_url(b.image))}" '
                            f'alt="{alt}" loading="lazy">{cap}</figure>')
            continue
        if not b.text.strip() and not b.html.strip():
            continue
        if bid in subs:
            tag = "h3" if subs[bid] >= 3 else "h2"
            body.append(f"<{tag}>{_block_html(b)}</{tag}>")
            continue
        classes = []
        if b.align in ("center", "right"):
            classes.append(b.align)
        elif not first_para_done:
            classes.append("first")
            # Same rule as the builder: only prose sections opening with a real paragraph.
            if section.kind in PROSE and len(b.text) >= 150:
                classes.append("cap")
            first_para_done = True
        cls = f' class="{" ".join(classes)}"' if classes else ""
        body.append(f"<p{cls}>{_block_html(b)}</p>")
    if not body:
        body.append('<p class="empty">This section has no body text.</p>')

    label = f'<span class="label">{html.escape(section.label)}</span>' if section.label else ""
    note = ('<p class="dropped-note">This section is left out of the book. '
            'Toggle it back on in the chapter list to include it.</p>') if dropped else ""
    body_cls = " ".join(c for c, on in (("justify", justify), ("dropcap", drop_caps)) if on)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(section.title)}</title>"
        f"<style>{_BASE}{_THEMES[theme]}</style></head>"
        f'<body class="{body_cls}">{note}<header class="head">{label}'
        f"<h1>{html.escape(section.title)}</h1></header>{''.join(body)}</body></html>"
    )


def image_url_factory(job_id: str):
    def url(key: str) -> str:
        return f"/api/jobs/{job_id}/images/{quote(key, safe='')}"
    return url


def first_paragraph(raw: RawBook, section: Section, drop_blocks: set[int],
                    limit: int = 200) -> str:
    heading = set(section.heading_blocks)
    end = min(section.end_block, len(raw.blocks) - 1)
    for bid in range(max(section.start_block, 0), end + 1):
        if bid in heading or bid in drop_blocks:
            continue
        b = raw.blocks[bid] if raw.blocks[bid].id == bid else None
        if b is None or b.kind != "text" or len(b.text.strip()) < 2:
            continue
        text = " ".join(b.text.split())
        return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"
    return ""
