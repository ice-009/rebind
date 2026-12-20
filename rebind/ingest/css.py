"""Just enough CSS to recover the visual signals a converter left in an EPUB: font size,
weight, style, alignment, text-indent and display:none. Only simple selectors
(`tag`, `.class`, `tag.class.other`) are understood; anything fancier is ignored."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

BASE_PX = 16.0
_HEADING_SCALE = {"h1": 2.0, "h2": 1.5, "h3": 1.25, "h4": 1.1, "h5": 1.0, "h6": 0.9}
_KEYWORD_PX = {"xx-small": 9, "x-small": 10, "small": 13, "medium": 16, "large": 18,
               "x-large": 24, "xx-large": 32, "xxx-large": 48}
_ITALIC_TAGS = {"i", "em", "cite", "var", "dfn"}
_BOLD_TAGS = {"b", "strong", "th"} | set(_HEADING_SCALE)
_SIMPLE_SELECTOR = re.compile(r"(?P<tag>[a-zA-Z][\w-]*|\*)?(?P<cls>(?:\.[\w-]+)*)")


@dataclass(frozen=True)
class Style:
    size: float = BASE_PX
    bold: bool = False
    italic: bool = False
    align: str | None = None
    indent: bool = False
    sup: bool = False
    sub: bool = False
    href: str | None = None
    pre: bool = False
    hidden: bool = False


@dataclass
class _Rule:
    tag: str | None
    classes: frozenset[str]
    decls: dict[str, str]
    order: int

    @property
    def specificity(self) -> tuple[int, int, int]:
        return (len(self.classes), self.tag is not None, self.order)


class Stylesheet:
    def __init__(self) -> None:
        self.rules: list[_Rule] = []

    def add_css(self, text: str) -> None:
        for selectors, body in _iter_rules(text):
            decls = parse_declarations(body)
            if not decls:
                continue
            for sel in selectors.split(","):
                m = _SIMPLE_SELECTOR.fullmatch(sel.strip())
                if not m or not sel.strip():
                    continue
                tag = m.group("tag")
                classes = frozenset(c for c in m.group("cls").split(".") if c)
                self.rules.append(_Rule(None if tag in (None, "*") else tag.lower(), classes,
                                        decls, len(self.rules)))

    def compute(self, tag: str, classes: set[str], inline: str | None, attrs: dict,
                parent: Style) -> Style:
        decls: dict[str, str] = {}
        matching = [r for r in self.rules
                    if (r.tag is None or r.tag == tag) and r.classes <= classes]
        for rule in sorted(matching, key=lambda r: r.specificity):
            decls.update(rule.decls)
        if inline:
            decls.update(parse_declarations(inline))
        return _apply(tag, decls, attrs, parent)


def _apply(tag: str, decls: dict[str, str], attrs: dict, parent: Style) -> Style:
    st = replace(parent, hidden=False)
    size = parse_font_size(decls["font-size"], parent.size) if "font-size" in decls else None
    if size is None:
        size = parent.size * _HEADING_SCALE.get(tag, 1.0)
        if tag == "small":
            size = parent.size * 0.83
        elif tag == "big":
            size = parent.size * 1.2
    bold = st.bold or tag in _BOLD_TAGS
    italic = st.italic or tag in _ITALIC_TAGS
    align = st.align
    if tag == "center" or (attrs.get("align") or "").lower() in ("center", "middle"):
        align = "center"
    weight = decls.get("font-weight", "")
    if weight:
        bold = weight in ("bold", "bolder") or (weight.isdigit() and int(weight) >= 600)
    fstyle = decls.get("font-style", "")
    if fstyle:
        italic = fstyle in ("italic", "oblique")
    if "text-align" in decls:
        align = {"left": "left", "start": "left", "right": "right", "end": "right",
                 "center": "center", "justify": "justify"}.get(decls["text-align"], align)
    indent = st.indent
    if "text-indent" in decls:
        val = _length(decls["text-indent"], parent.size)
        indent = val is not None and val > 1.0
    return replace(
        st, size=size, bold=bold, italic=italic, align=align, indent=indent,
        sup=st.sup or tag == "sup" or decls.get("vertical-align") == "super",
        sub=st.sub or tag == "sub" or decls.get("vertical-align") == "sub",
        pre=st.pre or tag == "pre" or decls.get("white-space", "").startswith("pre"),
        hidden=decls.get("display") == "none" or decls.get("visibility") == "hidden",
    )


def parse_declarations(body: str) -> dict[str, str]:
    out = {}
    for part in body.split(";"):
        if ":" in part:
            prop, val = part.split(":", 1)
            val = val.replace("!important", "").strip().lower()
            if val:
                out[prop.strip().lower()] = val
    return out


def parse_font_size(value: str, parent_px: float) -> float | None:
    value = value.strip().lower()
    if value in _KEYWORD_PX:
        return float(_KEYWORD_PX[value])
    if value == "smaller":
        return parent_px * 0.83
    if value == "larger":
        return parent_px * 1.2
    return _length(value, parent_px)


def _length(value: str, parent_px: float) -> float | None:
    m = re.fullmatch(r"(-?[\d.]+)\s*(em|rem|%|px|pt|ex|ch|pc|in|cm|mm)?", value.strip())
    if not m:
        return None
    try:
        n = float(m.group(1))
    except ValueError:
        return None
    unit = m.group(2) or "px"
    factors = {"em": parent_px, "rem": BASE_PX, "%": parent_px / 100, "px": 1.0, "pt": 4 / 3,
               "ex": parent_px / 2, "ch": parent_px / 2, "pc": 16.0, "in": 96.0,
               "cm": 96 / 2.54, "mm": 96 / 25.4}
    return n * factors[unit]


def _iter_rules(text: str):
    """Yield (selector, body) for plain rules, descending into @media blocks."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    i, n = 0, len(text)
    while i < n:
        brace = text.find("{", i)
        if brace < 0:
            return
        prelude = text[i:brace].strip()
        if prelude.startswith("@") and ";" in prelude:  # @import ...; @charset ...;
            prelude = prelude[prelude.rfind(";") + 1:].strip()
        depth, j = 1, brace + 1
        while j < n and depth:
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            j += 1
        body = text[brace + 1: j - 1]
        if prelude.startswith("@media"):
            yield from _iter_rules(body)
        elif not prelude.startswith("@"):
            yield prelude, body
        i = j
