"""Lesson claim records: the per-copy check, the lossless merge (B.2), conflict keys and acknowledgements.

One record per lesson lives in ledger.json with `slot_id` "lesson:<id>". It is a set of facts that only grows:
- owner entries (every run that ever claimed the lesson), each with fixed fields and bot facts;
- `resolutions`: manual state resolutions per owner identity (written only by `--resolve-lesson`);
- `acks`: manual acknowledgements of conflict keys (written only by `--resolve-lesson`);
- `malformed`: anything that failed the well-formed check, kept unchanged as evidence;
- `alerted`: alert keys already reported (repeat suppression only).

Every copy goes through the per-copy check, then copies are united. The union is commutative, associative and
idempotent, so every order and grouping gives the same bytes. Conflict keys are recomputed from the merged set;
a key stays open until a valid manual acknowledgement exists. A lesson is claimable only with no open key (in the
lesson or the quarantine), no live owner and no publication.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .ledgerio import LESSON_KIND, LESSON_PREFIX, ObjectPairs, canon, digest, has_duplicate, has_unwritable, to_plain

TOKEN_RE = re.compile(r"[0-9a-f]{32}")
SLOT_ID_RE = re.compile(r"[0-9A-Za-z+_-]+")
RUN_ID_RE = re.compile(r"[0-9A-Za-z_-]+")
HEX_RE = re.compile(r"[0-9a-f]{64}")

FIXED = ("seq", "claimed_at", "base_tip", "supersedes")
OWNER_FIELDS = {"slot_id", "run_id", "attempt", "token", "facts", "fixed_values", *FIXED}
SUPERSEDES_FIELDS = {"slot_id", "run_id", "attempt", "token", "seq", "state"}
DERIVED = ("state", "seq", "message_id", "conflict")  # recomputed on every write, ignored on load (decision G4)
RECORD_FIELDS = {"slot_id", "kind", "lesson_id", "owner", "previous", "resolutions", "acks", "malformed", "alerted"}
RELEASE_RESOLUTIONS = ("not_published", "confirmed_not_published")

STATE_PUBLISHED, STATE_CLAIMED, STATE_RELEASED = "published", "claimed", "released"


# --- atoms -------------------------------------------------------------------------------------------------------

def int_pos(x: Any) -> bool:
    return type(x) is int and x >= 1


def is_hex(x: Any) -> bool:
    return isinstance(x, str) and HEX_RE.fullmatch(x) is not None


def valid_identity(x: Any) -> bool:
    """[slot_id, run_id, attempt, token] within the C-21 character set."""
    return (
        isinstance(x, list) and len(x) == 4
        and isinstance(x[0], str) and SLOT_ID_RE.fullmatch(x[0]) is not None
        and isinstance(x[1], str) and RUN_ID_RE.fullmatch(x[1]) is not None
        and int_pos(x[2])
        and isinstance(x[3], str) and TOKEN_RE.fullmatch(x[3]) is not None
    )


def identity_of(entry: dict) -> list | None:
    ident = [entry.get("slot_id"), entry.get("run_id"), entry.get("attempt"), entry.get("token")]
    return ident if valid_identity(ident) else None


def readable(ident: list) -> str:
    return f"{ident[3]}@{ident[0]}/{ident[1]}/{ident[2]}"


def parse_readable(text: str) -> list | None:
    match = re.fullmatch(r"([0-9a-f]{32})@([0-9A-Za-z+_-]+)/([0-9A-Za-z_-]+)/([0-9]+)", text)
    if not match:
        return None
    ident = [match.group(2), match.group(3), int(match.group(4)), match.group(1)]
    return ident if valid_identity(ident) and str(ident[2]) == match.group(4) else None


def pair(x: Any, y: Any) -> list:
    return sorted([x, y], key=canon)


def _strict_pair(p: Any, member: Callable[[Any], bool]) -> bool:
    return isinstance(p, list) and len(p) == 2 and member(p[0]) and member(p[1]) and canon(p[0]) < canon(p[1])


def cset(items: Iterable[Any]) -> list:
    """A set written in ascending canon order."""
    return [v for _, v in sorted({canon(i): i for i in items}.items())]


# --- acknowledgement schema (C-23, C-24) --------------------------------------------------------------------------

_INNER_K7 = ("K3a", "K3b", "K3c", "K3d", "K3e", "K4f", "K4i")


def _pub_member(x: Any) -> bool:
    return isinstance(x, list) and len(x) == 2 and valid_identity(x[0]) and int_pos(x[1])


def _assertion(x: Any) -> bool:
    return (isinstance(x, list) and len(x) == 2 and x[0] == "pub" and int_pos(x[1])) or x in (["notpub"], ["rel"])


def valid_key(k: Any) -> bool:
    """The exact array shape of an acknowledgeable key (every kind except K1p and K5)."""
    if not isinstance(k, list) or not k or not isinstance(k[0], str):
        return False
    kind, n = k[0], len(k)
    if kind == "K1":
        return n == 2 and _strict_pair(k[1], _pub_member) and k[1][0][1] != k[1][1][1]
    if kind == "K2":
        return n == 3 and int_pos(k[1]) and _strict_pair(k[2], valid_identity)
    if kind == "K3a":
        return n == 4 and valid_identity(k[1]) and int_pos(k[2]) and is_hex(k[3])
    if kind == "K3b":
        return (n == 7 and valid_identity(k[1]) and int_pos(k[2]) and is_hex(k[3]) and is_hex(k[4])
                and k[5] in ("entry", "owner") and int_pos(k[6]) and k[6] != k[2] - 1)
    if kind == "K3c":
        return n == 4 and valid_identity(k[1]) and is_hex(k[2]) and is_hex(k[3])
    if kind == "K3d":
        return n == 5 and valid_identity(k[1]) and is_hex(k[2]) and is_hex(k[3]) and int_pos(k[4])
    if kind == "K3e":
        return n == 5 and valid_identity(k[1]) and int_pos(k[2]) and k[2] >= 2 and is_hex(k[3]) and valid_identity(k[4])
    if kind == "K4f":
        return n == 4 and valid_identity(k[1]) and k[2] in FIXED and _strict_pair(k[3], is_hex)
    if kind == "K4c":
        if not (n == 3 and valid_identity(k[1]) and _strict_pair(k[2], _assertion)):
            return False
        x, y = k[2]
        pubs = [a for a in (x, y) if a[0] == "pub"]
        return (len(pubs) == 2 and pubs[0][1] != pubs[1][1]) or len(pubs) == 1
    if kind == "K4i":
        return n == 3 and valid_identity(k[1]) and valid_identity(k[2])
    if kind == "K4m":
        return n == 2 and is_hex(k[1])
    if kind == "K6":
        return n == 2 and _strict_pair(k[1], valid_identity) and k[1][0][3] == k[1][1][3]
    if kind == "K7":
        return n == 3 and valid_identity(k[1]) and isinstance(k[2], list) and bool(k[2]) and k[2][0] in _INNER_K7 and valid_key(k[2])
    return False


def valid_ack(entry: Any) -> bool:
    """Exactly {"key": K} or {"key": K, "primary": P}; `primary` required on K1 (INT+) and forbidden elsewhere."""
    if not isinstance(entry, dict) or not valid_key(entry.get("key")):
        return False
    if entry["key"][0] == "K1":
        return set(entry) == {"key", "primary"} and int_pos(entry["primary"])
    return set(entry) == {"key"}


# --- facts and resolutions ---------------------------------------------------------------------------------------

def valid_fact(f: Any) -> bool:
    """Bot facts (decision G3): published(M), released, integrity_error(ref). Nothing else is well-formed."""
    if not isinstance(f, dict):
        return False
    kind = f.get("kind")
    if kind == "published":
        return set(f) == {"kind", "by", "message_id"} and f["by"] == "bot" and int_pos(f["message_id"])
    if kind == "released":
        return set(f) == {"kind", "by"} and f["by"] == "bot"
    if kind == "integrity_error":
        return set(f) == {"kind", "by", "ref"} and f["by"] == "bot" and valid_identity(f["ref"])
    return False


def valid_resolution(r: Any) -> bool:
    if not isinstance(r, dict):
        return False
    kind = r.get("kind")
    if kind == "published":
        return set(r) == {"kind", "message_id"} and int_pos(r["message_id"])
    return kind in RELEASE_RESOLUTIONS and set(r) == {"kind"}


def published_fact(message_id: int) -> dict:
    return {"kind": "published", "by": "bot", "message_id": message_id}


RELEASED_FACT = {"kind": "released", "by": "bot"}


def assertion_of(item: dict) -> list:
    kind = item["kind"]
    if kind == "published":
        return ["pub", item["message_id"]]
    if kind == "released":
        return ["rel"]
    return ["notpub"]


def _valid_supersedes_entry(e: Any) -> bool:
    return (isinstance(e, dict) and set(e) == SUPERSEDES_FIELDS and identity_of(e) is not None
            and int_pos(e["seq"]) and isinstance(e["state"], str))


def _normal_supersedes(v: Any) -> list | None:
    """A supersedes value as a set (dedup, ascending canon); None if any entry is incomplete."""
    if not isinstance(v, list) or not all(_valid_supersedes_entry(e) for e in v):
        return None
    return cset(v)


_ATOM = {
    "seq": lambda v: v if int_pos(v) else None,
    "claimed_at": lambda v: v if isinstance(v, str) else None,
    "base_tip": lambda v: v if isinstance(v, str) else None,
    "supersedes": _normal_supersedes,
}


# --- owner entries -----------------------------------------------------------------------------------------------

@dataclass
class Owner:
    ident: list
    facts: dict = field(default_factory=dict)  # canon(fact) -> fact
    fixed: dict = field(default_factory=dict)  # field -> {canon(value): value}

    @property
    def key(self) -> str:
        return canon(self.ident)

    def values(self, name: str) -> list:
        return [v for _, v in sorted(self.fixed.get(name, {}).items())]

    def merged(self, other: "Owner") -> "Owner":
        fixed = {f: {**self.fixed.get(f, {}), **other.fixed.get(f, {})} for f in FIXED}
        return Owner(list(self.ident), {**self.facts, **other.facts}, fixed)

    def to_json(self) -> dict:
        out: dict = {"slot_id": self.ident[0], "run_id": self.ident[1], "attempt": self.ident[2], "token": self.ident[3]}
        fixed_values = {}
        for name in FIXED:
            vals = self.values(name)
            if len(vals) == 1:
                out[name] = vals[0]
            else:
                out[name] = None
                fixed_values[name] = vals
        out["facts"] = [v for _, v in sorted(self.facts.items())]
        if fixed_values:
            out["fixed_values"] = fixed_values
        return out


def check_owner(entry: Any) -> Owner | None:
    """The well-formed check of one owner entry (B.3.1, C-21, C-27). None means: move it to `malformed` unchanged."""
    if not isinstance(entry, dict) or not set(entry) <= OWNER_FIELDS:
        return None
    ident = identity_of(entry)
    if ident is None or not all(name in entry for name in FIXED) or not isinstance(entry.get("facts"), list):
        return None
    if not all(valid_fact(f) for f in entry["facts"]):
        return None
    fixed_values = entry.get("fixed_values", {})
    if not isinstance(fixed_values, dict) or not set(fixed_values) <= set(FIXED):
        return None
    fixed: dict = {}
    for name in FIXED:
        extra = fixed_values.get(name, [])
        if not isinstance(extra, list):
            return None
        values: dict = {}
        for raw in extra:
            atom = _ATOM[name](raw)
            if atom is None:
                return None
            values[canon(atom)] = atom
        if entry[name] is None:
            if len(values) < 2:  # null needs at least two distinct recorded values
                return None
        else:
            atom = _ATOM[name](entry[name])
            if atom is None:
                return None
            values[canon(atom)] = atom
        fixed[name] = values
    return Owner(ident, {canon(f): f for f in entry["facts"]}, fixed)


# --- the record --------------------------------------------------------------------------------------------------

@dataclass
class LessonRec:
    lesson_id: str
    owners: dict = field(default_factory=dict)       # canon(identity) -> Owner
    resolutions: dict = field(default_factory=dict)  # canon(identity) -> {canon(entry): entry}
    acks: dict = field(default_factory=dict)         # canon(entry) -> entry
    malformed: dict = field(default_factory=dict)    # canon(item) -> item
    alerted: dict = field(default_factory=dict)      # string -> string

    @property
    def slot_id(self) -> str:
        return LESSON_PREFIX + self.lesson_id

    def union(self, other: "LessonRec") -> "LessonRec":
        if other.lesson_id != self.lesson_id:
            raise ValueError("cannot merge records of different lessons")
        owners = dict(self.owners)
        for key, owner in other.owners.items():
            owners[key] = owners[key].merged(owner) if key in owners else owner
        resolutions = {k: dict(v) for k, v in self.resolutions.items()}
        for key, entries in other.resolutions.items():
            resolutions.setdefault(key, {}).update(entries)
        return LessonRec(
            self.lesson_id, owners, resolutions, {**self.acks, **other.acks},
            {**self.malformed, **other.malformed}, {**self.alerted, **other.alerted},
        )

    def resolutions_of(self, key: str) -> list:
        return [v for _, v in sorted(self.resolutions.get(key, {}).items())]

    def has_state_resolution(self, key: str) -> bool:
        return bool(self.resolutions.get(key))

    def assertions(self, key: str) -> list:
        """Assertions on one identity: its bot facts (if present) plus its state resolutions (A2)."""
        out = [assertion_of(f) for f in self.resolutions_of(key)]
        owner = self.owners.get(key)
        if owner is not None:
            out += [assertion_of(f) for f in owner.facts.values() if f["kind"] in ("published", "released")]
        return cset(out)

    def is_live(self, key: str) -> bool:
        return key in self.owners and not self.assertions(key)

    def identities(self) -> list[str]:
        return sorted(set(self.owners) | set(self.resolutions))


def _malformed_field(name: str, value: Any) -> dict:
    return {"field": name, "value": value}


def raw_record(lesson_id: str, raw: str) -> LessonRec:
    """A record known only from one unreadable element: its raw text is the only (malformed) item."""
    return LessonRec(lesson_id, malformed={canon(raw): raw})


def from_copy(lesson_id: str, value: Any, raw: str) -> LessonRec:
    """The per-copy check (dupkeys §3 steps 3-6): N(x) for one element already classified as this lesson's."""
    if not isinstance(value, ObjectPairs) or has_duplicate(value) or has_unwritable(value):
        return raw_record(lesson_id, raw)
    plain = to_plain(value)
    # Decision G12: these failures make the whole element one raw item.
    if (
        plain.get("kind") != LESSON_KIND or plain.get("lesson_id") != lesson_id
        or not (plain.get("owner") is None or isinstance(plain.get("owner"), dict))
        or any(not isinstance(plain.get(name, []), list) for name in ("previous", "acks", "malformed", "alerted"))
        or not isinstance(plain.get("resolutions", {}), dict)
    ):
        return raw_record(lesson_id, raw)
    rec = LessonRec(lesson_id)
    for name, val in plain.items():
        if name not in RECORD_FIELDS and name not in DERIVED:
            rec.malformed[canon(_malformed_field(name, val))] = _malformed_field(name, val)
    # Owner set: `owner` plus `previous`, nested `previous` flattened.
    stack = [plain["owner"]] if plain.get("owner") is not None else []
    stack += list(plain.get("previous", []))
    while stack:
        entry = stack.pop()
        if isinstance(entry, dict) and "previous" in entry:
            nested = entry["previous"]
            if isinstance(nested, list):
                stack.extend(nested)
                entry = {k: v for k, v in entry.items() if k != "previous"}
            else:
                rec.malformed[canon(entry)] = entry
                continue
        owner = check_owner(entry)
        if owner is None:
            rec.malformed[canon(entry)] = entry
        elif owner.key in rec.owners:
            rec.owners[owner.key] = rec.owners[owner.key].merged(owner)
        else:
            rec.owners[owner.key] = owner
    for key, entries in plain.get("resolutions", {}).items():
        try:
            ident = json.loads(key)
        except ValueError:
            ident = None
        if not valid_identity(ident) or not isinstance(entries, list):
            bad = {"field": "resolutions", "key": key, "value": entries}
            rec.malformed[canon(bad)] = bad
            continue
        good = rec.resolutions.setdefault(canon(ident), {})
        for entry in entries:
            if valid_resolution(entry):
                good[canon(entry)] = entry
            else:
                bad = {"field": "resolutions", "key": key, "value": entry}
                rec.malformed[canon(bad)] = bad
        if not good:
            del rec.resolutions[canon(ident)]
    for entry in plain.get("acks", []):
        if valid_ack(entry):
            rec.acks[canon(entry)] = entry
        else:
            rec.malformed[canon(entry)] = entry
    for item in plain.get("malformed", []):
        rec.malformed[canon(item)] = item
    for item in plain.get("alerted", []):
        if isinstance(item, str):
            rec.alerted[item] = item
        else:
            rec.malformed[canon(item)] = item
    add_integrity_facts(rec)
    return rec


