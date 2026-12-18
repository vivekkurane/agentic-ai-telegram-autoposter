"""The channel's visual identity, loaded from brand.json at the repository root (P1.3-0).

brand.json is the single source for colours, fonts, the logo path, handles, links and footer text. The renderers
(card.py, svgcard.py, imageprompt.py, notespdf.py, reelrender.py) read their constants from here instead of
keeping their own copies. The Telegram and Reel profiles are separate on purpose: they are different designs today.

The file is checked when it is loaded. A missing or invalid brand.json raises BrandError at import time: it ships
with the code, so a broken copy should stop the run (and the test step before any post) rather than draw cards with
made-up colours.
"""
from __future__ import annotations

import json
import os
import re
from types import MappingProxyType

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRAND_PATH = os.path.join(ROOT, "brand.json")
SCHEMA_VERSION = 1
PILLAR_ACCENTS = ("repos", "workflows", "research", "roundup", "cheatsheet", "interview", "studynotes")
FONT_ROLES = ("sans_variable", "mono_variable", "sans_regular", "sans_bold", "mono_regular", "icons")
FONT_FAMILIES = ("sans", "mono", "icons")
TELEGRAM_COLORS = ("bg_top", "bg_bottom", "white", "muted", "soft", "panel", "code_bg", "code_text", "tint_base", "yellow", "ink", "svg_code_bg")
PDF_COLORS = ("ink", "muted", "title", "rule")
REEL_THEME_KEYS = ("bg", "dots", "ink", "muted", "card", "line", "chip", "spoken", "unspoken")
REEL_COLORS = ("blue", "orange", "green", "red", "terminal", "terminal_text", "shadow", "white", "card_ink",
               "slot_light", "slot_dark", "badge_light", "badge_dark", "star", "plane")
TEXT_KEYS = ("card_footer", "svg_footer", "caption_footer", "caption_footer_marker")
DESIGN_PALETTE_COLORS = ("bg", "bg2", "surface", "line", "text", "soft", "muted", "mark", "code_bg", "code_text")
DESIGN_MODES = ("dark", "light")
DESIGN_ACCENTS = 3
_PALETTE_ID = re.compile(r"[a-z][a-z_-]{1,23}")
_HEX = re.compile(r"#[0-9a-f]{6}")


class BrandError(ValueError):
    """brand.json is missing, unreadable or does not have the expected shape."""


def rgb(hex_colour: str) -> tuple[int, int, int]:
    """'#38bdf8' -> (56, 189, 248)."""
    if not isinstance(hex_colour, str) or not _HEX.fullmatch(hex_colour):
        raise BrandError(f"not a #rrggbb colour: {hex_colour!r}")
    return tuple(int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))  # type: ignore[return-value]


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def _section(data: dict, path: str) -> dict:
    node = data
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            raise BrandError(f"brand.json is missing '{path}'")
        node = node[part]
    if not isinstance(node, dict):
        raise BrandError(f"brand.json '{path}' must be an object")
    return node


def _strings(section: dict, keys: tuple[str, ...], path: str) -> None:
    for key in keys:
        value = section.get(key)
        if not isinstance(value, str) or not value.strip():
            raise BrandError(f"brand.json '{path}.{key}' must be a non-empty string")


def _colours(section: dict, keys: tuple[str, ...], path: str) -> None:
    for key in keys:
        if key not in section:
            raise BrandError(f"brand.json is missing '{path}.{key}'")
        try:
            rgb(section[key])
        except BrandError as exc:
            raise BrandError(f"brand.json '{path}.{key}': {exc}") from None


def _colour_list(value, path: str) -> None:
    if not isinstance(value, list) or not value:
        raise BrandError(f"brand.json '{path}' must be a non-empty list of colours")
    for i, item in enumerate(value):
        try:
            rgb(item)
        except BrandError as exc:
            raise BrandError(f"brand.json '{path}[{i}]': {exc}") from None


