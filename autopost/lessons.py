"""Which curriculum lesson a LEARN or BUILD slot teaches next, and the checks around it (P1.2a).

Selection (rev 2 §3, rev 8 §7, rev 13 B.6):
1. a published lesson is never offered again;
2. a lesson that may already be in the channel (an unresolved `publishing` slot attempt, or a claim record that is
   not claimable: a live owner, an open key) is never offered automatically; its series and every lesson that
   depends on it wait until it is resolved by hand (`--resolve-lesson`);
3. the candidate is always a series' first unpublished part: the track's active series first, then the queued
   series in file order;
4. everything the lesson depends on (transitively) must be published;
5. a lesson skipped (or left to expire) once in 14 days is offered again; twice, it is parked for 7 days and the
   next eligible series of the track runs; after the 7 days it comes back first;
6. nothing eligible means the track's fallback pillar runs, with the reason shown in the preview.

`ensure_publishable` is a second, simpler check run at selection and again after Approve. It is not the
exclusivity guarantee: that is the lesson claim (autopost/claim.py).

Nothing here sends, writes or runs code.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Sequence

from . import ledgerdoc
from .curriculum import Curriculum, Lesson
from .pillars import to_ist
from .research import KeyPool, Source
from .selection import fetch_text
from .urls import normalize_url

log = logging.getLogger(__name__)

RETRY_WINDOW_DAYS = 14
PARK_AFTER = 2          # skips or expiries in the window
PARK_DAYS = 7
REUSE_MAX_POSTS = 3     # a docs URL may appear in at most this many posts in total
MIN_UNSEEN = 2          # fewer unseen official pages than this allows one reused URL
FULL_PAGES = 2          # top results read in full
RESULTS = 8

_PUBLISHED, _PUBLISHING, _EXPIRED = "published", "publishing", "expired"


# --- the state of every lesson -------------------------------------------------------------------------------------

@dataclass
class LessonState:
    published: dict = field(default_factory=dict)   # lesson ID -> message ID (None when unknown or disputed)
    maybe_out: dict = field(default_factory=dict)   # lesson ID -> why it may already be in the channel
    blocked_all: str = ""                            # set when no lesson may be claimed (an open quarantine key)


def _slot_records(records: list) -> list[dict]:
    return [r for r in records if isinstance(r, dict) and not str(r.get("slot_id", "")).startswith("lesson")]


def _unresolved_publishing(record: dict) -> bool:
    return record.get("status") == _PUBLISHING and not record.get("resolved_as")


def lesson_state(history: list[dict], records: list) -> LessonState:
    """Published and maybe-out lessons from history.json, the slot records and the lesson claim records."""
    state = LessonState()
    for entry in history:
        if isinstance(entry, dict) and entry.get("lesson_id") and entry.get("status") == _PUBLISHED:
            state.published.setdefault(str(entry["lesson_id"]), entry.get("message_id"))
    for record in _slot_records(records):
        lesson_id = record.get("lesson_id")
        if not lesson_id:
            continue
        if record.get("status") == _PUBLISHED:
            state.published.setdefault(str(lesson_id), record.get("message_id"))
        elif _unresolved_publishing(record):
            state.maybe_out.setdefault(str(lesson_id), f"slot {record.get('slot_id')} is still publishing")
    try:
        view = ledgerdoc.view(ledgerdoc.doc_from_records(list(records)))
    except ValueError as exc:  # an unreadable ledger blocks every lesson (fail closed)
        state.blocked_all = f"the ledger could not be read ({exc})"
        return state
    if view.quarantine_open:
        state.blocked_all = "lesson-quarantine has an open key"
    for lesson_id, a in view.analyses.items():
        if a.published:
            if lesson_id not in state.published or state.published[lesson_id] is None:
                state.published[lesson_id] = a.message_id
        elif not view.claimable(lesson_id) and not state.blocked_all:
            reason = "a live claim on GitHub" if a.live else "an open conflict on GitHub"
            state.maybe_out.setdefault(lesson_id, reason)
    for lesson_id in state.published:
        state.maybe_out.pop(lesson_id, None)
    return state


# --- skips, expiries and parking -----------------------------------------------------------------------------------

def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def missed_offers(lesson_id: str, history: list[dict], records: list, today: date) -> list[date]:
    """Days in the last 14 on which this lesson was skipped (history) or left to expire (ledger)."""
    since = today - timedelta(days=RETRY_WINDOW_DAYS)
    days: list[date] = []
    for entry in history:
        if isinstance(entry, dict) and entry.get("lesson_id") == lesson_id and entry.get("status") == "skipped":
            d = _day(entry.get("date"))
            if d and since < d <= today:
                days.append(d)
    for record in _slot_records(records):
        attempts = [record] + [p for p in ledgerdoc.prior_items(record) if isinstance(p, dict)]
        for attempt in attempts:
            if attempt.get("lesson_id") == lesson_id and attempt.get("status") == _EXPIRED:
                d = _day(record.get("date") or record.get("slot_id"))
                if d and since < d <= today:
                    days.append(d)
    return sorted(days)


def parked_until(lesson_id: str, history: list[dict], records: list, today: date) -> date | None:
    days = missed_offers(lesson_id, history, records, today)
    if len(days) >= PARK_AFTER:
        until = days[-1] + timedelta(days=PARK_DAYS)
        if today < until:
            return until
    return None


# --- selection -----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Selection:
    lesson: Lesson | None
    reason: str = ""        # shown in the preview label; for a fallback it starts with "Fallback:"
    attempt: int = 1        # 1 + earlier skips and expiries of this lesson in the window
    notes: tuple = ()       # e.g. "zero-04 parked after 2 skips"


def _track_name(cur: Curriculum, track: str) -> str:
    return str(cur.tracks.get(track, track)).upper()


def select_lesson(cur: Curriculum, history: list[dict], records: list, track: str, now: datetime) -> Selection:
    today = to_ist(now).date()
    state = lesson_state(history, records)
    name = _track_name(cur, track)
    if state.blocked_all:
        return Selection(None, f"Fallback: {name} is blocked ({state.blocked_all})")
    done = set(state.published)
    rows = []  # (series, next lesson, missing requirements, why it may be out)
    for series in cur.series:
        if series.track != track:
            continue
        upcoming = next((lesson for lesson in series.lessons if lesson.id not in done), None)
        if upcoming is None:
            continue
        missing = tuple(r for r in cur.all_requirements(upcoming.id) if r not in done)
        rows.append((series, upcoming, missing, state.maybe_out.get(upcoming.id, "")))
    if not rows:
        return Selection(None, f"Fallback: {name} has no lessons left")

    ready = [(s, lesson) for s, lesson, missing, out in rows if not missing and not out]
    started = [(s, lesson) for s, lesson in ready if lesson.part > 1]
    order = started[:1] + [r for r in ready if r not in started[:1]]  # the active series first, then file order
    notes: list[str] = []
    for series, lesson in order:
        until = parked_until(lesson.id, history, records, today)
        if until is not None:
            count = len(missed_offers(lesson.id, history, records, today))
            notes.append(f"{lesson.id} parked after {count} skips (until {until.isoformat()})")
            continue
        attempt = 1 + len(missed_offers(lesson.id, history, records, today))
        return Selection(lesson, "; ".join(notes), attempt, tuple(notes))

    if notes:
        return Selection(None, "Fallback: " + "; ".join(notes), notes=tuple(notes))
    # Nothing ready: name what the first waiting series needs.
    series, lesson, missing, out = rows[0]
    if out:
        return Selection(None, f"Fallback: {name} is waiting for {lesson.id} ({out}; resolve it with --resolve-lesson)")
    first = next((m for m in missing if m in state.maybe_out), missing[0])
    extra = f" ({state.maybe_out[first]}; resolve it with --resolve-lesson)" if first in state.maybe_out else ""
    return Selection(None, f"Fallback: {name} is waiting for {first}{extra}")


def ensure_publishable(lesson_id: str, history: list[dict], records: list) -> str:
    """'' when the lesson may be offered; otherwise why not (rev 6 §1.2). Called at selection and after Approve."""
    for entry in history:
        if isinstance(entry, dict) and entry.get("lesson_id") == lesson_id and entry.get("status") == _PUBLISHED:
            return f"Lesson {lesson_id} is already published (message {entry.get('message_id') or '?'}); not sent again"
    for record in _slot_records(records):
        if record.get("lesson_id") != lesson_id:
            continue
        if record.get("status") == _PUBLISHED:
            return f"Lesson {lesson_id} is already published (message {record.get('message_id') or '?'}); not sent again"
        if _unresolved_publishing(record):
            return (f"Lesson {lesson_id} may already be in the channel (slot {record.get('slot_id')} is publishing); "
                    "not sent")
    return ""


def previous_link(cur: Curriculum, lesson: Lesson, history: list[dict], records: list) -> tuple[str, int] | None:
    """(label, message ID) of the lesson before this one: the previous part, or for part 1 the main prerequisite."""
    if lesson.part > 1:
        before = cur.get_series(lesson.series).lessons[lesson.part - 2]
        label = f"Part {before.part}: {before.title}"
    elif lesson.prerequisites:
        before = cur.lessons[lesson.prerequisites[0]]
        label = f"{cur.get_series(before.series).title}, part {before.part}: {before.title}"
    else:
        return None
    message = lesson_state(history, records).published.get(before.id)
    return (label, message) if isinstance(message, int) and message > 0 else None


# --- sources and the narrow docs-URL reuse rule (rev 2 §C) ---------------------------------------------------------

def on_domains(url: str, domains: Sequence[str]) -> bool:
    host = normalize_url(url).split("/", 1)[0]
    return any(host == d or host.endswith("." + d) for d in domains)


def reusable_urls(cur: Curriculum, lesson: Lesson, history: list[dict]) -> dict[str, str]:
    """URL key -> the lesson that first cited it, for URLs this lesson may cite again (all four conditions but 3)."""
    uses: dict[str, list[dict]] = {}
    for entry in history:
        if not isinstance(entry, dict):
            continue
        urls = list(entry.get("urls") or []) + ([entry["url"]] if entry.get("url") else [])
        for key in {normalize_url(u) for u in urls}:
            uses.setdefault(key, []).append(entry)
    out: dict[str, str] = {}
    for key, entries in uses.items():
        if not on_domains("https://" + key, lesson.sources):
            continue
        if len(entries) >= REUSE_MAX_POSTS:
            continue
        same_series = all(e.get("lesson_id") and e.get("lesson_id") in cur.lessons
                          and cur.lessons[e["lesson_id"]].series == lesson.series for e in entries)
        if same_series:
            out[key] = str(entries[0]["lesson_id"])
    return out


@dataclass(frozen=True)
class LessonSources:
    sources: list                 # Source objects, read pages first
    unseen: int                   # how many unseen official pages were found
    reusable: dict                # URL key -> lesson that first cited it (empty unless fewer than 2 unseen)
    note: str = ""


def _query(cur: Curriculum, lesson: Lesson) -> str:
    topics = ", ".join(cur.subtopics[t].name for t in lesson.subtopics)
    return f"{lesson.title} ({topics})"


def gather_lesson_sources(api_keys: Sequence[str], cur: Curriculum, lesson: Lesson, history: list[dict],
                          seen: set[str], pool: KeyPool | None = None, get=None) -> LessonSources:
    """Tavily limited to the lesson's official domains, no recency filter; the top pages read in full."""
    pool = pool or KeyPool.from_keys(api_keys)
    results = pool.search(query=_query(cur, lesson), search_depth="advanced", topic="general",
                          max_results=RESULTS, include_domains=list(lesson.sources)).get("results", [])
    reusable_all = reusable_urls(cur, lesson, history)
    unseen, again = [], []
    for item in results:
        url = item.get("url") or ""
        if not url or not on_domains(url, lesson.sources):
            continue
        key = normalize_url(url)
        source = Source(title=(item.get("title") or "").strip(), url=url, content=(item.get("content") or "").strip(),
                        published=item.get("published_date") or "", score=float(item.get("score") or 0.0))
        if key not in seen:
            if all(normalize_url(s.url) != key for s in unseen):
                unseen.append(source)
        elif key in reusable_all and all(normalize_url(s.url) != key for s in again):
            again.append(source)
    reusable = {}
    note = ""
    chosen = list(unseen)
    if len(unseen) < MIN_UNSEEN and again:
        reusable = {normalize_url(s.url): reusable_all[normalize_url(s.url)] for s in again}
        chosen += again
        note = f"Only {len(unseen)} unseen official page(s) found; one docs URL from this series may be cited again"
        log.info(note)
    read = []
    for source in chosen[:FULL_PAGES]:
        text = fetch_text(pool, source.url, get) if get else fetch_text(pool, source.url)
        read.append(Source(source.title, source.url, text or source.content, source.published, source.score, full=bool(text)))
    return LessonSources(read + chosen[FULL_PAGES:], len(unseen), reusable, note)
