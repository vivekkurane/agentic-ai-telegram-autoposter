"""PRACTICE (P1.2b): the existing recap posts linked to the curriculum lessons the channel actually published.

Approved design (P1.2 rev 1 §4-§5, rev 2 §5 and §G, rev 13 A.2 and D7). PRACTICE is not a pillar of its own: the
cheat sheet, interview prep, study notes and the weekly quiz record which lessons they cover (`covers`).

- **Published only.** A lesson counts when a history entry has its `lesson_id` and exactly `status: "published"`, or
  a ledger record says `published` (`lessons.lesson_state`). A lesson that may already be out (`publishing`, a live
  claim) does not count, and neither do skipped, expired, rejected, dry-run or unknown lessons. No default status.
- **Hard check.** Every ID in a draft's `covers` must be a published lesson that was in the material shown to the
  model, or the draft fails validation and is redrafted.
- **14 days.** Recaps use only lessons published in the last 14 days, preferring ones not yet practised.
- **Main theme.** A lesson is the main theme of at most one study-notes set and one interview set, ever.
- **Practice challenge.** Study notes that cover lessons end with a challenge card built from their theme lesson
  (from its curriculum objective and outcome: lesson exercises are not stored anywhere).
- **Links to lesson posts** (rev 1 §4, rev 2 §G). Album captions name the lessons they cover ("Built from: ..."),
  each linked to its post only through a verified message ID: a positive integer recorded for that lesson by a
  published history entry or a published ledger record, with every recorded reference agreeing. A lesson without
  one is named without a link. The link has the same form as P1.2a's "Previous" link: https://t.me/<channel>/<id>.
- **As before when nothing is linkable.** When no lesson is linkable (every run before P1.2c) the practice fields
  are ignored, so the recap is drafted and checked exactly as before. When lessons are linkable, a practice issue is
  a hard issue like any other: redrafted within the 3 attempts, then the slot fails (no unlinked fallback).

Only the bot's own published recaps count as practice: a skipped, expired, failed or uncertain recap never
reaches history as `published`, so it never counts.
"""
from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import lessons as lessons_mod
from .card import CardSpec, Point, squash, truncate
from .curriculum import RECAP_PILLARS, Curriculum
from .pillars import to_ist

log = logging.getLogger(__name__)

LOOKBACK_DAYS = 14  # recaps draw only on lessons published in this window (rev 1 §5)
THEME_PILLARS = frozenset({"studynotes", "interview"})  # a lesson is the main theme of one set of each, ever
CHALLENGE_PILLARS = frozenset({"studynotes"})  # their last card becomes a practice challenge
CHALLENGE_STEPS = (1, 2)
CHALLENGE_TITLE = "Practice challenge"
CHALLENGE_TASK_MAX = 100  # the card subtitle allows 110; the prompt and the check both use 100
CHALLENGE_LINE_MAX = 90  # a card point body allows 95; the prompt and the check both use 90
BASED_ON_MAX = 95  # the 'Based on' line is built here, so it uses the card's own limit
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CHANNEL = re.compile(r"@?([A-Za-z][A-Za-z0-9_]{4,31})")  # a public Telegram username
_WORD = re.compile(r"[a-z][a-z0-9-]{3,}")
_STOP = frozenset(
    "about after also and are build built can each from have into its just know make more most much one only other "
    "over same some such than that the their them then these they this those through used uses using what when where "
    "which while will with without your".split()
)
_PUBLISHED = "published"


@dataclass(frozen=True)
class LinkedLesson:
    """A published curriculum lesson that a recap may cover."""
    id: str
    track: str  # "learn" or "build"
    title: str
    series_title: str
    part: int
    parts: int
    objective: str
    outcome: str
    concepts: tuple[str, ...]
    mistakes: tuple[str, ...]
    published_on: str  # ISO date of its published history entry
    practised: int  # published recaps in the last 14 days that cover it
    message_id: int | None = None  # its verified post in the channel, or None (then it is never linked)


