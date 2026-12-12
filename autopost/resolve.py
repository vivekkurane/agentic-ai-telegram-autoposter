"""`python main.py --resolve-lesson ...`: the only writer of state resolutions, acknowledgements and attributions (I-B).

A laptop command. It sends nothing to Telegram and needs no bot credential; it uses your own git access, and its
commits carry your own git identity. Every run follows C-33, C-40a and C-42b:
- fetch, and read ledger.json only as the bytes of `git show <T>:ledger.json` (T = the fetched tip);
- refuse unless your HEAD is T, ledger.json is byte-identical to HEAD's blob and history.json has no local change;
- build one commit with T as its only parent and push it without force;
- a rejected push ends the command: nothing is written and nothing is merged; run it again.
Without --yes it prints the preview and writes nothing.

Forms (decision G35: `--owner` only, no `--slot-id`):
  --resolve-lesson L --owner O --published M | --not-published | --confirm-not-published
  --resolve-lesson L --acknowledge-conflict KEY [KEY ...] [--primary M]
  --resolve-lesson --quarantine --acknowledge-conflict KEY [KEY ...]
  --resolve-lesson L --recover KEY          --resolve-lesson --quarantine --recover KEY
A KEY is one argument holding the key's JSON array (G23), for example '["K4m","<64 hex>"]'.

Exit codes: 0 done or preview; 2 refused, nothing written; 1 the push result is unknown. `--recover` (C-46, G17):
0 RECOVERED, 3 RECORDED-BUT-CONFLICTED, 4 INCOMPLETE/UNRECOVERABLE (it writes attributions and copies in every
outcome: they only add blocking and keep the evidence durable).
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from . import evidence, gitops, ledgerdoc, lessonrec, statefiles
from .ledgerio import LESSON_ID_RE, canon, digest
from .pillars import IST, SLOT_TIME

LEDGER, HISTORY = statefiles.LEDGER_FILE, statefiles.HISTORY_FILE
RECOVERED, CONFLICTED, INCOMPLETE = "RECOVERED", "RECORDED-BUT-CONFLICTED", "INCOMPLETE/UNRECOVERABLE"
OUTCOME_CODE = {RECOVERED: 0, CONFLICTED: 3, INCOMPLETE: 4}
REFUSED, UNKNOWN = 2, 1
NOT_PUBLISHED_WARNING = "Use --not-published only after you have checked the channel and the post is not there."
K4M_WARNING = ("A malformed entry may be a damaged owner record. Check the channel for this lesson first. If the channel "
               "shows a post that the record does not explain, do not acknowledge: the lesson stays blocked, which is safe.")
KIND_LABEL = {
    "K1": "DUPLICATE PUBLICATION", "K1p": "TWO PRIMARIES (K1p)", "K2": "TWO OWNERS AT ONE SEQ (K2)",
    "K3a": "INVALID SUCCESSION (K3a)", "K3b": "INVALID SUCCESSION (K3b)", "K3c": "INVALID SUCCESSION (K3c)",
    "K3d": "INVALID SUCCESSION (K3d)", "K3e": "INVALID SUCCESSION (K3e)", "K4f": "DIFFERING FIXED VALUES (K4f)",
    "K4c": "CONTRADICTING ASSERTIONS (K4c)", "K4i": "INTEGRITY ERROR (K4i)", "K4m": "MALFORMED ITEM (K4m)",
    "K6": "DUPLICATE TOKEN (K6)", "K7": "SUCCESSION PROBLEM BELOW AN OWNER (K7)",
}
_LINK_RE = re.compile(r"https?://t\.me/[A-Za-z0-9_]+/([0-9]+)")


class Refused(Exception):
    """The command must stop with nothing written."""


@dataclass
class Request:
    lesson_id: str | None = None
    quarantine: bool = False
    owner: str | None = None
    published: str | None = None
    not_published: bool = False
    confirm_not_published: bool = False
    acknowledge: list = field(default_factory=list)
    primary: str | None = None
    recover: str | None = None
    yes: bool = False

    @property
    def action(self) -> str:
        actions = [name for name, used in (
            ("published", self.published is not None), ("not_published", self.not_published),
            ("confirm_not_published", self.confirm_not_published), ("acknowledge", bool(self.acknowledge)),
            ("recover", self.recover is not None),
        ) if used]
        if len(actions) != 1:
            raise Refused("give exactly one action: --published M, --not-published, --confirm-not-published, "
                          "--acknowledge-conflict KEY or --recover KEY")
        return actions[0]


@dataclass
class Plan:
    lines: list
    doc: ledgerdoc.Doc | None = None        # the ledger to write (None: nothing to write)
    history: list | None = None             # history entries to add (None: unchanged)
    message: str = ""
    code: int = 0


# --- request checks ------------------------------------------------------------------------------------------------

def check_request(req: Request, lesson_ids: set | None) -> str:
    """P1, P2 and the value checks (C-28). Returns the action."""
    action = req.action
    state = action in ("published", "not_published", "confirm_not_published")
    if req.quarantine:
        if req.lesson_id:
            raise Refused("--quarantine takes no lesson ID")
        if action not in ("acknowledge", "recover"):
            raise Refused("--quarantine works only with --acknowledge-conflict or --recover")
    else:
        if not req.lesson_id or not LESSON_ID_RE.fullmatch(req.lesson_id):
            raise Refused("name the lesson: --resolve-lesson <lesson_id> (letters, digits, - and _)")
        if lesson_ids is not None and req.lesson_id not in lesson_ids:
            raise Refused(f"lesson {req.lesson_id} is not in curriculum.json")
    if state and not req.owner:
        raise Refused("a state resolution needs --owner (a token, a unique token prefix, or token@slot_id/run_id/attempt)")
    if not state and req.owner:
        raise Refused("--owner goes only with --published, --not-published or --confirm-not-published")
    if req.primary is not None and action != "acknowledge":
        raise Refused("--primary goes only with --acknowledge-conflict")
    if req.published is not None:
        message_id(req.published)
    if req.primary is not None:
        message_id(req.primary)
    return action


def message_id(text) -> int:
    """A positive integer, or a t.me link to one (C-28: anything else is refused)."""
    value = str(text).strip()
    link = _LINK_RE.fullmatch(value)
    if link:
        value = link.group(1)
    if not re.fullmatch(r"[0-9]+", value) or int(value) < 1:
        raise Refused(f"{text!r} is not a message ID (a positive whole number, or a t.me link)")
    return int(value)


def parse_key(text: str) -> list:
    try:
        key = json.loads(text)
    except ValueError:
        raise Refused(f"{text!r} is not a key: give the key's JSON array as one argument") from None
    if isinstance(key, list) and key and key[0] in ("K1p", "K5"):
        raise Refused(f"{key[0]} cannot be acknowledged in P1.2a")
    if not lessonrec.valid_key(key):
        raise Refused(f"{text!r} is not a well-formed key")
    return json.loads(canon(key))


# --- identities and candidates -------------------------------------------------------------------------------------

def slot_attempts(doc: ledgerdoc.Doc):
    """(record, snapshot or None, identity or None, lesson_id) for every current and prior attempt (S2, X1)."""
    for rec in doc.slots:
        sid = rec.get("slot_id")
        current = [sid, str(rec.get("run_id") or ""), rec.get("attempts"), rec.get("claim_token")]
        yield rec, None, current if lessonrec.valid_identity(current) else None, rec.get("lesson_id")
        for snap in ledgerdoc.prior_items(rec):
            if isinstance(snap, dict):
                ident = [sid, str(snap.get("run_id") or ""), snap.get("attempt"), snap.get("claim_token")]
                yield rec, snap, ident if lessonrec.valid_identity(ident) else None, snap.get("lesson_id")


def candidates(doc: ledgerdoc.Doc, ident: str) -> set:
    """C(X) from S1 and S2, on the fetched tip only (C-40). S0 is added by the caller."""
    found = {lesson for lesson, rec in doc.lessons.items() if ident in rec.owners}
    for _rec, _snap, i, lesson in slot_attempts(doc):
        if i is not None and canon(i) == ident and isinstance(lesson, str) and LESSON_ID_RE.fullmatch(lesson):
            found.add(lesson)
    return found


def known_identities(doc: ledgerdoc.Doc, lesson_id: str) -> set:
    rec = doc.lessons.get(lesson_id)
    known = set(rec.identities()) if rec else set()
    known |= {canon(i) for _r, _s, i, lesson in slot_attempts(doc) if i is not None and lesson == lesson_id}
    return known


def find_identity(doc: ledgerdoc.Doc, lesson_id: str, spec: str) -> list:
    full = lessonrec.parse_readable(spec.strip())
    if full is not None:
        return full
    if not re.fullmatch(r"[0-9a-f]{1,32}", spec.strip()):
        raise Refused("--owner must be a token, a unique token prefix, or token@slot_id/run_id/attempt")
    matches = sorted(i for i in known_identities(doc, lesson_id) if json.loads(i)[3].startswith(spec.strip()))
    if not matches:
        raise Refused(f"no identity of lesson {lesson_id} on GitHub has a token starting with {spec}; "
                      "name a full identity as token@slot_id/run_id/attempt")
    if len(matches) > 1:
        raise Refused(f"--owner {spec} matches several identities; give one in full: "
                      + ", ".join(lessonrec.readable(json.loads(m)) for m in matches))
    return json.loads(matches[0])


# --- state resolutions ---------------------------------------------------------------------------------------------

def _current_attempt(doc: ledgerdoc.Doc, ident: list) -> dict | None:
    for rec, snap, i, _lesson in slot_attempts(doc):
        if snap is None and i == ident:
            return rec
    return None


def _any_attempt(doc: ledgerdoc.Doc, ident: list) -> tuple[dict, dict | None] | None:
    for rec, snap, i, _lesson in slot_attempts(doc):
        if i == ident:
            return rec, snap
    return None


def _slot_name(slot_id: str) -> str | None:
    """am / mid / pm from a slot ID such as 2026-12-14-1400-IST."""
    for slot, (hour, minute) in SLOT_TIME.items():
        if slot_id[11:15] == f"{hour:02d}{minute:02d}":
            return slot
    return None


def _stamp(now: datetime) -> str:
    return now.astimezone(IST).isoformat(timespec="seconds")


def _history_entry(doc: ledgerdoc.Doc, lesson_id: str, ident: list, m: int) -> dict:
    """The entry the bot would have written for that attempt, dated with the slot's date (rev 4 §1)."""
    found = _any_attempt(doc, ident)
    source: dict = {}
    if found:
        rec, snap = found
        source = dict(rec)
        if snap is not None:
            source.update(snap)
    sid = ident[0]
    entry = {
        "date": str(source.get("date") or sid[:10]),
        "slot": source.get("slot") or _slot_name(sid) or "",
        "pillar": source.get("pillar") or "",
        "headline": source.get("headline") or "",
        "urls": list(source.get("urls") or []),
        "status": "published",
        "message_id": m,
        "lesson_id": lesson_id,
        "resolved": "manual",
        "entry_id": f"{sid}/{ident[1]}/{ident[2]}/published",
    }
    for name in ("series", "part", "track", "page_url", "reused_urls"):
        if source.get(name) not in (None, "", []):
            entry[name] = source[name]
    return entry


