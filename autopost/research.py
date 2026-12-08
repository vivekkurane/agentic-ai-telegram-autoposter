from __future__ import annotations

import logging
from dataclasses import dataclass

from tavily import TavilyClient

from .pillars import Pillar, Search
from .urls import normalize_url

log = logging.getLogger(__name__)

MIN_RESULTS = 3
MAX_SOURCES = 15
RESULTS_PER_SEARCH = 8


@dataclass(frozen=True)
class Source:
    title: str
    url: str
    content: str
    published: str
    score: float


def _time_range(days: int) -> str:
    if days <= 1:
        return "day"
    if days <= 7:
        return "week"
    return "month"


def _run_search(client: TavilyClient, search: Search, pillar: Pillar, window: int) -> list[dict]:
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
    return client.search(**kwargs).get("results", [])


def gather_sources(api_key: str, pillar: Pillar, seen: set[str]) -> list[Source]:
    """Search Tavily, widening the recency window until enough unseen results are found."""
    client = TavilyClient(api_key=api_key)
    found: dict[str, Source] = {}

    for window in pillar.windows_days:
        found = {}
        failures = 0
        last_error: Exception | None = None

        for search in pillar.searches:
            try:
                results = _run_search(client, search, pillar, window)
            except Exception as exc:  # network, quota, auth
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