@dataclass(frozen=True)
class Context:
    cur: Curriculum
    today: date
    published: frozenset[str]  # confirmed published AND known to the curriculum
    practised: dict  # lesson ID -> number of published recaps in the last 14 days that cover it (read-only)
    themes_used: dict  # recap pillar -> frozenset of lesson IDs already the main theme of a published set (read-only)
    messages: dict = field(default_factory=dict)  # lesson ID -> verified message ID of its post (read-only)


def _day(value) -> date | None:
    """A history date: exactly 'YYYY-MM-DD' (as main._record writes it). Anything else is not trusted."""
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _ids(value) -> list[str]:
    """Lesson IDs from a recorded `covers` value; anything malformed is ignored, never trusted."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v]


def cutoff(today: date) -> date:
    """The oldest date inside the 14-day window, counted the same way as the recaps' own lookbacks."""
    return today - timedelta(days=LOOKBACK_DAYS)


def build(cur: Curriculum, history: list, records: list, now: datetime) -> Context:
    """Everything the recaps need, from history.json and the ledger records. Malformed entries are skipped."""
    today = to_ist(now).date()
    state = lessons_mod.lesson_state([e for e in history if isinstance(e, dict)], records)
    published = frozenset(i for i in state.published if isinstance(i, str) and i in cur.lessons and i not in state.maybe_out)
    since = cutoff(today)
    practised: dict[str, int] = {}
    themes: dict[str, set] = {key: set() for key in THEME_PILLARS}
    for entry in history:
        if not isinstance(entry, dict) or entry.get("status") != _PUBLISHED:
            continue
        pillar = entry.get("pillar")
        if not isinstance(pillar, str) or pillar not in RECAP_PILLARS:
            continue
        theme = entry.get("theme")
        if pillar in THEME_PILLARS and isinstance(theme, str) and theme:
            themes[pillar].add(theme)  # ever, not only in the window
        d = _day(entry.get("date"))
        if d is not None and since <= d <= today:
            for lesson_id in sorted(set(_ids(entry.get("covers")))):
                practised[lesson_id] = practised.get(lesson_id, 0) + 1
    return Context(cur, today, published, practised, {k: frozenset(v) for k, v in themes.items()},
                   verified_messages(history, records, published))


