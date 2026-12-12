from __future__ import annotations

import logging
import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import practice
from .drafter import MAX_ATTEMPTS, MAX_TOKENS, DraftError, request_options
from .jsonutil import extract_json
from .pillars import to_ist

log = logging.getLogger(__name__)

# Telegram limits, and softer limits that keep a poll readable on a phone.
QUESTION_MAX, OPTION_MAX, EXPLANATION_MAX = 300, 100, 200
QUESTION_SOFT, OPTION_SOFT = 140, 45
MIN_OPTIONS, MAX_OPTIONS = 2, 10
GOOD_OPTION_COUNTS = (4, 5)
LOOKBACK_DAYS = 8
MIN_LESSONS_FOR_QUIZ = 2  # a quiz must be built from what was actually taught this week
SURVEY, QUIZ = "survey", "quiz"

SURVEY_PROMPT = """You write the weekly poll for the Telegram channel "Agentic AI & Gen AI | Tools & Workflows".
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

QUIZ_PROMPT = """You write the weekly quiz for the Telegram channel "Agentic AI & Gen AI | Tools & Workflows".
Audience: AI engineers, developers, founders and technical learners. A quiz lets readers check what they
learned from this week's posts and shows the right answer with a short explanation.

Write ONE multiple-choice question that tests understanding of a single idea taught in THIS WEEK'S LESSONS.
Use only facts stated in those lessons.

Rules:
1. Output ONLY a JSON object: {"question": "...", "options": ["...", "...", "...", "..."], "correct": 0,
   "explanation": "..."} where "correct" is the 0-based index of the one right option. No commentary, no fences.
2. Plain text only: no HTML, no Markdown, no emoji.
3. Question: one sentence, at most 140 characters, ending with a question mark. It must make sense without
   having read the posts.
4. Exactly 4 options, each at most 40 characters, one clearly correct and three plausible but wrong. No
   "all of the above", no "none of the above", no trick wording.
5. Explanation: at most 180 characters, says why the answer is right.
6. Never repeat a question from the "already asked" list."""


@dataclass(frozen=True)
class PollDraft:
    question: str
    options: tuple[str, ...]
    kind: str = SURVEY
    correct: int | None = None  # index of the right option (quiz only)
    explanation: str = ""  # shown after a vote (quiz only)
    covers: tuple[str, ...] = ()  # PRACTICE (quiz only): the published curriculum lessons the question tests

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
        lines = [("🧠 " if self.kind == QUIZ else "📊 ") + self.question]
        for i, option in enumerate(self.options):
            lines.append(f"  {'●' if i == self.correct else '○'} {option}")
        if self.kind == QUIZ:
            lines.append(f"  Explanation: {self.explanation}")
        return "\n".join(lines)

    def send(self, tg, chat_id: str, reply_markup: dict | None = None) -> int:
        if self.kind == QUIZ:
            return tg.send_poll(
                chat_id, self.question, list(self.options), reply_markup,
                correct_option_id=self.correct, explanation=self.explanation,
            )
        return tg.send_poll(chat_id, self.question, list(self.options), reply_markup)


def _norm(text: str) -> str:
    return re.sub(r"\W+", " ", text.lower()).strip()


def recent_posts(history: list[dict], now: datetime, days: int = LOOKBACK_DAYS) -> list[dict]:
    """Posts published in the last `days` days. Polls, cheat sheets and skipped drafts are not lessons."""
    cutoff = (to_ist(now).date() - timedelta(days=days)).isoformat()
    return [
        e
        for e in history
        if e.get("headline")
        and e.get("status", "published") == "published"
        and (not e.get("lesson_id") or e.get("status") == "published")  # a lesson never counts by default (rev 2 §G)
        and e.get("pillar") not in ("poll", "cheatsheet", "interview", "studynotes")
        and e.get("date", "") >= cutoff
    ]


def week_headlines(history: list[dict], now: datetime) -> list[str]:
    return [e["headline"] for e in recent_posts(history, now)]


def week_entries(history: list[dict], now: datetime) -> list[dict]:
    """The week's posts that recorded what they taught."""
    return [e for e in recent_posts(history, now) if e.get("notes")]


