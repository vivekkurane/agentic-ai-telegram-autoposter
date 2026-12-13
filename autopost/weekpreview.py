"""`python main.py --week-preview [--assume-live] [--week-start YYYY-MM-DD]`: the next 7 days' 21 slots (P1.2c-1, D5).

Read-only by design: it reads `curriculum.json`, `history.json` and `ledger.json`, and prints. It writes no file, sends
nothing, calls no model and searches nothing. `--assume-live` only changes how this preview reads the in-memory plan;
`curriculum.json` is never changed and real runs keep following the CURRENT column.

The table shows, for every slot:
- **CURRENT**: the pillar a run would get today (the legacy `SLOT_SCHEDULE` while the plan is `proposed`);
- **HYPOTHETICAL LIVE**: what the weekly plan would schedule if it were live, or the legacy fallback with the reason
  when that plan entry is missing or invalid;
- the run-time fallback that can still replace that pillar (album slots with too few recent posts, lesson slots with
  no eligible lesson). Those are decided when the slot runs, so the preview names the rule, not the outcome.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import lessons as lessons_mod
from . import schedule
from .cheatsheet import KINDS
from .curriculum import Curriculum
from .pillars import IST, PILLARS, SLOT_TIME, SLOTS, Pillar, to_ist

DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class Row:
    day: date
    slot: str
    current: schedule.Choice
    hypothetical: schedule.Choice


def slot_moment(day: date, slot: str) -> datetime:
    hour, minute = SLOT_TIME[slot]
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


def rows(cur: Curriculum | None, start: date) -> list[Row]:
    out = []
    for offset in range(7):
        day = start + timedelta(days=offset)
        for slot in SLOTS:
            when = slot_moment(day, slot)
            out.append(Row(day, slot, schedule.choose(when, slot, cur), schedule.choose(when, slot, cur, assume_live=True)))
    return out


def runtime_rule(pillar: Pillar) -> str:
    """The fallback a run can still take for this pillar (decided at run time)."""
    if pillar.is_album and pillar.key in KINDS:
        kind = KINDS[pillar.key]
        return f"needs {kind.min_lessons} recent posts in {kind.lookback} days, else {kind.fallback}"
    if pillar.track:
        return f"no eligible {pillar.track.upper()} lesson -> {pillar.fallback}"
    return ""


def _status(cur: Curriculum | None) -> str:
    try:
        return str(cur.weekly_plan.status) if cur is not None else ""
    except Exception:
        return ""


def _cell(choice: schedule.Choice) -> str:
    if choice.source == schedule.PLAN:
        return f"{choice.pillar.key} [plan: {choice.plan_format}]"
    if choice.problem:
        return f"{choice.pillar.key} [LEGACY FALLBACK]"
    return f"{choice.pillar.key} [legacy]"


def _table(lines: list[list[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in lines) for i in range(len(lines[0]))]
    return ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in lines]


def lesson_state(cur: Curriculum, history: list[dict], records: list, now: datetime) -> list[str]:
    """What the lesson slots would pick right now, read-only (assumes nothing else publishes first)."""
    out = []
    for track in ("learn", "build"):
        pillar = schedule.track_pillar(track)
        try:
            selection = lessons_mod.select_lesson(cur, history, records, track, now)
        except Exception as exc:
            out.append(f"  {track.upper()}: could not be worked out ({type(exc).__name__})")
            continue
        if selection.lesson is not None:
            out.append(f"  {track.upper()}: next eligible lesson is {selection.lesson.id} \"{selection.lesson.title}\"")
        else:
            fallback = pillar.fallback if pillar else "?"
            out.append(f"  {track.upper()}: {selection.reason} -> a {pillar.key if pillar else track} slot would post {fallback}")
    return out


def render(cur: Curriculum | None, start: date, history: list[dict] | None = None, records: list | None = None,
           assume_live: bool = False, now: datetime | None = None, problem_reading: str = "") -> tuple[str, int]:
    """The preview text and the number of plan problems (missing or invalid entries, or an unreadable plan)."""
    now = now or datetime.now(IST)
    table = rows(cur, start)
    status = _status(cur)
    end = start + timedelta(days=6)
    out = [
        f"Weekly schedule preview: {start.isoformat()} ({DAY_NAMES[start.weekday()]}) to {end.isoformat()} "
        f"({DAY_NAMES[end.weekday()]}), IST",
        "Read-only: nothing is written, sent, searched or generated.",
    ]
    if cur is None:
        out.append(f"Weekly plan: COULD NOT BE READ ({problem_reading or 'unknown error'}). Real runs use the legacy "
                   "schedule (autopost/pillars.py SLOT_SCHEDULE).")
    elif status == "live":
        out.append("Weekly plan status: live. Real runs follow the weekly plan (CURRENT = HYPOTHETICAL LIVE).")
    else:
        out.append(f"Weekly plan status: {status}. Real runs use the CURRENT column: the legacy schedule "
                   "(autopost/pillars.py SLOT_SCHEDULE).")
    out.append("HYPOTHETICAL LIVE: what the weekly plan would schedule if its status were live. It is not in effect.")
    if assume_live:
        out.append("--assume-live: the preview reads the plan as live in memory only. curriculum.json is not changed, "
                   "and real runs still follow the CURRENT column.")
    out.append("")
    header = ["Date", "Day", "Slot", f"CURRENT ({'unreadable plan' if cur is None else status})", "HYPOTHETICAL LIVE",
              "Run-time rule (HYPOTHETICAL LIVE)"]
    grid = [header] + [[row.day.isoformat(), DAY_NAMES[row.day.weekday()], schedule.slot_text(row.slot),
                        _cell(row.current), _cell(row.hypothetical), runtime_rule(row.hypothetical.pillar)]
                       for row in table]
    out += _table(grid)

    problems = [row for row in table if row.hypothetical.problem]
    out += ["", "Missing or invalid plan entries (each uses the legacy table for that slot):"]
    if cur is None:
        out.append("  all slots: the curriculum could not be read -> the legacy table")
    elif problems:
        seen = set()
        for row in problems:
            key = (row.day.weekday(), row.slot)
            if key in seen:
                continue
            seen.add(key)
            out.append(f"  {row.hypothetical.problem} -> legacy {row.hypothetical.pillar.key}")
    else:
        out.append("  none")

    current = Counter(row.current.pillar.key for row in table)
    hypothetical = Counter(row.hypothetical.pillar.key for row in table)
    out += ["", "Posts in these 7 days by pillar (before run-time fallbacks):", "  pillar       CURRENT  HYPOTHETICAL LIVE"]
    for key in sorted(set(current) | set(hypothetical), key=lambda k: list(PILLARS).index(k)):
        out.append(f"  {key:<12} {current.get(key, 0):>7}  {hypothetical.get(key, 0):>17}")

    if cur is not None:
        out += ["", "Lesson state now (read-only; assumes no other lesson is published first):"]
        out += lesson_state(cur, history or [], records or [], now)
    count = (1 if cur is None else 0) + len({(row.day.weekday(), row.slot) for row in problems if cur is not None})
    return "\n".join(out), count


def week_start(text: str | None, now: datetime) -> date:
    """--week-start YYYY-MM-DD, or today in IST."""
    if text:
        return date.fromisoformat(text)
    return to_ist(now).date()