def plan_state(doc: ledgerdoc.Doc, history: list, req: Request, action: str, now: datetime) -> Plan:
    lesson_id = req.lesson_id
    ident = find_identity(doc, lesson_id, req.owner)
    key = canon(ident)
    ctx = ledgerdoc.gate_context(doc)
    elsewhere = ctx.attributions.get(key, set()) - {lesson_id}
    if elsewhere:
        raise Refused(f"identity {lessonrec.readable(ident)} is attributed to lesson {', '.join(sorted(elsewhere))}; "
                      "resolve it there (C-40)")
    rec = doc.lessons.get(lesson_id)
    asserted = rec.assertions(key) if rec else []
    slot = _current_attempt(doc, ident)
    if action == "published":
        m = message_id(req.published)
        entry = {"kind": "published", "message_id": m}
        analyses = ledgerdoc.view(doc).analyses
        for other in sorted(doc.lessons):
            if other != lesson_id and m in analyses[other].messages:
                raise Refused(f"message {m} is already recorded for lesson {other}")
        for h in history:
            if isinstance(h, dict) and h.get("message_id") == m and h.get("status") == "published" and h.get("lesson_id") != lesson_id:
                raise Refused(f"message {m} is already in history.json for another post ({h.get('headline', '?')})")
        for s in doc.slots:
            if s.get("message_id") == m and s.get("status") == "published" and s.get("lesson_id") != lesson_id:
                raise Refused(f"message {m} is already recorded for slot {s.get('slot_id')}")
    elif action == "not_published":
        entry = {"kind": "not_published"}
        if any(a[0] == "pub" for a in asserted) or (slot and slot.get("status") == "published"):
            raise Refused(f"{lessonrec.readable(ident)} is recorded as published; --not-published is refused")
    else:
        entry = {"kind": "confirmed_not_published"}
        if rec is not None and rec.is_live(key):
            raise Refused(f"{lessonrec.readable(ident)} is still live (no run released it): check the channel, then use "
                          "--not-published or --published M")
    if rec is not None and entry in rec.resolutions_of(key):
        raise Refused(f"{lessonrec.readable(ident)} already has this resolution on GitHub; nothing to do")

    new = copy.deepcopy(doc)
    nrec = new.lessons.get(lesson_id) or lessonrec.LessonRec(lesson_id)
    nrec.resolutions.setdefault(key, {})[canon(entry)] = entry
    new.lessons[lesson_id] = nrec
    stamp = _stamp(now)
    lines = [f"Lesson {lesson_id}, identity {lessonrec.readable(ident)}", f"  resolutions += {canon(entry)}"]
    history_add = None
    nslot = _current_attempt(new, ident)
    if nslot is not None and action == "published" and nslot.get("status") != "published":
        nslot.update(status="published", message_id=entry["message_id"], resolved_by="manual",
                     resolved_as="published", resolved_at=stamp, updated_at=stamp)
        lines.append(f"  slot {nslot['slot_id']} attempt {ident[2]}: -> published, message {entry['message_id']}")
    elif nslot is not None and action == "not_published" and nslot.get("status") != "published":
        nslot.update(status="failed", reason="Resolved by hand: not published", resolved_by="manual",
                     resolved_as="not_published", resolved_at=stamp, updated_at=stamp)
        if nslot.get("page_url"):
            nslot["orphan_page"] = nslot.pop("page_url")
        lines.append(f"  slot {nslot['slot_id']} attempt {ident[2]}: -> failed (resolved by hand: not published)")
    if action == "published":
        m = entry["message_id"]
        if not any(isinstance(h, dict) and h.get("lesson_id") == lesson_id and h.get("message_id") == m for h in history):
            history_add = [_history_entry(new, lesson_id, ident, m)]
            lines.append(f"  history.json += one published entry (message {m}, entry_id {history_add[0]['entry_id']})")
    if action == "not_published":
        lines.append("  " + NOT_PUBLISHED_WARNING)
    before = ledgerdoc.view(doc).analyses.get(lesson_id)
    after = ledgerdoc.view(new).analyses[lesson_id]
    lines.append(f"  state: {before.state if before else 'no record'} -> {after.state}"
                 + (f"; still open: {', '.join(after.open)}" if after.open else "; no open key"))
    return Plan(lines, new, history_add, f"chore: resolve lesson {lesson_id} ({entry['kind']}) [skip ci]")


