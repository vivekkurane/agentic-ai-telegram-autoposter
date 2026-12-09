"""The info card shown above a post: its content model, limits, and the Pillow renderer."""
from __future__ import annotations

import io
import os
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

TITLE_MAX, SUBTITLE_MAX = 60, 110
HEAD_MAX, BODY_MAX = 30, 95
POINTS_MIN, POINTS_MAX = 3, 5  # posts ask for 3-4 (readable on a phone); the roundup card has 5
CODE_LINES_MAX, CODE_WIDTH_MAX = 3, 56


class CardError(ValueError):
    """The card content is unusable or cannot be drawn."""


@dataclass(frozen=True)
class Point:
    head: str
    body: str


@dataclass(frozen=True)
class CardSpec:
    title: str
    subtitle: str
    points: tuple[Point, ...]
    code: tuple[str, ...] = ()


def squash(text: object) -> str:
    return re.sub(r"\s+", " ", text).strip() if isinstance(text, str) else ""


def truncate(text: str, limit: int) -> str:
    text = squash(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def parse_card(data: object) -> tuple[CardSpec | None, list[str]]:
    """Returns (card, issues). The card is None unless it is complete and within the limits."""
    if not isinstance(data, dict):
        return None, ["Card is missing: add a 'card' object with title, subtitle, points and code."]

    issues: list[str] = []
    title, subtitle = squash(data.get("title")), squash(data.get("subtitle"))
    if not title:
        issues.append("Card title is empty.")
    elif len(title) > TITLE_MAX:
        issues.append(f"Card title is {len(title)} characters; max {TITLE_MAX}.")
    if len(subtitle) > SUBTITLE_MAX:
        issues.append(f"Card subtitle is {len(subtitle)} characters; max {SUBTITLE_MAX}.")

    points: list[Point] = []
    raw_points = data.get("points")
    if not isinstance(raw_points, list):
        issues.append("Card 'points' must be a list.")
        raw_points = []
    for raw in raw_points:
        # The card numbers its points itself, so a "1." the model adds would show twice.
        head = re.sub(r"^\d+\s*[.):-]\s*", "", squash(raw.get("head"))) if isinstance(raw, dict) else ""
        body = squash(raw.get("body")) if isinstance(raw, dict) else ""
        if not head or not body:
            issues.append("Every card point needs a 'head' and a 'body'.")
            continue
        if len(head) > HEAD_MAX:
            issues.append(f"Card point head is {len(head)} characters; max {HEAD_MAX}: {head[:24]}...")
        if len(body) > BODY_MAX:
            issues.append(f"Card point body is {len(body)} characters; max {BODY_MAX}: {body[:24]}...")
        points.append(Point(head, body))
    if not POINTS_MIN <= len(points) <= POINTS_MAX:
        issues.append(f"Card has {len(points)} points; it needs {POINTS_MIN} to {POINTS_MAX}.")

    raw_code = data.get("code") or []
    code: list[str] = []
    if not isinstance(raw_code, list) or not all(isinstance(line, str) for line in raw_code):
        issues.append("Card 'code' must be a list of strings (or empty).")
    else:
        code = [line.rstrip() for line in raw_code if line.strip()]
        if len(code) > CODE_LINES_MAX:
            issues.append(f"Card code has {len(code)} lines; max {CODE_LINES_MAX}.")
        if any(len(line) > CODE_WIDTH_MAX for line in code):
            issues.append(f"A card code line is longer than {CODE_WIDTH_MAX} characters.")

    if issues:
        return None, issues
    return CardSpec(title, subtitle, tuple(points), tuple(code)), []


def card_from_items(headline: str, intro: str, items: list[tuple[str, str]]) -> CardSpec:
    """The roundup card is built from its five items, so it cannot disagree with the caption."""
    return CardSpec(
        title=truncate(headline, TITLE_MAX),
        subtitle=truncate(intro, SUBTITLE_MAX),
        points=tuple(Point(truncate(name, HEAD_MAX), truncate(why, BODY_MAX)) for name, why in items[:POINTS_MAX]),
    )


# --------------------------------------------------------------------------------------------------
# Rendering. Pillow is imported inside the functions, so the content model above works without it.

WIDTH, HEIGHT, MARGIN = 1080, 1350, 72
FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")
SANS, MONO = "IBMPlexSans.ttf", "JetBrainsMono.ttf"
# Accent colour per pillar; everything else is shared so the channel looks consistent.
ACCENTS = {
    "repos": (56, 189, 248),
    "workflows": (167, 139, 250),
    "research": (52, 211, 153),
    "roundup": (251, 191, 36),
    "cheatsheet": (244, 114, 182),
}
DEFAULT_ACCENT = (56, 189, 248)
BG_TOP, BG_BOTTOM = (11, 16, 32), (22, 30, 58)
WHITE, MUTED, SOFT = (248, 250, 252), (148, 163, 184), (203, 213, 225)
PANEL, CODE_BG, CODE_TEXT = (30, 41, 59), (8, 12, 24), (226, 232, 240)
# Largest first: short content is drawn big, long content shrinks until it fits.
SCALES = (1.12, 1.0, 0.92, 0.85, 0.78, 0.7, 0.64)
FOOTER_HEIGHT = 96


@lru_cache(maxsize=64)
def _font(filename: str, size: int, weight: int):
    from PIL import ImageFont

    try:
        font = ImageFont.truetype(os.path.join(FONT_DIR, filename), size)
    except OSError as exc:
        raise CardError(f"font file missing or unreadable: {filename}") from exc
    try:
        axes = font.get_variation_axes()
        font.set_variation_by_axes([weight if axis["name"] == b"Weight" else axis["default"] for axis in axes])
    except (OSError, AttributeError):  # a static font has nothing to set
        pass
    return font


def drawable_text(text: str) -> str:
    """Drop what the bundled fonts cannot draw (emoji, symbols, invisible joiners); keep everything else."""
    kept = []
    for ch in unicodedata.normalize("NFC", text):
        code = ord(ch)
        if code > 0xFFFF or 0x2600 <= code <= 0x27BF or 0xFE00 <= code <= 0xFE0F or code in (0x200B, 0x200D, 0x20E3):
            continue
        kept.append(ch)
    return re.sub(r"\s+", " ", "".join(kept)).strip()


def label_text(label: str) -> str:
    """A category label without its leading emoji, for the card's pill."""
    return drawable_text(label)


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    line = ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width:
            line = trial
            continue
        if line:
            lines.append(line)
        while len(word) > 1 and draw.textlength(word, font=font) > max_width:  # an over-long word: split it
            cut = len(word) - 1
            while cut > 1 and draw.textlength(word[:cut], font=font) > max_width:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        line = word
    if line:
        lines.append(line)
    return lines


@lru_cache(maxsize=8)
def _background(accent: tuple, size: tuple = (WIDTH, HEIGHT)):
    """The gradient with a soft glow in the accent colour. Cached; callers copy it before drawing."""
    from PIL import Image, ImageDraw, ImageFilter

    width, height = size
    image = Image.new("RGB", size, BG_TOP)
    draw = ImageDraw.Draw(image)
    for y in range(height):
        t = y / (height - 1)
        draw.line([(0, y), (width, y)], fill=tuple(round(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOTTOM)))
    glow = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((width - 420, -260, width + 260, 420), fill=accent + (70,))
    glow = glow.filter(ImageFilter.GaussianBlur(120))
    return Image.alpha_composite(image.convert("RGBA"), glow).convert("RGB")


def _compose(card: CardSpec, tag: str, accent: tuple, handle: str, scale: float, base, page: str = ""):
    """Draw the card at one scale. Returns (image, y where the content ends, y limit)."""
    from PIL import ImageDraw

    image = base.copy()
    draw = ImageDraw.Draw(image)
    width = WIDTH - 2 * MARGIN
    limit = HEIGHT - MARGIN - FOOTER_HEIGHT

    def size(n: float) -> int:
        return max(12, round(n * scale))

    # Category pill
    tag_font = _font(SANS, 26, 600)
    tag_text = label_text(tag).upper()
    pill_w = round(draw.textlength(tag_text, font=tag_font)) + 48
    pill_fill = tuple(c // 4 + 8 for c in accent)
    draw.rounded_rectangle((MARGIN, MARGIN, MARGIN + pill_w, MARGIN + 56), radius=28, fill=pill_fill)
    draw.text((MARGIN + 24, MARGIN + 28), tag_text, font=tag_font, fill=accent, anchor="lm")
    if page:  # "2 / 5" on the cards of an album
        draw.text((WIDTH - MARGIN, MARGIN + 28), page, font=_font(SANS, 30, 600), fill=MUTED, anchor="rm")
    y = MARGIN + 56 + 48

    # Title (at most 3 lines)
    title_font = _font(SANS, size(80), 700)
    title_lines = _wrap(draw, drawable_text(card.title), title_font, width)
    if len(title_lines) > 3:
        return image, limit + 1, limit
    for line in title_lines:
        draw.text((MARGIN, y), line, font=title_font, fill=WHITE)
        y += round(title_font.size * 1.14)
    y += 14

    # Subtitle (at most 2 lines)
    if card.subtitle:
        sub_font = _font(SANS, size(36), 400)
        sub_lines = _wrap(draw, drawable_text(card.subtitle), sub_font, width)
        if len(sub_lines) > 2:
            return image, limit + 1, limit
        for line in sub_lines:
            draw.text((MARGIN, y), line, font=sub_font, fill=MUTED)
            y += round(sub_font.size * 1.35)
        y += 8
    draw.rounded_rectangle((MARGIN, y + 14, MARGIN + 120, y + 19), radius=3, fill=accent)
    y += 19 + 48

    # Numbered points
    bullet = size(60)
    text_x = MARGIN + bullet + 28
    head_font, body_font = _font(SANS, size(40), 600), _font(SANS, size(31), 400)
    number_font = _font(SANS, size(34), 700)
    for number, point in enumerate(card.points, 1):
        head_lines = _wrap(draw, drawable_text(point.head), head_font, WIDTH - MARGIN - text_x)
        body_lines = _wrap(draw, drawable_text(point.body), body_font, WIDTH - MARGIN - text_x)
        top = y
        draw.ellipse((MARGIN, top, MARGIN + bullet, top + bullet), fill=accent)
        draw.text((MARGIN + bullet / 2, top + bullet / 2), str(number), font=number_font, fill=BG_TOP, anchor="mm")
        for line in head_lines:
            draw.text((text_x, y), line, font=head_font, fill=WHITE)
            y += round(head_font.size * 1.2)
        y += 6
        for line in body_lines:
            draw.text((text_x, y), line, font=body_font, fill=SOFT)
            y += round(body_font.size * 1.38)
        y = max(y, top + bullet) + round(34 * scale)

    # Command / code block
    if card.code:
        code_font = _font(MONO, min(26, size(26)), 400)  # 56 characters must fit on one line
        line_h = round(code_font.size * 1.55)
        panel_h = 2 * 30 + len(card.code) * line_h
        draw.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + panel_h), radius=22, fill=CODE_BG, outline=PANEL, width=2)
        draw.rounded_rectangle((MARGIN, y + 22, MARGIN + 6, y + panel_h - 22), radius=3, fill=accent)
        for i, line in enumerate(card.code):
            draw.text((MARGIN + 34, y + 30 + i * line_h), line, font=code_font, fill=CODE_TEXT)
        y += panel_h

    # Footer
    foot_y = HEIGHT - MARGIN
    rule_y = foot_y - FOOTER_HEIGHT + 24
    draw.line([(MARGIN, rule_y), (WIDTH - MARGIN, rule_y)], fill=PANEL, width=2)
    draw.text((MARGIN, foot_y - 20), handle, font=_font(SANS, 34, 700), fill=accent, anchor="ls")
    draw.text((WIDTH - MARGIN, foot_y - 20), "Save  |  Forward to an AI builder", font=_font(SANS, 26, 400), fill=MUTED, anchor="rs")
    return image, y, limit


