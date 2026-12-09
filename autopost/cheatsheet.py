"""The weekly cheat sheet: a swipeable album of study cards recapping what the week's posts taught.

It needs no web research. It is written from the lessons saved in history, so it cannot add facts
the channel never published.
"""
from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime

from .caption import MAX_HASHTAGS, NUMBER_EMOJI, normalize_hashtags
from .card import CardSpec, label_text, parse_card, render_card, squash
from .drafter import MAX_ATTEMPTS, MAX_TOKENS, DraftError, request_options
from .icons import ICON_NAMES
from .jsonutil import extract_json
from .pillars import Pillar, to_ist
from .poll import recent_posts
from .validate import CAPTION_MAX_CHARS, HEADLINE_MAX_WORDS, check_markup, footer_for, visible_length

log = logging.getLogger(__name__)

MIN_LESSONS = 4  # fewer than this and there is nothing worth a cheat sheet (the roundup runs instead)
LOOKBACK_DAYS = 7  # Sunday morning to Sunday morning, so no post is covered twice and none is missed
MAX_LESSONS = 24
MIN_CARDS, MAX_CARDS, GOOD_CARDS = 3, 6, (4, 6)

SYSTEM_PROMPT = """You write the weekly cheat sheet for the Telegram channel "Agentic AI & Gen AI | Tools & Workflows".
Audience: AI engineers, developers, founders and technical learners. The cheat sheet is a swipeable set of study
cards that recaps THIS WEEK'S LESSONS so a reader can review them in two minutes and save the cards.

Rules:
1. Reply with ONLY one JSON object. No commentary, no code fences. Plain text in every field: no HTML, no Markdown.
2. Use ONLY the facts, tools and commands in the lessons. Do not add new facts, numbers, tools or links.
3. Make 4 to 6 cards. Each card teaches one idea or one tool from the lessons; merge lessons that belong together.
4. Write for a phone screen: short plain sentences.

Shape:
{
  "emoji": "one hook emoji (not 📚)",
  "headline": "at most 10 words, starting with 'Cheat sheet:', e.g. Cheat sheet: RAG checks, agent loops, MCP",
  "intro": "one or two short lines on what the set covers",
  "cards": [{
    "title": "at most 55 characters",
    "highlight": ["1 to 3 key words copied exactly from the title"],
    "subtitle": "one line to remember, at most 100 characters",
    "points": [{"head": "at most 28 characters, no numbering", "body": "at most 90 characters", "icon": "icon_name"}],
    "code": ["optional command copied from the lessons, at most 3 lines of 56 characters"]
  }],
  "hashtags": ["#Tag1", "#Tag2"]
}
Each card has 3 or 4 points. Give 2 or 3 hashtags, CamelCase. Each point's icon is chosen ONLY from this list: ICON_LIST.""".replace(
    "ICON_LIST", ", ".join(ICON_NAMES)
)


@dataclass(frozen=True)
class CheatSheetDraft:
    text: str  # the caption of the first card: headline, contents list, hashtags, footer
    headline: str
    cards: tuple[CardSpec, ...]
    images: tuple[bytes, ...] = ()

    # Same shape as drafter.Draft, so history, approval and publishing treat all drafts alike.
    @property
    def urls(self) -> list[str]:
        return []

    @property
    def notes(self) -> tuple[str, ...]:
        return ()

    try_it = ""

    def send(self, tg, chat_id: str, reply_markup: dict | None = None) -> int:
        """Send the album. Albums cannot carry buttons, so a preview gets a small message under it for them."""
        if len(self.images) < 2:
            return tg.send_message(chat_id, self.text, reply_markup)
        first = tg.send_media_group(chat_id, list(self.images), self.text)
        if reply_markup:
            return tg.send_message(chat_id, "☝️ The cheat-sheet album is above. Publish it?", reply_markup)
        return first


def week_lessons(history: list[dict], now: datetime) -> list[dict]:
    """Published posts of the past week that recorded what they taught."""
    return [e for e in recent_posts(history, now, LOOKBACK_DAYS) if e.get("notes")][-MAX_LESSONS:]


def build_user_prompt(lessons: list[dict], now: datetime) -> str:
    lines = []
    for entry in lessons:
        line = f"- {entry['headline']}: " + " | ".join(entry["notes"])
        if entry.get("try_it"):
            line += f" | Try it: {entry['try_it']}"
        lines.append(line)
    return f"Today is {to_ist(now).strftime('%A, %d %B %Y')}.\n\nTHIS WEEK'S LESSONS:\n" + "\n".join(lines)


@dataclass(frozen=True)
class Spec:
    emoji: str
    headline: str
    intro: str
    cards: tuple[CardSpec, ...]
    card_issues: tuple[str, ...]
    hashtags: tuple[str, ...]
    hashtag_count: int


def parse_cheatsheet(raw: str) -> Spec:
    data = extract_json(raw)
    headline, intro = squash(data.get("headline")), squash(data.get("intro"))
    if not headline or not intro:
        raise ValueError("'headline' and 'intro' are required")
    raw_cards = data.get("cards")
    if not isinstance(raw_cards, list) or not raw_cards:
        raise ValueError("'cards' must be a list of cards")
    cards, issues = [], []
    for number, raw_card in enumerate(raw_cards, 1):
        card, card_issues = parse_card(raw_card)
        if card is None:
            issues.extend(f"Card {number}: {issue}" for issue in card_issues)
        else:
            cards.append(card)
    emoji = squash(data.get("emoji"))
    if not (1 <= len(emoji) <= 8) or any(c.isalnum() or c in "<>&" for c in emoji) or emoji.startswith("📚"):
        emoji = "🧠"
    tags, count = normalize_hashtags(data.get("hashtags"))
    return Spec(emoji, headline, intro, tuple(cards[:MAX_CARDS]), tuple(issues), tuple(tags), count)


