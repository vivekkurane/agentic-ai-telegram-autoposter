"""Swipeable albums of study cards written from the lessons the channel already published: the weekly cheat
sheet, interview prep and study notes. They need no web research, so they cannot add facts the channel never
published. The three differ only in their prompt, caption wording and how many lessons they need.
"""
from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime

from .caption import MAX_HASHTAGS, NUMBER_EMOJI, normalize_hashtags
from .card import CardSpec, label_text, parse_card, render_card, squash
from .drafter import MAX_ATTEMPTS, MAX_TOKENS, DraftError, request_options
from .icons import ICON_NAMES
from .jsonutil import extract_json
from .notespdf import build_pdf, pdf_filename
from .pillars import Pillar, to_ist
from . import practice
from .poll import recent_posts
from .validate import CAPTION_MAX_CHARS, HEADLINE_MAX_WORDS, check_markup, footer_for, visible_length

log = logging.getLogger(__name__)

MIN_LESSONS = 4  # fewer than this and there is nothing worth a cheat sheet (the roundup runs instead)
LOOKBACK_DAYS = 7  # Sunday morning to Sunday morning, so no post is covered twice and none is missed
MAX_LESSONS = 24
MIN_CARDS, MAX_CARDS, GOOD_CARDS = 3, 6, (4, 6)
MAX_PREVIOUS = 8  # earlier sets of the same kind, listed so the next one picks something new

_TEMPLATE = """You write {what} for the Telegram channel "Agentic AI & Gen AI | Tools & Workflows".
Audience: AI engineers, developers, founders and technical learners. {purpose}

Rules:
1. Reply with ONLY one JSON object. No commentary, no code fences. Plain text in every field: no HTML, no Markdown.
2. Use ONLY the facts, tools and commands in the lessons. Do not add new facts, numbers, tools or links.
3. {cards_rule}
4. Write for a phone screen: short plain sentences.

Shape:
{{
  "emoji": "one hook emoji (not 📚)",
  "headline": "at most 10 words, starting with '{prefix}', e.g. {example}",
  "intro": "one or two short lines on what the set covers",
  "cards": [{{
    "title": "{title_rule}",
    "highlight": ["1 to 3 key words copied exactly from the title"],
    "subtitle": "{subtitle_rule}",
    "points": [{{"head": "at most 28 characters, no numbering", "body": "at most 90 characters", "icon": "icon_name"}}],
    "code": ["optional command copied from the lessons, at most 3 lines of 56 characters"]
  }}],
  "hashtags": ["#Tag1", "#Tag2"]
}}
Each card has 3 or 4 points. Give 2 or 3 hashtags, CamelCase. Each point's icon is chosen ONLY from this list: ICON_LIST."""


@dataclass(frozen=True)
class Kind:
    system: str
    lookback: int  # days of lessons to draw on
    min_lessons: int
    fallback: str  # the pillar that runs instead when there are too few lessons
    cards: tuple[int, int]  # the good range of card counts
    swipe: str  # the line under the contents list
    contents: str = "In this set:"


def _system(**fields) -> str:
    return _TEMPLATE.format(**fields).replace("ICON_LIST", ", ".join(ICON_NAMES))


SYSTEM_PROMPT = _system(
    what="the weekly cheat sheet",
    purpose="The cheat sheet is a swipeable set of study cards that recaps THIS WEEK'S LESSONS so a reader can review them in two minutes and save the cards.",
    cards_rule="Make 4 to 6 cards. Each card teaches one idea or one tool from the lessons; merge lessons that belong together.",
    prefix="Cheat sheet:", example="Cheat sheet: RAG checks, agent loops, MCP",
    title_rule="at most 55 characters", subtitle_rule="one line to remember, at most 100 characters",
)

INTERVIEW_PROMPT = _system(
    what="an interview-prep set",
    purpose="The set is swipeable cards that prepare a reader for AI-engineer interviews, built from topics the channel has already taught. Each card is one question an interviewer could ask, with a model answer.",
    cards_rule=(
        "Make 3 to 5 cards, one interview question each, all from the lessons. Each card's points are the answer outline, "
        "in the order a candidate should say it (the direct answer first, then how it works, then the trade-off). "
        "End each card with a point whose head is 'Follow-up' and whose body is a likely follow-up question. "
        "Do not repeat a question from ALREADY POSTED."
    ),
    prefix="Interview prep:", example="Interview prep: RAG and agent questions",
    title_rule="the interview question, at most 55 characters, e.g. How do you debug a bad RAG answer?",
    subtitle_rule="the one-sentence answer to say first, at most 100 characters",
)

STUDYNOTES_PROMPT = _system(
    what="a study-notes set",
    purpose="The set is swipeable cards that teach ONE theme in depth, built from topics the channel has already taught, so a reader can learn it in five minutes and save the cards.",
    cards_rule=(
        "Pick the one theme the lessons cover best (for example RAG evaluation, agent loops or MCP) and make 4 or 5 cards about it, "
        "in this order: what it is, how it works, a worked example from the lessons, common mistakes, and what to try today. "
        "Use only the lessons that fit the theme. Do not repeat a theme from ALREADY POSTED."
    ),
    prefix="Study notes:", example="Study notes: how agent loops work",
    title_rule="what this card covers, at most 55 characters, e.g. RAG: how retrieval works",
    subtitle_rule="one line to remember, at most 100 characters",
)

