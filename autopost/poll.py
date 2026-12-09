from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .drafter import MAX_ATTEMPTS, MAX_TOKENS, DraftError, request_options
from .pillars import to_ist

log = logging.getLogger(__name__)

# Telegram limits, and softer limits that keep a poll readable on a phone.
QUESTION_MAX, OPTION_MAX = 300, 100
QUESTION_SOFT, OPTION_SOFT = 140, 45
MIN_OPTIONS, MAX_OPTIONS = 2, 10
GOOD_OPTION_COUNTS = (4, 5)
LOOKBACK_DAYS = 8

SYSTEM_PROMPT = """You write the weekly poll for the Telegram channel "Agentic AI & Gen AI | Tools & Workflows".
Audience: AI engineers, developers, founders and technical learners.

Write ONE poll: a quick builder survey with a practical question people can answer in one tap about the
tools, models, frameworks or practices they use. It should connect to the themes of this week's posts, but
nobody should need to have read them to answer.

Rules:
1. Output ONLY a JSON object: {"question": "...", "options": ["...", "..."]}. No commentary, no code fences.
2. Plain text only: no HTML, no Markdown, no emoji.
3. Question: one sentence, at most 120 characters, neutral wording, ending with a question mark.
4. 4 or 5 options, each at most 40 characters, mutually exclusive. No yes/no polls. When the list cannot be
   exhaustive, make the last option "Other" or "None of these".
5. Do not promote a product, and never repeat a question from the "already asked" list."""


@dataclass(frozen=True)
class PollDraft:
    question: str
    options: tuple[str, ...]

    # Same shape as drafter.Draft, so history, approval and publishing treat both alike.
    @property
    def headline(self) -> str:
        return self.question

    @property
    def urls(self) -> list[str]:
        return []

    @property
    def text(self) -> str:
        """Readable form, used for dry runs."""
        return "📊 " + self.question + "\n" + "\n".join(f"  ○ {option}" for option in self.options)

    def send(self, tg, chat_id: str, reply_markup: dict | None = None) -> int:
        return tg.send_poll(chat_id, self.question, list(self.options), reply_markup)


def _norm(text: str) -> str:
    return re.sub(r"\W+", " ", text.lower()).strip()


def week_headlines(history: list[dict], now: datetime) -> list[str]:
    """Headlines of posts published in the last week (polls and skipped drafts excluded)."""
    cutoff = (to_ist(now).date() - timedelta(days=LOOKBACK_DAYS)).isoformat()
    return [
        e["headline"]
        for e in history
        if e.get("headline")
        and e.get("status", "published") == "published"
        and e.get("pillar") != "poll"
        and e.get("date", "") >= cutoff
    ]


def past_questions(history: list[dict]) -> list[str]:
    return [e["headline"] for e in history if e.get("pillar") == "poll" and e.get("headline")]


def build_user_prompt(history: list[dict], now: datetime) -> str:
    posts = week_headlines(history, now)
    asked = past_questions(history)
    posts_block = "\n".join(f"- {h}" for h in posts) or "(no posts this week; pick a general agentic-AI tooling topic)"
    asked_block = "\n".join(f"- {q}" for q in asked) or "(none yet)"
    return (
        f"Today is {to_ist(now).strftime('%A, %d %B %Y')}.\n\n"
        f"THIS WEEK'S POSTS:\n{posts_block}\n\n"
        f"POLLS ALREADY ASKED (do not repeat):\n{asked_block}"
    )


def parse_poll(raw: str) -> tuple[str, tuple[str, ...]]:
    text = raw.strip()
    text = re.sub(r"^```[a-zA-Z]*\s*\n", "", text)
    text = re.sub(r"\n```\s*$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found")
    data = json.loads(text[start : end + 1])
    question, options = data.get("question"), data.get("options")
    if not isinstance(question, str) or not isinstance(options, list) or not all(isinstance(o, str) for o in options):
        raise ValueError("needs a string 'question' and a list of string 'options'")
    return question.strip(), tuple(o.strip() for o in options)


def validate_poll(question: str, options: tuple[str, ...], asked: set[str]) -> tuple[list[str], list[str]]:
    """Returns (hard, soft) issues. Hard issues must never be published."""
    hard: list[str] = []
    soft: list[str] = []

    if not question:
        hard.append("Question is empty.")
    elif len(question) > QUESTION_MAX:
        hard.append(f"Question is {len(question)} characters; Telegram allows {QUESTION_MAX}.")
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        hard.append(f"Poll has {len(options)} options; Telegram needs {MIN_OPTIONS} to {MAX_OPTIONS} (aim for 4 or 5).")
    for option in options:
        if not option:
            hard.append("An option is empty.")
        elif len(option) > OPTION_MAX:
            hard.append(f"Option is {len(option)} characters; Telegram allows {OPTION_MAX}: {option[:30]}...")
    if len({_norm(o) for o in options}) != len(options):
        hard.append("Options must be different from each other.")
    if any(token in text for text in (question, *options) for token in ("<", ">", "**")):
        hard.append("Use plain text only: no HTML or Markdown.")
    if question and _norm(question) in asked:
        hard.append("This question was already asked. Choose a different one.")

    if len(question) > QUESTION_SOFT:
        soft.append(f"Question is {len(question)} characters; keep it under about 120.")
    if question and not question.endswith("?"):
        soft.append("Question should end with a question mark.")
    if MIN_OPTIONS <= len(options) <= MAX_OPTIONS and len(options) not in GOOD_OPTION_COUNTS:
        soft.append(f"Use {GOOD_OPTION_COUNTS[0]} or {GOOD_OPTION_COUNTS[1]} options, not {len(options)}.")
    if any(OPTION_SOFT < len(o) <= OPTION_MAX for o in options):
        soft.append(f"Keep each option under about {OPTION_SOFT} characters.")
    return hard, soft


def draft_poll(client, *, model: str, history: list[dict], now: datetime) -> PollDraft:
    asked = {_norm(q) for q in past_questions(history)}
    messages: list[dict] = [{"role": "user", "content": build_user_prompt(history, now)}]

    question, options, hard, soft = "", (), [], []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = client.messages.create(
            model=model, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT, messages=messages, **request_options(model)
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        truncated = getattr(response, "stop_reason", None) == "max_tokens"

        unparsable = False
        try:
            question, options = parse_poll(raw)
            hard, soft = validate_poll(question, options, asked)
        except ValueError as exc:  # includes json.JSONDecodeError
            question, options, soft, unparsable = "", (), [], True
            hard = [f"Reply was not valid JSON with 'question' and 'options' ({exc})."]
        if truncated:
            hard.append("Reply was cut off at the token limit.")

        issues = hard + soft
        if not issues:
            log.info("Poll accepted on attempt %d", attempt)
            return PollDraft(question, options)

        log.warning(
            "Poll attempt %d issues: %s (stop_reason=%s, reply starts: %r)",
            attempt, " | ".join(issues), getattr(response, "stop_reason", None), raw[:200],
        )
        if attempt < MAX_ATTEMPTS:
            if unparsable or truncated:
                messages = messages[:1]  # nothing usable to build on: start over
            else:
                messages.append({"role": "assistant", "content": raw.strip()})
                messages.append({
                    "role": "user",
                    "content": "Fix these problems and output the complete corrected JSON only:\n- " + "\n- ".join(issues),
                })

    if hard:
        raise DraftError("Poll failed validation: " + " | ".join(hard))
    log.warning("Publishing poll with unresolved style issues: %s", " | ".join(soft))
    return PollDraft(question, options)