def week_lessons(history: list[dict], now: datetime) -> list[tuple[str, list[str]]]:
    """(headline, key points) of the week's posts that recorded what they taught."""
    return [(e["headline"], list(e["notes"])) for e in week_entries(history, now)]


def past_questions(history: list[dict]) -> list[str]:
    return [e["headline"] for e in history if e.get("pillar") == "poll" and e.get("headline")]


def choose_kind(history: list[dict], now: datetime) -> str:
    """Alternate survey and quiz week by week. A quiz needs lessons to be built from, else it is a survey."""
    published = [e for e in history if e.get("pillar") == "poll" and e.get("status") == "published"]
    wanted = QUIZ if published and published[-1].get("kind", SURVEY) == SURVEY else SURVEY
    if wanted == QUIZ and len(week_lessons(history, now)) < MIN_LESSONS_FOR_QUIZ:
        return SURVEY
    return wanted


def build_user_prompt(history: list[dict], now: datetime, kind: str = SURVEY, extra: str = "") -> str:
    asked = past_questions(history)
    asked_block = "\n".join(f"- {q}" for q in asked) or "(none yet)"
    if kind == QUIZ:
        lessons = "\n".join(
            f"- {practice.entry_label(e)}{e['headline']}: " + " | ".join(e["notes"]) for e in week_entries(history, now)
        )
        material = f"THIS WEEK'S LESSONS:\n{lessons}{extra}"
    else:
        posts = "\n".join(f"- {h}" for h in week_headlines(history, now))
        material = f"THIS WEEK'S POSTS:\n{posts or '(no posts this week; pick a general agentic-AI tooling topic)'}"
    return (
        f"Today is {to_ist(now).strftime('%A, %d %B %Y')}.\n\n"
        f"{material}\n\n"
        f"POLLS ALREADY ASKED (do not repeat):\n{asked_block}"
    )


def _question_and_options(data: dict) -> tuple[str, tuple[str, ...]]:
    question, options = data.get("question"), data.get("options")
    if not isinstance(question, str) or not isinstance(options, list) or not all(isinstance(o, str) for o in options):
        raise ValueError("needs a string 'question' and a list of string 'options'")
    return question.strip(), tuple(o.strip() for o in options)


def parse_poll(raw: str) -> tuple[str, tuple[str, ...]]:
    return _question_and_options(extract_json(raw))


def parse_quiz(raw: str) -> tuple[str, tuple[str, ...], int, str]:
    data = extract_json(raw)
    question, options = _question_and_options(data)
    correct, explanation = data.get("correct"), data.get("explanation")
    if isinstance(correct, bool) or not isinstance(correct, int):
        raise ValueError("'correct' must be the 0-based index of the right option")
    if not isinstance(explanation, str):
        raise ValueError("'explanation' must be a string")
    return question, options, correct, explanation.strip()


def validate_poll(
    question: str,
    options: tuple[str, ...],
    asked: set[str],
    *,
    kind: str = SURVEY,
    correct: int | None = None,
    explanation: str = "",
) -> tuple[list[str], list[str]]:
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
    if any(token in text for text in (question, explanation, *options) for token in ("<", ">", "**")):
        hard.append("Use plain text only: no HTML or Markdown.")
    if question and _norm(question) in asked:
        hard.append("This question was already asked. Choose a different one.")

    if kind == QUIZ:
        if correct is None or not 0 <= correct < len(options):
            hard.append(f"'correct' must be an index from 0 to {len(options) - 1}.")
        if not explanation:
            hard.append("A quiz needs an explanation of the right answer.")
        elif len(explanation) > EXPLANATION_MAX:
            hard.append(f"Explanation is {len(explanation)} characters; Telegram allows {EXPLANATION_MAX}.")

    if len(question) > QUESTION_SOFT:
        soft.append(f"Question is {len(question)} characters; keep it under about 120.")
    if question and not question.endswith("?"):
        soft.append("Question should end with a question mark.")
    if MIN_OPTIONS <= len(options) <= MAX_OPTIONS and len(options) not in GOOD_OPTION_COUNTS:
        soft.append(f"Use {GOOD_OPTION_COUNTS[0]} or {GOOD_OPTION_COUNTS[1]} options, not {len(options)}.")
    if any(OPTION_SOFT < len(o) <= OPTION_MAX for o in options):
        soft.append(f"Keep each option under about {OPTION_SOFT} characters.")
    return hard, soft


