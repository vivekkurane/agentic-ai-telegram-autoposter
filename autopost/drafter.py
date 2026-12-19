from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable, Sequence

import anthropic

from . import history as history_mod
from .caption import add_notes_link, build_caption, parse_post, spec_issues
from .card import CardSpec, label_text, render_card
from .icons import ICON_NAMES
from .notes_page import NotesError, NotesPage, create_page
from .pillars import Pillar, to_ist
from .research import Source
from .urls import normalize_url
from .validate import CAPTION_MAX_CHARS, Validation, validate_post, visible_length

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
# Generous on purpose: models that think by default (e.g. Sonnet 5.5) spend hidden thinking tokens
# against max_tokens, and a 1,500 cap produced empty or cut-off replies. A reply is ~800 tokens.
MAX_TOKENS = 16000
# Drafting from supplied sources is a formatting-heavy task; medium effort keeps thinking modest.
EFFORT = "medium"
# Only these model families accept output_config.effort; older models (e.g. 3.7, Haiku 4.5) would 400.
EFFORT_MODEL_PREFIXES = (
    "claude-sonnet-4-6", "claude-sonnet-5", "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8",
    "claude-opus-5", "claude-fable", "claude-mythos", "claude-haiku-5",
)
# Enough of each page for the model to explain how something works instead of guessing.
SOURCE_SNIPPET_CHARS = 1500
# Sources read in full (a README, a paper page) show much more of the page.
FULL_TEXT_CHARS = 6000
MAX_MENTIONED_LINKS = 5
URL_IN_TEXT_RE = re.compile(r"https?://[^\s)\]>\"'<]+")


class DraftError(RuntimeError):
    pass


@dataclass(frozen=True)
class Draft:
    text: str  # the Telegram-HTML caption (or the whole post when there is no image)
    headline: str
    urls: list[str]
    notes: tuple[str, ...] = ()  # what the post teaches; kept in history for the weekly cheat sheet and quiz
    try_it: str = ""
    card: CardSpec | None = None  # content of the info card
    image: bytes | None = None  # the rendered card (PNG), when there is one
    notes_page: NotesPage | None = None  # research posts: the long-form notes, published as a Telegraph page
    notes_url: str = ""  # where that page ended up
    affiliate: str = ""  # name of the affiliate link added to the caption, if any
    image_source: str = "card"  # "svg" (Claude-designed card), "design" (design engine, dry runs only for now), else "card"
    image_note: str = ""  # why the standard card was used instead of the SVG one (shown in the approval preview)
    design_meta: dict | None = None  # sanitised design-engine metadata (admin and history only, never the caption)

    def send(self, tg, chat_id: str, reply_markup: dict | None = None) -> int:
        """Send this draft to a chat (the admin for a preview, or the channel). Returns the message id."""
        if self.image:
            return tg.send_photo(chat_id, self.image, self.text, reply_markup)
        return tg.send_message(chat_id, self.text, reply_markup)


def with_image(draft: Draft, pillar: Pillar, handle: str) -> Draft:
    """Attach the rendered info card. If it cannot be drawn the post goes out as text, never lost."""
    if draft.card is None or draft.image:  # nothing to draw, or the SVG card is already attached
        return draft
    try:
        image = render_card(
            draft.card, tag=label_text(pillar.label), pillar_key=pillar.key, handle=handle, try_it=draft.try_it
        )
    except Exception as exc:  # a missing font or odd text must not cost a post
        log.warning("Info card could not be drawn (%s); the post will be text only.", exc)
        return draft
    return replace(draft, image=image)


def with_notes_page(draft: Draft, handle: str) -> Draft:
    """Publish the long-form notes (research posts) and link them from the caption. Failing only drops the link."""
    if draft.notes_page is None:
        return draft
    try:
        url = create_page(draft.notes_page, source_url=draft.urls[0] if draft.urls else "", handle=handle)
    except NotesError as exc:
        log.warning("Notes page could not be created (%s); posting without the link.", exc)
        return draft
    text = add_notes_link(draft.text, url)
    if visible_length(text) > CAPTION_MAX_CHARS:
        log.warning("The notes link would push the caption over %d characters; posting without it.", CAPTION_MAX_CHARS)
        return draft
    return replace(draft, text=text, notes_url=url)


