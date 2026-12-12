"""Merge this run's state files with the newest copy on GitHub, entry by entry, before they are pushed.

A plain `git pull --rebase` fails when two runs both added a line to the end of history.json, and the update was
then lost. Here the remote copy is taken as the base and this run's new entries are added to it, so nothing either
side wrote is dropped. Used by the workflow:  python -m autopost.statefiles FETCH_HEAD
"""
from __future__ import annotations

import json
import os
import sys

from . import gitops, ledgerdoc
from .history import HISTORY_LIMIT, kept_forever

HISTORY_FILE, LEDGER_FILE, SUBSCRIBERS_FILE = "history.json", "ledger.json", "subscribers.csv"


def _entry_key(entry: dict) -> tuple:
    """History identity (S2): a published message, else the event ID, else the old fields. The lesson is in all three."""
    lesson = str(entry.get("lesson_id") or "")
    if entry.get("status") == "published" and entry.get("message_id"):
        return ("published", lesson, str(entry["message_id"]))
    if entry.get("entry_id"):
        return ("entry", lesson, str(entry["entry_id"]))
    return _legacy_key(entry)


def _legacy_key(entry: dict) -> tuple:
    return ("legacy", *(str(entry.get(k, "")) for k in ("date", "slot", "pillar", "headline", "status")), str(entry.get("lesson_id") or ""))


def _same_post(a: dict, b: dict) -> bool:
    """Same identity; or the same old fields when at most one side carries each distinguishing ID.

    Two different message IDs, or two different event IDs, are never merged.
    """
    if _entry_key(a) == _entry_key(b):
        return True
    both = lambda name: bool(a.get(name)) and bool(b.get(name))  # noqa: E731
    return _legacy_key(a) == _legacy_key(b) and not both("entry_id") and not both("message_id")


def trim_history(entries: list[dict]) -> list[dict]:
    """The newest HISTORY_LIMIT other entries; entries with a `lesson_id` (S2.6) or a recap `theme` (P1.2b) are never
    dropped."""
    plain = [i for i, e in enumerate(entries) if not kept_forever(e)]
    keep = set(plain[-HISTORY_LIMIT:]) if HISTORY_LIMIT else set()
    return [e for i, e in enumerate(entries) if kept_forever(e) or i in keep]


def merge_history(theirs: list[dict], ours: list[dict]) -> list[dict]:
    """Their entries, plus ours that they do not have, oldest first. For the same post the remote copy wins."""
    merged = list(theirs)
    for entry in ours:
        if not any(_same_post(entry, other) for other in merged):
            merged.append(entry)
    merged.sort(key=lambda e: str(e.get("date", "")))  # stable: entries of one day keep their order
    return trim_history(merged)


def merge_ledger(theirs: list[dict], ours: list[dict]) -> list[dict]:
    """Slot records by the attempt rules R1-R4; lesson and quarantine records by the lossless union (ledgerdoc)."""
    doc = ledgerdoc.merge_docs(ledgerdoc.doc_from_records(theirs), ledgerdoc.doc_from_records(ours))
    return ledgerdoc.doc_records(doc)


def merge_csv(theirs: str, ours: str) -> str:
    """The header once, then every distinct row of both logs in time order."""
    header, rows = "", set()
    for text in (theirs, ours):
        lines = [line for line in text.splitlines() if line.strip()]
        if lines:
            header = header or lines[0]
            rows.update(line for line in lines[1:] if line != header)
    if not header:
        return ""
    return "\n".join([header, *sorted(rows)]) + "\n"


def _text(data: bytes | str, name: str) -> str:
    """history.json and subscribers.csv as text. Only ledger.json is read strictly (C-39, through ledgerdoc); here a
    byte-order mark is dropped from the CSV (a copy saved from Excel) and kept in history.json, as before P1.2a."""
    if not isinstance(data, (bytes, bytearray)):
        return data
    return bytes(data).decode("utf-8-sig" if name == SUBSCRIBERS_FILE else "utf-8")


def _json_list(text: str, name: str) -> list[dict]:
    if not text.strip():
        return []
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError(f"{name} must contain a JSON list")
    return data


def _dump(entries: list[dict]) -> str:
    return json.dumps(entries, indent=2, ensure_ascii=False) + "\n"


def merged_text(name: str, theirs: bytes | str, ours: bytes | str) -> str:
    """The merged file text. ledger.json goes through the byte-exact element loader (C-34, C-39)."""
    if name == LEDGER_FILE:
        doc = ledgerdoc.merge_docs(ledgerdoc.parse_doc(theirs, name), ledgerdoc.parse_doc(ours, name))
        return ledgerdoc.dumps(ledgerdoc.doc_records(doc))
    theirs, ours = _text(theirs, name), _text(ours, name)
    if name == HISTORY_FILE:
        return _dump(merge_history(_json_list(theirs, name), _json_list(ours, name)))
    return merge_csv(theirs, ours)


def _remote(ref: str, name: str) -> bytes:
    """The file's repository bytes at `ref` (b'' if it does not exist there). A failed read raises GitError rather
    than counting as empty, so the save step retries instead of writing our copy over GitHub's (audit C1)."""
    return gitops.show(".", ref, name) or b""


def merge_with(ref: str, directory: str = ".", remote=_remote) -> list[str]:
    """Rewrite each state file in `directory` as the merge of the copy at `ref` and the local one. Returns the names changed."""
    changed = []
    for name in (HISTORY_FILE, LEDGER_FILE, SUBSCRIBERS_FILE):
        path = os.path.join(directory, name)
        theirs = remote(ref, name)
        ours = b""
        if os.path.exists(path):
            with open(path, "rb") as fh:
                ours = fh.read()
        if _blank(theirs) and _blank(ours):
            continue
        merged = merged_text(name, theirs, ours).encode("utf-8")
        if merged != (ours if isinstance(ours, bytes) else ours.encode("utf-8")):
            with open(path, "wb") as fh:
                fh.write(merged)
            changed.append(name)
    return changed


def _blank(data: bytes | str) -> bool:
    return not (data.strip() if isinstance(data, (bytes, bytearray)) else data.strip())


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python -m autopost.statefiles <git ref of the newest remote copy>")
    try:
        names = merge_with(sys.argv[1])
    except gitops.GitError as exc:
        sys.exit(f"Could not read the remote copy: {exc}")
    print("Merged with the remote copy: " + (", ".join(names) if names else "nothing to merge"))