def build_caption(spec: Spec, pillar: Pillar, handle: str) -> str:
    e = lambda s: html.escape(s, quote=False)  # noqa: E731
    # The headline already says "Cheat sheet", so there is no separate category line as on other posts.
    parts = [f"{spec.emoji} <b>{e(spec.headline)}</b>", "", e(spec.intro), "", "In this set:"]
    parts += [f"{number} {e(card.title)}" for number, card in zip(NUMBER_EMOJI, spec.cards)]
    parts += ["", "👉 Swipe through and save it for later."]
    if spec.hashtags:
        parts += ["", " ".join(spec.hashtags)]
    parts += ["", footer_for(handle)]
    return "\n".join(parts)


def _compact(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def check(spec: Spec, caption: str, lesson_text: str) -> tuple[list[str], list[str]]:
    """Returns (hard, soft) issues."""
    hard, soft = [], []
    if len(spec.cards) < MIN_CARDS:
        hard.append(f"Only {len(spec.cards)} usable cards; make {GOOD_CARDS[0]} to {GOOD_CARDS[1]}.")
    elif not GOOD_CARDS[0] <= len(spec.cards) <= GOOD_CARDS[1]:
        soft.append(f"Make {GOOD_CARDS[0]} to {GOOD_CARDS[1]} cards, not {len(spec.cards)}.")
    hard.extend(check_markup(caption))
    length = visible_length(caption)
    if length > CAPTION_MAX_CHARS:
        hard.append(f"Caption is {length} characters; the limit is {CAPTION_MAX_CHARS}. Shorten the titles and intro.")
    soft.extend(spec.card_issues)
    if len(spec.headline.split()) > HEADLINE_MAX_WORDS:
        soft.append(f"Headline is {len(spec.headline.split())} words; keep it to about 10.")
    if not 2 <= spec.hashtag_count <= MAX_HASHTAGS:
        soft.append(f"Give 2 or {MAX_HASHTAGS} hashtags, not {spec.hashtag_count}.")
    for number, card in enumerate(spec.cards, 1):
        for line in card.code:
            if _compact(line) not in lesson_text:
                soft.append(f"Card {number}: the command '{line[:40]}' is not in the lessons. Copy it exactly or remove it.")
    return hard, soft


def draft_cheatsheet(
    client, *, model: str, handle: str, pillar: Pillar, history: list[dict], now: datetime
) -> CheatSheetDraft:
    lessons = week_lessons(history, now)
    if len(lessons) < MIN_LESSONS:
        raise DraftError(f"Only {len(lessons)} lessons this week; a cheat sheet needs {MIN_LESSONS}.")
    lesson_text = _compact(" ".join(" ".join([e["headline"], *e["notes"], e.get("try_it", "")]) for e in lessons))
    messages: list[dict] = [{"role": "user", "content": build_user_prompt(lessons, now)}]

    spec, caption, hard, soft = None, "", [], []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = client.messages.create(
            model=model, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT, messages=messages, **request_options(model)
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        truncated = getattr(response, "stop_reason", None) == "max_tokens"

        unusable = False
        try:
            spec = parse_cheatsheet(raw)
            caption = build_caption(spec, pillar, handle)
            hard, soft = check(spec, caption, lesson_text)
        except ValueError as exc:
            spec, caption, soft, unusable = None, "", [], True
            hard = [f"Reply was not usable ({exc})."]
        if truncated:
            hard.append("Reply was cut off at the token limit.")

        issues = hard + soft
        if not issues:
            log.info("Cheat sheet accepted on attempt %d (%d cards)", attempt, len(spec.cards))
            return _finish(spec, caption, handle, pillar)

        log.warning(
            "Cheat sheet attempt %d issues: %s (stop_reason=%s, reply starts: %r)",
            attempt, " | ".join(issues), getattr(response, "stop_reason", None), raw[:200],
        )
        if attempt < MAX_ATTEMPTS:
            if unusable or truncated:
                messages = messages[:1]
            else:
                messages.append({"role": "assistant", "content": raw.strip()})
                messages.append({
                    "role": "user",
                    "content": "Fix these problems and reply with the complete corrected JSON only:\n- " + "\n- ".join(issues),
                })

    if hard or spec is None:
        raise DraftError("Cheat sheet failed validation: " + " | ".join(hard))
    log.warning("Publishing the cheat sheet with unresolved style issues: %s", " | ".join(soft))
    return _finish(spec, caption, handle, pillar)


def _finish(spec: Spec, caption: str, handle: str, pillar: Pillar) -> CheatSheetDraft:
    images: tuple[bytes, ...] = ()
    try:
        total = len(spec.cards)
        images = tuple(
            render_card(
                card, tag=label_text(pillar.label), pillar_key=pillar.key, handle=handle, page=f"{i} / {total}"
            )
            for i, card in enumerate(spec.cards, 1)
        )
    except Exception as exc:  # the cheat sheet then goes out as its text caption, never lost
        log.warning("Cheat-sheet cards could not be drawn (%s); posting text only.", exc)
    return CheatSheetDraft(caption, spec.headline, spec.cards, images)