def build_system_prompt(handle: str) -> str:
    return f"""You write posts for the Telegram channel "Agentic AI & Gen AI | Tools & Workflows" ({handle}).
Audience: AI engineers, developers, founders and technical learners who want practical, actionable resources, not hype.
Every post must TEACH: after reading it and its info card, a subscriber knows what the thing is, how it works,
and one concrete way to try it today.

OUTPUT RULES (strict):
1. Reply with ONLY one JSON object, in the shape you are given. No commentary, no code fences.
2. Every field is plain text. No HTML and no Markdown: the program formats the post for you.
3. Be specific and technical. Do not invent facts, numbers, star counts, commands or URLs.
   Use ONLY information and links that appear in the research material you are given.
4. Never cover a topic or link that appears in the "already published" list.
5. Headline: at most 10 words, specific and concrete. No clickbait, no stacked clauses.
6. Link to the PRIMARY source (the GitHub repository, the paper, the official announcement or vendor docs),
   not a news write-up or aggregator about it. Sources list the links found inside each page under
   "Links mentioned"; use one of those when it is the primary source. Only if no primary source is
   in the material, link the best available page.
7. Write for a phone screen: short plain sentences, no filler, no emoji except the one hook emoji."""


STANDARD_SPEC = """REPLY FORMAT: one JSON object with exactly these fields.
{
  "emoji": "one hook emoji that fits the topic (not 🧰, ⚙️, 🔬 or 📅)",
  "headline": "at most 10 words",
  "summary": ["line 1: what it is", "line 2: why builders should care"],
  "bullets": ["takeaway 1", "takeaway 2", "takeaway 3"],
  "try_it": {"kind": "command | prompt | action", "text": "..."},
  "link": "https://primary-source-url",
  "hashtags": ["#Tag1", "#Tag2"],
  "card": {
    "title": "at most 55 characters",
    "highlight": ["1 to 3 key words copied exactly from the title"],
    "subtitle": "one line, at most 100 characters",
    "flow": ["optional stage 1", "stage 2", "stage 3"],
    "points": [{"head": "at most 28 characters, no numbering", "body": "at most 90 characters", "icon": "icon_name"}],
    "code": ["optional command or code line copied from the material"]
  }
}
Field rules:
- summary: exactly 2 lines, each at most 22 words.
- bullets: exactly 3, each ONE short line (at most 14 words) with a concrete technical detail.
- try_it: one thing the reader can do today. Use kind "command" ONLY for a command that appears verbatim in the
  research material. Otherwise use "prompt" (a short prompt to paste into an AI tool) or "action" (one concrete
  step, at most 20 words). Use null if nothing honest fits. Never invent flags, package names or commands.
- hashtags: 2 or 3, CamelCase, no spaces (for example "#AIAgents", "#MCP").
- card: the visual notes that go deeper than the caption. 3 or 4 points that explain how it works or the steps to
  use it, in order. Do not repeat the bullets word for word. "code" holds at most 3 lines of at most 56 characters,
  copied from the material, or an empty list.
- card.highlight: the 1 to 3 most important words of the title, spelled exactly as in the title (they are shown in yellow).
- card.flow: ONLY when the topic is a pipeline or sequence of stages (an agent loop, a request path, a build
  process): 3 to 5 stage names, each at most 16 characters, in order, using terms from the material. Otherwise [].
- card.points[].icon: one icon name per point that fits its meaning, chosen ONLY from this list: ICON_LIST.""".replace(
    "ICON_LIST", ", ".join(ICON_NAMES)
)

NOTES_SPEC = """
Also add this field for readers who want more depth. It becomes a full-length notes page linked from the post:
  "notes_page": {
    "title": "at most 80 characters",
    "sections": [{"heading": "at most 50 characters", "paragraphs": ["2 or 3 short paragraphs"], "bullets": ["optional list"]}]
  }
3 to 6 sections, 250 to 450 words in total: what it is, how it works, the evidence or results, what builders should
do with it, and its limits. Use ONLY facts from the research material."""

