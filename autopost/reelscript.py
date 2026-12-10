"""The script for a reel, written from the channel's own recent posts.

Claude gets the posts' saved facts (headline, lessons, command, real GitHub details) and writes a short spoken script
and on-screen text. Code then checks it (length, no numbers that are not in the facts) and adds everything
that must be exact itself: repository names, star counts, language, license and the command shown on screen.
So the video can sound lively without being able to invent a statistic.
"""
from __future__ import annotations

import logging
import re

import requests

from .drafter import request_options
from .jsonutil import extract_json
from .selection import _github_repo

log = logging.getLogger(__name__)

PILLAR_KEYS = ("repos", "workflows", "research")
MAX_TOKENS = 4000
HTTP_TIMEOUT = 15
COMMAND_STARTS = ("uv ", "uvx ", "pip ", "pipx ", "npx ", "npm ", "pnpm ", "bun ", "docker ", "git ", "brew ", "python ", "cargo ", "go ")
NUMBER_WORDS = {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five"}

PROMPT = """You write the script for a short vertical video (an Instagram Reel) for @AgenticAIGenAI, a channel for AI
engineers and builders. The video shows {count} tools or ideas one after another: a repo card, a few points and a
typed command, with a voiceover and word-by-word captions. It is based ONLY on the facts below, taken from posts
the channel already published.

FACTS:
{facts}

Reply with ONLY a JSON object:
{{
  "title_lines": ["1 or 2 short lines for the opening title, each at most 22 characters, e.g. \\"{count} AI tools\\", \\"worth trying\\""],
  "intro": "the spoken hook, at most 6 words, said in about 2 seconds: the payoff first, no greeting, no list of the items",
  "items": [
    {{
      "index": the FACT number this item is about,
      "name": "short name as it is written (at most 26 characters)",
      "description": "one line on what it is, at most 90 characters",
      "takeaway": "the one idea to remember, shown big on screen: a punchy phrase of at most 34 characters, e.g. \\"Cap loops at 5 steps\\"",
      "points": ["one or two short points a builder cares about, each at most 48 characters"],
      "narration": "spoken, 12 to 18 words in short sentences: the ordinal ('One.', 'Two.', ...), the name, then the one thing it does that a builder wants"
    }}
  ],
  "outro": "the closing line, at most 12 words: ask the viewer to send this to a builder who needs it, then to follow",
  "cta_title": "at most 24 characters, e.g. Send this to a builder",
  "cta_sub": "at most 44 characters, e.g. Follow for a new AI tool every day",
  "caption": "an Instagram caption, at most 500 characters: a hook line, one line per item, a question to drive comments, 4 to 6 hashtags"
}}

Rules:
- Use every fact number exactly once, in the order you think holds attention best (strongest first).
- Spoken words only: write names the way they are said, no URLs, no symbols, no markdown, no emoji.
- Use only information in the FACTS. Do not add numbers, benchmarks, comparisons or claims that are not there.
- Plain, concrete, energetic. No hype words (revolutionary, game-changing, insane)."""


def _is_tool(entry: dict) -> bool:
    """A repo or tool post: it has a repository card, often stars and a command, which make the best reels."""
    return entry.get("pillar") == "repos" or _github_repo(entry["urls"][0]) is not None


def entries_from_history(history: list[dict], count: int = 3, pillars=PILLAR_KEYS, max_articles: int = 1) -> list[dict]:
    """Recent published posts with enough facts for a reel: tools first (newest first), then at most `max_articles`
    articles. When there are fewer than two tools the articles fill the reel instead, so there is still something to make."""
    tools: list[dict] = []
    articles: list[dict] = []
    seen: set[str] = set()
    for entry in reversed(history):
        if entry.get("status") != "published" or entry.get("pillar") not in pillars:
            continue
        urls = entry.get("urls") or []
        if not urls or not (entry.get("notes") or entry.get("try_it")):
            continue
        key = urls[0].lower().rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        (tools if _is_tool(entry) else articles).append(entry)
    chosen = tools[:count]
    room = count - len(chosen)
    allowed = max_articles if len(tools) >= 2 else count
    return chosen + articles[: min(room, allowed)]


def fetch_repo_facts(url: str, get=requests.get) -> dict:
    """Real details of a GitHub repository (stars, language, license, description); {} when unavailable."""
    repo = _github_repo(url)
    if repo is None:
        return {}
    try:
        response = get(f"https://api.github.com/repos/{repo[0]}/{repo[1]}", timeout=HTTP_TIMEOUT, headers={"Accept": "application/vnd.github+json"})
        if response.status_code != 200:
            return {}
        data = response.json()
    except (requests.RequestException, ValueError):
        return {}
    license_id = (data.get("license") or {}).get("spdx_id")
    return {
        "owner": (data.get("owner") or {}).get("login") or repo[0],
        "name": data.get("name") or repo[1],
        "description": (data.get("description") or "").strip(),
        "stars": data.get("stargazers_count") if isinstance(data.get("stargazers_count"), int) else None,
        "language": data.get("language") or "",
        "license": license_id if license_id and license_id != "NOASSERTION" else "",
    }


def _domain(url: str) -> str:
    return re.sub(r"^www\.", "", re.sub(r"^https?://", "", url).split("/")[0])


def gather(entries: list[dict], get=requests.get) -> list[dict]:
    """Each history entry plus whatever GitHub says about its repository."""
    return [{"entry": e, "repo": fetch_repo_facts(e["urls"][0], get)} for e in entries]


def facts_text(gathered: list[dict]) -> str:
    blocks = []
    for number, item in enumerate(gathered, 1):
        entry, repo = item["entry"], item["repo"]
        lines = [f"FACT {number}: {entry['headline']}", f"Link: {entry['urls'][0]}"]
        if repo.get("description"):
            lines.append(f"Repository description: {repo['description']}")
        if repo.get("language"):
            lines.append(f"Language: {repo['language']}")
        for note in entry.get("notes") or []:
            lines.append(f"- {note}")
        if entry.get("try_it"):
            lines.append(f"Try it: {entry['try_it']}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _words(text: str) -> int:
    return len(text.split())


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d[\d,.]*\d|\d", text))


def check(data: dict, count: int, facts: str) -> list[str]:
    """Problems with a script (empty list = fine)."""
    issues: list[str] = []
    known = _numbers(facts) | {str(n) for n in range(0, count + 1)}

    def numbers_ok(label: str, text: str) -> None:
        extra = sorted(n for n in _numbers(text) if n not in known)
        if extra:
            issues.append(f"{label} uses numbers that are not in the facts: {', '.join(extra)}")

    lines = data.get("title_lines")
    if not isinstance(lines, list) or not 1 <= len(lines) <= 2 or not all(isinstance(x, str) and 0 < len(x) <= 22 for x in lines):
        issues.append("title_lines must be 1 or 2 strings of at most 22 characters")
    else:
        numbers_ok("title", " ".join(lines))
    for key, limit in (("intro", 6), ("outro", 12)):
        value = data.get(key)
        if not isinstance(value, str) or not 3 <= _words(value) <= limit + 2:
            issues.append(f"{key} must be a sentence of at most {limit} words")
        if isinstance(value, str):
            numbers_ok(key, value)
    for key, limit in (("cta_title", 24), ("cta_sub", 44)):
        value = data.get(key)
        if not isinstance(value, str) or not 0 < len(value) <= limit:
            issues.append(f"{key} must be at most {limit} characters")
    caption = data.get("caption")
    if not isinstance(caption, str) or not 40 <= len(caption) <= 600:
        issues.append("caption must be 40 to 600 characters")
    items = data.get("items")
    if not isinstance(items, list) or len(items) != count:
        issues.append(f"items must hold exactly {count} entries")
        return issues
    indexes = [item.get("index") for item in items if isinstance(item, dict)]
    if sorted(i for i in indexes if isinstance(i, int)) != list(range(1, count + 1)):
        issues.append(f"every fact number 1 to {count} must be used exactly once")
    for position, item in enumerate(items, 1):
        if not isinstance(item, dict):
            issues.append(f"item {position} must be an object")
            continue
        name, desc, points, narration = item.get("name"), item.get("description"), item.get("points"), item.get("narration")
        if not isinstance(name, str) or not 0 < len(name) <= 26:
            issues.append(f"item {position}: name must be at most 26 characters")
        if not isinstance(desc, str) or not 10 <= len(desc) <= 100:
            issues.append(f"item {position}: description must be 10 to 100 characters")
        takeaway = item.get("takeaway")
        if not isinstance(takeaway, str) or not 4 <= len(takeaway) <= 40:
            issues.append(f"item {position}: takeaway must be 4 to 40 characters")
        else:
            numbers_ok(f"item {position} takeaway", takeaway)
        if not isinstance(points, list) or not 1 <= len(points) <= 2 or not all(isinstance(p, str) and 0 < len(p) <= 52 for p in points):
            issues.append(f"item {position}: points must be 1 or 2 strings of at most 52 characters")
        if not isinstance(narration, str) or not 8 <= _words(narration) <= 21:
            issues.append(f"item {position}: narration must be 12 to 18 words")
        if isinstance(narration, str):
            numbers_ok(f"item {position} narration", narration)
        if isinstance(desc, str):
            numbers_ok(f"item {position} description", desc)
        if isinstance(points, list):
            numbers_ok(f"item {position} points", " ".join(p for p in points if isinstance(p, str)))
    return issues


def _command(try_it: str) -> str | None:
    """The try-it text if it is a real one-line command, else None."""
    text = (try_it or "").strip().strip("`")
    if "\n" in text or not 3 <= len(text) <= 64:
        return None
    return text if text.startswith(COMMAND_STARTS) else None


def assemble(data: dict, gathered: list[dict], handle: str) -> dict:
    """The reel spec: the model's words plus facts the code supplies itself."""
    items = []
    for item in data["items"]:
        source = gathered[item["index"] - 1]
        entry, repo = source["entry"], source["repo"]
        github = bool(repo)
        items.append({
            "name": (repo.get("name") or item["name"])[:30],
            "owner": repo.get("owner") or _domain(entry["urls"][0]),
            "label": "Public" if github else "Article",
            "description": item["description"],
            "takeaway": item["takeaway"],
            "stars": repo.get("stars"),
            "language": repo.get("language") or "",
            "license": repo.get("license") or "",
            "points": item["points"],
            "command": _command(entry.get("try_it", "")),
            "narration": item["narration"],
            "url": entry["urls"][0],
        })
    return {
        "handle": handle,
        "title_lines": data["title_lines"],
        "sub": "",
        "intro": data["intro"],
        "items": items,
        "outro": data["outro"],
        "cta_title": data["cta_title"],
        "cta_sub": data["cta_sub"],
        "caption": data["caption"].strip() + f"\n\nFollow {handle} for a new AI tool or workflow every day.",
    }


def write_spec(client, model: str, gathered: list[dict], handle: str) -> dict:
    """Ask Claude for the script (one retry that lists the problems), check it and build the spec. Raises ValueError."""
    count = len(gathered)
    facts = facts_text(gathered)
    prompt = PROMPT.format(count=count, facts=facts)
    messages = [{"role": "user", "content": prompt}]
    issues: list[str] = []
    for attempt in (1, 2):
        response = client.messages.create(model=model, max_tokens=MAX_TOKENS, messages=messages, **request_options(model))
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        try:
            data = extract_json(raw)
            issues = check(data, count, facts)
        except ValueError as exc:
            data, issues = {}, [f"the reply was not valid JSON ({exc})"]
        if not issues:
            return assemble(data, gathered, handle)
        log.warning("Reel script attempt %d: %s", attempt, "; ".join(issues))
        messages = [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": raw},
            {"role": "user", "content": "Fix these problems and reply with the full corrected JSON only:\n- " + "\n- ".join(issues)},
        ]
    raise ValueError("the reel script failed its checks: " + "; ".join(issues))


def build_spec(client, model: str, history: list[dict], handle: str, count: int = 3, get=requests.get) -> dict:
    """A reel spec from the newest published posts. Raises ValueError when there are too few usable posts."""
    entries = entries_from_history(history, count)
    if len(entries) < 2:
        raise ValueError("need at least 2 recent published posts with links and lessons to make a reel")
    return write_spec(client, model, gather(entries, get), handle)
