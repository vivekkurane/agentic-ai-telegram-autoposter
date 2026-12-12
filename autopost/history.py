from __future__ import annotations

import json
import os
import tempfile

from .urls import normalize_url

# Three posts a day: 120 entries is about 40 days of URLs to avoid repeating.
HISTORY_LIMIT = 120


def load_history(path: str) -> list[dict]:
    """Load history. A missing file is empty; a corrupt file raises rather than being overwritten."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        content = fh.read().strip()
    if not content:
        return []
    data = json.loads(content)
    if not isinstance(data, list):
        raise ValueError(f"{path} must contain a JSON list")
    return data


def trimmed(entries: list[dict]) -> list[dict]:
    """The newest HISTORY_LIMIT entries without a lesson; lesson entries are never dropped (lesson progress)."""
    plain = [i for i, e in enumerate(entries) if not e.get("lesson_id")]
    keep = set(plain[-HISTORY_LIMIT:])
    return [e for i, e in enumerate(entries) if e.get("lesson_id") or i in keep]


def save_history(path: str, entries: list[dict]) -> None:
    trimmed_entries = trimmed(entries)
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(trimmed_entries, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def seen_urls(entries: list[dict]) -> set[str]:
    seen: set[str] = set()
    for entry in entries:
        urls = list(entry.get("urls", []))
        if entry.get("url"):
            urls.append(entry["url"])
        seen.update(normalize_url(u) for u in urls)
    return seen


def recent_headlines(entries: list[dict]) -> list[str]:
    return [e["headline"] for e in entries[-HISTORY_LIMIT:] if e.get("headline")]
