"""
Canonical character handling, shared across every module that normalizes tag
values and filenames (audit, standardize, import_tracks, browse).

These helpers were previously duplicated per module with slight drift (only
browse applied NFC; audit's sanitize skipped the quote table; standardize's
parse_track handled whitespace differently). They now live here once, and the
modules import them under their historical local names.
"""

import re
import unicodedata

# Audio file extensions the library tools recognize. One shared home so a new
# backend (see tagio.py) is added by extending this set, not by hunting down
# scattered glob("*.mp3") calls. Order-independent; discovery globs each.
AUDIO_EXTENSIONS: frozenset[str] = frozenset({".mp3", ".opus"})


def is_audio(path) -> bool:
    """True if *path*'s extension is a recognized audio format."""
    from pathlib import Path
    return Path(path).suffix.lower() in AUDIO_EXTENSIONS


def audio_files(folder, recursive: bool = False) -> list:
    """Sorted audio files (AUDIO_EXTENSIONS) directly in *folder*, or recursively.
    The multi-format replacement for the old sorted(glob("*.mp3")) calls.

    The reserved ``.mp3tools`` directory (settings + the streaming/transcode
    cache, whose entries can share our audio extensions) is never library
    content, so it is excluded from discovery for every consumer (audit,
    standardize, browse)."""
    from pathlib import Path
    folder = Path(folder)
    walk = folder.rglob("*") if recursive else folder.glob("*")
    return sorted(p for p in walk
                  if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS
                  and ".mp3tools" not in p.parts)

# Typographic apostrophes → ASCII '  and curly quotes → ASCII "  — the eight
# quotation marks U+2018–U+201F plus the look-alikes that show up in downloaded /
# looked-up tags in place of an apostrophe or quote (modifier-letter apostrophe,
# a bare acute accent, primes, fullwidth forms). U+02BB (ʻokina) is a letter and
# deliberately left alone.
CHAR_REPLACEMENTS: dict[str, str] = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",   # ‘ ’ ‚ ‛
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',   # “ ” „ ‟
    "\u02bc": "'",                                                # ʼ modifier letter apostrophe
    "\u00b4": "'",                                                # ´ acute accent
    "\u2032": "'", "\u2033": '"',                                 # ′ ″ primes
    "\uff07": "'", "\uff02": '"',                                 # ＇ ＂ fullwidth
}

# Filesystem-unsafe character substitutions (files and folders).
_SANITIZE_REPLACEMENTS: dict[str, str] = {
    "/": "-", "\\": "-", ":": " -", "*": "",
    "?": "", '"': "'", "<": "", ">": "", "|": "-",
}

_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def normalize(s: str) -> str:
    """Compose to Unicode NFC, then replace typographic quotes with ASCII."""
    s = unicodedata.normalize("NFC", s)
    for old, new in CHAR_REPLACEMENTS.items():
        s = s.replace(old, new)
    return s


def needs_normalization(s: str) -> bool:
    """True when normalize() would change *s* (table chars or non-NFC form)."""
    return normalize(s) != s


def sanitize(name: str) -> str:
    """Filesystem-safe name: normalize, strip unsafe chars, trim trailing '. '."""
    name = normalize(name)
    for old, new in _SANITIZE_REPLACEMENTS.items():
        name = name.replace(old, new)
    return name.rstrip(". ")


def extract_year(value: str) -> str | None:
    """First 19xx/20xx year in *value*, or None."""
    m = _YEAR_RE.search(str(value))
    return m.group(1) if m else None


def parse_track(s: str) -> tuple[int | None, int | None]:
    """Parse "N" or "N/T" → (num, total); each part None when absent/invalid."""
    parts = s.split("/")
    try:
        n = int(parts[0].strip()) if parts[0].strip() else None
        t = int(parts[1].strip()) if len(parts) > 1 and parts[1].strip() else None
        return n, t
    except ValueError:
        return None, None
