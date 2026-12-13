"""Which slot a triggering event is for, and whether it arrived in time (P1.2c cron reliability, Options A + B).

GitHub delivers scheduled (cron) events many hours late: in December 2026 every event of a week arrived 15 to 17 hours
after its cron time (preview/cron-delay-root-cause.md). Reading the slot from the clock alone then gives the wrong
answer: a 7 PM cron delivered at 10:49 the next morning looked like that day's 10:00 slot. So a run started by an event
takes its slot from the event itself:

- **A GitHub cron event** (`schedule`) names its cron in the event payload (`GITHUB_EVENT_PATH`, key `schedule`). The
  cron maps to one slot (`CRON_TABLE`, built from `pillars.SLOT_TIME`; the backup crons are 40 minutes later). The
  event belongs to the cron's latest occurrence at or before `now + EARLY`, and the slot's date is that occurrence's
  IST date, so a late event never takes a later day's slot. (An event almost exactly a day late cannot be told apart
  from the next day's on-time event, since the payload has no date; it then counts as that one, at that slot's own
  time, and the ledger still allows only one post per slot.)
- **An external scheduler dispatch** (`workflow_dispatch` with the `scheduled_slot` input, passed as `SCHEDULED_SLOT`)
  names its slot directly; the date is today's IST date.

Either way the event is **accepted** only when it arrived no more than `EARLY` before and no more than `LATE_LIMIT`
after its intended time, and before the slot's window closes (`ledger.window_end`). A rejected event posts nothing.
"Arrived" is when main.py reads the clock, after checkout, install and the tests, so those minutes count too.

A schedule event whose payload is missing or unreadable, an unknown cron, an invalid `SCHEDULED_SLOT`, or
`SCHEDULED_SLOT` on a run that is not a `workflow_dispatch` raises `EventError`: the run stops with an error, so the
workflow's failure alert tells the admin. Any other run (a human dispatch without `scheduled_slot`, a laptop run) has
no event: `from_env` returns None and the run behaves exactly as before.

Nothing here reads or writes the ledger, the history or Telegram.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from . import ledger
from .pillars import IST, SLOTS, SLOT_TIME, to_ist

EARLY = timedelta(minutes=10)  # an event may arrive this much before its time and still count
LATE_LIMIT = timedelta(minutes=90)  # an event more late than this is ignored (stale)
BACKUP_OFFSET = timedelta(minutes=40)  # the backup crons run this long after each slot's main cron

SCHEDULE, EXTERNAL = "schedule", "external"  # the kinds of event
_NO_SLOT = ("", "none")  # SCHEDULED_SLOT values that mean "not an external scheduler run"


class EventError(ValueError):
    """The event cannot be read or does not make sense. The run must stop and alert, not guess."""


def _utc_cron(slot: str, offset: timedelta) -> str:
    """The daily cron (UTC) for a slot's IST time plus `offset`, e.g. '30 4 * * *' for am."""
    when = datetime.combine(date(2026, 1, 1), time(*SLOT_TIME[slot]), IST).astimezone(timezone.utc) + offset
    return f"{when.minute} {when.hour} * * *"


def _cron_table() -> dict[str, tuple[str, bool]]:
    table: dict[str, tuple[str, bool]] = {}
    for slot in SLOTS:
        table[_utc_cron(slot, timedelta(0))] = (slot, False)
        table[_utc_cron(slot, BACKUP_OFFSET)] = (slot, True)
    return table


# cron string -> (slot, is_backup). It must list exactly the crons in .github/workflows/autopost.yml (a test checks).
CRON_TABLE: dict[str, tuple[str, bool]] = _cron_table()


def normalise_cron(cron: str) -> str:
    return " ".join(str(cron).split())


def span(delta: timedelta) -> str:
    """'15h 36m', '12m', '1h 30m 1s': whole seconds, zero parts left out."""
    seconds = int(abs(delta).total_seconds())
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{hours}h"] if hours else []
    if minutes or (hours and secs):
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


