"""The execution ledger: one record per posting slot, saved to ledger.json and committed with the history.

Every slot has an ID such as 2026-12-10-1000-IST. Before a real run does any work it looks its slot up here, so a
slot that is already handled is never posted twice (a late cron, a backup cron, a retry or a second manual run),
and a slot that expired, failed or was missed leaves a trace. Dry runs never touch the ledger.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable

from . import ledgerdoc, ledgerio
from .pillars import IST, MID_START_HOUR_IST, PM_START_HOUR_IST, POSTING_END, POSTING_START, SLOT_LABEL, SLOT_TIME, SLOTS, pillar_for, to_ist

log = logging.getLogger(__name__)

DEFAULT_PATH = "ledger.json"
LIMIT = ledgerdoc.LIMIT  # about four months of slots (lesson and quarantine records are not counted)
MAX_ATTEMPTS = 2  # a failed slot is tried once more automatically, then left for a manual run
MISSED_LOOKBACK_DAYS = 3
REPORT_DAYS = 7

STARTED = "started"
AWAITING = "awaiting_approval"
PUBLISHING = "publishing"  # set just before the post is sent: a crash here means "it may be in the channel"
PUBLISHED = "published"
SKIPPED = "skipped"
EXPIRED = "expired"
FAILED = "failed"
MISSED = "missed"
DONE = (PUBLISHED, SKIPPED, EXPIRED)  # an automatic run never touches these again
UNFINISHED = (STARTED, AWAITING, FAILED)  # nothing reached the channel: safe to try again

SCHEDULE, MANUAL, LOCAL = "schedule", "manual", "local"
# A dispatch by the external scheduler (scheduler/, P1.2c Option B): the workflow_dispatch `scheduled_slot` input.
# It is treated like a GitHub cron run: posting hours, no second offer of an expired slot, the attempt limit, and no
# "already handled" note to the admin when it finds its slot done (its 15-minute retry always does).
EXTERNAL = "external"
SCHEDULED_TRIGGERS = (SCHEDULE, EXTERNAL)


def slot_id(day: date, slot: str) -> str:
    hour, minute = SLOT_TIME[slot]
    return f"{day.isoformat()}-{hour:02d}{minute:02d}-IST"


def slot_time(day: date, slot: str) -> datetime:
    """When the slot is meant to post (IST)."""
    return datetime.combine(day, time(*SLOT_TIME[slot]), IST)


def window_end(day: date, slot: str) -> datetime:
    """After this moment a run no longer belongs to the slot (see pillars.slot_for), so an empty slot was missed."""
    end = {"am": (MID_START_HOUR_IST, 0), "mid": (PM_START_HOUR_IST, 0), "pm": POSTING_END}[slot]
    return datetime.combine(day, time(*end), IST)


def in_posting_hours(now: datetime) -> bool:
    clock = to_ist(now).time()
    return time(*POSTING_START) <= clock < time(*POSTING_END)


def trigger_from_env(env=os.environ) -> str:
    event = (env.get("GITHUB_EVENT_NAME") or "").strip()
    if event == "schedule":
        return SCHEDULE
    if event and (env.get("SCHEDULED_SLOT") or "").strip().lower() not in ("", "none"):
        return EXTERNAL
    return MANUAL if event else LOCAL


def _stamp(now: datetime) -> str:
    return to_ist(now).isoformat(timespec="seconds")


stamp = _stamp


def load(path: str = DEFAULT_PATH) -> list[dict]:
    """A missing file is empty; a corrupt file raises rather than being overwritten.

    The file is read as bytes and every element is sorted into its part (ledgerdoc): slot records come back as
    they are, in file order; lesson claim records and the quarantine record come back in their written form.
    A byte-order mark or invalid UTF-8 raises, so no lesson decision is made from a damaged file.
    """
    if not os.path.exists(path):
        return []
    with open(path, "rb") as fh:
        data = fh.read()
    doc = ledgerdoc.parse_doc(data, path)
    return ledgerdoc.doc_records(doc, trim=False)


def save(path: str, records: list[dict]) -> None:
    """Write the slot records sorted and trimmed, then every lesson record, then the quarantine (C-32, C-36).

    Written as UTF-8 with LF line ends on every system (`newline=""`), so the bytes match the git blob.
    """
    out = ledgerdoc.doc_records(ledgerdoc.doc_from_records(records))
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)  # the same text as ledgerdoc.dumps
            fh.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def slot_records(records: list) -> list[dict]:
    """Only the slot records: lesson claim records and the quarantine record are never read as slots (C-36)."""
    return [r for r in records if ledgerio.classify_plain(r) == ledgerio.SLOT]


def find(records: list[dict], sid: str) -> dict | None:
    for record in reversed(slot_records(records)):
        if record.get("slot_id") == sid:
            return record
    return None


@dataclass(frozen=True)
class Verdict:
    run: bool
    reason: str = ""
    uncertain: bool = False  # the slot stopped while publishing: the admin should look at the channel


def decide(records: list[dict], sid: str, *, trigger: str, now: datetime, force: bool = False) -> Verdict:
    """Should this run post in the slot? `force` is a deliberate extra post asked for by hand."""
    scheduled = trigger in SCHEDULED_TRIGGERS
    if scheduled and not in_posting_hours(now):
        start, end = (f"{h:02d}:{m:02d}" for h, m in (POSTING_START, POSTING_END))
        return Verdict(False, f"A scheduled run at {to_ist(now):%H:%M} IST is outside posting hours ({start} to {end} IST).")
    if force:
        return Verdict(True)
    record = find(records, sid)
    if record is None:
        return Verdict(True)
    status = record.get("status")
    if status == PUBLISHING:
        return Verdict(False, f"Slot {sid} stopped while publishing; the post may already be in the channel.", uncertain=True)
    if status in (PUBLISHED, SKIPPED):
        return Verdict(False, f"Slot {sid} is already {status}.")
    if status == EXPIRED:
        if scheduled:  # no answer means skip: it is offered again only when asked for by hand
            return Verdict(False, f"Slot {sid} already expired without an answer.")
        return Verdict(True)
    if status in UNFINISHED and scheduled and int(record.get("attempts") or 1) >= MAX_ATTEMPTS:
        return Verdict(False, f"Slot {sid} already {status} after {record.get('attempts')} attempts.")
    return Verdict(True)  # failed or interrupted before anything was sent, or missed and now run by hand


class ReopenError(RuntimeError):
    """Invariant I1: a slot whose current attempt is publishing or published is never reopened."""


def begin(
    records: list[dict], sid: str, *, slot: str, pillar: str, trigger: str, now: datetime, run_id: str = "", extra: bool = False
) -> dict:
    """Open the slot's record and start a new attempt. Returns the record, which lives in `records`.

    A retry keeps the slot's record: the previous attempt is moved, field by field, into `prior` (nothing is
    deleted) and the new attempt starts clean. A deliberate extra post on a settled or uncertain slot gets its own
    record `<slot_id>+N`, so the first one keeps its result.
    """
    slots = slot_records(records)
    record = find(slots, sid)
    if record is not None and extra and record.get("status") not in UNFINISHED + (MISSED,):
        sid = f"{sid}+{sum(1 for r in slots if str(r.get('slot_id', '')).startswith(sid)) + 1}"
        record = None
    if record is None:
        record = {"slot_id": sid, "date": to_ist(now).date().isoformat(), "slot": slot, "attempts": 0}
        records.append(record)
    else:
        if record.get("status") in (PUBLISHING, PUBLISHED):
            raise ReopenError(f"Slot {sid} is {record.get('status')}; it is never reopened (use an extra post).")
        record["prior"] = ledgerdoc.prior_items(record) + [ledgerdoc.snapshot(record)]
        for key in [k for k in record if k not in ("slot_id", "date", "slot", "prior", "attempts")]:
            del record[key]
    record.update(
        pillar=pillar, status=STARTED, trigger=trigger, run_id=run_id, attempts=int(record.get("attempts") or 0) + 1,
        started_at=_stamp(now), updated_at=_stamp(now), rev=1,
    )
    return record


def mark(record: dict, status: str, now: datetime, **fields) -> None:
    """Every mark also counts up `rev`, so the merge can tell a later view from an earlier one in the same second."""
    record.update(status=status, updated_at=_stamp(now), rev=(ledgerdoc.rev(record) or 0) + 1,
                  **{k: v for k, v in fields.items() if v not in (None, "")})


def find_missed(records: list[dict], now: datetime, label_for=None) -> list[dict]:
    """Add a 'missed' record for every recent slot whose window closed with no run, and return the new ones.

    Counting starts at the first slot the ledger knows, so slots from before the ledger existed are not reported.
    `label_for(slot_time, slot) -> Pillar` names the post type a missed slot would have had (P1.2c-1, D4: the run passes
    `schedule.labeller`). Without it, or if it fails, the legacy `pillar_for` is used: a label never stops a run.
    """
    def label(when: datetime, slot: str) -> str:
        if label_for is not None:
            try:
                return label_for(when, slot).key
            except Exception:
                pass
        return pillar_for(when, slot).key

    slots = slot_records(records)
    known = [r for r in slots if r.get("date") and r.get("slot") in SLOTS]
    if not known:
        return []
    first = min(known, key=lambda r: (r["date"], SLOTS.index(r["slot"])))
    first_key = (first["date"], SLOTS.index(first["slot"]))
    today = to_ist(now).date()
    missed: list[dict] = []
    for back in range(MISSED_LOOKBACK_DAYS, -1, -1):
        day = today - timedelta(days=back)
        for index, slot in enumerate(SLOTS):
            if (day.isoformat(), index) <= first_key or window_end(day, slot) > to_ist(now):
                continue
            sid = slot_id(day, slot)
            if find(slots, sid) is None:
                missed.append({
                    "slot_id": sid, "date": day.isoformat(), "slot": slot, "pillar": label(slot_time(day, slot), slot),
                    "status": MISSED, "attempts": 0, "updated_at": _stamp(now), "reason": "No run started in this slot's window.",
                })
    # Only the slot part is re-sorted; lesson and quarantine records keep their place and are never dropped.
    others = [r for r in records if ledgerio.classify_plain(r) != ledgerio.SLOT]
    records[:] = sorted(slots + missed, key=lambda r: str(r.get("slot_id", ""))) + others
    return missed


def delay_minutes(record: dict) -> int | None:
    """Minutes between the slot's time and when its run started (negative = early)."""
    try:
        started = datetime.fromisoformat(record["started_at"])
        planned = slot_time(date.fromisoformat(record["date"]), record["slot"])
    except (KeyError, TypeError, ValueError):
        return None
    return round((to_ist(started) - planned).total_seconds() / 60)


