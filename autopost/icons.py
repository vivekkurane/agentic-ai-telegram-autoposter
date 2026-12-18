"""The icons a card may use: names the model can pick from, drawn from the bundled Material Icons font.

Material Icons (Apache License 2.0, see assets/fonts/LICENSE-MaterialIcons-Apache-2.0.txt) is a font, so an
icon is one glyph. Only the names below are accepted: anything else is dropped and the card shows a number.
"""
from __future__ import annotations

from . import brand as B

FONT_FILE = B.FONT_FILES["icons"]

_CODEPOINTS = {
    "search": 0xE8B6, "manage_search": 0xF02F, "travel_explore": 0xE2DB, "visibility": 0xE8F4,
    "psychology": 0xEA4A, "model_training": 0xF0CF, "smart_toy": 0xF06C, "memory": 0xE322, "auto_awesome": 0xE65F,
    "code": 0xE86F, "terminal": 0xEB8E, "data_object": 0xEAD3, "integration_instructions": 0xEF54, "bug_report": 0xE868,
    "settings": 0xE8B8, "tune": 0xE429, "build": 0xE869, "extension": 0xE87B,
    "verified_user": 0xE8E8, "security": 0xE32A, "shield": 0xE9E0, "lock": 0xE897, "key": 0xE73C,
    "storage": 0xE1DB, "dns": 0xE875, "folder": 0xE2C7, "cloud": 0xE2BD, "layers": 0xE53B,
    "description": 0xE873, "fact_check": 0xF0C5, "checklist": 0xE6B1, "rule": 0xF1C2, "check_circle": 0xE86C,
    "hub": 0xE9F4, "account_tree": 0xE97A, "alt_route": 0xF184, "compare_arrows": 0xE915, "link": 0xE157,
    "sync": 0xE627, "cached": 0xE86A, "filter_alt": 0xEF4F, "schedule": 0xE8B5,
    "bar_chart": 0xE26B, "speed": 0xE9E4, "bolt": 0xEA0B, "rocket_launch": 0xEB9B, "play_arrow": 0xE037,
    "lightbulb": 0xE0F0, "science": 0xEA4B, "school": 0xE80C, "forum": 0xE0BF, "group": 0xE7EF, "web": 0xE051,
    "send": 0xE163,
}

ICONS: dict[str, str] = {name: chr(code) for name, code in _CODEPOINTS.items()}
ICON_NAMES: tuple[str, ...] = tuple(ICONS)


def icon_char(name: object) -> str:
    """The glyph for an icon name, or '' when the name is not one we offer."""
    return ICONS.get(name, "") if isinstance(name, str) else ""
