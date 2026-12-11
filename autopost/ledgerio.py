"""Reading ledger.json byte for byte, element by element (P1.2a, corrections C-34 to C-39).

The ledger holds three kinds of element:
- slot records (one per posting slot, as since P0);
- lesson claim records (`slot_id` "lesson:<id>"), one per lesson;
- the quarantine record (`slot_id` "lesson-quarantine"), which keeps anything lesson-like that could not be read.

Lesson evidence must never be lost or changed by a load/save cycle, so:
- the file is read as bytes and decoded as strict UTF-8 (a BOM or invalid UTF-8 stops the run, as a corrupt file
  always did);
- every top-level element is parsed on its own, with its exact source text kept, and JSON objects become
  `ObjectPairs` so a duplicated key is seen instead of silently collapsed;
- a lesson-like element with a duplicated key, a lone surrogate or a non-finite number is kept as its raw text.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

JSON_WS = " \t\n\r"
QUARANTINE_ID = "lesson-quarantine"
LESSON_PREFIX = "lesson:"
LESSON_KIND = "lesson_claim"
QUARANTINE_KIND = "lesson_quarantine"
LESSON_ID_RE = re.compile(r"[0-9A-Za-z_-]+")
_LESSON_SLOT_RE = re.compile(r"lesson:([0-9A-Za-z_-]+)")

# Kinds of element returned by classify().
SLOT, LESSON, QUARANTINE_COPY, QUARANTINE_RAW = "slot", "lesson", "quarantine_copy", "quarantine_raw"


class ObjectPairs:
    """A JSON object exactly as written: every (key, value) pair in source order, duplicates included.

    Deliberately not a dict, list or tuple, so no code can mistake it for an already-collapsed object.
    """

    __slots__ = ("pairs",)

    def __init__(self, pairs):
        object.__setattr__(self, "pairs", tuple(pairs))

    def __setattr__(self, name, value):
        raise AttributeError("ObjectPairs is immutable")

    def __repr__(self) -> str:
        return f"ObjectPairs({list(self.pairs)!r})"

    def __eq__(self, other) -> bool:
        return isinstance(other, ObjectPairs) and self.pairs == other.pairs

    def __hash__(self) -> int:
        return hash(self.pairs)

    def values_of(self, key: str) -> list:
        return [v for k, v in self.pairs if k == key]

    def keys(self) -> list[str]:
        return [k for k, _ in self.pairs]


def canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value: Any) -> str:
    return hashlib.sha256(canon(value).encode("ascii")).hexdigest()


def decode(data: bytes, name: str = "ledger.json") -> str:
    """Strict UTF-8. A byte-order mark or invalid UTF-8 raises: no lesson decision is made from a damaged file."""
    if data.startswith(b"\xef\xbb\xbf"):
        raise ValueError(f"{name} starts with a byte-order mark; refusing to read it")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{name} is not valid UTF-8: {exc}") from None


_DECODER = json.JSONDecoder(object_pairs_hook=ObjectPairs)


def _skip_ws(text: str, i: int) -> int:
    n = len(text)
    while i < n and text[i] in JSON_WS:
        i += 1
    return i


def elements(text: str, name: str = "ledger.json") -> list[tuple[Any, str]]:
    """Each top-level element as (parsed value with ObjectPairs, exact source text). Empty text is []."""
    i = _skip_ws(text, 0)
    if i == len(text):
        return []
    if text[i] != "[":
        # Same error as before for a file that is valid JSON but not a list; a syntax error stays a syntax error.
        json.loads(text)
        raise ValueError(f"{name} must contain a JSON list")
    out: list[tuple[Any, str]] = []
    i = _skip_ws(text, i + 1)
    if i < len(text) and text[i] == "]":
        end = i + 1
    else:
        while True:
            value, end = _DECODER.raw_decode(text, i)
            out.append((value, text[i:end]))
            i = _skip_ws(text, end)
            if i < len(text) and text[i] == ",":
                i = _skip_ws(text, i + 1)
                continue
            if i < len(text) and text[i] == "]":
                end = i + 1
                break
            raise json.JSONDecodeError("Expecting ',' delimiter", text, i)
    if _skip_ws(text, end) != len(text):
        raise json.JSONDecodeError("Extra data", text, _skip_ws(text, end))
    return out


def _children(v):
    if isinstance(v, ObjectPairs):
        return [x for pair in v.pairs for x in pair]
    if isinstance(v, (list, dict)):
        return list(v.items()) if isinstance(v, dict) else list(v)
    return []


def has_duplicate(value: Any) -> bool:
    """True if any object at any depth names a key twice (identical values included)."""
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, ObjectPairs):
            keys = v.keys()
            if len(keys) != len(set(keys)):
                return True
            stack.extend(val for _, val in v.pairs)
        elif isinstance(v, list):
            stack.extend(v)
    return False


def _bad_string(s: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def has_unwritable(value: Any) -> bool:
    """A lone surrogate in any key or string (A3), or a non-finite number: such a record is kept as raw text."""
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, ObjectPairs):
            for k, val in v.pairs:
                if _bad_string(k):
                    return True
                stack.append(val)
        elif isinstance(v, dict):
            for k, val in v.items():
                if isinstance(k, str) and _bad_string(k):
                    return True
                stack.append(val)
        elif isinstance(v, list):
            stack.extend(v)
        elif isinstance(v, str):
            if _bad_string(v):
                return True
        elif isinstance(v, float) and not math.isfinite(v):
            return True
    return False


def to_plain(value: Any) -> Any:
    """ObjectPairs → dict (dict(pairs): first position, last value) at every depth; lists and scalars unchanged."""
    if isinstance(value, ObjectPairs):
        return {k: to_plain(v) for k, v in value.pairs}
    if isinstance(value, list):
        return [to_plain(v) for v in value]
    return value


def classify(value: Any) -> tuple[str, str]:
    """(kind, lesson_id) for one top-level element, by the C-35/C-36 rows. First matching row wins.

    Decision G11 (reported): a non-string top-level `slot_id`, or several different `slot_id` values, also go to
    the quarantine (U96(d)); no slot record ever written by the bot has either.
    """
    if not isinstance(value, ObjectPairs):
        return QUARANTINE_RAW, ""  # row 3
    slot_ids = value.values_of("slot_id")
    kinds = value.values_of("kind")
    if slot_ids and all(isinstance(s, str) and s == QUARANTINE_ID for s in slot_ids):
        return QUARANTINE_COPY, ""  # row 0
    if slot_ids and all(isinstance(s, str) for s in slot_ids) and len(set(slot_ids)) == 1:
        match = _LESSON_SLOT_RE.fullmatch(slot_ids[0])
        if match:
            return LESSON, match.group(1)  # row 1
    if (
        any(isinstance(s, str) and (s.startswith(LESSON_PREFIX) or s == QUARANTINE_ID) for s in slot_ids)
        or any(k in (LESSON_KIND, QUARANTINE_KIND) for k in kinds if isinstance(k, str))
        or any(not isinstance(s, str) for s in slot_ids)
        or len(set(s for s in slot_ids if isinstance(s, str))) > 1
    ):
        return QUARANTINE_RAW, ""  # row 2 (+ G11)
    return SLOT, ""


def classify_plain(record: Any) -> str:
    """classify() for an already-plain element (a dict in memory)."""
    if not isinstance(record, dict):
        return QUARANTINE_RAW
    return classify(ObjectPairs(record.items()))[0]


def parse(data: bytes | str, name: str = "ledger.json") -> list[tuple[str, str, Any, str]]:
    """Every element as (kind, lesson_id, value, raw text). Bytes are decoded strictly first."""
    text = decode(data, name) if isinstance(data, (bytes, bytearray)) else data
    return [(*classify(value), value, raw) for value, raw in elements(text, name)]