KINDS: dict[str, Kind] = {
    "cheatsheet": Kind(SYSTEM_PROMPT, LOOKBACK_DAYS, MIN_LESSONS, "roundup", GOOD_CARDS, "👉 Swipe through and save it for later."),
    "interview": Kind(INTERVIEW_PROMPT, 14, 3, "workflows", (3, 5), "👉 Swipe for the answers and save it before your next interview.", "Questions in this set:"),
    "studynotes": Kind(STUDYNOTES_PROMPT, 14, 3, "research", (4, 5), "👉 Swipe through and save these notes.", "Covered in these notes:"),
}


@dataclass(frozen=True)
class CheatSheetDraft:
    text: str  # the caption of the first card: headline, contents list, hashtags, footer
    headline: str
    cards: tuple[CardSpec, ...]
    images: tuple[bytes, ...] = ()
    pdf: bytes | None = None  # the same cards as a downloadable PDF, sent right after the album
    pdf_name: str = ""
    covers: tuple[str, ...] = ()  # PRACTICE: the published curriculum lessons this set uses (P1.2b)
    theme: str = ""  # study notes and interview prep: the lesson the set is mainly about, if any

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
        self._send_pdf(tg, chat_id)
        if reply_markup:
            return tg.send_message(chat_id, "☝️ The cheat-sheet album is above. Publish it?", reply_markup)
        return first


    def _send_pdf(self, tg, chat_id: str) -> None:
        """The PDF is a bonus: if it cannot be sent, the album is already out and nothing else is lost."""
        if not self.pdf:
            return
        try:
            tg.send_document(chat_id, self.pdf, self.pdf_name or "notes.pdf", "📄 The same notes as a PDF. Save it or forward it.")
        except Exception as exc:
            log.warning("Could not send the PDF (%s); the album is already posted.", exc)


def week_lessons(history: list[dict], now: datetime, days: int = LOOKBACK_DAYS) -> list[dict]:
    """Published posts of the past `days` days that recorded what they taught."""
    return [e for e in recent_posts(history, now, days) if e.get("notes")][-MAX_LESSONS:]


def previous_headlines(history: list[dict], key: str) -> list[str]:
    """Headlines of the last sets of this kind, so the next one covers something new."""
    return [e["headline"] for e in history if e.get("pillar") == key and e.get("headline")][-MAX_PREVIOUS:]


def build_user_prompt(lessons: list[dict], now: datetime, previous: list[str] | tuple[str, ...] = (), extra: str = "") -> str:
    lines = []
    for entry in lessons:
        line = f"- {practice.entry_label(entry)}{entry['headline']}: " + " | ".join(entry["notes"])
        if entry.get("try_it"):
            line += f" | Try it: {entry['try_it']}"
        lines.append(line)
    prompt = f"Today is {to_ist(now).strftime('%A, %d %B %Y')}.\n\nTHIS WEEK'S LESSONS:\n" + "\n".join(lines)
    if previous:
        prompt += "\n\nALREADY POSTED (cover something different):\n" + "\n".join(f"- {h}" for h in previous)
    return prompt + extra


@dataclass(frozen=True)
class Spec:
    emoji: str
    headline: str
    intro: str
    cards: tuple[CardSpec, ...]
    card_issues: tuple[str, ...]
    hashtags: tuple[str, ...]
    hashtag_count: int
    covers: tuple[str, ...] = ()
    theme: str = ""
    challenge: practice.Challenge | None = None
    practice_error: str = ""  # a malformed covers/theme/challenge; it matters only when lessons are linked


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
    try:
        covers, theme = tuple(practice.parse_covers(data)), practice.parse_theme(data)
        challenge, practice_error = practice.parse_challenge(data), ""
    except ValueError as exc:
        covers, theme, challenge, practice_error = (), "", None, str(exc)
    return Spec(
        emoji, headline, intro, tuple(cards[:MAX_CARDS]), tuple(issues), tuple(tags), count,
        covers, theme, challenge, practice_error,
    )


def build_caption(spec: Spec, pillar: Pillar, handle: str, built_from: str = "") -> str:
    """`built_from`: the PRACTICE line naming and linking the covered lessons (built by practice.built_from from the
    curriculum and verified message IDs, never by the model); '' leaves the caption exactly as before P1.2b."""
    e = lambda s: html.escape(s, quote=False)  # noqa: E731
    # The headline already says "Cheat sheet", so there is no separate category line as on other posts.
    kind = KINDS.get(pillar.key, KINDS["cheatsheet"])
    parts = [f"{spec.emoji} <b>{e(spec.headline)}</b>", "", e(spec.intro)]
    if built_from:
        parts += [built_from]
    parts += ["", kind.contents]
    parts += [f"{number} {e(card.title)}" for number, card in zip(NUMBER_EMOJI, spec.cards)]
    parts += ["", kind.swipe]
    if spec.hashtags:
        parts += ["", " ".join(spec.hashtags)]
    parts += ["", footer_for(handle)]
    return "\n".join(parts)