def render_card(card: CardSpec, *, tag: str, pillar_key: str, handle: str, page: str = "") -> bytes:
    """Draw the info card and return it as PNG bytes. Raises CardError when it cannot be drawn."""
    try:
        import PIL  # noqa: F401
    except ImportError as exc:
        raise CardError("Pillow is not installed") from exc

    accent = ACCENTS.get(pillar_key, DEFAULT_ACCENT)
    base = _background(accent)
    for scale in SCALES:
        image, end_y, limit = _compose(card, tag, accent, handle, scale, base, page)
        if end_y <= limit:
            buffer = io.BytesIO()
            image.save(buffer, "PNG", optimize=True)
            return buffer.getvalue()
    raise CardError("the card text does not fit on the card")


# --------------------------------------------------------------------------------------------------
# The wide card (1200x627, the shape LinkedIn and X show best): title, subtitle and the first three points.
# It is a teaser that sends readers to the channel, so it has no code block and one line per point.

WIDE_WIDTH, WIDE_HEIGHT, WIDE_MARGIN = 1200, 627, 56
WIDE_FOOTER = 72
WIDE_POINTS = 3
WIDE_SCALES = (1.1, 1.0, 0.92, 0.85, 0.78)


def card_to_dict(card: CardSpec) -> dict:
    """The card as plain data, for history.json."""
    return {
        "title": card.title,
        "subtitle": card.subtitle,
        "points": [{"head": p.head, "body": p.body} for p in card.points],
        "code": list(card.code),
    }