def describe(record: dict) -> str:
    """e.g. '9 Dec, 7:00 PM IST (studynotes)'."""
    try:
        day = date.fromisoformat(record["date"])
        when = f"{day.day} {day:%b}, {SLOT_LABEL[record['slot']]} IST"
    except (KeyError, TypeError, ValueError):
        when = str(record.get("slot_id", "?"))
    return f"{when} ({record.get('pillar', '?')})"


def report(records: list[dict], now: datetime | None = None, days: int = REPORT_DAYS) -> str:
    now = now or datetime.now(timezone.utc)
    cutoff = (to_ist(now).date() - timedelta(days=days - 1)).isoformat()
    recent = [r for r in slot_records(records) if str(r.get("date", "")) >= cutoff]
    if not recent:
        return "No slots in the ledger yet. A record is saved for every real run."
    lines = [f"Slots of the last {days} days", ""]
    counts: dict[str, int] = {}
    delays: list[int] = []
    for record in recent:
        status = str(record.get("status", "?"))
        counts[status] = counts.get(status, 0) + 1
        delay = delay_minutes(record)
        late = ""
        if delay is not None:
            late = f", started {abs(delay)} min {'late' if delay >= 0 else 'early'}"
            if record.get("trigger") in SCHEDULED_TRIGGERS:
                delays.append(delay)
        extra = "".join(
            f", {label} {record[key]}" for key, label in (("trigger", "by"), ("attempts", "attempts"), ("message_id", "message")) if record.get(key)
        )
        lines.append(f"  {record.get('slot_id', '?')}  {status:<17} {record.get('pillar', '')}{late}{extra}")
        if record.get("reason"):
            lines.append(f"      {record['reason']}")
        lines += [f"      {problem}" for problem in attempt_problems(record)]
    lines += ["", "Totals: " + ", ".join(f"{name} {count}" for name, count in sorted(counts.items()))]
    if delays:
        average, worst = round(sum(delays) / len(delays)), max(delays)
        lines.append(
            f"Scheduled runs started on average {abs(average)} min {'after' if average >= 0 else 'before'} the slot time"
            + (f" (latest: {worst} min after)." if worst > 0 else ".")
        )
    return "\n".join(lines)


def attempt_problems(record: dict) -> list[str]:
    """Invariant I1 broken by a hand edit: a published attempt that is not the slot's last attempt."""
    attempts = [(ledgerdoc._attempt({"attempts": s.get("attempt")}), s.get("status"))
                for s in ledgerdoc.prior_items(record) if isinstance(s, dict)]
    attempts.append((ledgerdoc._attempt(record), record.get("status")))
    last = max(n for n, _ in attempts)
    return [f"published attempt {n} is older than attempt {last}" for n, status in attempts if status == PUBLISHED and n < last]


class Tracker:
    """Keeps one slot's record up to date on disk while the run goes on."""

    def __init__(self, path: str, records: list[dict], record: dict, clock: Callable[[], datetime] | None = None):
        self.path, self.records, self.record = path, records, record
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def slot_id(self) -> str:
        return self.record["slot_id"]

    def clock(self) -> datetime:
        return self._clock()

    @property
    def status(self) -> str:
        return self.record["status"]

    def mark(self, status: str, **fields) -> None:
        mark(self.record, status, self._clock(), **fields)
        try:
            save(self.path, self.records)
        except OSError as exc:  # the ledger must never cost a post
            log.warning("Could not save the ledger: %s", exc)