ROUNDUP_SPEC = """REPLY FORMAT: one JSON object with exactly these fields.
{
  "emoji": "one hook emoji",
  "headline": "TOP 5 ... THIS WEEK, at most 10 words",
  "intro": "one short line, at most 20 words",
  "items": [{"name": "at most 30 characters", "why": "at most 100 characters: why builders should care", "link": "https://..."}],
  "hashtags": ["#Tag1", "#Tag2"]
}
Field rules: exactly 5 distinct items, each with its own primary-source link. hashtags: 2 or 3, CamelCase."""


def _mentioned_links(source: Source) -> list[str]:
    """Links inside the page text (before truncation), so primary sources are visible to the model."""
    own = normalize_url(source.url)
    links: list[str] = []
    for raw in URL_IN_TEXT_RE.findall(source.content):
        url = raw.rstrip(".,;")
        if normalize_url(url) != own and url not in links:
            links.append(url)
    return links[:MAX_MENTIONED_LINKS]


def _shown(source: Source) -> str:
    """The part of a source the model is shown."""
    return source.content[: FULL_TEXT_CHARS if source.full else SOURCE_SNIPPET_CHARS]


def _format_sources(sources: list[Source]) -> str:
    blocks = []
    for i, s in enumerate(sources, 1):
        snippet = _shown(s)
        date = f" | published {s.published}" if s.published else ""
        full = " | FULL TEXT" if s.full else ""
        block = f"[{i}] {s.title}{date}{full}\nURL: {s.url}\n{snippet}"
        links = _mentioned_links(s)
        if links:
            block += "\nLinks mentioned: " + ", ".join(links)
        blocks.append(block)
    return "\n\n".join(blocks)


def avoid_block(avoid: Sequence[str]) -> str:
    """P1.2b: subtopics already covered 2+ times this week by new posts, for news and tool posts to steer away from."""
    if not avoid:
        return ""
    return (
        "\n\nAVOID THESE SUBTOPICS THIS WEEK (each already has 2+ posts in the last 7 days; choose a source about "
        "something else):\n" + "\n".join(f"- {line}" for line in avoid)
    )


def build_user_prompt(pillar: Pillar, sources: list[Source], history: list[dict], now: datetime,
                      avoid: Sequence[str] = ()) -> str:
    today = to_ist(now).strftime("%A, %d %B %Y")
    previous = []
    for entry in history[-history_mod.HISTORY_LIMIT:]:
        urls = ", ".join(entry.get("urls", []))
        previous.append(f"- {entry.get('headline', '')} ({urls})")
    already = "\n".join(previous) if previous else "(none yet)"
    spec = ROUNDUP_SPEC if pillar.is_roundup else STANDARD_SPEC
    if pillar.has_notes:
        spec += NOTES_SPEC
    deep = (
        "\nSources marked FULL TEXT are the whole page and the best candidates. Choose among all sources, but prefer one of "
        "those, and use its real details (how it works, steps, commands, numbers) rather than a general summary.\n"
        if any(s.full for s in sources) else ""
    )
    return f"""Today is {today}. Content pillar: {pillar.name}.

TASK: {pillar.angle}
{deep}
{spec}

ALREADY PUBLISHED (do not repeat these topics or links):
{already}{avoid_block(avoid)}

RESEARCH MATERIAL:
{_format_sources(sources)}"""


def allowed_urls(sources: list[Source]) -> set[str]:
    """Links the model may cite: the sources themselves plus URLs mentioned inside their text."""
    allowed: set[str] = set()
    for s in sources:
        allowed.add(normalize_url(s.url))
        allowed.update(normalize_url(u.rstrip(".,;")) for u in URL_IN_TEXT_RE.findall(s.content))
    return allowed


