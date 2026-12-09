"""Stronger source material: pick the most useful candidates, then read them in full.

Search results come with a short snippet each. Posts are better when Claude sees real details (a repo's README, a
paper's abstract, an article's text) and starts from the best candidates, so before drafting:
  1. one short Claude call ranks the candidates for usefulness to builders,
  2. the top few are read in full (GitHub README directly, other pages through Tavily's extract),
  3. those go first in the research material, marked FULL TEXT; the rest stay as snippets.
Every step is best-effort: any failure leaves the sources as they were, so a post is never lost.
"""
from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import datetime
from urllib.parse import urlparse

import requests

from .drafter import FULL_TEXT_CHARS
from .jsonutil import extract_json
from .pillars import Pillar
from .research import KeyPool, Source

log = logging.getLogger(__name__)

TOP_N = 4  # candidates read in full (regenerating a post picks among the rest)
MIN_FULL_CHARS = 300  # shorter than this is a failed fetch, not an article
RANK_SNIPPET_CHARS = 350
RANK_MAX_TOKENS = 4000
HTTP_TIMEOUT = 15

RANK_PROMPT = """You choose what a Telegram channel for AI engineers and builders should cover next.
Content pillar: {pillar}. Angle: {angle}

Rank the candidates below from most to least worth a post. Prefer: a practical thing a builder can use or learn
today; something new rather than a rehash; a primary source (the repo, the paper, the official post) rather than
a news write-up; enough substance to teach how it works. Penalise: hype, listicles, press releases, marketing
pages, tutorials for beginners' basics, anything without a clear technical detail.

CANDIDATES:
{candidates}

Reply with ONLY a JSON object: {{"order": [candidate numbers, best first]}}"""


def _clean_readme(text: str) -> str:
    """A README without badges, images, HTML comments and runs of blank lines."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("![", "[![", "<img", "<p align", "<div align", "</p>", "</div>")):
            continue
        lines.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _github_repo(url: str) -> tuple[str, str] | None:
    parsed = urlparse(url)
    if parsed.netloc.lower() not in ("github.com", "www.github.com"):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2 or parts[0] in ("orgs", "topics", "sponsors", "marketplace", "features", "collections"):
        return None
    return parts[0], parts[1].removesuffix(".git")


def fetch_readme(url: str, get=requests.get) -> str:
    """The README of a GitHub repository URL, or '' when it is not one or cannot be read."""
    repo = _github_repo(url)
    if repo is None:
        return ""
    for name in ("README.md", "readme.md", "README.rst", "README"):
        try:
            response = get(f"https://raw.githubusercontent.com/{repo[0]}/{repo[1]}/HEAD/{name}", timeout=HTTP_TIMEOUT)
        except requests.RequestException:
            return ""
        if response.status_code == 200 and response.text.strip():
            return _clean_readme(response.text)
    return ""


def fetch_text(pool: KeyPool | None, url: str, get=requests.get) -> str:
    """Full text of a page: the GitHub README directly, anything else through Tavily extract. '' on any failure."""
    text = fetch_readme(url, get)
    if len(text) >= MIN_FULL_CHARS:
        return text
    if pool is None:
        return ""
    try:
        result = pool.extract(urls=[url], extract_depth="basic", format="markdown")
    except Exception as exc:
        log.warning("Could not read %s in full (%s)", url, type(exc).__name__)
        return ""
    for item in result.get("results", []):
        raw = (item.get("raw_content") or "").strip()
        if raw:
            return re.sub(r"\n{3,}", "\n\n", raw)
    return ""


def rank(client, model: str, pillar: Pillar, sources: list[Source]) -> list[int]:
    """Indices of `sources`, best first. Falls back to the search order on any failure."""
    from .drafter import request_options

    default = list(range(len(sources)))
    if len(sources) <= 1:
        return default
    candidates = "\n\n".join(
        f"[{i}] {s.title}\nURL: {s.url}\n{s.content[:RANK_SNIPPET_CHARS]}" for i, s in enumerate(sources, 1)
    )
    prompt = RANK_PROMPT.format(pillar=pillar.name, angle=pillar.angle, candidates=candidates)
    try:
        response = client.messages.create(
            model=model, max_tokens=RANK_MAX_TOKENS, messages=[{"role": "user", "content": prompt}], **request_options(model)
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        order = extract_json(raw).get("order")
        picked = []
        for number in order if isinstance(order, list) else []:
            if isinstance(number, int) and 1 <= number <= len(sources) and number - 1 not in picked:
                picked.append(number - 1)
    except Exception as exc:
        log.warning("Ranking the sources failed (%s); keeping the search order.", type(exc).__name__)
        return default
    return picked + [i for i in default if i not in picked]


def prepare(
    client, model: str, pillar: Pillar, sources: list[Source], api_keys, *, pool: KeyPool | None = None, get=requests.get,
) -> list[Source]:
    """The sources with the best candidates first and read in full. Never raises; returns `sources` unchanged on failure."""
    if pillar.is_roundup or len(sources) < 2:
        return sources
    try:
        order = rank(client, model, pillar, sources)
        if pool is None and api_keys:
            pool = KeyPool.from_keys(api_keys)
        ranked = [sources[i] for i in order]
        deep: list[Source] = []
        for source in ranked[:TOP_N]:
            text = fetch_text(pool, source.url, get)
            if len(text) >= MIN_FULL_CHARS:
                deep.append(replace(source, content=text[:FULL_TEXT_CHARS], full=True))
            else:
                deep.append(source)
        log.info("Ranked %d sources; read %d in full", len(sources), sum(s.full for s in deep))
        deep.sort(key=lambda s: not s.full)  # stable: full-text sources first, ranking order kept inside each group
        return deep + ranked[TOP_N:]
    except Exception as exc:
        log.warning("Source preparation failed (%s); using the search results as they are.", exc)
        return sources
