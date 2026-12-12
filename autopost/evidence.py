"""Read-only evidence scanner for malformed items, and the K4m recovery gates (C-37, C-40, C-43 to C-47, X2 to X7).

A malformed item may be a damaged owner record of a lesson that really reached the channel. Its key K4m can be
acknowledged by hand only when the item carries no evidence, or when every identity and publication in it has been
attributed to exactly one lesson and resolved there. The scanner looks for that evidence:
- E-1: every maximal run of exactly 32 lowercase hex characters (a claim token);
- E-2: an object key used by owner records (`owner`, `token`, `message_id`, ...);
- E-3: a string value naming a claim state (`published`, `released`, ...).

It never changes the item: parse trees stay inside the scanner. Every limit is a fixed constant, so the findings
are identical on every clone. Any limit or unexpected failure makes the scan incomplete, and an incomplete scan
is evidence-bearing and can never pass the gate (C-47).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .ledgerio import JSON_WS, ObjectPairs, canon
from .lessonrec import int_pos, valid_identity

NEST_MAX = 8            # nested parses on any path from the item (C-44)
DEPTH_MAX = 64          # objects/arrays on any path, counted across nested parses (C-44)
# Whole-item limits (C-47, decision G16). Changing one is a reviewed code change.
ITEM_CHARS_MAX = 1_000_000      # the stored item's own text (Path R) or all its keys and strings (Path E)
NODES_MAX = 200_000             # values visited in total, nested parses included
PARSES_MAX = 10_000             # nested parses in total
PARSED_CHARS_MAX = 9_000_000    # characters handed to the parser in total

E2_KEYS = frozenset({
    "owner", "previous", "facts", "supersedes", "resolutions", "acks", "token", "run_id", "attempt", "seq",
    "claimed_at", "base_tip", "message_id", "primary", "ref",
})
E3_VALUES = frozenset({"published", "released", "not_published", "confirmed_not_published", "integrity_error", "claimed"})
_HEX32 = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")
_DECODER = json.JSONDecoder(object_pairs_hook=ObjectPairs)
_NOT_PARSED = object()


@dataclass(frozen=True)
class Findings:
    markers: tuple          # marker kinds hit ("E-1", "E-2", "E-3")
    tokens: tuple           # every E-1 hit
    identities: tuple       # canon(identity) of every identity found
    publications: tuple     # (canon(identity) or "?", message id)
    bad_message: bool       # a message ID that is not a positive integer
    claims: tuple           # (canon(identity), lesson_id) from {identity, lesson_id} objects (X6)
    incomplete: str         # "" or the limit / failure that stopped the scan

    @property
    def evidence_bearing(self) -> bool:
        return bool(self.markers) or bool(self.incomplete)

    @property
    def unplaced(self) -> bool:
        return any(x == "?" for x, _ in self.publications)


class _Limit(Exception):
    pass


def _bracket_depth(s: str, start: int) -> int:
    """Deepest bracket nesting outside string literals, in one linear pass."""
    depth = best = 0
    in_string = escaped = False
    for ch in s[start:]:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            best = max(best, depth)
        elif ch in "]}":
            depth -= 1
    return best


def _first(s: str) -> int:
    i = 0
    while i < len(s) and s[i] in JSON_WS:
        i += 1
    return i


class _Scan:
    def __init__(self):
        self.nodes = self.parses = self.parsed_chars = self.chars = 0
        self.markers: set = set()
        self.tokens: set = set()
        self.ids: set = set()
        self.pubs: set = set()
        self.bad_message = False
        self.claims: set = set()

    # -- budgets --
    def _count(self, attr: str, amount: int, limit: int, name: str) -> None:
        value = getattr(self, attr) + amount
        setattr(self, attr, value)
        if value > limit:
            raise _Limit(name)

    def parse(self, s: str, i: int, nest: int, depth: int, any_value: bool = False):
        """One nested parse of s from index i: the rest must be exactly one value, then only JSON whitespace."""
        if nest + 1 > NEST_MAX:
            raise _Limit(f"NEST_MAX ({NEST_MAX} nested parses)")
        if depth + _bracket_depth(s, i) > DEPTH_MAX:
            raise _Limit(f"DEPTH_MAX ({DEPTH_MAX} levels)")
        self._count("parses", 1, PARSES_MAX, f"PARSES_MAX ({PARSES_MAX} parses per item)")
        self._count("parsed_chars", len(s) - i, PARSED_CHARS_MAX, f"PARSED_CHARS_MAX ({PARSED_CHARS_MAX} characters)")
        try:
            value, end = _DECODER.raw_decode(s, i)
        except json.JSONDecodeError:
            return _NOT_PARSED  # ordinary text: E-1 and E-3 already ran on it
        if _first(s[end:]) != len(s) - end:
            return _NOT_PARSED
        return value

    def scan_string(self, s: str, nest: int, depth: int, ctx):
        self._count("chars", len(s), ITEM_CHARS_MAX, f"ITEM_CHARS_MAX ({ITEM_CHARS_MAX} characters)")
        hits = _HEX32.findall(s)
        if hits:
            self.markers.add("E-1")
            self.tokens.update(hits)
        if s in E3_VALUES:
            self.markers.add("E-3")
        i = _first(s)
        if i < len(s) and s[i] in "{[":
            value = self.parse(s, i, nest, depth)
            if value is not _NOT_PARSED:
                self.walk(value, nest + 1, depth, ctx)
                return value
        return _NOT_PARSED

    def message(self, m, ctx) -> None:
        if int_pos(m):
            self.pubs.add((ctx or "?", m))
        else:
            self.bad_message = True

    def walk(self, value, nest: int, depth: int, ctx) -> None:
        stack = [(value, depth, ctx)]
        while stack:
            v, d, c = stack.pop()
            self._count("nodes", 1, NODES_MAX, f"NODES_MAX ({NODES_MAX} values per item)")
            if isinstance(v, (ObjectPairs, dict)):
                if d + 1 > DEPTH_MAX:
                    raise _Limit(f"DEPTH_MAX ({DEPTH_MAX} levels)")
                pairs = v.pairs if isinstance(v, ObjectPairs) else tuple(v.items())
                child = c
                fields: dict = {}
                for k, val in pairs:
                    fields.setdefault(k, []).append(val)
                ident = [fields.get(n, [None])[0] for n in ("slot_id", "run_id", "attempt", "token")]
                if all(len(fields.get(n, [])) == 1 for n in ("slot_id", "run_id", "attempt", "token")) and valid_identity(ident):
                    child = canon(ident)
                    self.ids.add(child)
                for x in fields.get("identity", []):
                    if valid_identity(x):
                        for lesson in fields.get("lesson_id", []):
                            if isinstance(lesson, str):
                                self.claims.add((canon(x), lesson))
                for k, val in pairs:
                    if k in E2_KEYS:
                        self.markers.add("E-2")
                    parsed = self.scan_string(k, nest, d + 1, child)
                    value_ctx = canon(parsed) if parsed is not _NOT_PARSED and valid_identity(parsed) else child
                    if k == "message_id":
                        self.message(val, value_ctx)
                    stack.append((val, d + 1, value_ctx))
            elif isinstance(v, list):
                if d + 1 > DEPTH_MAX:
                    raise _Limit(f"DEPTH_MAX ({DEPTH_MAX} levels)")
                if valid_identity(v):
                    self.ids.add(canon(v))
                if len(v) == 2 and v[0] == "pub":
                    self.message(v[1], c)
                if len(v) == 2 and valid_identity(v[0]) and int_pos(v[1]):
                    self.pubs.add((canon(v[0]), v[1]))  # a [identity, message] pair, as in K1 keys (decision G19)
                stack.extend((x, d + 1, c) for x in v)
            elif isinstance(v, str):
                self.scan_string(v, nest, d, c)
            elif not (v is None or isinstance(v, (bool, int, float))):
                # Audit L2: only JSON values can come from a loaded ledger. Anything else (a set, a tuple, bytes) is
                # not walked, so it is never reported as evidence-free (C-47).
                raise _Limit(f"unexpected value type ({type(v).__name__})")

    def findings(self, incomplete: str) -> Findings:
        return Findings(
            tuple(sorted(self.markers)), tuple(sorted(self.tokens)), tuple(sorted(self.ids)),
            tuple(sorted(self.pubs, key=lambda p: (p[0], p[1]))), self.bad_message,
            tuple(sorted(self.claims)), incomplete,
        )


def _run(item: Any) -> Findings:
    scan = _Scan()
    incomplete = ""
    try:
        if isinstance(item, str):
            # Path R: the stored string is scanned, then (unless it begins with { or [) parsed once as any value.
            if len(item) > ITEM_CHARS_MAX:
                raise _Limit(f"ITEM_CHARS_MAX ({ITEM_CHARS_MAX} characters)")
            scan.scan_string(item, 0, 0, None)
            i = _first(item)
            if i < len(item) and item[i] not in "{[":
                value = scan.parse(item, i, 0, 0, any_value=True)
                if value is not _NOT_PARSED:
                    scan.walk(value, 1, 0, None)
        else:
            # Path E: the stored value is walked directly, never serialised or reparsed.
            scan.walk(item, 0, 0, None)
    except _Limit as exc:
        incomplete = str(exc)
    except Exception as exc:  # RecursionError, MemoryError, a bug: never "evidence-free"
        incomplete = f"unexpected failure ({type(exc).__name__})"
    return scan.findings(incomplete)


_CACHE: dict = {}


def scan(item: Any) -> Findings:
    """F(m): a function of the stored item only (exact string for Path R; value for Path E)."""
    try:
        key = (isinstance(item, str), canon(item))
    except Exception as exc:  # audit L2: a value the cache key cannot encode is incomplete, never an exception (C-47)
        return _Scan().findings(f"unexpected failure ({type(exc).__name__})")
    found = _CACHE.get(key)
    if found is None:
        if len(_CACHE) > 4096:
            _CACHE.clear()
        found = _CACHE[key] = _run(item)
    return found


# --- gates -------------------------------------------------------------------------------------------------------

QUARANTINE = "lesson-quarantine"


@dataclass
class GateContext:
    """Stored state the gates read: attributions, claims (X6), which records hold each item, and resolutions."""

    attributions: dict  # canon(identity) -> set of lesson IDs
    claims: dict        # canon(identity) -> set of lesson IDs (from evidence-bearing items anywhere)
    holders: dict       # canon(item) -> set of lesson IDs whose `malformed` holds it
    lessons: dict       # lesson ID -> LessonRec

    def conflicted(self, ident: str) -> bool:
        return len(self.attributions.get(ident, set()) | self.claims.get(ident, set())) > 1

    def assoc(self, ident: str) -> str | None:
        found = self.attributions.get(ident, set())
        return next(iter(found)) if len(found) == 1 else None

    def assoc_all(self, f: Findings) -> set:
        """Every lesson named by a stored attribution of an identity in the item (C-45 reading, decision G18)."""
        return set().union(*(self.attributions.get(x, set()) for x in f.identities)) if f.identities else set()


def g0_problems(f: Findings, ctx: GateContext) -> list[str]:
    problems = []
    if f.incomplete:
        problems.append(f"scan incomplete: {f.incomplete}")
    if not f.identities:
        problems.append("no full identity in the item")
    ids = [json.loads(x) for x in f.identities]
    for token in f.tokens:
        n = sum(1 for i in ids if i[3] == token)
        if n != 1:
            problems.append(f"token {token} " + ("has no full identity" if n == 0 else f"is in {n} identities"))
    if f.unplaced:
        problems.append("a message ID not placed under any identity")
    if f.bad_message:
        problems.append("a message ID that is not a positive integer")
    for x in f.identities:
        count = len(ctx.attributions.get(x, set()))
        if count != 1:
            problems.append(f"identity {x} has {count} attributions")
        if ctx.conflicted(x):
            problems.append(f"identity {x} is conflicted")
    return problems


def gl_problems(f: Findings, lesson_id: str, ctx: GateContext) -> list[str]:
    rec = ctx.lessons.get(lesson_id)
    problems = []
    for x in f.identities:
        if ctx.assoc(x) == lesson_id and (rec is None or not rec.has_state_resolution(x)):
            problems.append(f"identity {x} has no state resolution in lesson {lesson_id}")
    for x, m in f.publications:
        if x != "?" and ctx.assoc(x) == lesson_id:
            if rec is None or {"kind": "published", "message_id": m} not in rec.resolutions_of(x):
                problems.append(f"publication {m} of {x} is not recorded in lesson {lesson_id}")
    return problems


def x7b_problems(item: Any, f: Findings, ctx: GateContext) -> list[str]:
    assoc = {ctx.assoc(x) for x in f.identities} - {None}
    holders = ctx.holders.get(canon(item), set())
    problems = [f"lesson {lesson} does not hold the item" for lesson in sorted(assoc - holders)]
    problems += [f"lesson {lesson} holds the item but is not attributed" for lesson in sorted(holders - assoc)]
    return problems


def lesson_copy_problems(item: Any, lesson_id: str, ctx: GateContext) -> list[str]:
    f = scan(item)
    if not f.evidence_bearing:
        return []
    return g0_problems(f, ctx) + gl_problems(f, lesson_id, ctx) + x7b_problems(item, f, ctx)


def quarantine_copy_problems(item: Any, ctx: GateContext) -> list[str]:
    f = scan(item)
    if not f.evidence_bearing:
        return []
    problems = g0_problems(f, ctx)
    for lesson in sorted({ctx.assoc(x) for x in f.identities} - {None}):
        problems += gl_problems(f, lesson, ctx)
    return problems + x7b_problems(item, f, ctx)
