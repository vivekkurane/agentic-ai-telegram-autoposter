"""Text measurement with the exact font files resvg draws with (the variable IBM Plex Sans and JetBrains Mono).

Pillow measures; resvg draws. Both read the same .ttf files and both apply the weight axis, so a measured width is
what appears (a test keeps the two within 2%). Every fit test adds a 2% safety margin on top.
"""
from __future__ import annotations

import os
from functools import lru_cache

from .. import brand as B

SANS_FILE = B.FONT_FILES["sans_variable"]
MONO_FILE = B.FONT_FILES["mono_variable"]
ICON_FILE = B.FONT_FILES["icons"]
SAFETY = 1.02
_NOTDEF_PROBE = chr(0x10FFFD)  # a private-use code point no bundled font has: renders as the "missing" glyph


class MeasureError(RuntimeError):
    """A font file is missing or unreadable."""


@lru_cache(maxsize=256)
def font(size: int, weight: int = 400, mono: bool = False):
    from PIL import ImageFont

    name = MONO_FILE if mono else SANS_FILE
    try:
        f = ImageFont.truetype(os.path.join(B.FONTS_DIR, name), size)
    except OSError as exc:
        raise MeasureError(f"font file missing or unreadable: {name}") from exc
    try:
        axes = f.get_variation_axes()
        f.set_variation_by_axes([weight if axis["name"] == b"Weight" else axis["default"] for axis in axes])
    except (OSError, AttributeError):  # a static font has no axes to set
        pass
    return f


REF_SIZE = 256  # widths are measured at this size and scaled: FreeType hinting rounds advances at small sizes


@lru_cache(maxsize=8192)
def width(text: str, size: int, weight: int = 400, mono: bool = False) -> float:
    """Unhinted advance width, as resvg lays text out (at 22px, hinted widths drift by up to 0.5px per glyph)."""
    return font(REF_SIZE, weight, mono).getlength(text) * size / REF_SIZE


def fits(text: str, size: int, max_w: float, weight: int = 400, mono: bool = False) -> bool:
    return width(text, size, weight, mono) * SAFETY <= max_w


@lru_cache(maxsize=64)
def metrics(size: int, weight: int = 400, mono: bool = False) -> tuple[int, int]:
    """(ascent, descent) in px."""
    return font(size, weight, mono).getmetrics()


def baseline(size: int, line_h: float, weight: int = 400, mono: bool = False) -> float:
    """Distance from the top of a line box to the baseline, with the glyphs centred in the box."""
    ascent, descent = metrics(size, weight, mono)
    return (line_h - (ascent + descent)) / 2 + ascent


def _greedy(words: list[str], size: int, max_w: float, weight: int, mono: bool) -> list[str] | None:
    lines: list[str] = []
    line = ""
    for word in words:
        if not fits(word, size, max_w, weight, mono):
            return None  # one word wider than the box: never break words, let the caller try a smaller size
        trial = f"{line} {word}" if line else word
        if fits(trial, size, max_w, weight, mono):
            line = trial
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def wrap(text: str, size: int, max_w: float, *, weight: int = 400, mono: bool = False, max_lines: int = 99,
         balance: bool = False) -> tuple[str, ...] | None:
    """Wrap on spaces to at most `max_lines` lines of at most `max_w` px. None when it cannot fit (never truncates).

    With `balance`, lines are made as even as possible for the same line count (nicer for titles)."""
    words = text.split()
    if not words:
        return ()
    lines = _greedy(words, size, max_w, weight, mono)
    if lines is None or len(lines) > max_lines:
        return None
    if balance and len(lines) > 1:
        lo, hi = max_w / len(lines), max_w
        best = lines
        for _ in range(12):
            mid = (lo + hi) / 2
            trial = _greedy(words, size, mid, weight, mono)
            if trial is not None and len(trial) <= len(lines):
                best, hi = trial, mid
            else:
                lo = mid
        lines = best
    return tuple(lines)


@lru_cache(maxsize=1024)
def has_glyph(ch: str, mono: bool = False) -> bool:
    """True when the font has a real glyph for `ch` (whitespace always counts as drawable)."""
    if ch.isspace():
        return True
    f = font(32, 400, mono)
    probe = f.getmask(ch)
    missing = f.getmask(_NOTDEF_PROBE)
    return not (probe.size == missing.size and bytes(probe) == bytes(missing))


def missing_glyphs(text: str, mono: bool = False) -> str:
    return "".join(sorted({ch for ch in text if not has_glyph(ch, mono)}))