@dataclass(frozen=True)
class SlotEvent:
    """One triggering event and the slot it is for."""
    kind: str  # SCHEDULE or EXTERNAL
    slot: str  # am, mid or pm
    day: date  # the slot's IST date
    intended: datetime  # when the event was meant to arrive (UTC)
    now: datetime  # when the run looked at it (UTC)
    source: str  # the cron, or "scheduled_slot=am"
    backup: bool = False  # one of the +40 min backup crons
    reason: str = ""  # why it was rejected; "" when accepted

    @property
    def accepted(self) -> bool:
        return not self.reason

    @property
    def lateness(self) -> timedelta:
        """How late the event arrived (negative = early)."""
        return self.now - self.intended

    @property
    def slot_id(self) -> str:
        return ledger.slot_id(self.day, self.slot)

    def describe(self) -> str:
        if self.kind == SCHEDULE:
            what = f"Scheduled event (cron {self.source}{', backup' if self.backup else ''})"
        else:
            what = f"External scheduler run ({self.source})"
        if self.accepted:
            late = self.lateness
            timing = f"{span(late)} {'late' if late >= timedelta(0) else 'early'}"
            return f"{what} for slot {self.slot_id}, {timing}."
        return f"{what} for slot {self.slot_id} {self.reason}; ignored."


def _judge(kind: str, slot: str, intended: datetime, now: datetime, source: str, backup: bool = False) -> SlotEvent:
    day = to_ist(intended).date()
    late = now - intended
    closes = ledger.window_end(day, slot)
    if late < -EARLY:
        reason = f"arrived {span(late)} before its time (limit {int(EARLY.total_seconds() // 60)} min early)"
    elif late > LATE_LIMIT:
        reason = f"arrived {span(late)} late (limit {int(LATE_LIMIT.total_seconds() // 60)} min)"
    elif now >= closes:
        reason = f"arrived after the slot's window closed ({closes:%H:%M} IST)"
    else:
        reason = ""
    return SlotEvent(kind, slot, day, intended.astimezone(timezone.utc), now.astimezone(timezone.utc), source, backup, reason)


def for_cron(cron: str, now: datetime) -> SlotEvent:
    """The slot a GitHub cron event is for: its latest occurrence at or before `now + EARLY`."""
    key = normalise_cron(cron)
    if key not in CRON_TABLE:
        raise EventError(f"Scheduled event with unknown cron {cron!r}: it is not one of the slot crons ({', '.join(CRON_TABLE)}).")
    slot, backup = CRON_TABLE[key]
    minute, hour = (int(part) for part in key.split()[:2])
    utc_now = now.astimezone(timezone.utc)
    intended = utc_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if intended > utc_now + EARLY:
        intended -= timedelta(days=1)
    return _judge(SCHEDULE, slot, intended, utc_now, key, backup)


def for_external(slot: str, now: datetime) -> SlotEvent:
    """The slot an external scheduler dispatch names, on today's IST date."""
    if slot not in SLOTS:
        raise EventError(f"SCHEDULED_SLOT={slot!r} is not one of: {', '.join(SLOTS)}.")
    intended = ledger.slot_time(to_ist(now).date(), slot)
    return _judge(EXTERNAL, slot, intended, now.astimezone(timezone.utc), f"scheduled_slot={slot}")


def read_cron(env) -> str:
    """The cron string from a schedule event's payload (the file at GITHUB_EVENT_PATH)."""
    path = str(env.get("GITHUB_EVENT_PATH") or "").strip()
    if not path:
        raise EventError("Scheduled event without a payload (GITHUB_EVENT_PATH is not set), so its slot is unknown.")
    try:
        with open(path, "rb") as fh:
            payload = json.loads(fh.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise EventError(f"Could not read the scheduled event's payload: {type(exc).__name__}.") from None
    cron = payload.get("schedule") if isinstance(payload, dict) else None
    if not isinstance(cron, str) or not cron.strip():
        raise EventError("The scheduled event's payload has no cron (key 'schedule'), so its slot is unknown.")
    return cron


def requested_slot(env) -> str:
    """SCHEDULED_SLOT as set by the external scheduler, or '' (unset or 'none')."""
    value = str(env.get("SCHEDULED_SLOT") or "").strip().lower()
    return "" if value in _NO_SLOT else value


def from_env(env, now: datetime) -> SlotEvent | None:
    """The run's triggering event, or None for a run without one (a human dispatch, a laptop run)."""
    event = str(env.get("GITHUB_EVENT_NAME") or "").strip()
    wanted = requested_slot(env)
    if event == "schedule":
        if wanted:
            raise EventError(f"SCHEDULED_SLOT={wanted!r} is set on a GitHub cron run; it is only for the external scheduler.")
        return for_cron(read_cron(env), now)
    if not wanted:
        return None
    if event != "workflow_dispatch":
        raise EventError(f"SCHEDULED_SLOT={wanted!r} is only valid on a workflow_dispatch run (this run: {event or 'local'}).")
    return for_external(wanted, now)