def validate(data: object) -> None:
    """Raise BrandError unless data has every value the renderers need, in the right form."""
    if not isinstance(data, dict):
        raise BrandError("brand.json must hold a JSON object")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise BrandError(f"brand.json schema_version must be {SCHEMA_VERSION}, found {data.get('schema_version')!r}")
    channel = _section(data, "channel")
    _strings(channel, ("telegram_handle", "telegram_link", "instagram_handle"), "channel")
    for key in ("telegram_handle", "instagram_handle"):
        if not channel[key].startswith("@"):
            raise BrandError(f"brand.json 'channel.{key}' must start with @")
    _strings(_section(data, "assets"), ("fonts_dir", "logo"), "assets")
    _strings(_section(data, "fonts.files"), FONT_ROLES, "fonts.files")
    _strings(_section(data, "fonts.families"), FONT_FAMILIES, "fonts.families")
    text = _section(data, "text")
    _strings(text, TEXT_KEYS, "text")
    if "{handle}" not in text["caption_footer"] or text["caption_footer_marker"] not in text["caption_footer"]:
        raise BrandError("brand.json 'text.caption_footer' must contain {handle} and the caption_footer_marker text")

    accents = _section(data, "telegram.accents")
    for pillar in PILLAR_ACCENTS:
        entry = accents.get(pillar)
        if not isinstance(entry, dict):
            raise BrandError(f"brand.json is missing 'telegram.accents.{pillar}'")
        _colours(entry, ("color",), f"telegram.accents.{pillar}")
        _strings(entry, ("name",), f"telegram.accents.{pillar}")
    default = _section(data, "telegram").get("default_accent")
    if default not in accents:
        raise BrandError("brand.json 'telegram.default_accent' must name one of telegram.accents")
    _colours(_section(data, "telegram.colors"), TELEGRAM_COLORS, "telegram.colors")
    _colour_list(data["telegram"].get("steps"), "telegram.steps")

    _colours(_section(data, "pdf.colors"), PDF_COLORS, "pdf.colors")

    for theme in ("light", "dark"):
        _colours(_section(data, f"reel.themes.{theme}"), REEL_THEME_KEYS, f"reel.themes.{theme}")
    _colours(_section(data, "reel.colors"), REEL_COLORS, "reel.colors")
    _colour_list(data["reel"].get("window_dots"), "reel.window_dots")

    if "design" in data:  # optional: the P1.3-1 design engine's palettes; nothing else reads it
        _validate_design(data)


def _validate_design(data: dict) -> None:
    palettes = _section(data, "design.palettes")
    if not palettes:
        raise BrandError("brand.json 'design.palettes' must hold at least one palette")
    for pid, palette in palettes.items():
        path = f"design.palettes.{pid}"
        if not _PALETTE_ID.fullmatch(pid):
            raise BrandError(f"brand.json palette id {pid!r} must be 2-24 lowercase letters, '-' or '_'")
        if not isinstance(palette, dict):
            raise BrandError(f"brand.json '{path}' must be an object")
        if palette.get("mode") not in DESIGN_MODES:
            raise BrandError(f"brand.json '{path}.mode' must be one of {DESIGN_MODES}")
        _colours(palette, DESIGN_PALETTE_COLORS, path)
        accents = palette.get("accents")
        _colour_list(accents, f"{path}.accents")
        if len(accents) != DESIGN_ACCENTS:
            raise BrandError(f"brand.json '{path}.accents' must hold exactly {DESIGN_ACCENTS} colours")


def load(path: str = BRAND_PATH):
    """Read and check brand.json; returns a read-only view of it."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise BrandError(f"brand.json not found at {path}") from None
    except (OSError, ValueError) as exc:
        raise BrandError(f"brand.json could not be read: {exc}") from None
    validate(data)
    return _freeze(data)


BRAND = load()

# ----- Shared -------------------------------------------------------------------------------------------------------
TELEGRAM_HANDLE: str = BRAND["channel"]["telegram_handle"]
TELEGRAM_LINK: str = BRAND["channel"]["telegram_link"]
INSTAGRAM_HANDLE: str = BRAND["channel"]["instagram_handle"]
FONTS_DIR: str = os.path.join(ROOT, *BRAND["assets"]["fonts_dir"].split("/"))
LOGO_PATH: str = os.path.join(ROOT, *BRAND["assets"]["logo"].split("/"))
FONT_FILES = BRAND["fonts"]["files"]
FAMILIES = BRAND["fonts"]["families"]
TEXT = BRAND["text"]

# ----- Telegram card profile ----------------------------------------------------------------------------------------
TELEGRAM = BRAND["telegram"]
TG_COLORS = TELEGRAM["colors"]
TG_ACCENT_RGB: dict[str, tuple[int, int, int]] = {k: rgb(v["color"]) for k, v in TELEGRAM["accents"].items()}
TG_ACCENT_NAME: dict[str, str] = {k: v["name"] for k, v in TELEGRAM["accents"].items()}
TG_ACCENT_HEX: dict[str, str] = {k: v["color"] for k, v in TELEGRAM["accents"].items()}
TG_DEFAULT_ACCENT: str = TELEGRAM["default_accent"]

# ----- PDF profile --------------------------------------------------------------------------------------------------
PDF_COLORS_MAP = BRAND["pdf"]["colors"]

# ----- Reel profile -------------------------------------------------------------------------------------------------
REEL = BRAND["reel"]
REEL_COLORS_MAP = REEL["colors"]


# ----- Design engine palettes (P1.3-1; optional section) ------------------------------------------------------------
DESIGN_PALETTES = BRAND["design"]["palettes"] if "design" in BRAND else MappingProxyType({})


def reel_theme(name: str) -> dict:
    """A reel theme as reelrender uses it: background and dots as RGB tuples (Pillow), the rest as hex strings (SVG)."""
    theme = REEL["themes"][name]
    return {key: rgb(theme[key]) if key in ("bg", "dots") else theme[key] for key in REEL_THEME_KEYS}