def shuffled(options: tuple[str, ...], correct: int, rng: random.Random) -> tuple[tuple[str, ...], int]:
    """Models tend to put the right answer in the same slot; mix it, keeping track of where it went."""
    order = list(range(len(options)))
    rng.shuffle(order)
    return tuple(options[i] for i in order), order.index(correct)


def draft_poll(
    client,
    *,
    model: str,
    history: list[dict],
    now: datetime,
    kind: str | None = None,
    rng: random.Random | None = None,
    practice_ctx: practice.Context | None = None,
) -> PollDraft:
    """PRACTICE (P1.2b): a quiz uses only confirmed published lessons and records the ones it tests in `covers`."""
    history = practice.recap_history(history, practice_ctx)
    kind = kind or choose_kind(history, now)
    asked = {_norm(q) for q in past_questions(history)}
    system = QUIZ_PROMPT if kind == QUIZ else SURVEY_PROMPT
    linked = practice.linked_lessons(practice_ctx, week_entries(history, now)) if kind == QUIZ else []
    messages: list[dict] = [{"role": "user", "content": build_user_prompt(history, now, kind, practice.quiz_block(linked))}]

    question, options, correct, explanation, covers = "", (), None, "", []
    hard: list[str] = []
    soft: list[str] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = client.messages.create(
            model=model, max_tokens=MAX_TOKENS, system=system, messages=messages, **request_options(model)
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        truncated = getattr(response, "stop_reason", None) == "max_tokens"

        unparsable = False
        try:
            if kind == QUIZ:
                question, options, correct, explanation = parse_quiz(raw)
            else:
                question, options = parse_poll(raw)
            hard, soft = validate_poll(question, options, asked, kind=kind, correct=correct, explanation=explanation)
            covers = []
            if linked:  # with no linked lesson the quiz is drafted and checked exactly as before P1.2b
                link_hard: list[str] = []
                link_soft: list[str] = []
                try:
                    covers = practice.parse_covers(extract_json(raw))
                except ValueError as exc:
                    link_hard = [f"{exc}."]
                else:
                    link_hard, link_soft = practice.check_links(practice_ctx, "poll", linked, covers)
                    if not covers:
                        link_soft.append("Test one of this week's curriculum lessons and list it in covers.")
                hard, soft = hard + link_hard, soft + link_soft
        except ValueError as exc:  # includes json.JSONDecodeError
            question, options, correct, explanation, covers, soft, unparsable = "", (), None, "", [], [], True
            hard = [f"Reply was not valid JSON in the required shape ({exc})."]
        if truncated:
            hard.append("Reply was cut off at the token limit.")

        issues = hard + soft
        if not issues:
            log.info("%s accepted on attempt %d", kind.capitalize(), attempt)
            return _finish(kind, question, options, correct, explanation, rng, covers)

        log.warning(
            "%s attempt %d issues: %s (stop_reason=%s, reply starts: %r)",
            kind.capitalize(), attempt, " | ".join(issues), getattr(response, "stop_reason", None), raw[:200],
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

    if hard:  # a covers issue included: the slot fails as for any other hard issue (no fallback)
        raise DraftError(f"{kind.capitalize()} failed validation: " + " | ".join(hard))
    log.warning("Publishing %s with unresolved style issues: %s", kind, " | ".join(soft))
    return _finish(kind, question, options, correct, explanation, rng, covers)


def _finish(kind, question, options, correct, explanation, rng, covers=()) -> PollDraft:
    if kind == QUIZ:
        options, correct = shuffled(options, correct, rng or random.Random())
        return PollDraft(question, options, QUIZ, correct, explanation, tuple(covers))
    return PollDraft(question, options)