# --- acknowledgements ----------------------------------------------------------------------------------------------

def _missing(rec: lessonrec.LessonRec, k: lessonrec.Key, entry: dict, lesson_id: str, ctx) -> list[str]:
    out = [f"identity {lessonrec.readable(json.loads(i))} has no state resolution" for i in sorted(k.ids)
           if not rec.has_state_resolution(i)]
    if k.kind == "K1":
        primary = entry.get("primary")
        if not any({"kind": "published", "message_id": primary} in rec.resolutions_of(i) for i in rec.resolutions):
            out.append(f"primary {primary} has no manual published resolution")
        for member in k.key[1]:
            if {"kind": "published", "message_id": member[1]} not in rec.resolutions_of(canon(member[0])):
                out.append(f"{lessonrec.readable(member[0])} needs a manual --published {member[1]}")
    if k.kind == "K4m":
        item = next((m for m in rec.malformed.values() if digest(m) == k.key[1]), None)
        if item is not None:
            out += evidence.lesson_copy_problems(item, lesson_id, ctx)
    return out


def _evidence_lines(item) -> list[str]:
    f = evidence.scan(item)
    lines = ["  item (canonical text): " + (item if isinstance(item, str) else canon(item))]
    if f.evidence_bearing:
        lines.append("  it holds evidence: " + ", ".join(lessonrec.readable(json.loads(x)) for x in f.identities) if f.identities
                     else "  it holds evidence but no full identity")
    else:
        lines.append("  " + K4M_WARNING)
    return lines