def _compact(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def check(spec: Spec, caption: str, lesson_text: str, good: tuple[int, int] = GOOD_CARDS) -> tuple[list[str], list[str]]:
    """Returns (hard, soft) issues."""
    hard, soft = [], []
    if len(spec.cards) < MIN_CARDS:
        hard.append(f"Only {len(spec.cards)} usable cards; make {good[0]} to {good[1]}.")
    elif not good[0] <= len(spec.cards) <= good[1]:
        soft.append(f"Make {good[0]} to {good[1]} cards, not {len(spec.cards)}.")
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
    client, *, model: str, handle: str, pillar: Pillar, history: list[dict], now: datetime,
    practice_ctx: practice.Context | None = None,
) -> CheatSheetDraft:
    """PRACTICE (P1.2b): lesson entries are used only when they are confirmed published, known and recent; the set
    records the lessons it covers, and study notes that cover lessons end with a practice challenge."""
    kind = KINDS.get(pillar.key, KINDS["cheatsheet"])
    lessons = week_lessons(practice.recap_history(history, practice_ctx), now, kind.lookback)
    if len(lessons) < kind.min_lessons:
        raise DraftError(f"Only {len(lessons)} lessons lately; {pillar.name} needs {kind.min_lessons}.")
    linked = practice.linked_lessons(practice_ctx, lessons)
    lesson_text = _compact(" ".join(" ".join([e["headline"], *e["notes"], e.get("try_it", "")]) for e in lessons))
    messages: list[dict] = [{
        "role": "user",
        "content": build_user_prompt(lessons, now, previous_headlines(history, pillar.key),
                                     practice.prompt_block(practice_ctx, pillar.key, linked)),
    }]

    spec, caption, hard, soft = None, "", [], []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = client.messages.create(
            model=model, max_tokens=MAX_TOKENS, system=kind.system, messages=messages, **request_options(model)
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        truncated = getattr(response, "stop_reason", None) == "max_tokens"

        unusable = False
        try:
            spec = parse_cheatsheet(raw)
            spec, link_hard, link_soft = _with_practice(spec, practice_ctx, pillar.key, linked, kind.cards[1])
            lines_from = "" if link_hard else practice.built_from(practice_ctx, linked, list(spec.covers), handle)
            caption = build_caption(spec, pillar, handle, lines_from)
            hard, soft = check(spec, caption, lesson_text, kind.cards)
            hard, soft = hard + link_hard, soft + link_soft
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

    if hard or spec is None:  # practice issues included: the slot fails as for any other hard issue (no fallback)
        raise DraftError("Cheat sheet failed validation: " + " | ".join(hard))
    log.warning("Publishing the cheat sheet with unresolved style issues: %s", " | ".join(soft))
    return _finish(spec, caption, handle, pillar)


def _plain(spec: Spec) -> Spec:
    """The set without any practice field: exactly what it was before P1.2b."""
    return replace(spec, covers=(), theme="", challenge=None, practice_error="")


def _with_practice(spec: Spec, ctx: practice.Context | None, pillar_key: str, linked: list,
                   max_cards: int = MAX_CARDS) -> tuple[Spec, list[str], list[str]]:
    """Checks `covers`, `theme` and the challenge; a valid challenge becomes the last card (within `max_cards`).

    With no linked lesson (no context, or none published in the window) the practice fields are ignored, so the
    set is drafted and checked exactly as before P1.2b.
    """
    if not linked or ctx is None:
        return _plain(spec), [], []
    if spec.practice_error:
        return _plain(spec), [f"{spec.practice_error}."], []
    hard, soft = practice.check_links(ctx, pillar_key, linked, list(spec.covers), spec.theme)
    ch_hard, ch_soft = practice.check_challenge(ctx, pillar_key, linked, list(spec.covers), spec.challenge, spec.theme)
    hard, soft = hard + ch_hard, soft + ch_soft
    if spec.challenge is not None and not hard:
        card = practice.challenge_card(ctx, spec.challenge)
        spec = replace(spec, cards=spec.cards[:min(max_cards, MAX_CARDS) - 1] + (card,))
    return spec, hard, soft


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
    pdf, pdf_name = None, ""
    try:
        pdf = build_pdf(spec.headline, spec.intro, spec.cards, pillar_key=pillar.key, handle=handle, tag=label_text(pillar.label))
        pdf_name = pdf_filename(spec.headline)
    except Exception as exc:  # the PDF is a bonus: the album goes out without it
        log.warning("The notes PDF could not be built (%s); posting the album only.", exc)
    return CheatSheetDraft(caption, spec.headline, spec.cards, images, pdf, pdf_name, spec.covers, spec.theme)
