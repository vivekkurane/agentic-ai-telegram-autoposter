"""The sharing kit: ready-to-paste LinkedIn, X and Reddit posts about the week's most useful lesson.

It is written only from lessons the channel already published (no new research), and sent to the admin
chat to post by hand. Each post teaches something on its own and mentions the channel once, at the end,
added by code so the link is always exact.
"""
from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime

from .card import CardSpec, card_from_dict, label_text, render_wide_card
from .cheatsheet import week_lessons
from .config import DEFAULT_HANDLE  # the channel's Telegram handle
from .drafter import MAX_ATTEMPTS, MAX_TOKENS, DraftError, request_options
from .imageprompt import build_prompt
from .jsonutil import extract_json
from .pillars import PILLARS, to_ist

log = logging.getLogger(__name__)

MIN_LESSONS = 2
TOPIC_PILLARS = ("repos", "workflows", "research")  # one topic each; roundups and cheat sheets cover many
X_LINK_ROOM = 2 + 23  # "\n\n" plus a link, which X counts as 23 characters
X_MAX = 280 - X_LINK_ROOM
LINKEDIN_RANGE, LINKEDIN_MAX = (500, 1200), 2800
REDDIT_BODY_RANGE, REDDIT_BODY_MAX, REDDIT_TITLE_MAX = (350, 1300), 8000, 300
SUBREDDITS = {
    "repos": ("r/LocalLLaMA", "r/LLMDevs"),
    "workflows": ("r/AI_Agents", "r/LLMDevs"),
    "research": ("r/LocalLLaMA", "r/MachineLearning"),
}
LINK_RE = re.compile(r"https?://|www\.|t\.me/", re.IGNORECASE)

SYSTEM_PROMPT = """You write social posts for the owner of the Telegram channel "Agentic AI & Gen AI | Tools & Workflows".
The posts go on LinkedIn, X and Reddit to attract AI engineers, developers, founders and learners. They must be useful on their own:
a reader should learn something real, so a post is never an advert.

Pick the ONE lesson from the list that is most practical for builders, then write three posts about it.

Rules:
1. Reply with ONLY one JSON object. No commentary, no code fences. Plain text in every field: no HTML, no Markdown.
2. Use ONLY facts in the chosen lesson. Do not add numbers, claims, tools, commands or links.
3. Do not put any link or URL in any field, and do not mention the channel: the program adds those.
4. Write in the first person as someone sharing what they found, in short plain sentences. No hype, no clickbait.

Shape:
{
  "pick": 3,
  "linkedin": "500 to 1100 characters. First line is a hook that states the takeaway. Short paragraphs, 3 to 5 key points, a closing question to invite replies, then 3 hashtags. At most 2 emoji.",
  "x": "At most 240 characters. One sharp takeaway, no hashtags, no emoji.",
  "reddit": {
    "title": "At most 110 characters, factual and specific, not clickbait.",
    "body": "400 to 1200 characters. Explain how it works and how to try it, like a helpful forum answer. No marketing, no emoji."
  }
}"""


@dataclass(frozen=True)
class SharingKit:
    headline: str
    pillar: str
    linkedin: str
    x: str
    reddit_title: str
    reddit_body: str
    subreddits: tuple[str, ...]
    card: CardSpec | None = None  # the post's info card, for the wide LinkedIn/X image (None for older history)


def candidates(history: list[dict], now: datetime) -> list[dict]:
    return [e for e in week_lessons(history, now) if e.get("pillar") in TOPIC_PILLARS]


def build_user_prompt(lessons: list[dict], now: datetime) -> str:
    lines = []
    for number, entry in enumerate(lessons, 1):
        line = f"{number}. {entry['headline']}: " + " | ".join(entry["notes"])
        if entry.get("try_it"):
            line += f" | Try it: {entry['try_it']}"
        lines.append(line)
    return f"Today is {to_ist(now).strftime('%A, %d %B %Y')}.\n\nTHIS WEEK'S LESSONS:\n" + "\n".join(lines)


def _field(data: dict, key: str) -> str:
    value = data.get(key)
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise ValueError(f"'{key}' is missing or empty")
    return text


def parse_reply(raw: str, lessons: list[dict]):
    """Returns (entry, linkedin, x, title, body, hard issues, soft issues). Raises ValueError if unusable."""
    data = extract_json(raw)
    pick = data.get("pick")
    if isinstance(pick, bool) or not isinstance(pick, int) or not 1 <= pick <= len(lessons):
        raise ValueError(f"'pick' must be a lesson number from 1 to {len(lessons)}")
    reddit = data.get("reddit")
    if not isinstance(reddit, dict):
        raise ValueError("'reddit' must have a title and a body")
    linkedin, x = _field(data, "linkedin"), _field(data, "x")
    title, body = _field(reddit, "title"), _field(reddit, "body")

    hard, soft = [], []
    if any(LINK_RE.search(text) for text in (linkedin, x, title, body)):
        hard.append("Do not put links in any post: the program adds them.")
    if len(x) > X_MAX:
        hard.append(f"The X post is {len(x)} characters; the limit is {X_MAX}.")
    if len(linkedin) > LINKEDIN_MAX:
        hard.append(f"The LinkedIn post is {len(linkedin)} characters; keep it under {LINKEDIN_RANGE[1]}.")
    if len(title) > REDDIT_TITLE_MAX:
        hard.append(f"The Reddit title is {len(title)} characters; the limit is {REDDIT_TITLE_MAX}.")
    if len(body) > REDDIT_BODY_MAX:
        hard.append(f"The Reddit body is {len(body)} characters; keep it under {REDDIT_BODY_RANGE[1]}.")
    if not LINKEDIN_RANGE[0] <= len(linkedin) <= LINKEDIN_RANGE[1]:
        soft.append(f"The LinkedIn post is {len(linkedin)} characters; aim for {LINKEDIN_RANGE[0]} to {LINKEDIN_RANGE[1]}.")
    if not REDDIT_BODY_RANGE[0] <= len(body) <= REDDIT_BODY_RANGE[1]:
        soft.append(f"The Reddit body is {len(body)} characters; aim for {REDDIT_BODY_RANGE[0]} to {REDDIT_BODY_RANGE[1]}.")
    if len(title) > 110:
        soft.append(f"The Reddit title is {len(title)} characters; aim for 110 or fewer.")
    return lessons[pick - 1], linkedin, x, title, body, hard, soft