def plan_ack(doc: ledgerdoc.Doc, req: Request) -> Plan:
    keys = [parse_key(t) for t in req.acknowledge]
    v = ledgerdoc.view(doc)
    new = copy.deepcopy(doc)
    lines, added, refusals = [], [], []
    if req.quarantine:
        q = new.quarantine or ledgerdoc.Quarantine()
        for key in keys:
            text = canon(key)
            if key[0] != "K4m":
                refusals.append(f"{text}: only K4m keys exist in the quarantine")
            elif text in v.quarantine_keys and text not in v.quarantine_open:
                lines.append(f"{text}: already acknowledged on GitHub; nothing written for it")
            elif text not in v.quarantine_open:
                refusals.append(f"{text}: not an open quarantine key on GitHub")
            else:
                item = v.quarantine_keys[text]
                lines.append(f"Quarantine {text}")
                lines += _evidence_lines(item)
                problems = evidence.quarantine_copy_problems(item, v.ctx)
                if problems:
                    refusals.append(f"{text}: " + "; ".join(problems))
                else:
                    entry = {"key": key}
                    q.acks[canon(entry)] = entry
                    added.append(text)
        new.quarantine = q
        target = "the quarantine"
    else:
        lesson_id = req.lesson_id
        rec = new.lessons.get(lesson_id)
        a = v.analyses.get(lesson_id)
        if rec is None or a is None:
            raise Refused(f"lesson {lesson_id} has no claim record on GitHub")
        for key in keys:
            text = canon(key)
            if text in a.acked:
                lines.append(f"{text}: already acknowledged on GitHub; nothing written for it")
                continue
            if text not in a.open or text not in a.keys:
                refusals.append(f"{text}: not an open key of lesson {lesson_id} on GitHub")
                continue
            k = a.keys[text]
            entry: dict = {"key": key}
            if k.kind == "K1":
                recorded = sorted({e["primary"] for e in rec.acks.values() if canon(e["key"]) == text})
                wanted = message_id(req.primary) if req.primary is not None else None
                if recorded and wanted is not None and wanted not in recorded:
                    refusals.append(f"{text}: the primary recorded on GitHub is {recorded[0]}; changing it is not supported")
                    continue
                if not recorded and wanted is None:
                    refusals.append(f"{text}: a K1 key needs --primary M")
                    continue
                entry["primary"] = wanted if wanted is not None else recorded[0]
            elif req.primary is not None:
                refusals.append(f"{text}: --primary goes only with a K1 key")
                continue
            lines.append(f"Lesson {lesson_id} {text}")
            if k.kind == "K4m":
                item = next(m for m in rec.malformed.values() if digest(m) == key[1])
                lines += _evidence_lines(item)
            trial = copy.deepcopy(new)
            trial.lessons[lesson_id].acks[canon(entry)] = entry
            if text not in ledgerdoc.view(trial).analyses[lesson_id].acked:
                refusals.append(f"{text}: " + ("; ".join(_missing(rec, k, entry, lesson_id, ledgerdoc.gate_context(trial)))
                                               or "the acknowledgement would not be valid (B.6)"))
                continue
            rec.acks[canon(entry)] = entry
            added.append(text)
        target = f"lesson {lesson_id}"
    if refusals:
        raise Refused("; ".join(refusals))
    if not added:
        return Plan(lines + ["Nothing to write."])
    lines.append(f"acks += {len(added)} entr{'y' if len(added) == 1 else 'ies'} in {target}")
    return Plan(lines, new, None, f"chore: acknowledge {len(added)} key(s) in {target} [skip ci]")