def card_from_dict(data: object) -> CardSpec | None:
    """A card saved by card_to_dict, or None when it is missing or no longer valid."""
    card, _ = parse_card(data)
    return card


def _one_line(draw, text: str, font, max_width: int) -> str:
    """The text on a single line, cut with an ellipsis if it is too wide."""
    if draw.textlength(text, font=font) <= max_width:
        return text
    words = text.split()
    while words and draw.textlength(" ".join(words) + "…", font=font) > max_width:
        words.pop()
    return (" ".join(words) + "…") if words else text[:1] + "…"


def _compose_wide(card: CardSpec, tag: str, accent: tuple, handle: str, scale: float, base):
    """Draw the wide card at one scale. Returns (image, y where the content ends, y limit)."""
    from PIL import ImageDraw

    image = base.copy()
    draw = ImageDraw.Draw(image)
    margin, width = WIDE_MARGIN, WIDE_WIDTH - 2 * WIDE_MARGIN
    foot_y = WIDE_HEIGHT - 30
    rule_y = foot_y - WIDE_FOOTER + 26
    limit = rule_y - 18

    def size(n: float) -> int:
        return max(12, round(n * scale))

    tag_font = _font(SANS, 22, 600)
    tag_text = label_text(tag).upper()
    pill_w = round(draw.textlength(tag_text, font=tag_font)) + 40
    top = 40
    draw.rounded_rectangle((margin, top, margin + pill_w, top + 42), radius=21, fill=tuple(c // 4 + 8 for c in accent))
    draw.text((margin + 20, top + 21), tag_text, font=tag_font, fill=accent, anchor="lm")
    y = top + 42 + 24

    title_font = _font(SANS, size(52), 700)
    title_lines = _wrap(draw, drawable_text(card.title), title_font, width)
    if len(title_lines) > 2:
        return image, limit + 1, limit
    for line in title_lines:
        draw.text((margin, y), line, font=title_font, fill=WHITE)
        y += round(title_font.size * 1.14)
    y += 8

    if card.subtitle:
        sub_font = _font(SANS, size(26), 400)
        draw.text((margin, y), _one_line(draw, drawable_text(card.subtitle), sub_font, width), font=sub_font, fill=MUTED)
        y += round(sub_font.size * 1.4)
    draw.rounded_rectangle((margin, y + 8, margin + 90, y + 12), radius=2, fill=accent)
    y += 12 + 22

    bullet = size(40)
    text_x = margin + bullet + 22
    head_font, body_font, number_font = _font(SANS, size(30), 600), _font(SANS, size(24), 400), _font(SANS, size(24), 700)
    for number, point in enumerate(card.points[:WIDE_POINTS], 1):
        row = y
        draw.ellipse((margin, row, margin + bullet, row + bullet), fill=accent)
        draw.text((margin + bullet / 2, row + bullet / 2), str(number), font=number_font, fill=BG_TOP, anchor="mm")
        draw.text((text_x, y), _one_line(draw, drawable_text(point.head), head_font, WIDE_WIDTH - margin - text_x),
                  font=head_font, fill=WHITE)
        y += round(head_font.size * 1.2)
        draw.text((text_x, y), _one_line(draw, drawable_text(point.body), body_font, WIDE_WIDTH - margin - text_x),
                  font=body_font, fill=SOFT)
        y += round(body_font.size * 1.4)
        y = max(y, row + bullet) + round(16 * scale)

    draw.line([(margin, rule_y), (WIDE_WIDTH - margin, rule_y)], fill=PANEL, width=2)
    draw.text((margin, foot_y), handle, font=_font(SANS, 28, 700), fill=accent, anchor="ls")
    draw.text((WIDE_WIDTH - margin, foot_y), f"t.me/{handle.lstrip('@')}", font=_font(SANS, 24, 400), fill=MUTED, anchor="rs")
    return image, y, limit


def render_wide_card(card: CardSpec, *, tag: str, pillar_key: str, handle: str) -> bytes:
    """Draw the wide LinkedIn/X version of a card and return it as PNG bytes. Raises CardError when it cannot be drawn."""
    try:
        import PIL  # noqa: F401
    except ImportError as exc:
        raise CardError("Pillow is not installed") from exc

    accent = ACCENTS.get(pillar_key, DEFAULT_ACCENT)
    base = _background(accent, (WIDE_WIDTH, WIDE_HEIGHT))
    for scale in WIDE_SCALES:
        image, end_y, limit = _compose_wide(card, tag, accent, handle, scale, base)
        if end_y <= limit:
            buffer = io.BytesIO()
            image.save(buffer, "PNG", optimize=True)
            return buffer.getvalue()
    raise CardError("the card text does not fit on the wide card")
