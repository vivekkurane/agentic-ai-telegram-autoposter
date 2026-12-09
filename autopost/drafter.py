from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime

import anthropic

from . import history as history_mod
from .pillars import Pillar, to_ist
from .research import Source
from .urls import normalize_url
from .validate import clean_post, validate_post

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
# Generous on purpose: models that think by default (e.g. Sonnet 5.5) spend hidden thinking tokens
# against max_tokens, and a 1,500 cap produced empty or cut-off replies. A 240-word post needs ~400.
MAX_TOKENS = 16000
# Drafting from supplied sources is a formatting-heavy task; medium effort keeps thinking modest.
EFFORT = "medium"
# Only these model families accept output_config.effort; older models (e.g. 3.7, Haiku 4.5) would 400.
EFFORT_MODEL_PREFIXES = (
    "claude-sonnet-4-6", "claude-sonnet-5", "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8",
    "claude-opus-5", "claude-fable", "claude-mythos", "claude-haiku-5",
)
SOURCE_SNIPPET_CHARS = 700
MAX_MENTIONED_LINKS = 5
# A reply shorter than this is not a post at all (refusal, question, fragment).
BROKEN_REPLY_WORDS = 60
URL_IN_TEXT_RE = re.compile(r"https?://[^\s)\]>\"'<]+")


class DraftError(RuntimeError):
    pass


@dataclass(frozen=True)
class Draft:
    text: str
    headline: str
    urls: list[str]

    def send(self, tg, chat_id: str, reply_markup: dict | None = None) -> int:
        """Send this draft to a chat (the admin for a preview, or the channel). Returns the message id."""
        return tg.send_message(chat_id, self.text, reply_markup)


def build_system_prompt(handle: str) -> str:
    return f"""You write posts for the Telegram channel "Agentic AI & Gen AI | Tools & Workflows" ({handle}).
Audience: AI engineers, developers, founders and technical learners who want practical, actionable resources, not hype.

OUTPUT RULES (strict):
1. Output ONLY the ready-to-publish post. No intro ("Here is your post"), no outro, no code fences, no commentary.
2. Telegram HTML only: <b>, <i>, <code>, <pre>, <a href="URL">. NEVER use Markdown (**, ##, [text](url)).
   Escape literal &, < and > in text as &amp;, &lt;, &gt;.
3. Length: 180 to 240 words so it fits a mobile screen without "Read more" truncation.
4. Be specific and technical. Do not invent facts, numbers, star counts, commands or URLs.
   Use ONLY information and links that appear in the research material you are given.
5. Never cover a topic or link that appears in the "already published" list.
6. Headline: at most 10 words, specific and concrete. No clickbait, no stacked clauses.
7. Link to the PRIMARY source (the GitHub repository, the paper, the official announcement or vendor docs),
   not a news write-up or aggregator about it. Sources list the links found inside each page under
   "Links mentioned"; use one of those when it is the primary source. Only if no primary source is
   in the material, link the best available page."""


STANDARD_STRUCTURE = """STRUCTURE:
<hook emoji> <b>BOLD, SPECIFIC HEADLINE</b>

Two short lines summarising what the tool / paper does.

• concrete technical detail 1
• concrete technical detail 2
• concrete technical detail 3

🔗 <a href="OFFICIAL_URL">Check it out here</a>

(Do not write the footer; it is appended automatically.)"""

ROUNDUP_STRUCTURE = """STRUCTURE:
<hook emoji> <b>TOP 5 AI BREAKTHROUGHS THIS WEEK</b>

One short intro line.

1️⃣ <b>Name</b> - one line on why builders should care (<a href="URL">link</a>)
2️⃣ ... 3️⃣ ... 4️⃣ ... 5️⃣ ... (same format, each with its own link)

(Do not write the footer; it is appended automatically.)"""


def _mentioned_links(source: Source) -> list[str]:
    """Links inside the page text (before truncation), so primary sources are visible to the model."""
    own = normalize_url(source.url)
    links: list[str] = []
    for raw in URL_IN_TEXT_RE.findall(source.content):
        url = raw.rstrip(".,;")
        if normalize_url(url) != own and url not in links:
            links.append(url)
    return links[:MAX_MENTIONED_LINKS]


def _format_sources(sources: list[Source]) -> str:
    blocks = []
    for i, s in enumerate(sources, 1):
        snippet = s.content[:SOURCE_SNIPPET_CHARS]
        date = f" | published {s.published}" if s.published else ""
        block = f"[{i}] {s.title}{date}\nURL: {s.url}\n{snippet}"
        links = _mentioned_links(s)
        if links:
            block += "\nLinks mentioned: " + ", ".join(links)
        blocks.append(block)
    return "\n\n".join(blocks)


def build_user_prompt(pillar: Pillar, sources: list[Source], history: list[dict], now: datetime) -> str:
    today = to_ist(now).strftime("%A, %d %B %Y")
    previous = []
    for entry in history[-history_mod.HISTORY_LIMIT:]:
        urls = ", ".join(entry.get("urls", []))
        previous.append(f"- {entry.get('headline', '')} ({urls})")
    already = "\n".join(previous) if previous else "(none yet)"
    structure = ROUNDUP_STRUCTURE if pillar.is_roundup else STANDARD_STRUCTURE
    return f"""Today is {today}. Content pillar: {pillar.name}.

TASK: {pillar.angle}

{structure}

ALREADY PUBLISHED (do not repeat these topics or links):
{already}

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


def draft_post(
    client: anthropic.Anthropic,
    *,
    model: str,
    handle: str,
    pillar: Pillar,
    sources: list[Source],
    history: list[dict],
    now: datetime,
) -> Draft:
    seen = history_mod.seen_urls(history)
    allowed = allowed_urls(sources)
    system = build_system_prompt(handle)
    messages: list[dict] = [{"role": "user", "content": build_user_prompt(pillar, sources, history, now)}]

    post, result = "", None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = client.messages.create(
            model=model, max_tokens=MAX_TOKENS, system=system, messages=messages, **request_options(model)
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        post = clean_post(raw, handle)
        result = validate_post(post, pillar, seen, allowed)
        truncated = getattr(response, "stop_reason", None) == "max_tokens"
        if truncated:
            # The footer is added by code, so a cut-off post can otherwise look complete.
            result.hard.append("Reply was cut off at the token limit.")

        issues = result.hard + result.soft
        if not issues:
            log.info("Draft accepted on attempt %d (%d words)", attempt, result.words)
            return Draft(post, result.headline, result.urls)

        log.warning(
            "Attempt %d issues: %s (stop_reason=%s, reply starts: %r)",
            attempt, " | ".join(issues), getattr(response, "stop_reason", None), raw[:300],
        )
        if attempt < MAX_ATTEMPTS:
            if truncated or result.words < BROKEN_REPLY_WORDS:
                # Not a usable post: don't build on it, start over from the original prompt.
                log.warning("Reply was not a usable post (%d words); restarting from the original prompt", result.words)
                messages = messages[:1]
            else:
                messages.append({"role": "assistant", "content": raw.strip() or "(empty)"})
                messages.append({
                    "role": "user",
                    "content": "Fix these problems and output the complete corrected post only:\n- " + "\n- ".join(issues),
                })

    assert result is not None
    if result.hard:
        raise DraftError("Draft failed validation: " + " | ".join(result.hard))
    log.warning("Publishing with unresolved style issues: %s", " | ".join(result.soft))
    return Draft(post, result.headline, result.urls)
