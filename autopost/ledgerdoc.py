"""The whole ledger.json as three parts: slot records, lesson claim records and the quarantine record.

Every reader and writer of ledger.json goes through here (C-34 "one loader", C-36 partition, C-39 bytes):
- `parse_doc` reads bytes (or text) element by element and sorts each element into its part;
- `merge_docs` unites two documents: slot records by the attempt rules R1-R4, lesson records and the quarantine
  by the lossless union (never by "which copy got further");
- `doc_records` writes slot records sorted and trimmed to the newest 400 (an unresolved `publishing` record is
  never trimmed), then every lesson record, then the quarantine record. Lesson and quarantine records are never
  trimmed and are written with their fields sorted.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from . import evidence, lessonrec
from .ledgerio import (
    LESSON, QUARANTINE_COPY, QUARANTINE_ID, QUARANTINE_KIND, QUARANTINE_RAW, SLOT, LESSON_ID_RE, ObjectPairs, canon,
    digest, has_duplicate, has_unwritable, parse, to_plain,
)

LIMIT = 400  # slot records kept (lesson and quarantine records are never trimmed)

# Slot statuses (the same strings as autopost.ledger; repeated here to avoid an import cycle).
_PUBLISHED, _PUBLISHING, _SKIPPED, _EXPIRED, _MISSED = "published", "publishing", "skipped", "expired", "missed"
_SLOT_LEVEL = ("slot_id", "date", "slot", "prior")


# --- quarantine --------------------------------------------------------------------------------------------------

@dataclass
class Quarantine:
    malformed: dict = field(default_factory=dict)     # canon(item) -> raw string
    acks: dict = field(default_factory=dict)          # canon(entry) -> entry (K4m keys only)
    attributions: dict = field(default_factory=dict)  # canon(entry) -> {"identity": ID, "lesson_id": L}

    def union(self, other: "Quarantine") -> "Quarantine":
        return Quarantine({**self.malformed, **other.malformed}, {**self.acks, **other.acks},
                          {**self.attributions, **other.attributions})

    def add_raw(self, raw: str) -> None:
        self.malformed[canon(raw)] = raw

    def to_json(self) -> dict:
        return json.loads(canon({
            "slot_id": QUARANTINE_ID, "kind": QUARANTINE_KIND,
            "malformed": [v for _, v in sorted(self.malformed.items())],
            "acks": [v for _, v in sorted(self.acks.items())],
            "attributions": [v for _, v in sorted(self.attributions.items())],
        }))


def valid_attribution(e: Any) -> bool:
    return (isinstance(e, dict) and set(e) == {"identity", "lesson_id"} and lessonrec.valid_identity(e["identity"])
            and isinstance(e["lesson_id"], str) and LESSON_ID_RE.fullmatch(e["lesson_id"]) is not None)


def quarantine_from_copy(value: Any, raw: str) -> Quarantine:
    """A valid quarantine copy, or (C-36 insertion 2) its exact raw text as one quarantine item."""
    q = Quarantine()
    if isinstance(value, ObjectPairs) and not has_duplicate(value) and not has_unwritable(value):
        plain = to_plain(value)
        if (
            set(plain) == {"slot_id", "kind", "malformed", "acks", "attributions"}
            and plain["kind"] == QUARANTINE_KIND
            and isinstance(plain["malformed"], list) and all(isinstance(m, str) for m in plain["malformed"])
            and isinstance(plain["acks"], list)
            and all(lessonrec.valid_ack(e) and e["key"][0] == "K4m" for e in plain["acks"])
            and isinstance(plain["attributions"], list) and all(valid_attribution(e) for e in plain["attributions"])
        ):
            for m in plain["malformed"]:
                q.malformed[canon(m)] = m
            for e in plain["acks"]:
                q.acks[canon(e)] = e
            for e in plain["attributions"]:
                q.attributions[canon(e)] = e
            return q
    q.add_raw(raw)
    return q


# --- document ----------------------------------------------------------------------------------------------------

@dataclass
class Doc:
    slots: list = field(default_factory=list)       # plain slot records, input order
    lessons: dict = field(default_factory=dict)     # lesson ID -> LessonRec
    quarantine: Quarantine | None = None

    def add_lesson(self, rec: lessonrec.LessonRec) -> None:
        old = self.lessons.get(rec.lesson_id)
        self.lessons[rec.lesson_id] = old.union(rec) if old else rec

    def add_quarantine(self, q: Quarantine) -> None:
        self.quarantine = self.quarantine.union(q) if self.quarantine else q


def parse_doc(data: bytes | str, name: str = "ledger.json") -> Doc:
    doc = Doc()
    for kind, lesson_id, value, raw in parse(data, name):
        if kind == SLOT:
            doc.slots.append(to_plain(value))
        elif kind == LESSON:
            doc.add_lesson(lessonrec.from_copy(lesson_id, value, raw))
        elif kind == QUARANTINE_COPY:
            doc.add_quarantine(quarantine_from_copy(value, raw))
        else:
            q = Quarantine()
            q.add_raw(raw)
            doc.add_quarantine(q)
    return doc


def doc_from_records(records: list) -> Doc:
    """The same path for records already in memory (they are written out and read back)."""
    return parse_doc(json.dumps(records, ensure_ascii=False))


# --- slot merge (R1-R4, prior combining) ---------------------------------------------------------------------------

def _rank(record: dict) -> int:
    return {_PUBLISHING: 3, _SKIPPED: 2, _EXPIRED: 2, _MISSED: 0}.get(record.get("status"), 1)


def _attempt(record: dict) -> int:
    try:
        return int(record.get("attempts") or 0)
    except (TypeError, ValueError, OverflowError):  # a hand-edited Infinity or a string: treated as unknown (0)
        return 0


def rev(record: dict) -> int | None:
    """How many times this attempt's record was marked (`rev`), or None when it is missing or not a whole number.

    Every status change of one attempt is written by the one run that owns it, one after another, so a higher `rev`
    is always the later view. `updated_at` alone cannot tell: it has whole seconds, and two marks can share one.
    """
    value = record.get("rev")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def prior_items(record: dict) -> list:
    """`prior` as a list. A hand-edited value that is not a list is kept as one item, never split or dropped (audit M3)."""
    value = record.get("prior")
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _s(record: dict, name: str) -> str:
    return str(record.get(name) or "")


def _same_run(a: dict, b: dict) -> bool:
    """Decision G10: only a known, equal run ID makes two copies views of one run."""
    return bool(_s(a, "run_id")) and _s(a, "run_id") == _s(b, "run_id")


def _r3(theirs: dict, ours: dict) -> dict:
    """Same attempt of one run: resolved first, then G43, then the later mark (`rev`), then the newer view, then the
    higher rank, then the local copy."""
    ra, rb = bool(theirs.get("resolved_as")), bool(ours.get("resolved_as"))
    if ra != rb:
        return theirs if ra else ours
    # Decision G43: a view that knows the send started is never replaced by one from before the send, and when
    # both know it, the uncertain `publishing` view is kept over any other (it only blocks the slot).
    sa, sb = bool(theirs.get("send_started")), bool(ours.get("send_started"))
    if sa != sb:
        return theirs if sa else ours
    if sa and sb:
        pa, pb = theirs.get("status") == _PUBLISHING, ours.get("status") == _PUBLISHING
        if pa != pb:
            return theirs if pa else ours
    # The later mark wins even within one second (Linux dry run 48763765795: `publishing` and the `failed` that
    # followed it shared a second, and the rank rule below kept the stale `publishing`). Records written before
    # `rev` existed have none and fall through to the rules below, unchanged.
    va, vb = rev(theirs), rev(ours)
    if va is not None and vb is not None and va != vb:
        return theirs if va > vb else ours
    ua, ub = _s(theirs, "updated_at"), _s(ours, "updated_at")
    if ua != ub:
        return theirs if ua > ub else ours
    if _rank(theirs) != _rank(ours):
        return theirs if _rank(theirs) > _rank(ours) else ours
    return ours


def _winner(theirs: dict, ours: dict) -> dict:
    pa, pb = theirs.get("status") == _PUBLISHED, ours.get("status") == _PUBLISHED
    if pa != pb:  # R1
        return theirs if pa else ours
    if pa and pb:
        ma, mb = bool(theirs.get("message_id")), bool(ours.get("message_id"))
        if ma != mb:
            return theirs if ma else ours
        return theirs if _s(theirs, "updated_at") > _s(ours, "updated_at") else ours
    if _attempt(theirs) != _attempt(ours):  # R2
        return theirs if _attempt(theirs) > _attempt(ours) else ours
    if _same_run(theirs, ours):  # R3
        return _r3(theirs, ours)
    if _rank(theirs) != _rank(ours):  # R4
        return theirs if _rank(theirs) > _rank(ours) else ours
    sa, sb = _s(theirs, "started_at"), _s(ours, "started_at")
    if sa != sb:
        return theirs if sa > sb else ours
    return ours


def snapshot(record: dict) -> dict:
    """Every attempt-specific field of the current attempt (decision G2: all fields but the slot-level ones)."""
    snap = {k: v for k, v in record.items() if k not in _SLOT_LEVEL and k != "attempts"}
    snap["attempt"] = _attempt(record)
    return snap


def _snap_key(snap: dict) -> tuple:
    return (_attempt({"attempts": snap.get("attempt")}), _s(snap, "run_id"))


def merge_slot(theirs: dict, ours: dict) -> dict:
    """One slot record from two copies (R1-R4). No attempt either side recorded is dropped (`prior`)."""
    win = _winner(theirs, ours)
    lose = ours if win is theirs else theirs
    snaps: dict = {}
    extras: dict = {}  # items of `prior` that are not attempt snapshots (hand edits): kept once each, never dropped
    for snap in prior_items(theirs) + prior_items(ours):
        if not isinstance(snap, dict):
            extras[canon(snap)] = snap
            continue
        key = _snap_key(snap)
        snaps[key] = _r3(snaps[key], snap) if key in snaps else snap
    if (_attempt(lose), _s(lose, "run_id")) != (_attempt(win), _s(win, "run_id")):
        snap = snapshot(lose)
        key = _snap_key(snap)
        snaps[key] = _r3(snaps[key], snap) if key in snaps else snap
    if not snaps and not extras and "prior" not in win:
        return win
    out = dict(win)
    out["prior"] = [snaps[k] for k in sorted(snaps)] + [extras[k] for k in sorted(extras)]
    return out


def merge_docs(theirs: Doc, ours: Doc) -> Doc:
    by_id: dict = {}
    for record in theirs.slots + ours.slots:
        sid = str(record.get("slot_id", ""))
        by_id[sid] = merge_slot(by_id[sid], record) if sid in by_id else record
    out = Doc(slots=[by_id[sid] for sid in sorted(by_id)])
    for doc in (theirs, ours):
        for rec in doc.lessons.values():
            out.add_lesson(rec)
        if doc.quarantine is not None:
            out.add_quarantine(doc.quarantine)
    return out


# --- views -------------------------------------------------------------------------------------------------------

def _unresolved_publishing(record: dict) -> bool:
    return record.get("status") == _PUBLISHING and not record.get("resolved_as")


@dataclass
class View:
    doc: Doc
    ctx: evidence.GateContext
    analyses: dict           # lesson ID -> Analysis
    quarantine_keys: dict    # canon(key) -> item
    quarantine_open: list    # canon texts of open quarantine keys

    def lesson_open(self, lesson_id: str) -> list:
        a = self.analyses.get(lesson_id)
        return list(a.open) if a else []

    def claimable(self, lesson_id: str) -> bool:
        """No open key in the lesson or the quarantine, no live owner, not published (B.6, C-35)."""
        if self.quarantine_open:
            return False
        a = self.analyses.get(lesson_id)
        return a is None or (not a.open and not a.live and not a.published and not a.k5)


def gate_context(doc: Doc) -> evidence.GateContext:
    attributions: dict = {}
    if doc.quarantine:
        for e in doc.quarantine.attributions.values():
            attributions.setdefault(canon(e["identity"]), set()).add(e["lesson_id"])
    claims: dict = {}
    holders: dict = {}
    items = [(None, m) for m in (doc.quarantine.malformed.values() if doc.quarantine else [])]
    for lesson_id, rec in doc.lessons.items():
        for m in rec.malformed.values():
            items.append((lesson_id, m))
            holders.setdefault(canon(m), set()).add(lesson_id)
    for _, m in items:
        f = evidence.scan(m)
        if f.evidence_bearing:
            for ident, lesson in f.claims:
                claims.setdefault(ident, set()).add(lesson)
    return evidence.GateContext(attributions, claims, holders, doc.lessons)


def view(doc: Doc) -> View:
    ctx = gate_context(doc)
    analyses = {}
    for lesson_id, rec in sorted(doc.lessons.items()):
        analyses[lesson_id] = lessonrec.analyse(
            rec, lambda item, lesson_id=lesson_id: not evidence.lesson_copy_problems(item, lesson_id, ctx)
        )
    q_keys, q_open = {}, []
    if doc.quarantine:
        acked = {canon(e["key"]) for e in doc.quarantine.acks.values()}
        for m in doc.quarantine.malformed.values():
            text = canon(["K4m", digest(m)])
            q_keys[text] = m
            if text not in acked or evidence.quarantine_copy_problems(m, ctx):
                q_open.append(text)
    return View(doc, ctx, analyses, q_keys, sorted(q_open))


# --- writing -----------------------------------------------------------------------------------------------------

def trim_slots(slots: list) -> list:
    """Newest LIMIT slot records by slot ID; an unresolved `publishing` record is never dropped (decision G1)."""
    ordered = sorted(slots, key=lambda r: str(r.get("slot_id", "")))
    cut = max(0, len(ordered) - LIMIT)
    return [r for i, r in enumerate(ordered) if i >= cut or _unresolved_publishing(r)]


def doc_records(doc: Doc, v: View | None = None, *, trim: bool = True) -> list:
    """The ledger as written. `trim=False` (loading) keeps the slot records as they are, in file order."""
    v = v or view(doc)
    out = trim_slots(doc.slots) if trim else list(doc.slots)
    for lesson_id in sorted(doc.lessons, key=lambda x: lessonrec.LESSON_PREFIX + x):
        out.append(lessonrec.to_json(doc.lessons[lesson_id], v.analyses[lesson_id]))
    if doc.quarantine is not None:
        out.append(doc.quarantine.to_json())
    return out


def dumps(records: list) -> str:
    return json.dumps(records, indent=2, ensure_ascii=False) + "\n"