def _has_release(rec: LessonRec, key: str) -> bool:
    owner = rec.owners.get(key)
    if owner is None:
        return False
    if any(f["kind"] == "released" for f in owner.facts.values()):
        return True
    return any(r["kind"] in RELEASE_RESOLUTIONS for r in rec.resolutions.get(key, {}).values())


def add_integrity_facts(rec: LessonRec) -> None:
    """I-S rule 3 (B.3.2), on one copy: every predecessor named in a supersedes value must be present and released."""
    for owner in rec.owners.values():
        for value in owner.values("supersedes"):
            for e in value:
                ref = identity_of(e)
                if not _has_release(rec, canon(ref)):
                    fact = {"kind": "integrity_error", "by": "bot", "ref": ref}
                    owner.facts[canon(fact)] = fact


# --- conflict keys -----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Key:
    key: tuple  # canon text is the identity of the key; the array itself is kept for writing
    ids: frozenset  # canon(identity) of every identity that must be resolved before it can be acknowledged
    kind: str
    subject: str = ""  # canon(identity) of the subject, for K7

    @property
    def text(self) -> str:
        return canon(list(self.key))


def _k(arr: list, ids: Iterable[str], subject: str = "") -> Key:
    return Key(tuple(json.loads(canon(arr))), frozenset(ids), arr[0], subject)