# --- recovery (C-40, C-45, C-46, C-47) -----------------------------------------------------------------------------

def outcome_of(f: evidence.Findings, item, ctx) -> tuple[str, list[str]]:
    """C-46: the most blocking outcome wins; every contributing condition is listed."""
    incomplete, conflicted = [], []
    if f.incomplete:
        incomplete.append(f"scan incomplete ({f.incomplete})")
    if not f.identities:
        incomplete.append("no full identity in the item")
    ids = [json.loads(x) for x in f.identities]
    for token in f.tokens:
        n = sum(1 for i in ids if i[3] == token)
        if n != 1:
            incomplete.append(f"token {token} " + ("has no full identity" if n == 0 else f"is in {n} identities"))
    if f.unplaced:
        incomplete.append("a message ID not placed under any identity")
    if f.bad_message:
        incomplete.append("a message ID that is not a positive integer")
    for x in f.identities:
        count = len(ctx.attributions.get(x, set()))
        if count == 0:
            incomplete.append(f"identity {lessonrec.readable(json.loads(x))} has no candidate lesson")
        if ctx.conflicted(x):
            names = sorted(ctx.attributions.get(x, set()) | ctx.claims.get(x, set()))
            conflicted.append(f"identity {lessonrec.readable(json.loads(x))} is conflicted (lessons {', '.join(names)})")
    holders = ctx.holders.get(canon(item), set())
    outside = holders - ctx.assoc_all(f)
    conflicted += [f"lesson {lesson} holds the item but is not attributed" for lesson in sorted(outside)]
    if incomplete:
        return INCOMPLETE, incomplete + conflicted
    if conflicted:
        return CONFLICTED, conflicted
    return RECOVERED, []


