"""Shared fixtures for the lesson-claim tests: identities, owner entries, records and ledger texts."""
from __future__ import annotations

import itertools
import json

from autopost import ledgerdoc, lessonrec, statefiles
from autopost.ledgerio import canon, digest

TOKENS = [f"{i:x}" * 32 for i in range(1, 10)]  # "111...", "222...", ...
TIP = "c" * 40


def ident(n: int = 1, slot: str = "2027-01-05-1000-IST", run: str | None = None, attempt: int = 1, token: str | None = None) -> list:
    return [slot, run or str(99 + n), attempt, token or TOKENS[n - 1]]


def sup(*entries) -> list:
    """supersedes entries from (identity, seq[, state])."""
    out = []
    for e in entries:
        i, s = e[0], e[1]
        state = e[2] if len(e) > 2 else "released"
        out.append({"slot_id": i[0], "run_id": i[1], "attempt": i[2], "token": i[3], "seq": s, "state": state})
    return out


def owner(i: list, seq=1, supersedes=None, facts=(), claimed_at="2027-01-05T10:00:00+05:30", base_tip=TIP, **extra) -> dict:
    entry = {
        "slot_id": i[0], "run_id": i[1], "attempt": i[2], "token": i[3], "seq": seq,
        "claimed_at": claimed_at, "base_tip": base_tip, "supersedes": [] if supersedes is None else supersedes,
        "facts": list(facts),
    }
    entry.update(extra)
    return entry


PUB = lambda m: {"kind": "published", "by": "bot", "message_id": m}  # noqa: E731
REL = {"kind": "released", "by": "bot"}


def record(lesson="x", owners=(), resolutions=None, acks=(), malformed=(), alerted=(), **extra) -> dict:
    owners = list(owners)
    rec = {
        "slot_id": f"lesson:{lesson}", "kind": "lesson_claim", "lesson_id": lesson,
        "owner": owners[0] if owners else None, "previous": owners[1:],
        "resolutions": resolutions or {},
        "acks": list(acks), "malformed": list(malformed), "alerted": list(alerted),
    }
    rec.update(extra)
    return rec


def res(*pairs) -> dict:
    """resolutions from (identity, entry, ...) pairs."""
    out: dict = {}
    for i, entry in pairs:
        out.setdefault(canon(i), []).append(entry)
    return out


RPUB = lambda m: {"kind": "published", "message_id": m}  # noqa: E731
RNOT = {"kind": "not_published"}
RCONF = {"kind": "confirmed_not_published"}


def text(*elements) -> str:
    return json.dumps(list(elements), indent=2)


def view_of(*elements):
    return ledgerdoc.view(ledgerdoc.parse_doc(text(*elements)))


def analysis(*elements, lesson="x"):
    return view_of(*elements).analyses[lesson]


def merge_texts(*texts) -> str:
    """Left fold through the real save-path merge."""
    if len(texts) == 1:
        return statefiles.merged_text(statefiles.LEDGER_FILE, texts[0], "[]")
    out = texts[0]
    for t in texts[1:]:
        out = statefiles.merged_text(statefiles.LEDGER_FILE, out, t)
    return out


def lesson_bytes(ledger_text: str, lesson: str = "x") -> str:
    for r in json.loads(ledger_text):
        if isinstance(r, dict) and r.get("slot_id") == f"lesson:{lesson}":
            return canon(r)
    return ""


def quarantine_bytes(ledger_text: str) -> str:
    for r in json.loads(ledger_text):
        if isinstance(r, dict) and r.get("slot_id") == "lesson-quarantine":
            return canon(r)
    return ""


def all_orders(texts: list[str]):
    """Every order of the inputs, and for three inputs both groupings of each order."""
    for perm in itertools.permutations(texts):
        yield merge_texts(*perm)
        if len(perm) == 3:
            yield statefiles.merged_text(statefiles.LEDGER_FILE, perm[0], merge_texts(perm[1], perm[2]))


def key_text(*arr) -> str:
    return canon(list(arr))


def k4m(item) -> str:
    return canon(["K4m", digest(item)])


__all__ = [n for n in dir() if not n.startswith("_")] + ["lessonrec"]