def draft_sharing(client, *, model: str, lessons: list[dict], channel_url: str, now: datetime) -> SharingKit:
    if len(lessons) < MIN_LESSONS:
        raise DraftError(f"Only {len(lessons)} topic posts this week; a sharing kit needs {MIN_LESSONS}.")
    messages: list[dict] = [{"role": "user", "content": build_user_prompt(lessons, now)}]
    parsed, hard, soft = None, [], []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = client.messages.create(
            model=model, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT, messages=messages, **request_options(model)
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        truncated = getattr(response, "stop_reason", None) == "max_tokens"
        unusable = False
        try:
            parsed = parse_reply(raw, lessons)
            hard, soft = parsed[5], parsed[6]
        except ValueError as exc:
            parsed, soft, unusable = None, [], True
            hard = [f"Reply was not usable ({exc})."]
        if truncated:
            hard.append("Reply was cut off at the token limit.")
        issues = hard + soft
        if not issues:
            break
        log.warning("Sharing kit attempt %d issues: %s", attempt, " | ".join(issues))
        if attempt < MAX_ATTEMPTS:
            if unusable or truncated:
                messages = messages[:1]
            else:
                messages.append({"role": "assistant", "content": raw.strip()})
                messages.append({
                    "role": "user",
                    "content": "Fix these problems and reply with the complete corrected JSON only:\n- " + "\n- ".join(issues),
                })
    if hard or parsed is None:
        raise DraftError("Sharing kit failed validation: " + " | ".join(hard))
    return _assemble(parsed, channel_url)


def _assemble(parsed, channel_url: str) -> SharingKit:
    entry, linkedin, x, title, body, _, _ = parsed
    source = (entry.get("urls") or [""])[0]
    reddit_body = body + (f"\n\nSource: {source}" if source else "")
    reddit_body += f"\n\nI collect these in a free Telegram channel if it helps: {channel_url}"
    return SharingKit(
        headline=entry["headline"],
        pillar=entry["pillar"],
        linkedin=f"{linkedin}\n\nI share one AI tool or workflow a day, free on Telegram: {channel_url}",
        x=f"{x}\n\n{channel_url}",
        reddit_title=title,
        reddit_body=reddit_body,
        subreddits=SUBREDDITS.get(entry["pillar"], ()),
        card=card_from_dict(entry.get("card")),
    )


def _pre(text: str) -> str:
    return f"<pre>{html.escape(text, quote=False)}</pre>"


def wide_image(kit: SharingKit, handle: str) -> bytes | None:
    """The 1200x627 LinkedIn/X card for this topic, or None if there is no card or it cannot be drawn."""
    if kit.card is None:
        return None
    try:
        return render_wide_card(kit.card, tag=label_text(PILLARS[kit.pillar].label), pillar_key=kit.pillar, handle=handle)
    except Exception as exc:  # the text posts are still worth sending
        log.warning("Could not draw the wide card: %s", exc)
        return None


def send_kit(tg, admin_chat_id: str, kit: SharingKit, handle: str = DEFAULT_HANDLE) -> None:
    """The admin gets a header, the wide image when there is one, then one tap-to-copy block per platform."""
    e = lambda s: html.escape(s, quote=False)  # noqa: E731
    image = wide_image(kit, handle)
    attach = (
        "The wide image below fits LinkedIn and X: attach it to those two posts."
        if image else "Attach the matching card from the Instagram kit (images get more attention)."
    )
    tg.send_message(
        admin_chat_id,
        f"🤝 <b>Sharing kit:</b> {e(kit.headline)}\nPost these today. {attach} Tap a block to copy it.",
        preview=False,
    )
    if image:
        tg.send_document(admin_chat_id, image, f"{kit.pillar}-linkedin-x.png", "🖼 Image for LinkedIn and X (1200×627)")
    if kit.card is not None:
        prompt = build_prompt(kit.card, pillar_key=kit.pillar, wide=True)
        tg.send_message(
            admin_chat_id,
            "🎨 <b>Optional richer image.</b> Paste this into ChatGPT or Gemini for a wide version, check the spelling, "
            "and use it on LinkedIn and X instead.\n" + _pre(prompt),
            preview=False,
        )
    tg.send_message(admin_chat_id, "<b>LinkedIn</b>\n" + _pre(kit.linkedin), preview=False)
    x_length = len(kit.x.rsplit("\n\n", 1)[0]) + X_LINK_ROOM  # X counts any link as 23 characters
    tg.send_message(admin_chat_id, f"<b>X</b> ({x_length}/280 characters)\n" + _pre(kit.x), preview=False)
    where = " or ".join(kit.subreddits) or "a relevant subreddit"
    tg.send_message(
        admin_chat_id,
        f"<b>Reddit</b> in {e(where)}. Read the subreddit rules first, and delete the last line if self-promotion "
        "is not allowed.\n" + _pre(kit.reddit_title) + "\n" + _pre(kit.reddit_body),
        preview=False,
    )