def plan_recover(doc: ledgerdoc.Doc, req: Request) -> Plan:
    key = parse_key(req.recover)
    if key[0] != "K4m":
        raise Refused("--recover takes a K4m key")
    if req.quarantine:
        pool = list(doc.quarantine.malformed.values()) if doc.quarantine else []
        where = "the quarantine"
    else:
        rec = doc.lessons.get(req.lesson_id)
        pool = list(rec.malformed.values()) if rec else []
        where = f"lesson {req.lesson_id}"
    item = next((m for m in pool if digest(m) == key[1]), None)
    if item is None:
        raise Refused(f"{canon(key)} is not an item of {where} on GitHub")
    f = evidence.scan(item)
    if not f.evidence_bearing:
        raise Refused("the item holds no evidence: there is nothing to recover; use --acknowledge-conflict after checking it")
    new = copy.deepcopy(doc)
    q = new.quarantine or ledgerdoc.Quarantine()  # C-40a: created when the tip has none
    new.quarantine = q
    lines = [f"Recover {canon(key)} from {where}"] + _evidence_lines(item)
    stored = ledgerdoc.gate_context(doc).attributions
    added = []
    for x in f.identities:
        c = candidates(doc, x) | (set() if req.quarantine else {req.lesson_id})
        lines.append(f"  C({lessonrec.readable(json.loads(x))}) = {', '.join(sorted(c)) or 'none'}")
        for lesson in sorted(c - stored.get(x, set())):  # X7(a): every candidate not yet recorded
            entry = {"identity": json.loads(x), "lesson_id": lesson}
            q.attributions[canon(entry)] = entry
            added.append(f"{lessonrec.readable(json.loads(x))} -> {lesson}")
    ctx = ledgerdoc.gate_context(new)
    copies = []
    for lesson in sorted(ctx.assoc_all(f)):  # C-45: the identical item into every required lesson
        rec = new.lessons.get(lesson) or lessonrec.LessonRec(lesson)
        if canon(item) not in rec.malformed:
            rec.malformed[canon(item)] = item
            copies.append(lesson)
        new.lessons[lesson] = rec
    ctx = ledgerdoc.gate_context(new)
    outcome, reasons = outcome_of(f, item, ctx)
    lines += [f"  attribution: {a}" for a in added] + [f"  copy into lesson {lesson}" for lesson in copies]
    lines.append(f"Outcome: {outcome}")
    lines += [f"  - {r}" for r in reasons]
    if outcome == RECOVERED:
        for lesson in sorted(ctx.assoc_all(f)):
            todo = evidence.gl_problems(f, lesson, ctx)
            lines += [f"  next in lesson {lesson}: {t}" for t in todo]
            lines.append(f"  then: --resolve-lesson {lesson} --acknowledge-conflict '{canon(key)}' --yes")
        if req.quarantine:
            lines.append(f"  then: --resolve-lesson --quarantine --acknowledge-conflict '{canon(key)}' --yes")
    else:
        lines.append("  This item can never be acknowledged in P1.2a: the lessons it names stay blocked, which is safe.")
    code = OUTCOME_CODE[outcome]
    if not added and not copies and (doc.quarantine is not None):
        return Plan(lines + ["Nothing new to write."], code=code)
    return Plan(lines, new, None, f"chore: recover evidence {key[1][:12]} ({outcome}) [skip ci]", code)