def _message(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def verified_messages(history: list, records: list, published: frozenset) -> dict[str, int]:
    """Lesson ID -> the message ID of its post, only when it is certain.

    Every published history entry and published slot record for the lesson that records a message ID must hold
    the same positive integer. A malformed reference (0, a string, a bool, ...) or two different IDs mean the link
    is not verified, so none is made. Lessons that are not confirmed published get none.
    """
    refs: dict[str, list] = {}
    for entry in history:
        if isinstance(entry, dict) and entry.get("status") == _PUBLISHED and isinstance(entry.get("lesson_id"), str):
            refs.setdefault(entry["lesson_id"], []).append(entry.get("message_id"))
    for record in records:
        if (isinstance(record, dict) and record.get("status") == _PUBLISHED and isinstance(record.get("lesson_id"), str)
                and not str(record.get("slot_id", "")).startswith("lesson")):
            refs.setdefault(record["lesson_id"], []).append(record.get("message_id"))
    out: dict[str, int] = {}
    for lesson_id, values in refs.items():
        present = [v for v in values if v is not None]
        valid = {_message(v) for v in present}
        if lesson_id in published and present and None not in valid and len(valid) == 1:
            out[lesson_id] = valid.pop()
    return out


def is_linkable(entry: dict, ctx: Context | None) -> bool:
    """Whether a history entry with a `lesson_id` may feed a recap: exactly published, confirmed, known, recent."""
    if ctx is None or entry.get("status") != _PUBLISHED:
        return False
    lesson_id = entry.get("lesson_id")
    if not isinstance(lesson_id, str) or lesson_id not in ctx.published:
        return False
    d = _day(entry.get("date"))
    return d is not None and cutoff(ctx.today) <= d <= ctx.today


def recap_history(history: list, ctx: Context | None) -> list[dict]:
    """The history a recap is drafted from: every post as today, except lesson entries that are not linkable.

    Without a context (the curriculum could not be read) no lesson entry is used: lessons are never assumed. A lesson
    published twice (a manual repost) is used once, from its newest linkable entry.
    """
    newest: dict[str, int] = {}
    for i, e in enumerate(history):
        if isinstance(e, dict) and e.get("lesson_id") and is_linkable(e, ctx):
            newest[e["lesson_id"]] = i  # is_linkable guarantees a str lesson_id
    return [
        e for i, e in enumerate(history)
        if isinstance(e, dict)
        and (not e.get("lesson_id") or (isinstance(e["lesson_id"], str) and newest.get(e["lesson_id"]) == i))
    ]


def linked_lessons(ctx: Context | None, entries: list[dict]) -> list[LinkedLesson]:
    """The curriculum lessons among the recap's material, in material order (deterministic for the same history)."""
    if ctx is None:
        return []
    found: dict[str, LinkedLesson] = {}
    for entry in entries:
        lesson_id = entry.get("lesson_id")
        if not is_linkable(entry, ctx) or lesson_id in found:
            continue
        lesson = ctx.cur.lessons[lesson_id]
        series = ctx.cur.get_series(lesson.series)
        found[lesson_id] = LinkedLesson(
            lesson.id, series.track, lesson.title, series.title, lesson.part, series.parts, lesson.objective,
            lesson.outcome, tuple(lesson.concepts), tuple(lesson.mistakes), str(entry.get("date", ""))[:10],
            ctx.practised.get(lesson_id, 0), ctx.messages.get(lesson_id),
        )
    return list(found.values())


def theme_used(ctx: Context | None, pillar_key: str, lesson_id: str) -> bool:
    return ctx is not None and lesson_id in ctx.themes_used.get(pillar_key, frozenset())


def suggested_theme(ctx: Context | None, pillar_key: str, linked: list[LinkedLesson]) -> str:
    """The lesson the set should be built around: not yet a main theme of this kind, least practised, oldest first."""
    if pillar_key not in THEME_PILLARS:
        return ""
    free = [lesson for lesson in linked if not theme_used(ctx, pillar_key, lesson.id)]
    if not free:
        return ""
    return min(free, key=lambda lesson: (lesson.practised, lesson.published_on, lesson.id)).id


def entry_label(entry: dict) -> str:
    """The prefix a lesson entry gets in a recap prompt, so the model can name it in `covers`."""
    lesson_id = entry.get("lesson_id")
    return f"[{lesson_id}] " if isinstance(lesson_id, str) and lesson_id else ""


def _track_word(track: str) -> str:
    return "LEARN" if track == "learn" else "BUILD"


def prompt_block(ctx: Context | None, pillar_key: str, linked: list[LinkedLesson]) -> str:
    """Extra instructions for a recap whose material holds curriculum lessons ('' when it holds none)."""
    if not linked:
        return ""
    lines = ["", "", "CURRICULUM LESSONS IN THE MATERIAL (marked [id] above):"]
    for lesson in linked:
        status = "not yet practised" if lesson.practised == 0 else f"practised {lesson.practised}x in the last 14 days"
        if theme_used(ctx, pillar_key, lesson.id):
            status += f"; already the main theme of a {pillar_key} set, so do not make it the theme"
        lines.append(f"- {_lesson_line(lesson)} [{status}]")
    lines += [
        "",
        'Add these as top-level keys in the same JSON object. "covers": the IDs of the curriculum lessons this set '
        "actually uses, copied exactly from the list above (an empty list if it uses none). Never list an ID that is "
        "not above. Prefer lessons not yet practised when they fit the set well.",
    ]
    if pillar_key in THEME_PILLARS:
        suggestion = suggested_theme(ctx, pillar_key, linked)
        if suggestion:
            lines.append(
                f'"theme": the ID of the one lesson this set is mainly about; it must also be in covers and must not be '
                f"marked as already a main theme. Suggested theme: {suggestion}. When covers is not empty, theme is "
                "required."
            )
        else:
            lines.append(
                'Every lesson above was already the main theme of a set like this, so give "covers": [] and "theme": "" '
                "and pick a theme from the other material."
            )
    if pillar_key in CHALLENGE_PILLARS:
        lines.append(
            "If covers is empty, leave out the challenge and keep the usual 4 or 5 cards. If covers is not empty, add "
            '"challenge": {"lesson": "the theme ID", "task": "one task the reader can do in 15 minutes, at most '
            f'{CHALLENGE_TASK_MAX} characters", "steps": ["1 or 2 short steps, each at most {CHALLENGE_LINE_MAX} '
            f'characters"], "expected": "what the reader sees when it works, at most {CHALLENGE_LINE_MAX} characters"}}. '
            "Build it ONLY from the theme lesson's objective, outcome and the material above: no new tools, commands, "
            "numbers or facts. The challenge REPLACES the 'what to try today' card: make exactly 4 cards (what it is, how "
            "it works, a worked example, common mistakes); the challenge is added as card 5."
        )
    return "\n".join(lines)


def _lesson_line(lesson: LinkedLesson) -> str:
    line = (
        f"{lesson.id} ({_track_word(lesson.track)} · {lesson.series_title} part {lesson.part}/{lesson.parts}): "
        f"{lesson.title}. Objective: {lesson.objective} Outcome: {lesson.outcome}"
    )
    if lesson.concepts:
        line += " Concepts: " + ", ".join(lesson.concepts) + "."
    if lesson.mistakes:
        line += " Common mistakes: " + "; ".join(lesson.mistakes) + "."
    return line


def quiz_block(linked: list[LinkedLesson]) -> str:
    """Extra instructions for a quiz whose week holds curriculum lessons."""
    if not linked:
        return ""
    lines = ["", "", "CURRICULUM LESSONS THIS WEEK (marked [id] above):"]
    for lesson in linked:
        status = "not yet practised" if lesson.practised == 0 else f"practised {lesson.practised}x in the last 14 days"
        lines.append(f"- {_lesson_line(lesson)} [{status}]")
    lines.append(
        "Test one of these lessons, preferring one not yet practised; wrong options may be its common mistakes. Add the "
        'top-level key "covers": ["the one lesson ID the question tests"], copied exactly from this list.'
    )
    return "\n".join(lines)


def parse_covers(data: dict) -> list[str]:
    """`covers` from a model reply: missing means none; anything that is not a list of strings is an error."""
    value = data.get("covers", [])
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError("'covers' must be a list of lesson IDs")
    out: list[str] = []
    for v in (squash(v) for v in value):
        if v and v not in out:
            out.append(v)
    return out


def parse_theme(data: dict) -> str:
    value = data.get("theme", "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("'theme' must be a lesson ID or an empty string")
    return squash(value)


def check_links(ctx: Context | None, pillar_key: str, linked: list[LinkedLesson], covers: list[str],
                theme: str = "") -> tuple[list[str], list[str]]:
    """Returns (hard, soft) issues for `covers` and `theme`.

    Study notes and interview sets that cover lessons must name a theme not used before, so a lesson can never be
    the subject of a second set of the same kind just because the theme was left out.
    """
    hard: list[str] = []
    soft: list[str] = []
    allowed = {lesson.id for lesson in linked}
    unknown = [c for c in covers if c not in allowed]
    if unknown:
        hard.append(
            "covers lists " + ", ".join(unknown) + ", which is not a published lesson in the material. "
            + ("Use only IDs from the CURRICULUM LESSONS list." if allowed else "Give an empty covers list.")
        )
    if theme:
        if pillar_key not in THEME_PILLARS:
            hard.append("Only study notes and interview sets have a theme; leave it out.")
        elif theme not in covers:
            hard.append(f"The theme {theme} must also be in covers.")
        elif theme_used(ctx, pillar_key, theme):
            hard.append(f"{theme} was already the main theme of a {pillar_key} set. Choose another theme from covers.")
    elif covers and pillar_key in THEME_PILLARS:
        suggestion = suggested_theme(ctx, pillar_key, linked)
        hard.append(
            f'These cards cover lessons, so set "theme" to the one lesson they are mainly about (suggested: {suggestion}).'
            if suggestion else
            'Every covered lesson was already the main theme of a set like this: give "covers": [] and "theme": "".'
        )
    fresh = {lesson.id for lesson in linked if lesson.practised == 0}
    if fresh and not fresh & set(covers):
        soft.append("Cover at least one lesson not yet practised: " + ", ".join(sorted(fresh)) + ".")
    return hard, soft


@dataclass(frozen=True)
class Challenge:
    lesson: str
    task: str
    steps: tuple[str, ...]
    expected: str


def parse_challenge(data: dict) -> Challenge | None:
    """The challenge from a model reply, or None when there is none. Raises ValueError when it is malformed."""
    raw = data.get("challenge")
    if raw in (None, {}, ""):
        return None
    if not isinstance(raw, dict):
        raise ValueError("'challenge' must be an object with lesson, task, steps and expected")
    steps = raw.get("steps", [])
    if isinstance(steps, str):
        steps = [steps]
    if not isinstance(steps, list) or not all(isinstance(s, str) for s in steps):
        raise ValueError("'challenge.steps' must be a list of strings")
    return Challenge(squash(raw.get("lesson")), squash(raw.get("task")), tuple(squash(s) for s in steps if squash(s)),
                     squash(raw.get("expected")))


def check_challenge(ctx: Context | None, pillar_key: str, linked: list[LinkedLesson], covers: list[str],
                    challenge: Challenge | None, theme: str = "") -> tuple[list[str], list[str]]:
    """Returns (hard, soft) issues. Study notes that cover lessons must end with a challenge from their theme lesson."""
    hard: list[str] = []
    soft: list[str] = []
    if pillar_key not in CHALLENGE_PILLARS:
        if challenge is not None:
            hard.append("Only study notes have a practice challenge; leave it out.")
        return hard, soft
    if not covers:
        if challenge is not None:
            hard.append("A practice challenge needs covers: name the lesson it comes from, or leave the challenge out.")
        return hard, soft
    if challenge is None:
        return ["These notes cover lessons, so add the practice challenge from one of them."], soft
    if challenge.lesson not in covers:
        hard.append(f"The challenge lesson {challenge.lesson or '(none)'} must be one of covers.")
    elif theme and challenge.lesson != theme:
        hard.append(f"Build the challenge from the theme lesson {theme}, not {challenge.lesson}.")
    if not challenge.task:
        hard.append("The challenge task is empty.")
    elif len(challenge.task) > CHALLENGE_TASK_MAX:
        hard.append(f"The challenge task is {len(challenge.task)} characters; keep it to {CHALLENGE_TASK_MAX}.")
    if not CHALLENGE_STEPS[0] <= len(challenge.steps) <= CHALLENGE_STEPS[1]:
        hard.append(f"Give 1 or 2 challenge steps, not {len(challenge.steps)}.")
    if not challenge.expected:
        hard.append("The challenge needs the expected result.")
    for text in (*challenge.steps, challenge.expected):
        if len(text) > CHALLENGE_LINE_MAX:
            hard.append(f"A challenge line is {len(text)} characters; keep it to {CHALLENGE_LINE_MAX}: {text[:30]}...")
    lesson = next((item for item in linked if item.id == challenge.lesson), None)
    if lesson is not None and ctx is not None and not _grounded(ctx, lesson, challenge):
        soft.append(f"The challenge does not mention what {lesson.id} teaches; build it from that lesson's objective and outcome.")
    return hard, soft


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP}


def _grounded(ctx: Context, lesson: LinkedLesson, challenge: Challenge) -> bool:
    """A light check: the challenge mentions one of the lesson's own subtopics (same keyword rules as the report), or
    shares at least two content words with the lesson's title, objective, outcome or concepts."""
    texts = [challenge.task, *challenge.steps, challenge.expected]
    patterns = [ctx.cur.subtopics[s].patterns for s in ctx.cur.lessons[lesson.id].subtopics if s in ctx.cur.subtopics]
    if any(all(p.search(t) for p in group) for groups in patterns for group in groups for t in texts):
        return True
    taught = _words(" ".join([lesson.title, lesson.objective, lesson.outcome, *lesson.concepts]))
    return len(taught & _words(" ".join(texts))) >= 2


def challenge_card(ctx: Context, challenge: Challenge) -> CardSpec:
    """The last study-notes card. The 'Based on' line comes from the curriculum, never from the model."""
    lesson = ctx.cur.lessons[challenge.lesson]
    series = ctx.cur.get_series(lesson.series)
    points = [Point(f"Step {n}", step, "play_arrow") for n, step in enumerate(challenge.steps, 1)]
    points.append(Point("Expected result", challenge.expected, "check_circle"))
    points.append(Point("Based on", based_on(lesson.title, series.track, lesson.part, series.parts, series.title), "school"))
    return CardSpec(CHALLENGE_TITLE, challenge.task, tuple(points), highlight=("challenge",))


def based_on(title: str, track: str, part: int, parts: int, series_title: str) -> str:
    """'<lesson> (LEARN part 2/10, <series>)', lesson first, the series shortened with '…' when it is too long."""
    head = f"{squash(title)} ({_track_word(track)} part {part}/{parts}"
    room = BASED_ON_MAX - len(head) - 3  # ", " and ")"
    if room < 8:
        return truncate(squash(title), BASED_ON_MAX)
    return f"{head}, {truncate(series_title, room)})"


def post_url(handle: str, message_id: int | None) -> str | None:
    """The public link to a channel post, as P1.2a builds it; None unless the handle and message ID are valid."""
    match = _CHANNEL.fullmatch(handle or "")
    message = _message(message_id)
    if match is None or message is None:
        return None
    return f"https://t.me/{match.group(1)}/{message}"


def built_from(ctx: Context | None, linked: list[LinkedLesson], covers: list[str], handle: str) -> str:
    """The caption line naming the covered lessons, grouped by series, LEARN parts and BUILD steps kept apart:
    '📚 Built from: LEARN · Agentic AI from Zero: part 1, part 2'. A part is a link only when its post is verified.
    Only lessons in `linked` (confirmed published, in the material) are named; '' when none is covered."""
    if ctx is None:
        return ""
    by_id = {lesson.id: lesson for lesson in linked}
    groups: dict[str, list] = {}
    order: list[str] = []
    for lesson_id in covers:
        lesson = by_id.get(lesson_id)
        if lesson is None:
            continue
        key = ctx.cur.lessons[lesson.id].series
        if key not in groups:
            groups[key] = [lesson.track, lesson.series_title, []]
            order.append(key)
        groups[key][2].append(lesson)
    pieces = []
    for key in order:
        track, title, lessons = groups[key]
        word = "part" if track == "learn" else "step"
        parts = []
        for lesson in sorted(lessons, key=lambda item: item.part):
            text = f"{word} {lesson.part}"
            url = post_url(handle, lesson.message_id)
            parts.append(f'<a href="{url}">{text}</a>' if url else text)
        pieces.append(f"{_track_word(track)} · {html.escape(title, quote=False)}: " + ", ".join(parts))
    return "📚 Built from: " + "; ".join(pieces) if pieces else ""
