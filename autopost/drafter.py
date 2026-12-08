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
MAX_TOKENS = 1500
SOURCE_SNIPPET_CHARS = 700
URL_IN_TEXT_RE = re.compile(r"https?://[^\s)\]>\"'<]+")


class DraftError(RuntimeError):
    pass


@dataclass(frozen=True)
class Draft:
    text: str
    headline: str
    urls: list[str]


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
5. Never cover a topic or link that appears in the "already published" list."""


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


def _format_sources(sources: list[Source]) -> str:
    blocks = []
    for i, s in enumerate(sources, 1):
        snippet = s.content[:SOURCE_SNIPPET_CHARS]
        date = f" | published {s.published}" if s.published else ""
        blocks.append(f"[{i}] {s.title}{date}\nURL: {s.url}\n{snippet}")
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
        response = client.messages.create(model=model, max_tokens=MAX_TOKENS, system=system, messages=messages)
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        post = clean_post(raw, handle)
        result = validate_post(post, pillar, seen, allowed)

        issues = result.hard + result.soft
        if not issues:
            log.info("Draft accepted on attempt %d (%d words)", attempt, result.words)
            return Draft(post, result.headline, result.urls)

        log.warning("Attempt %d issues: %s", attempt, " | ".join(issues))
        if attempt < MAX_ATTEMPTS:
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