# --- the command ---------------------------------------------------------------------------------------------------

def _history_dirty(cwd: str) -> bool:
    result = gitops.run(["git", "status", "--porcelain", "--", HISTORY], cwd, check=False)
    return bool(result.stdout.strip())


def run(req: Request, cwd: str, *, remote: str = "origin", branch: str = "main", lesson_ids: set | None = None,
        now: datetime | None = None, out: Callable[[str], None] = print) -> int:
    now = now or datetime.now(timezone.utc)
    try:
        action = check_request(req, lesson_ids)
        tip = gitops.fetch(cwd, remote, branch)
        if tip is None:
            raise Refused(f"could not fetch {remote}/{branch}")
        head = gitops.rev_parse(cwd, "HEAD")
        if head != tip:
            raise Refused(f"your HEAD ({(head or 'none')[:12]}) is not GitHub's tip ({tip[:12]}): run git pull first "
                          "(and push or drop local commits)")
        if not gitops.byte_clean(cwd, LEDGER):
            raise Refused("ledger.json is not byte-identical to HEAD's copy (an empty git status is not enough). If you "
                          "did not edit it: delete ledger.json, run git checkout -- ledger.json, then run this again")
        if _history_dirty(cwd):
            raise Refused("history.json has local changes: commit or discard them first")
        doc = ledgerdoc.parse_doc(gitops.show(cwd, tip, LEDGER) or b"[]")
        history_bytes = gitops.show(cwd, tip, HISTORY) or b"[]"
        history = json.loads(history_bytes.decode("utf-8") or "[]")
        if action == "acknowledge":
            plan = plan_ack(doc, req)
        elif action == "recover":
            plan = plan_recover(doc, req)
        else:
            plan = plan_state(doc, history, req, action, now)
    except Refused as exc:
        out(f"Refused: {exc}")
        out("Nothing was written.")
        return REFUSED
    except (gitops.GitError, ValueError) as exc:  # an unreadable file on GitHub: fail closed, never read as empty
        out(f"Refused: could not read the state on GitHub ({gitops.safe(str(exc))})")
        out("Nothing was written.")
        return REFUSED
    for line in plan.lines:
        out(line)
    if plan.doc is None:
        return plan.code
    if not req.yes:
        out("Preview only: nothing was written. Run the same command with --yes to write it.")
        return plan.code
    files = {LEDGER: ledgerdoc.dumps(ledgerdoc.doc_records(plan.doc)).encode("utf-8")}
    if plan.history:
        ours = json.dumps(history + plan.history, ensure_ascii=False)
        files[HISTORY] = statefiles.merged_text(HISTORY, history_bytes, ours).encode("utf-8")
    commit = gitops.commit_on(cwd, tip, files, plan.message, bot=False)
    result = gitops.push(cwd, remote, commit, branch)
    if result.kind == gitops.REJECTED:
        out("GitHub moved on while this ran, so nothing was written. Run git pull, then the same command again.")
        return REFUSED
    if result.kind != gitops.OK:
        out("The push result is unknown. Run git fetch and look at origin/main before anything else "
            f"(this commit is {commit[:12]}).")
        return UNKNOWN
    out(f"Written to GitHub in commit {commit[:12]}. Run git pull to update your copy.")
    return plan.code


def request_from_args(args) -> Request:
    return Request(
        lesson_id=args.resolve_lesson or None, quarantine=bool(args.quarantine), owner=args.owner,
        published=args.published, not_published=bool(args.not_published),
        confirm_not_published=bool(args.confirm_not_published), acknowledge=list(args.acknowledge_conflict or []),
        primary=args.primary, recover=args.recover, yes=bool(args.yes),
    )


# --- consistency report (rev 8 §3.4, B.9, C-29c) -------------------------------------------------------------------

def _ids_text(rec: lessonrec.LessonRec, keys) -> str:
    parts = []
    for k in sorted(keys):
        seqs = rec.owners[k].values("seq") if k in rec.owners else []
        parts.append(lessonrec.readable(json.loads(k)) + (f" (seq {', '.join(map(str, seqs))})" if seqs else ""))
    return ", ".join(parts)