def request_options(model: str) -> dict:
    if model.startswith(EFFORT_MODEL_PREFIXES):
        return {"output_config": {"effort": EFFORT}}
    return {}


def _source_text(sources: list[Source]) -> str:
    """What the model was shown, normalised, for checking that a quoted command really is in it."""
    shown = " ".join(f"{s.title} {_shown(s)}" for s in sources)
    return re.sub(r"\s+", " ", shown).strip().lower()


def draft_post(
    client: anthropic.Anthropic,
    *,
    model: str,
    handle: str,
    pillar: Pillar,
    sources: list[Source],
    history: list[dict],
    now: datetime,
    avoid: Sequence[str] = (),
    avoid_hits: Callable[[list[str]], list[str]] | None = None,
) -> Draft:
    """`avoid` lists saturated subtopics for the prompt; `avoid_hits` names the ones a draft still touches. A hit is a
    soft issue: the draft is redrafted within the usual attempts and, if it still hits, reaches the admin with a
    warning. It never blocks a post (P1.2 rev 1 §5)."""
    seen = history_mod.seen_urls(history)
    allowed = allowed_urls(sources)
    source_text = _source_text(sources)
    system = build_system_prompt(handle)
    messages: list[dict] = [{"role": "user", "content": build_user_prompt(pillar, sources, history, now, avoid)}]

    caption, spec, result = "", None, Validation()
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = client.messages.create(
            model=model, max_tokens=MAX_TOKENS, system=system, messages=messages, **request_options(model)
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        truncated = getattr(response, "stop_reason", None) == "max_tokens"

        unusable = False
        try:
            spec = parse_post(raw, pillar)
            caption = build_caption(spec, pillar, handle)
            result = validate_post(caption, pillar, seen, allowed)
            result.soft.extend(spec_issues(spec, pillar, source_text))
            if avoid_hits is not None:
                hit = avoid_hits(draft_texts(result.headline, spec))
                if hit:
                    result.soft.append(
                        "This draft is about " + ", ".join(hit) + ", a subtopic to avoid this week (2+ posts in the "
                        "last 7 days). Pick a source about a different subtopic."
                    )
        except ValueError as exc:  # includes json.JSONDecodeError
            spec, caption, unusable = None, "", True
            result = Validation(hard=[f"Reply was not a usable post ({exc})."])
        if truncated:
            result.hard.append("Reply was cut off at the token limit.")

        issues = result.hard + result.soft
        if not issues:
            log.info("Draft accepted on attempt %d (%d words)", attempt, result.words)
            return _finish(caption, result, spec)

        log.warning(
            "Attempt %d issues: %s (stop_reason=%s, reply starts: %r)",
            attempt, " | ".join(issues), getattr(response, "stop_reason", None), raw[:300],
        )
        if attempt < MAX_ATTEMPTS:
            if truncated or unusable:
                # Nothing usable to build on: start over from the original prompt.
                log.warning("Reply was not usable; restarting from the original prompt")
                messages = messages[:1]
            else:
                messages.append({"role": "assistant", "content": raw.strip() or "(empty)"})
                messages.append({
                    "role": "user",
                    "content": "Fix these problems and reply with the complete corrected JSON only:\n- " + "\n- ".join(issues),
                })

    if result.hard or spec is None:
        raise DraftError("Draft failed validation: " + " | ".join(result.hard))
    log.warning("Publishing with unresolved style issues: %s", " | ".join(result.soft))
    return _finish(caption, result, spec)


def draft_texts(headline: str, spec) -> list[str]:
    """The parts of a draft that say what it is about: headline, key points and the try-it line."""
    try_it = getattr(getattr(spec, "try_it", None), "text", "") or ""
    return [headline or "", *getattr(spec, "notes", ()), try_it]


def _finish(caption: str, result: Validation, spec) -> Draft:
    return Draft(
        text=caption,
        headline=result.headline,
        urls=result.urls,
        notes=spec.notes,
        try_it=spec.try_it.text if spec.try_it else "",
        card=spec.card,  # None when its content was unusable: the post then goes out as text only
        notes_page=spec.notes_page,
    )
