"""A ready-to-paste prompt that makes a richer infographic of a post in ChatGPT or Gemini.

It is a fixed template filled with the post's own card text, so it costs nothing and the wording on the image
can only be what the channel already published. The same prompt feeds the automatic AI images.
"""
from __future__ import annotations

from .card import CardSpec, drawable_text, label_text
from .pillars import PILLARS

ACCENT_NAMES = {
    "repos": "sky blue",
    "workflows": "violet",
    "research": "emerald green",
    "roundup": "amber",
    "cheatsheet": "pink",
}
TELEGRAM_HANDLE = "@AgenticAIGenAI"
INSTAGRAM_HANDLE = "@agenticai.genai"
WIDE_POINTS = 3


def _clean(text: str) -> str:
    return drawable_text(text)


def expected_texts(card: CardSpec, *, try_it: str = "", tag: str = "", wide: bool = False) -> list[str]:
    """Every piece of text the image is allowed to contain (the footer handles aside)."""
    texts = [_clean(card.title)]
    if tag:
        texts.append(_clean(tag))
    if card.subtitle:
        texts.append(_clean(card.subtitle))
    texts.extend(_clean(label) for label in getattr(card, "flow", ()))
    points = card.points[:WIDE_POINTS] if wide else card.points
    for point in points:
        texts.extend([_clean(point.head), _clean(point.body)])
    if try_it and not wide:
        texts.append(f"Try it: {_clean(try_it)}")
    if card.code and not wide:
        texts.extend(card.code)
    return [t for t in texts if t]


def build_prompt(
    card: CardSpec,
    *,
    pillar_key: str,
    try_it: str = "",
    wide: bool = False,
    telegram: str = TELEGRAM_HANDLE,
    instagram: str = INSTAGRAM_HANDLE,
) -> str:
    """The prompt for a 4:5 portrait infographic, or a 1.91:1 wide one (LinkedIn and X) when wide=True."""
    pillar = PILLARS.get(pillar_key)
    tag = label_text(pillar.label).upper() if pillar and pillar.label else ""
    accent = ACCENT_NAMES.get(pillar_key, "sky blue")
    highlight = ", ".join(f'"{w}"' for w in getattr(card, "highlight", ())) or "the one or two most important words"
    flow = getattr(card, "flow", ())
    points = card.points[:WIDE_POINTS] if wide else card.points

    size = "wide landscape 1.91:1 (1200x627 px)" if wide else "portrait 4:5 (1080x1350 px)"
    lines = [
        f"Create a polished educational infographic for social media, {size}.",
        "",
        "STYLE: modern tech explainer on a deep navy blue background (#0B1020 to #161E3A) with a soft glow. Clean flat "
        "vector icons, rounded panels with thin tinted borders, high contrast, large readable text, tidy spacing, "
        f"nothing cramped. Main accent colour: {accent}. Give the step panels different accent colours (blue, green, "
        "purple, orange).",
        "",
        "LAYOUT, top to bottom:",
    ]
    step = 1
    if tag:
        lines.append(f'{step}. A small rounded label with the text: "{tag}".')
        step += 1
    lines.append(
        f'{step}. The title in very large bold white text, with {highlight} highlighted in yellow: "{_clean(card.title)}".'
    )
    step += 1
    if card.subtitle:
        lines.append(f'{step}. Under it, one line in light grey: "{_clean(card.subtitle)}".')
        step += 1
    if flow and not wide:
        lines.append(
            f"{step}. A simple left-to-right flow diagram of rounded boxes joined by arrows, each box with a small icon "
            f"and one of these labels in order: {' -> '.join(chr(34) + _clean(f) + chr(34) for f in flow)}."
        )
        step += 1
    panel = "rows" if wide else "panels"
    lines.append(f"{step}. {len(points)} numbered step {panel}, each with a simple icon that fits its meaning, a bold heading and one short line:")
    for number, point in enumerate(points, 1):
        lines.append(f'   {number}. Heading "{_clean(point.head)}" - line "{_clean(point.body)}"')
    step += 1
    if card.code and not wide:
        code = " / ".join(card.code)
        lines.append(f"{step}. A dark rounded code panel in a monospace font showing exactly: {code}")
        step += 1
    if try_it and not wide:
        lines.append(
            f'{step}. A full-width yellow bar with a lightbulb icon and the text: "Try it: {_clean(try_it)}".'
        )
        step += 1
    footer = f'the Telegram paper-plane logo with "{telegram}"'
    if not wide:
        footer += f' on the left, and on the right "Follow {instagram} for a new AI tool or workflow every day."'
    else:
        footer += f' on the left and "t.me/{telegram.lstrip("@")}" on the right'
    lines.append(f"{step}. A footer with {footer}.")
    lines += [
        "",
        "RULES: use ONLY the text given above, word for word. Do not add any other words, numbers, statistics, "
        "product logos or claims. Check that every word is spelled correctly and no text is cut off or overlapping. "
        "No watermark, no photographs of people.",
    ]
    return "\n".join(lines)
