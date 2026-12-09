"""Turns the model's JSON reply into a post: parsing, checks that need no network, and the Telegram-HTML caption.

The model never writes markup. It returns plain fields and this module escapes and assembles them, so a
post cannot contain broken HTML.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass

from .card import CardSpec, card_from_items, parse_card, squash
from .jsonutil import extract_json
from .notes_page import NotesPage, parse_notes_page
from .pillars import Pillar
from .validate import footer_for

DEFAULT_EMOJI = "🚀"
MAX_HASHTAGS = 3
BULLET_MAX_WORDS = 16  # the prompt asks for 14; more than this wraps to several lines on a phone
TRY_IT_KINDS = ("command", "prompt", "action")
URL_RE = re.compile(r"https?://[^\s\"'<>]+")
NUMBER_EMOJI = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣")
ROUNDUP_ITEMS = 5


@dataclass(frozen=True)
class TryIt:
    kind: str  # command | prompt | action
    text: str


@dataclass(frozen=True)
class Item:
    name: str
    why: str
    link: str


@dataclass(frozen=True)
class PostSpec:
    emoji: str
    headline: str
    summary: tuple[str, ...] = ()
    bullets: tuple[str, ...] = ()
    try_it: TryIt | None = None
    link: str = ""
    hashtags: tuple[str, ...] = ()
    intro: str = ""  # roundup only
    items: tuple[Item, ...] = ()  # roundup only
    card: CardSpec | None = None
    card_issues: tuple[str, ...] = ()
    notes_page: NotesPage | None = None  # research posts: the long-form notes behind the post
    notes_issues: tuple[str, ...] = ()
    raw_hashtag_count: int = 0

    @property
    def notes(self) -> tuple[str, ...]:
        """What a reader learned, kept in history so the weekly cheat sheet and quiz stay grounded."""
        if self.items:
            return tuple(f"{item.name}: {item.why}" for item in self.items)
        return self.bullets


def _text(data: dict, key: str, *, required: bool = True) -> str:
    value = squash(data.get(key))
    if required and not value:
        raise ValueError(f"'{key}' is missing or empty")
    return value


def _lines(data: dict, key: str) -> tuple[str, ...]:
    value = data.get(key)
    if not isinstance(value, list):
        raise ValueError(f"'{key}' must be a list of strings")
    lines = tuple(squash(v) for v in value if isinstance(v, str) and squash(v))
    if not lines:
        raise ValueError(f"'{key}' is empty")
    return lines


def _url(value: str, where: str) -> str:
    if not URL_RE.fullmatch(value):
        raise ValueError(f"{where} is not a valid http(s) URL: {value[:60]!r}")
    return value


def normalize_hashtags(raw: object) -> tuple[list[str], int]:
    """Clean hashtags (letters/digits only, one leading #). Returns (tags kept, how many the model sent)."""
    if not isinstance(raw, list):
        return [], 0
    tags: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        word = re.sub(r"[^0-9A-Za-z]", "", item)
        tag = f"#{word}" if word else ""
        if tag and tag.lower() not in {t.lower() for t in tags}:
            tags.append(tag)
    return tags[:MAX_HASHTAGS], len(tags)


def parse_post(raw: str, pillar: Pillar) -> PostSpec:
    """Parse a model reply. Raises ValueError when a required field is missing or malformed."""
    data = extract_json(raw)
    emoji = squash(data.get("emoji"))
    if not (1 <= len(emoji) <= 8) or any(c.isalnum() or c in "<>&" for c in emoji) or pillar.label.startswith(emoji):
        emoji = DEFAULT_EMOJI  # also when it would repeat the category label's own emoji
    headline = _text(data, "headline")
    hashtags, hashtag_count = normalize_hashtags(data.get("hashtags"))

    if pillar.is_roundup:
        raw_items = data.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("'items' must be a list of {name, why, link}")
        items = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                raise ValueError("every item needs name, why and link")
            items.append(Item(
                _text(entry, "name"), _text(entry, "why"), _url(_text(entry, "link"), "an item link")
            ))
        intro = _text(data, "intro")
        card = card_from_items(headline, intro, [(i.name, i.why) for i in items])
        return PostSpec(
            emoji, headline, intro=intro, items=tuple(items), hashtags=tuple(hashtags),
            card=card, raw_hashtag_count=hashtag_count,
        )

    try_it = None
    raw_try = data.get("try_it")
    if isinstance(raw_try, dict) and squash(raw_try.get("text")):
        kind = squash(raw_try.get("kind")).lower()
        try_it = TryIt(kind if kind in TRY_IT_KINDS else "action", squash(raw_try["text"]))
    card, card_issues = parse_card(data.get("card"))
    notes_page, notes_issues = parse_notes_page(data.get("notes_page")) if pillar.has_notes else (None, [])
    return PostSpec(
        notes_page=notes_page,
        notes_issues=tuple(notes_issues),
        emoji=emoji,
        headline=headline,
        summary=_lines(data, "summary"),
        bullets=_lines(data, "bullets"),
        try_it=try_it,
        link=_url(_text(data, "link"), "the link"),
        hashtags=tuple(hashtags),
        card=card,
        card_issues=tuple(card_issues),
        raw_hashtag_count=hashtag_count,
    )


def _e(text: str) -> str:
    return html.escape(text, quote=False)


def _href(url: str) -> str:
    return html.escape(url, quote=True)


def build_caption(spec: PostSpec, pillar: Pillar, handle: str) -> str:
    """The Telegram-HTML text of the post, footer included."""
    parts = [f"{spec.emoji} <b>{_e(spec.headline)}</b>"]
    if pillar.label:
        parts.append(_e(pillar.label))

    if pillar.is_roundup:
        parts.append("\n" + _e(spec.intro) + "\n")
        for number, item in zip(NUMBER_EMOJI, spec.items):
            parts.append(f'{number} <b>{_e(item.name)}</b> - {_e(item.why)} (<a href="{_href(item.link)}">link</a>)')
    else:
        parts.append("\n" + "\n".join(_e(line) for line in spec.summary) + "\n")
        parts.extend(f"• {_e(line)}" for line in spec.bullets)
        parts.append("")
        if spec.try_it:
            body = f"<code>{_e(spec.try_it.text)}</code>" if spec.try_it.kind == "command" else _e(spec.try_it.text)
            parts.append(f"💡 <b>Try it:</b> {body}")
        parts.append(f'🔗 <a href="{_href(spec.link)}">Check it out here</a>')

    if spec.hashtags:
        parts.append("\n" + " ".join(spec.hashtags))
    parts.append("\n" + footer_for(handle))
    return "\n".join(parts)


def _words(text: str) -> int:
    return len([w for w in text.split() if any(c.isalnum() for c in w)])


def _compact(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def spec_issues(spec: PostSpec, pillar: Pillar, source_text: str) -> list[str]:
    """Style problems worth a retry (never reasons to refuse to publish)."""
    issues: list[str] = []
    if not 2 <= spec.raw_hashtag_count <= MAX_HASHTAGS:
        issues.append(f"Give 2 or {MAX_HASHTAGS} hashtags, not {spec.raw_hashtag_count}.")
    if pillar.is_roundup:
        if len(spec.items) != ROUNDUP_ITEMS:
            issues.append(f"Roundup needs exactly {ROUNDUP_ITEMS} items, not {len(spec.items)}.")
        return issues

    if len(spec.summary) != 2:
        issues.append(f"Summary must be exactly 2 short lines, not {len(spec.summary)}.")
    for line in spec.bullets:
        if _words(line) > BULLET_MAX_WORDS:
            issues.append(f"Bullet is {_words(line)} words; keep each to one short line: {line[:40]}...")
            break
    if spec.try_it and spec.try_it.kind == "command" and _compact(spec.try_it.text) not in source_text:
        issues.append(
            "The try_it command is not in the research material. Copy it exactly, or use kind 'action' "
            "with a plain-language step, or set try_it to null."
        )
    issues.extend(spec.card_issues)
    issues.extend(spec.notes_issues)
    return issues


def add_notes_link(caption: str, url: str) -> str:
    """Put the "Read the full notes" line right under the source link."""
    line = f'📖 <a href="{_href(url)}">Read the full notes</a>'
    lines = caption.split("\n")
    for i, existing in enumerate(lines):
        if existing.startswith("🔗"):
            lines.insert(i + 1, line)
            return "\n".join(lines)
    return caption