def consistency_report(doc: ledgerdoc.Doc, history: list) -> list[str]:
    """Problems first (every open key, what to run next), then cross-file checks, then Resolved."""
    v = ledgerdoc.view(doc)
    problems, resolved = [], []
    for lesson_id in sorted(v.analyses):
        a, rec = v.analyses[lesson_id], doc.lessons[lesson_id]
        if a.k5:
            problems.append(f"{lesson_id}: SEVERAL LIVE OWNERS (K5): {_ids_text(rec, a.live)}. Either may have sent the post. "
                            f"Lesson blocked. Check the channel, then --resolve-lesson {lesson_id} --owner <token> "
                            "--published M | --not-published for each, then --acknowledge-conflict.")
        for text in a.open:
            key = json.loads(text)
            kind = key[0]
            ids = a.keys[text].ids if text in a.keys else set()
            line = f"{lesson_id}: {KIND_LABEL.get(kind, kind)} {text}"
            if ids:
                line += f"; identities {_ids_text(rec, ids)}"
            if kind == "K1":
                line += (f"; messages {', '.join(str(m[1]) for m in key[1])}. New claims blocked. Check the channel, then "
                         f"--resolve-lesson {lesson_id} --acknowledge-conflict '{text}' --primary M --yes")
            elif kind == "K4m":
                item = next((m for m in rec.malformed.values() if digest(m) == key[1]), None)
                bearing = item is not None and evidence.scan(item).evidence_bearing
                line += (f". Next: --resolve-lesson {lesson_id} --recover '{text}' --yes" if bearing else
                         f". Next: check it, then --resolve-lesson {lesson_id} --acknowledge-conflict '{text}' --yes")
            elif kind == "K1p":
                line += ". Two different primaries are recorded; not clearable in P1.2a"
            else:
                line += (f". Next: resolve each identity (--resolve-lesson {lesson_id} --owner <token> --published M | "
                         f"--not-published | --confirm-not-published), then --acknowledge-conflict '{text}' --yes")
            problems.append(line)
        for text in a.acked:
            key = json.loads(text)
            extra = ""
            if key[0] == "K1":
                primaries = sorted({e["primary"] for e in rec.acks.values() if canon(e["key"]) == text})
                extra = f" (primary {', '.join(map(str, primaries))})"
            elif key[0] == "K4m":
                item = next((m for m in rec.malformed.values() if digest(m) == key[1]), None)
                extra = f" (item: {item if isinstance(item, str) else canon(item)})"
            resolved.append(f"{lesson_id}: {text}{extra}")
        # Cross-file checks: publications versus history.json and slot records.
        lesson_history = {h.get("message_id") for h in history if isinstance(h, dict) and h.get("lesson_id") == lesson_id
                          and h.get("status") == "published"}
        for m in a.messages:
            if m not in lesson_history:
                problems.append(f"{lesson_id}: publication {m} has no history.json entry")
        if a.messages:
            for m in sorted(x for x in lesson_history if x not in a.messages and x is not None):
                problems.append(f"{lesson_id}: history.json has message {m}, which the claim record does not show")
        for s in doc.slots:
            if s.get("lesson_id") == lesson_id and s.get("status") == "published" and s.get("message_id") not in a.messages:
                problems.append(f"{lesson_id}: slot {s.get('slot_id')} is published as message {s.get('message_id')}, "
                                "which the claim record does not show")
    for text in v.quarantine_open:
        item = v.quarantine_keys[text]
        bearing = evidence.scan(item).evidence_bearing
        problems.append(f"lesson-quarantine: {KIND_LABEL['K4m']} {text}: every lesson is blocked. Next: "
                        + (f"--resolve-lesson --quarantine --recover '{text}' --yes" if bearing else
                           f"check it, then --resolve-lesson --quarantine --acknowledge-conflict '{text}' --yes"))
    for text in sorted(set(v.quarantine_keys) - set(v.quarantine_open)):
        item = v.quarantine_keys[text]
        resolved.append(f"lesson-quarantine: {text} (item: {item if isinstance(item, str) else canon(item)})")
    lines = [f"Problems: {len(problems)}"] + [f"  {p}" for p in problems]
    lines += [f"Resolved: {len(resolved)}"] + [f"  {r}" for r in resolved]
    return lines
