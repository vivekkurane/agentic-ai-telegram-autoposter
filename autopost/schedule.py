"""Which post type a slot gets: the legacy table or the weekly plan (P1.2c-1).

`schedule_for(now, slot, cur)` is what a run uses to pick its pillar (rev 2 §1, decisions D1-D4 of the P1.2c audit):

- **While `weekly_plan.status` is `proposed`** (or the curriculum could not be read) it returns exactly
  `pillars.pillar_for(now, slot)`, the legacy `SLOT_SCHEDULE`. Scheduling behaviour is therefore unchanged until the
  separate, reviewed activation commit (P1.2c-2) sets the status to `live`.
- **Once `live`** it returns the plan's format for that weekday and slot: a format names a `pillar`, or a `track`
  that maps to the one pillar with that track (learn -> lesson, build -> build).
- **A missing or invalid plan entry** uses the legacy table for that slot only, with a reason (D3).

Nothing here writes, sends or fetches anything; it only reads the `Curriculum` it is given. `pillars.py` stays free of
curriculum imports (D2), and `SLOT_SCHEDULE` / `pillar_for` stay as the legacy table and the rollback path.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .curriculum import DAYS, Curriculum
from .pillars import PILLARS, SLOT_TIME, SLOTS, Pillar, pillar_for, to_ist

log = logging.getLogger(__name__)

LEGACY, PLAN = "legacy", "plan"


@dataclass(frozen=True)
class Choice:
    """The pillar for one slot and where it came from."""
    pillar: Pillar
    source: str  # LEGACY or PLAN
    plan_format: str = ""  # the plan's format key for this slot, when one could be read
    problem: str = ""  # why the plan entry could not be used (then source is LEGACY); "" when it was fine


def slot_text(slot: str) -> str:
    """The plan's name for a slot, e.g. "10:00" for am (curriculum.json `weekly_plan.slots`)."""
    hour, minute = SLOT_TIME[slot]
    return f"{hour:02d}:{minute:02d}"


def track_pillar(track: str) -> Pillar | None:
    """The one pillar that runs a track (learn -> lesson, build -> build); None if there is not exactly one."""
    found = [p for p in PILLARS.values() if p.track == track]
    return found[0] if len(found) == 1 else None


def plan_entry(cur: Curriculum | None, weekday: int, slot: str) -> tuple[str, Pillar | None, str]:
    """(format key, pillar, problem) for one plan slot, read defensively. Never raises.

    The status is not looked at here: this is what the plan *would* schedule. A problem means the entry is missing or
    invalid, and the caller uses the legacy table for that slot.
    """
    try:
        if cur is None:
            return "", None, "the curriculum could not be read"
        plan = cur.weekly_plan
        index = SLOTS.index(slot)
        slots = list(plan.slots)
        if index >= len(slots) or slots[index] != slot_text(slot):
            return "", None, f"the plan has no {slot_text(slot)} slot at position {index + 1}"
        day = DAYS[weekday]
        entries = plan.days.get(day) if isinstance(plan.days, dict) else None
        if not isinstance(entries, (list, tuple)) or index >= len(entries):
            return "", None, "no entry for this slot"
        key = entries[index]
        if not isinstance(key, str) or not key:
            return "", None, "the entry is not a format name"
        spec = plan.formats.get(key) if isinstance(plan.formats, dict) else None
        if not isinstance(spec, dict):
            return key, None, f"unknown format {key!r}"
        pillar_key, track = spec.get("pillar"), spec.get("track")
        if (pillar_key is None) == (track is None):
            return key, None, f"format {key!r} needs exactly one of 'pillar' or 'track'"
        if pillar_key is not None:
            if not isinstance(pillar_key, str) or pillar_key not in PILLARS:
                return key, None, f"format {key!r}: unknown pillar {pillar_key!r}"
            return key, PILLARS[pillar_key], ""
        pillar = track_pillar(track) if isinstance(track, str) else None
        if pillar is None:
            return key, None, f"format {key!r}: no single post type runs track {track!r}"
        return key, pillar, ""
    except Exception as exc:  # a strange curriculum object must never stop a run: the legacy table is always there
        return "", None, f"the plan entry could not be read ({type(exc).__name__})"


def choose(now: datetime, slot: str, cur: Curriculum | None, assume_live: bool = False) -> Choice:
    """The pillar a run at `now` in `slot` gets. `assume_live` (only for --week-preview) treats the plan as live
    without changing anything; real runs never pass it."""
    legacy = pillar_for(now, slot)
    live = assume_live or _is_live(cur)
    if not live:
        return Choice(legacy, LEGACY)
    weekday = to_ist(now).weekday()
    key, pillar, problem = plan_entry(cur, weekday, slot)
    if pillar is None:
        where = f"{DAYS[weekday]} {slot_text(slot)}"
        return Choice(legacy, LEGACY, key, f"{where}: {problem or 'the plan entry could not be used'}")
    return Choice(pillar, PLAN, key)


def schedule_for(now: datetime, slot: str, cur: Curriculum | None) -> Pillar:
    """The pillar for this slot: the legacy table while the plan is proposed, the weekly plan once it is live."""
    choice = choose(now, slot, cur)
    if choice.problem:
        log.warning("Weekly plan: %s; using the legacy schedule (%s) for this slot.", choice.problem, choice.pillar.key)
    return choice.pillar


def labeller(cur: Curriculum | None) -> Callable[[datetime, str], Pillar]:
    """The label function `ledger.find_missed` uses (D4): the same choice as `schedule_for`, without logging."""
    def label(when: datetime, slot: str) -> Pillar:
        return choose(when, slot, cur).pillar
    return label


def _is_live(cur: Curriculum | None) -> bool:
    try:
        return cur is not None and cur.live is True
    except Exception:
        return False