def compute_keys(rec: LessonRec) -> dict[str, Key]:
    """Every conflict key of the merged record (B.4.2), keyed by canon text."""
    keys: dict[str, Key] = {}

    def add(k: Key) -> None:
        keys[k.text] = k

    owners = rec.owners
    ident = {k: json.loads(k) for k in rec.identities()}
    # K1 and K4c: assertions per identity, including resolution-only identities (A2).
    pubs = []
    for key in rec.identities():
        asserted = rec.assertions(key)
        for a in asserted:
            if a[0] == "pub":
                pubs.append((key, a[1]))
        for i, x in enumerate(asserted):
            for y in asserted[i + 1:]:
                kinds = {x[0], y[0]}
                if (x[0] == y[0] == "pub" and x[1] != y[1]) or kinds in ({"pub", "notpub"}, {"pub", "rel"}):
                    add(_k(["K4c", ident[key], pair(x, y)], [key]))
    for i, (ka, ma) in enumerate(pubs):
        for kb, mb in pubs[i + 1:]:
            if ma != mb:
                add(_k(["K1", pair([ident[ka], ma], [ident[kb], mb])], [ka, kb]))
    owner_keys = sorted(owners)
    # K2: two owners sharing a recorded seq.
    for i, a in enumerate(owner_keys):
        for b in owner_keys[i + 1:]:
            for s in set(owners[a].values("seq")) & set(owners[b].values("seq")):
                add(_k(["K2", s, pair(ident[a], ident[b])], [a, b]))
    # K6: two identities with one token.
    all_ids = rec.identities()
    for i, a in enumerate(all_ids):
        for b in all_ids[i + 1:]:
            if ident[a][3] == ident[b][3]:
                add(_k(["K6", pair(ident[a], ident[b])], [a, b]))
    base: list[Key] = []
    for b in owner_keys:
        ob = owners[b]
        for s in ob.values("seq"):
            for value in ob.values("supersedes"):
                dv = digest(value)
                if (s == 1 and value) or (s > 1 and not value):
                    base.append(_k(["K3a", ident[b], s, dv], [b], b))
                named = set()
                for e in value:
                    eid = identity_of(e)
                    ek = canon(eid)
                    named.add(ek)
                    de = digest(e)
                    if e["seq"] != s - 1:
                        base.append(_k(["K3b", ident[b], s, dv, de, "entry", e["seq"]], [b, ek], b))
                    if ek in owners:
                        for t in owners[ek].values("seq"):
                            if t != s - 1:
                                base.append(_k(["K3b", ident[b], s, dv, de, "owner", t], [b, ek], b))
                    for a in rec.assertions(ek):
                        if a[0] == "pub":
                            base.append(_k(["K3d", ident[b], dv, de, a[1]], [b, ek], b))
                    # K3c does not use s, so it is the same key for every seq.
                    if e["state"] != "released":
                        base.append(_k(["K3c", ident[b], dv, de], [b, ek], b))
                if s >= 2:
                    for x in owner_keys:
                        if s - 1 in owners[x].values("seq") and x not in named:
                            base.append(_k(["K3e", ident[b], s, dv, ident[x]], [b, x], b))
        # K3c also for a seq-less owner (seq null with values handled above; nothing recorded is impossible).
    for o in owner_keys:
        oo = owners[o]
        for name in FIXED:
            vals = oo.values(name)
            for i, a in enumerate(vals):
                for bval in vals[i + 1:]:
                    base.append(_k(["K4f", ident[o], name, pair(digest(a), digest(bval))], [o], o))
        for f in oo.facts.values():
            if f["kind"] == "integrity_error":
                base.append(_k(["K4i", ident[o], f["ref"]], [o, canon(f["ref"])], o))
    for k in base:
        add(k)
    # K7: a base key whose subject is a descendant of O.
    edges = {o: set() for o in owner_keys}
    for o in owner_keys:
        for value in owners[o].values("supersedes"):
            for e in value:
                ek = canon(identity_of(e))
                if ek in owners:
                    edges[o].add(ek)
    for o in owner_keys:
        seen, stack = set(), list(edges[o])
        while stack:
            q = stack.pop()
            if q in seen:
                continue
            seen.add(q)
            stack.extend(edges[q])
        for k in base:
            if k.subject in seen:
                add(_k(["K7", ident[o], list(k.key)], {o} | set(k.ids), o))
    for item in rec.malformed.values():
        add(_k(["K4m", digest(item)], []))
    return keys


