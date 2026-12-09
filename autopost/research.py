from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Sequence

from tavily import TavilyClient
from tavily.errors import ForbiddenError, InvalidAPIKeyError, MissingAPIKeyError, UsageLimitExceededError

from .pillars import Pillar, Search
from .urls import normalize_url

log = logging.getLogger(__name__)

MIN_RESULTS = 3
MAX_SOURCES = 15
RESULTS_PER_SEARCH = 8
# Errors that mean "this key can't serve requests right now" (bad key, quota or rate limit, plan
# limit). Anything else (bad request, timeout, network) would fail the same way on another key.
KEY_ERRORS = (InvalidAPIKeyError, MissingAPIKeyError, UsageLimitExceededError, ForbiddenError)
# Social feeds are never a primary source for a teaching post (a general search once returned an Instagram post).
EXCLUDED_DOMAINS = ("instagram.com", "facebook.com", "tiktok.com", "pinterest.com")


@dataclass(frozen=True)
class Source:
    title: str
    url: str
    content: str
    published: str
    score: float
    full: bool = False  # content is the whole page (a README, an article), not a search snippet


class KeyPool:
    """Tavily clients in priority order. Moves on to the next key when one is rejected or out of quota."""

    def __init__(self, clients: Sequence):
        if not clients:
            raise ValueError("KeyPool needs at least one client")
        self._clients = list(clients)
        self._active = 0

    @classmethod
    def from_keys(cls, api_keys: Sequence[str]) -> "KeyPool":
        return cls([TavilyClient(api_key=key) for key in api_keys])

    def search(self, **kwargs) -> dict:
        while True:
            try:
                return self._clients[self._active].search(**kwargs)
            except KEY_ERRORS as exc:
                number, total = self._active + 1, len(self._clients)
                # Log the error class only; never the key.
                log.warning("Tavily key %d of %d unusable (%s)", number, total, type(exc).__name__)
                if number >= total:
                    raise
                self._active += 1
                log.warning("Switching to Tavily key %d of %d for the rest of this run", number + 1, total)


    def extract(self, **kwargs) -> dict:
        """Read pages in full, moving to the next key on a key error like `search` does."""
        while True:
            try:
                return self._clients[self._active].extract(**kwargs)
            except KEY_ERRORS as exc:
                number, total = self._active + 1, len(self._clients)
                log.warning("Tavily key %d of %d unusable (%s)", number, total, type(exc).__name__)
                if number >= total:
                    raise
                self._active += 1


def _time_range(days: int) -> str:
    if days <= 1:
        return "day"
    if days <= 7:
        return "week"
    return "month"


def _run_search(pool: KeyPool, search: Search, pillar: Pillar, window: int) -> list[dict]:
    topic = search.topic or pillar.topic
    kwargs: dict = {
        "query": search.query,
        "search_depth": "advanced",
        "topic": topic,
        "max_results": RESULTS_PER_SEARCH,
    }
    if topic == "news":
        kwargs["days"] = window
    else:
        kwargs["time_range"] = _time_range(window)
    if search.domains:
        kwargs["include_domains"] = list(search.domains)
    else:
        kwargs["exclude_domains"] = list(EXCLUDED_DOMAINS)
    return pool.search(**kwargs).get("results", [])


def gather_sources(api_keys: Sequence[str], pillar: Pillar, seen: set[str]) -> list[Source]:
    """Search Tavily, widening the recency window until enough unseen results are found."""
    pool = KeyPool.from_keys(api_keys)
    found: dict[str, Source] = {}

    for window in pillar.windows_days:
        found = {}
        failures = 0
        last_error: Exception | None = None

        for search in pillar.searches:
            try:
                results = _run_search(pool, search, pillar, window)
            except Exception as exc:  # network, quota on every key, auth
                failures += 1
                last_error = exc
                log.warning("Tavily search failed (%s): %s", search.query, exc)
                continue
            for item in results:
                url = item.get("url") or ""
                key = normalize_url(url)
                if not url or key in seen or key in found:
                    continue
                found[key] = Source(
                    title=(item.get("title") or "").strip(),
                    url=url,
                    content=(item.get("content") or "").strip(),
                    published=item.get("published_date") or "",
                    score=float(item.get("score") or 0.0),
                )

        if failures == len(pillar.searches) and last_error is not None:
            raise RuntimeError(f"All Tavily searches failed: {last_error}") from last_error

        log.info("Window %sd: %d unseen results", window, len(found))
        if len(found) >= MIN_RESULTS:
            break

    return sorted(found.values(), key=lambda s: s.score, reverse=True)[:MAX_SOURCES]
