"""The info card shown above a post: its content model and limits (rendering is added separately)."""
from __future__ import annotations

import re
from dataclasses import dataclass

TITLE_MAX, SUBTITLE_MAX = 60, 110
HEAD_MAX, BODY_MAX = 32, 110
POINTS_MIN, POINTS_MAX = 3, 5
CODE_LINES_MAX, CODE_WIDTH_MAX = 4, 56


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
        head = squash(raw.get("head")) if isinstance(raw, dict) else ""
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