# --- analysis ----------------------------------------------------------------------------------------------------

@dataclass
class Analysis:
    keys: dict
    open: list            # canon texts of open keys
    acked: list           # canon texts of validly acknowledged keys
    live: list            # canon(identity) of live owners
    messages: list        # distinct published message IDs
    state: str
    seq: int | None
    message_id: int | None
    owner: str | None     # canon(identity) written as `owner`
    k5: bool
    k1p: list

    @property
    def published(self) -> bool:
        return self.state == STATE_PUBLISHED

    @property
    def conflict(self) -> bool:
        return bool(self.open) or self.k5


def _manual_published(rec: LessonRec, key: str, message_id: int) -> bool:
    return {"kind": "published", "message_id": message_id} in rec.resolutions_of(key)


def ack_valid(rec: LessonRec, k: Key, entry: dict, k4m_valid: Callable[[Any], bool]) -> bool:
    """B.6 + X4 + C-25: the entry is in this record's `acks` and matches exactly; every identity is resolved."""
    if not all(rec.has_state_resolution(i) for i in k.ids):
        return False
    if k.kind == "K1":
        primary = entry.get("primary")
        if not int_pos(primary) or not any(_manual_published(rec, i, primary) for i in rec.resolutions):
            return False
        for member in k.key[1]:
            if not _manual_published(rec, canon(json.loads(canon(member[0]))), member[1]):
                return False
        return True
    if k.kind == "K4m":
        item = next((m for m in rec.malformed.values() if digest(m) == k.key[1]), None)
        return item is not None and k4m_valid(item)
    return True


