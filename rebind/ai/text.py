"""Small text helpers shared by the structure detector and the metadata resolver."""

from __future__ import annotations

import re
import unicodedata

SMALL_WORDS = {
    "a", "an", "the", "and", "but", "or", "for", "nor", "of", "on", "in", "at", "to",
    "by", "up", "as", "vs", "via", "from", "into", "with", "per", "de", "la", "le", "du", "von",
}

ROMAN_RE = re.compile(r"^(?=[MDCLXVI])M{0,4}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$", re.I)

NUMBER_WORDS = [
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty", "twenty-one", "twenty-two", "twenty-three", "twenty-four",
    "twenty-five", "twenty-six", "twenty-seven", "twenty-eight", "twenty-nine", "thirty",
]
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
             "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10}


def normalize_space(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def fold(s: str) -> str:
    """Lowercase, strip accents/punctuation: for fuzzy comparisons."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^\w\s]", " ", s.lower().replace("&", " and "))
    return normalize_space(s)


def number_word_value(word: str) -> int | None:
    """'seven' -> 7, 'twenty-one' -> 21, 'XIV' -> 14, '12' -> 12; None if not a number."""
    w = word.strip().strip(".:").lower()
    if not w:
        return None
    if w.isdigit():
        return int(w)
    if w in NUMBER_WORDS:
        return NUMBER_WORDS.index(w)
    if w in _ORDINALS:
        return _ORDINALS[w]
    parts = re.split(r"[-\s]", w)
    if len(parts) == 2 and parts[0] in _TENS and parts[1] in NUMBER_WORDS[1:10]:
        return _TENS[parts[0]] + NUMBER_WORDS.index(parts[1])
    if w in _TENS:
        return _TENS[w]
    if ROMAN_RE.match(w):
        return roman_to_int(w)
    return None


def roman_to_int(s: str) -> int:
    vals = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
    total, prev = 0, 0
    for ch in reversed(s.lower()):
        v = vals[ch]
        total += -v if v < prev else v
        prev = max(prev, v)
    return total


def fix_letter_spacing(s: str) -> str:
    """'T H E  E N D' -> 'THE END' (OCR / letter-spaced display type)."""
    tokens = s.split(" ")
    letters = [t for t in tokens if t]
    if len(letters) < 3 or sum(len(t) == 1 for t in letters) / len(letters) < 0.8:
        return s
    words = re.split(r"\s{2,}", s.strip())
    if len(words) > 1:
        return " ".join(w.replace(" ", "") for w in words)
    return s.replace(" ", "")


def is_shouting(s: str) -> bool:
    letters = [c for c in s if c.isalpha()]
    return len(letters) >= 2 and all(c.isupper() for c in letters)


def smart_title_case(s: str) -> str:
    """Title-case a string, keeping small words lower and roman numerals upper."""
    words = s.split(" ")
    out = []
    for i, w in enumerate(words):
        core = w.strip("\"'“”‘’()[]:;,.!?")
        if not core:
            out.append(w)
            continue
        low = w.lower()
        first_or_last = i == 0 or i == len(words) - 1 or words[i - 1].endswith((":", "—", "-"))
        if ROMAN_RE.match(core) and (len(core) > 1 or core.upper() == "I") and core.upper() == core:
            out.append(w.upper())
        elif core.lower() in SMALL_WORDS and not first_or_last:
            out.append(low)
        else:
            out.append(_cap_word(low))
    return " ".join(out)


def _cap_word(w: str) -> str:
    # capitalise first letter, and after hyphens / apostrophe-prefixes like O'Brien, Mc
    w = re.sub(r"(^|[-/(\"“‘])([a-zà-ÿ])", lambda m: m.group(1) + m.group(2).upper(), w)
    w = re.sub(r"\b([oO]['’])([a-z])", lambda m: "O" + m.group(1)[1] + m.group(2).upper(), w)
    return w


def clean_display_title(s: str) -> str:
    """Make a heading presentable: fix letter spacing, drop dot leaders/page numbers, fix CAPS."""
    s = normalize_space(fix_letter_spacing(normalize_space_keep_double(s)))
    s = strip_page_number(s)
    s = s.strip(" -–—:|·•")
    if is_shouting(s) or (s.islower() and len(s) > 3):
        s = smart_title_case(s)
    return s


def normalize_space_keep_double(s: str) -> str:
    """Collapse whitespace but keep double spaces (word gaps in letter-spaced text)."""
    s = re.sub(r"[\t\r\n]+", "  ", s or "")
    return re.sub(r" {3,}", "  ", s).strip()


def strip_page_number(s: str, aggressive: bool = False) -> str:
    """Remove dot leaders + trailing page numbers ('Loomings ...... 12' -> 'Loomings')."""
    s2 = re.sub(r"(\s*[.·…_]{2,}\s*|\s{2,}|\t)(\d{1,4}|[ivxlc]{1,7})\s*$", "", s, flags=re.I)
    if s2 != s:
        return s2.rstrip()
    if aggressive:
        m = re.match(r"^(.*\D)\s+(\d{1,4})$", s)
        if m and not LABEL_RE.match(s):
            return m.group(1).rstrip(" .")
    return s


LABEL_RE = re.compile(
    r"^(chapter|chap\.?|part|book|section|volume|vol\.?|act|canto|letter)\s+"
    r"([0-9]+|[ivxlcdm]+|[a-z]+(?:-[a-z]+)?)\b\.?",
    re.I,
)


def name_case(name: str) -> str:
    """Fix author-name casing: 'deblina bhattacharyya' / 'JANE AUSTEN' -> proper case.

    Names that already have sensible mixed case ('bell hooks' excepted) are left alone
    unless some word starts lowercase while others are capitalised (e.g. 'Deblina bhattacharyya').
    """
    name = normalize_space(name)
    words = name.split(" ")
    if not words or not name:
        return name
    particles = {"van", "von", "de", "der", "den", "da", "di", "du", "la", "le", "bin", "al"}
    mixed_ok = all(w[:1].isupper() or w.lower() in particles for w in words if w[:1].isalpha())
    if mixed_ok and not is_shouting(name):
        return name
    out = []
    for i, w in enumerate(words):
        lw = w.lower()
        if i > 0 and lw in particles and i < len(words) - 1:
            out.append(lw)
        elif re.fullmatch(r"([a-z]\.)+", lw):
            out.append(lw.upper())
        else:
            cw = _cap_word(lw)
            cw = re.sub(r"^Mc([a-z])", lambda m: "Mc" + m.group(1).upper(), cw)
            out.append(cw)
    return " ".join(out)


# --------------------------------------------------------------------------- junk titles

_JUNK_TITLE_RE = re.compile(
    r"microsoft\s*word|\.(docx?|pdf|indd|qxd|rtf|odt|pages|txt|epub|mobi|azw3?|html?)\b|"
    r"^\s*(untitled|unknown|document\d*|title|book\d*|ebook|none|null|n/a)\s*$|"
    r"^\s*\d+\s*$|^[\W_]+$",
    re.I,
)
_JUNK_AUTHOR_RE = re.compile(
    r"^\s*(unknown|administrator|admin|user|owner|author|microsoft|windows user|"
    r"pc|calibre|adobe|indesign|abbyy|ocr|scanner|n/a|none|anonymous|various)\b|"
    r"\b(pc|laptop|desktop)\b|@|\d{3,}|^[a-z0-9_.-]+$",
    re.I,
)


def looks_like_junk_title(title: str | None) -> bool:
    """True for file-name-ish or tool-generated titles ('Microsoft Word - final.docx')."""
    if not title or not title.strip():
        return True
    t = title.strip()
    if _JUNK_TITLE_RE.search(t):
        return True
    if "_" in t and " " not in t:
        return True
    return bool(re.search(r"\b(final|draft|copy|v\d+|rev\d*|print|proof|layout)\b", t, re.I)
                and len(t.split()) <= 6)


def looks_like_junk_author(name: str | None) -> bool:
    if not name or len(name.strip()) < 3:
        return True
    n = name.strip()
    # an all-lowercase single token like 'john' or 'jdoe' is a login, not an author
    if " " not in n and n.islower():
        return True
    return bool(_JUNK_AUTHOR_RE.search(n)) and not re.search(r"[A-Z][a-z]+ [A-Z]", n)
