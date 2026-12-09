"""Affiliate links, added to a post only when the topic really matches and always labelled as affiliate links.

The list lives in affiliates.json (public, like the posts). Each entry:
  {"name": "Railway", "url": "https://...", "blurb": "Deploy your agent in minutes",
   "keywords": ["deploy", "hosting"], "pillars": ["repos", "workflows"]}   <- "pillars" is optional
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .caption import _href
from .drafter import Draft
from .pillars import Pillar, to_ist
from .validate import CAPTION_MAX_CHARS, TAG_RE, visible_length

log = logging.getLogger(__name__)

DEFAULT_PATH = "affiliates.json"
MAX_PER_DAY = 1  # never more than one affiliate line a day, however many posts match
COOLDOWN_DAYS = 3  # and the same one is not repeated within this many days
BLURB_MAX = 90
URL_RE = re.compile(r"https://[^\s\"'<>]+")


@dataclass(frozen=True)
class Affiliate:
    name: str
    url: str
    blurb: str
    keywords: tuple[str, ...]
    pillars: tuple[str, ...] = ()  # empty = any


def load_affiliates(path: str = DEFAULT_PATH) -> list[Affiliate]:
    """Read the list. A missing file means none; a broken file or entry is skipped with a warning, never fatal."""
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        log.warning("Could not read %s (%s); posting without affiliate links.", path, exc)
        return []
    if not isinstance(raw, list):
        log.warning("%s must contain a list; posting without affiliate links.", path)
        return []

    found: list[Affiliate] = []
    for number, entry in enumerate(raw, 1):
        problem = _problem(entry)
        if problem:
            log.warning("affiliates.json entry %d skipped: %s", number, problem)
            continue
        found.append(Affiliate(
            name=entry["name"].strip(),
            url=entry["url"].strip(),
            blurb=entry["blurb"].strip(),
            keywords=tuple(k.strip().lower() for k in entry["keywords"] if isinstance(k, str) and k.strip()),
            pillars=tuple(entry.get("pillars") or ()),
        ))
    return found


def _problem(entry: object) -> str:
    if not isinstance(entry, dict):
        return "not an object"
    for field in ("name", "url", "blurb"):
        if not isinstance(entry.get(field), str) or not entry[field].strip():
            return f"'{field}' is missing"
    if not URL_RE.fullmatch(entry["url"].strip()):
        return "'url' must be a full https:// link"
    if len(entry["blurb"].strip()) > BLURB_MAX:
        return f"'blurb' is longer than {BLURB_MAX} characters"
    keywords = entry.get("keywords")
    if not isinstance(keywords, list) or not any(isinstance(k, str) and k.strip() for k in keywords):
        return "'keywords' needs at least one word"
    pillars = entry.get("pillars")
    if pillars is not None and not (isinstance(pillars, list) and all(isinstance(p, str) for p in pillars)):
        return "'pillars' must be a list of pillar names"
    return ""


def _topic_text(draft: Draft) -> str:
    return " ".join([draft.headline, *draft.notes, html.unescape(TAG_RE.sub(" ", draft.text))]).lower()


def matches(affiliate: Affiliate, text: str) -> bool:
    return any(re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text) for keyword in affiliate.keywords)


def _recent_uses(history: list[dict], now: datetime) -> tuple[dict[str, str], bool]:
    """(last day each affiliate was published, whether one was already used today)."""
    today = to_ist(now).date()
    last: dict[str, str] = {}
    used_today = 0
    for entry in history:
        if entry.get("affiliate") and entry.get("status", "published") == "published":
            last[entry["affiliate"]] = max(last.get(entry["affiliate"], ""), entry.get("date", ""))
            used_today += entry.get("date") == today.isoformat()
    return last, used_today >= MAX_PER_DAY


def choose(affiliates: list[Affiliate], draft: Draft, pillar: Pillar, history: list[dict], now: datetime) -> Affiliate | None:
    last, used_today = _recent_uses(history, now)
    if used_today:
        return None
    cutoff = (to_ist(now).date() - timedelta(days=COOLDOWN_DAYS)).isoformat()
    text = _topic_text(draft)
    candidates = [
        a for a in affiliates
        if (not a.pillars or pillar.key in a.pillars)
        and last.get(a.name, "") <= cutoff
        and matches(a, text)
    ]
    # The one used least recently first, so several matching links take turns.
    return min(candidates, key=lambda a: last.get(a.name, ""), default=None)


def affiliate_line(affiliate: Affiliate) -> str:
    return (
        f"🤝 {html.escape(affiliate.blurb, quote=False)}: "
        f'<a href="{_href(affiliate.url)}">{html.escape(affiliate.name, quote=False)}</a> <i>(affiliate link)</i>'
    )


def insert_line(caption: str, line: str) -> str:
    """Put the line under the last source/notes link; unchanged if the caption has none."""
    lines = caption.split("\n")
    anchors = [i for i, existing in enumerate(lines) if existing.startswith(("🔗", "📖"))]
    if not anchors:
        return caption
    lines.insert(anchors[-1] + 1, line)
    return "\n".join(lines)


def with_affiliate(
    draft: Draft, affiliates: list[Affiliate], pillar: Pillar, history: list[dict], now: datetime
) -> Draft:
    """Add the matching affiliate line, if any. Roundups and posts without a source link are left alone."""
    if not affiliates or pillar.is_roundup:
        return draft
    chosen = choose(affiliates, draft, pillar, history, now)
    if chosen is None:
        return draft
    text = insert_line(draft.text, affiliate_line(chosen))
    if text == draft.text or visible_length(text) > CAPTION_MAX_CHARS:
        log.info("Affiliate %s matched but does not fit the caption; skipped.", chosen.name)
        return draft
    log.info("Affiliate link added: %s", chosen.name)
    return replace(draft, text=text, affiliate=chosen.name)