def analyse(rec: LessonRec, k4m_valid: Callable[[Any], bool] | None = None) -> Analysis:
    """Derived state of a merged record. `k4m_valid(item)` decides a K4m acknowledgement (evidence gates)."""
    k4m_valid = k4m_valid or (lambda item: False)
    keys = compute_keys(rec)
    acks_by_key: dict[str, list] = {}
    for entry in rec.acks.values():
        acks_by_key.setdefault(canon(entry["key"]), []).append(entry)
    acked, valid_primaries = [], set()
    for text, k in keys.items():
        valid = [e for e in acks_by_key.get(text, []) if ack_valid(rec, k, e, k4m_valid)]
        if valid:
            acked.append(text)
            if k.kind == "K1":
                valid_primaries.update(e["primary"] for e in valid)
    k1p = [canon(["K1p", pair(a, b)]) for a in sorted(valid_primaries) for b in sorted(valid_primaries) if a < b]
    open_keys = sorted(set(keys) - set(acked)) + k1p
    live = [k for k in sorted(rec.owners) if rec.is_live(k)]
    pubs = sorted({a[1] for k in rec.identities() for a in rec.assertions(k) if a[0] == "pub"})
    seqs = [s for o in rec.owners.values() for s in o.values("seq")]
    state = STATE_PUBLISHED if pubs else STATE_CLAIMED if live else STATE_RELEASED
    if len(pubs) == 1:
        message_id = pubs[0]
    elif valid_primaries and len(valid_primaries) == 1 and not k1p:
        message_id = next(iter(valid_primaries))
    else:
        message_id = None
    owner = None
    if not open_keys:
        if len(live) == 1:
            owner = live[0]
        elif not live and pubs:
            publishers = [k for k in sorted(rec.owners) if any(a[0] == "pub" for a in rec.assertions(k))]
            owner = publishers[0] if len(publishers) == 1 else None
        elif not live and rec.owners:
            top = max(seqs) if seqs else None
            at_top = [k for k in sorted(rec.owners) if top in rec.owners[k].values("seq")]
            owner = at_top[0] if len(at_top) == 1 else None
    return Analysis(keys, open_keys, sorted(acked), live, pubs, state, max(seqs) if seqs else None, message_id,
                    owner, len(live) >= 2, k1p)


