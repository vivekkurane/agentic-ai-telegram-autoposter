"""Palettes for the design engine, read from brand.json ("design.palettes"), and WCAG contrast helpers.

A palette changes the mood of a post; the brand anchors stay the same in every palette: the fonts, the handle and
footer text, the footer rule and the category pill, which is always filled with the pillar's own accent colour.
"""
from __future__ import annotations

from dataclasses import dataclass

from .. import brand as B


@dataclass(frozen=True)
class Palette:
    id: str
    mode: str  # "dark" or "light"
    bg: str
    bg2: str
    surface: str
    line: str
    text: str
    soft: str
    muted: str
    accents: tuple[str, str, str]
    mark: str  # highlighted title words
    code_bg: str
    code_text: str

    def accent(self, i: int) -> str:
        return self.accents[i % len(self.accents)]


def _palette(pid: str, data) -> Palette:
    return Palette(
        id=pid, mode=data["mode"], bg=data["bg"], bg2=data["bg2"], surface=data["surface"], line=data["line"],
        text=data["text"], soft=data["soft"], muted=data["muted"], accents=tuple(data["accents"]), mark=data["mark"],
        code_bg=data["code_bg"], code_text=data["code_text"],
    )


PALETTES: dict[str, Palette] = {pid: _palette(pid, data) for pid, data in B.DESIGN_PALETTES.items()}
PALETTE_IDS: tuple[str, ...] = tuple(PALETTES)
DARK_IDS: tuple[str, ...] = tuple(p for p in PALETTE_IDS if PALETTES[p].mode == "dark")
LIGHT_IDS: tuple[str, ...] = tuple(p for p in PALETTE_IDS if PALETTES[p].mode == "light")

# Text drawn on a filled shape (a pill, a badge) uses whichever of these reads best on that fill.
INK_DARK = B.TG_COLORS["bg_top"]
INK_LIGHT = B.TG_COLORS["white"]


def identity(pillar_key: str) -> str:
    """The pillar's accent colour, the same one the existing cards use."""
    return B.TG_ACCENT_HEX.get(pillar_key, B.TG_ACCENT_HEX[B.TG_DEFAULT_ACCENT])


def _channel(value: int) -> float:
    c = value / 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def luminance(hex_colour: str) -> float:
    r, g, b = B.rgb(hex_colour)
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def contrast(a: str, b: str) -> float:
    """WCAG 2 contrast ratio, 1.0 to 21.0."""
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def blend(top: str, under: str, alpha: float) -> str:
    """`top` drawn at `alpha` opacity over `under`, as a hex colour."""
    t, u = B.rgb(top), B.rgb(under)
    return "#" + "".join(f"{round(a * alpha + b * (1 - alpha)):02x}" for a, b in zip(t, u))


def best_on(fill: str, candidates: tuple[str, ...] = (INK_DARK, INK_LIGHT)) -> str:
    """The candidate colour with the highest contrast on `fill`."""
    return max(candidates, key=lambda c: contrast(c, fill))


def readable(preferred: str, fallback: str, backgrounds: tuple[str, ...], need: float = 4.5) -> str:
    """`preferred` if it reaches `need` on every background, else `fallback`."""
    return preferred if all(contrast(preferred, bg) >= need for bg in backgrounds) else fallback
