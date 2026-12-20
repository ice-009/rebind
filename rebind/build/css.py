"""Reader-friendly stylesheets. No body font-size, no colours/backgrounds, em units only."""

from __future__ import annotations

from rebind.models import BuildOptions

BASE = """@charset "UTF-8";
/* Rebind: {theme} */
html, body { margin: 0; padding: 0; }
p {
  margin: 0;
  text-indent: 1.4em;
  text-align: justify;
  -webkit-hyphens: auto; -epub-hyphens: auto; adobe-hyphenate: auto; hyphens: auto;
  widows: 2; orphans: 2;
}
p.first, p.centered, p.right, header p, blockquote p, figure p { text-indent: 0; }
p.centered { text-align: center; margin: 0.6em 0; }
p.right { text-align: right; margin: 0.6em 0; }
h1, h2, h3, h4 {
  -webkit-hyphens: none; -epub-hyphens: none; adobe-hyphenate: none; hyphens: none;
  page-break-after: avoid; break-after: avoid; line-height: 1.25;
}
h2 { font-size: 1.15em; margin: 1.8em 0 0.8em; }
h3 { font-size: 1em; margin: 1.5em 0 0.6em; }
h4 { font-size: 1em; font-style: italic; font-weight: normal; margin: 1.2em 0 0.5em; }
section { page-break-before: always; break-before: page; }
header { margin: 3em 0 2.5em; text-align: center; page-break-inside: avoid; break-inside: avoid; }
header h1 { font-size: 1.6em; margin: 0; }
p.label {
  text-align: center; text-transform: uppercase; letter-spacing: 0.2em;
  font-size: 0.8em; margin: 0 0 1em;
}
blockquote { margin: 1em 1.5em; }
figure { margin: 1.2em 0; text-align: center; page-break-inside: avoid; break-inside: avoid; }
figure img { max-width: 100%; height: auto; }
a { text-decoration: none; }
sup, sub { line-height: 0; font-size: 0.75em; }

/* part pages */
section.part header { margin-top: 30%; }
section.part h1 { font-size: 1.8em; }

/* dedication & epigraph */
section.dedication { margin: 30% 2em 0; text-align: center; }
p.dedication { text-align: center; text-indent: 0; font-style: italic; margin: 0.4em 0; }
section.epigraph { margin: 20% 0 0; }
section.epigraph blockquote { margin: 0 2em; }
section.epigraph p { text-align: left; font-style: italic; margin: 0 0 0.6em; }
section.epigraph p.attribution { text-align: right; font-style: normal; margin: 0.4em 0 1.6em; }

/* copyright page */
section.copyright { font-size: 0.8em; margin-top: 2em; }
section.copyright p { text-indent: 0; text-align: left; margin: 0 0 0.8em; }

/* back matter lists */
section.notes p, section.bibliography p, section.glossary p, section.index p {
  text-indent: -1.4em; margin-left: 1.4em; text-align: left;
}

/* title page */
section.titlepage { text-align: center; margin-top: 18%; }
section.titlepage h1 { font-size: 2em; margin: 0 0 0.4em; line-height: 1.2; }
section.titlepage p { text-align: center; text-indent: 0; }
p.subtitle { font-size: 1.15em; font-style: italic; margin: 0 0 0.6em; }
hr.ornament { border: 0; border-top: 1px solid; width: 3em; margin: 2em auto; opacity: 0.5; }
p.author { font-size: 1.2em; letter-spacing: 0.08em; margin: 0 0 6em; }
p.imprint { font-size: 0.8em; letter-spacing: 0.15em; text-transform: uppercase; margin: 0; }

/* contents page */
nav ol, ol.toc { list-style: none; margin: 0; padding: 0; }
ol.toc ol { margin: 0 0 0.6em 1.5em; padding: 0; list-style: none; }
ol.toc li { margin: 0.35em 0; text-align: left; }
ol.toc a { color: inherit; }
ol.toc li.part { margin-top: 1.2em; }
ol.toc li.part > a { text-transform: uppercase; letter-spacing: 0.12em; font-size: 0.85em; }

hr.scene-break {
  border: 0; height: 1.5em; margin: 1em 0; text-align: center;
  page-break-after: avoid; break-after: avoid;
}
"""

THEMES = {
    "classic": """
h1, h2, h3, h4, p.label, section.titlepage { font-family: serif; }
header h1, section.titlepage h1 { font-weight: normal; }
h2, h3 { font-weight: normal; font-variant: small-caps; letter-spacing: 0.05em; }
hr.scene-break:after { content: "*\\00a0\\00a0\\00a0*\\00a0\\00a0\\00a0*"; }
span.dropcap {
  float: left; font-size: 3.3em; line-height: 0.85; margin: 0.03em 0.08em 0 0;
}
span.lead { font-variant: small-caps; letter-spacing: 0.04em; }
""",
    "modern": """
h1, h2, h3, h4, p.label, section.titlepage h1, p.imprint, ol.toc li.part > a {
  font-family: sans-serif;
}
p { text-indent: 0; margin: 0 0 0.8em; }
header { text-align: left; margin: 2em 0 2em; }
header h1 { font-weight: bold; text-align: left; }
p.label { text-align: left; font-weight: bold; letter-spacing: 0.12em; margin-bottom: 0.6em; }
section.part header { text-align: center; }
section.part p.label, section.part h1 { text-align: center; }
h2, h3 { font-weight: bold; }
hr.scene-break { height: 0; border-top: 1px solid; width: 4em; margin: 1.6em auto; opacity: 0.4; }
span.lead { text-transform: uppercase; letter-spacing: 0.06em; font-size: 0.9em; }
""",
    "minimal": """
header h1 { font-weight: normal; font-size: 1.4em; }
p.label { letter-spacing: 0.15em; }
h2, h3 { font-weight: normal; font-style: italic; }
hr.scene-break:after { content: "*"; }
span.lead { font-variant: small-caps; }
""",
}


def stylesheet(options: BuildOptions) -> str:
    theme = options.theme if options.theme in THEMES else "classic"
    css = BASE.replace("{theme}", theme) + THEMES[theme]
    if not options.justify:
        css += "\np { text-align: left; }\n"
    return css