def to_json(rec: LessonRec, analysis: Analysis) -> dict:
    """The record as written: constants, collections in normal form, derived fields recomputed (C-31)."""
    owner = rec.owners.get(analysis.owner) if analysis.owner else None
    out: dict = {
        "slot_id": rec.slot_id, "kind": LESSON_KIND, "lesson_id": rec.lesson_id,
        "owner": owner.to_json() if owner else None,
        "previous": [rec.owners[k].to_json() for k in sorted(rec.owners) if k != analysis.owner],
        "resolutions": {k: rec.resolutions_of(k) for k in sorted(rec.resolutions) if rec.resolutions[k]},
        "acks": [v for _, v in sorted(rec.acks.items())],
        "malformed": [v for _, v in sorted(rec.malformed.items())],
        "alerted": sorted(rec.alerted),
        "state": analysis.state,
        "conflict": analysis.conflict,
    }
    if analysis.seq is not None:
        out["seq"] = analysis.seq
    if analysis.message_id is not None:
        out["message_id"] = analysis.message_id
    return json.loads(canon(out))


# --- K5 alert key --------------------------------------------------------------------------------------------------

def k5_alert_keys(analysis: Analysis) -> list[str]:
    live = [json.loads(k) for k in analysis.live]
    out = []
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            x, y = sorted([readable(a), readable(b)])
            out.append(f"K5:[{x},{y}]")
    return out
