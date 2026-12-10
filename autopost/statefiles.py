"""Merge this run's state files with the newest copy on GitHub, entry by entry, before they are pushed.

A plain `git pull --rebase` fails when two runs both added a line to the end of history.json, and the update was
then lost. Here the remote copy is taken as the base and this run's new entries are added to it, so nothing either
side wrote is dropped. Used by the workflow:  python -m autopost.statefiles FETCH_HEAD
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

from . import ledger
from .history import HISTORY_LIMIT

HISTORY_FILE, LEDGER_FILE, SUBSCRIBERS_FILE = "history.json", "ledger.json", "subscribers.csv"
# When both sides hold a record for the same slot, the one that got further wins.
_RANK = {ledger.PUBLISHED: 4, ledger.PUBLISHING: 3, ledger.SKIPPED: 2, ledger.EXPIRED: 2, ledger.MISSED: 0}


def _entry_key(entry: dict) -> tuple:
    return tuple(str(entry.get(k, "")) for k in ("date", "slot", "pillar", "headline", "status"))


def merge_history(theirs: list[dict], ours: list[dict]) -> list[dict]:
    """Their entries, plus ours that they do not have, oldest first."""
    seen = {_entry_key(e) for e in theirs}
    merged = list(theirs)
    for entry in ours:
        if _entry_key(entry) not in seen:
            seen.add(_entry_key(entry))
            merged.append(entry)
    merged.sort(key=lambda e: str(e.get("date", "")))  # stable: entries of one day keep their order
    return merged[-HISTORY_LIMIT:]


def _better(a: dict, b: dict) -> dict:
    rank_a, rank_b = _RANK.get(a.get("status"), 1), _RANK.get(b.get("status"), 1)
    if rank_a != rank_b:
        return a if rank_a > rank_b else b
    return a if str(a.get("updated_at", "")) >= str(b.get("updated_at", "")) else b


def merge_ledger(theirs: list[dict], ours: list[dict]) -> list[dict]:
    """One record per slot ID: the one that got further, or the newer one."""
    by_id: dict[str, dict] = {}
    for record in list(theirs) + list(ours):
        sid = str(record.get("slot_id", ""))
        by_id[sid] = _better(record, by_id[sid]) if sid in by_id else record
    return [by_id[sid] for sid in sorted(by_id)][-ledger.LIMIT:]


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


def _json_list(text: str, name: str) -> list[dict]:
    if not text.strip():
        return []
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError(f"{name} must contain a JSON list")
    return data


def _dump(entries: list[dict]) -> str:
    return json.dumps(entries, indent=2, ensure_ascii=False) + "\n"


def merged_text(name: str, theirs: str, ours: str) -> str:
    if name == HISTORY_FILE:
        return _dump(merge_history(_json_list(theirs, name), _json_list(ours, name)))
    if name == LEDGER_FILE:
        return _dump(merge_ledger(_json_list(theirs, name), _json_list(ours, name)))
    return merge_csv(theirs, ours)


def _remote(ref: str, name: str) -> str:
    """The file as it is at `ref` ('' if it does not exist there)."""
    result = subprocess.run(["git", "show", f"{ref}:{name}"], capture_output=True)
    return result.stdout.decode("utf-8") if result.returncode == 0 else ""


def merge_with(ref: str, directory: str = ".", remote=_remote) -> list[str]:
    """Rewrite each state file in `directory` as the merge of the copy at `ref` and the local one. Returns the names changed."""
    changed = []
    for name in (HISTORY_FILE, LEDGER_FILE, SUBSCRIBERS_FILE):
        path = os.path.join(directory, name)
        theirs = remote(ref, name)
        ours = ""
        if os.path.exists(path):
            with open(path, encoding="utf-8", newline="") as fh:
                ours = fh.read()
        if not theirs.strip() and not ours.strip():
            continue
        merged = merged_text(name, theirs, ours)
        if merged != ours:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(merged)
            changed.append(name)
    return changed


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python -m autopost.statefiles <git ref of the newest remote copy>")
    names = merge_with(sys.argv[1])
    print("Merged with the remote copy: " + (", ".join(names) if names else "nothing to merge"))
