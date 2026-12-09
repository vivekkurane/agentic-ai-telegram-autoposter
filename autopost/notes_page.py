"""Long-form study notes for research posts, published as a free Telegraph page (telegra.ph).

Telegraph needs no key: an account is created for each page, and the page then lives at a public URL.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

import requests

from .card import squash

log = logging.getLogger(__name__)

API_URL = "https://api.telegra.ph/{method}"
TITLE_MAX, HEADING_MAX = 80, 60
SECTIONS_MIN, SECTIONS_MAX = 3, 6
WORDS_MIN, WORDS_MAX = 150, 650
HTTP_TIMEOUT = 30


class NotesError(RuntimeError):
    pass


@dataclass(frozen=True)
class Section:
    heading: str
    paragraphs: tuple[str, ...]
    bullets: tuple[str, ...] = ()


@dataclass(frozen=True)
class NotesPage:
    title: str
    sections: tuple[Section, ...]

    @property
    def words(self) -> int:
        text = " ".join(" ".join((s.heading, *s.paragraphs, *s.bullets)) for s in self.sections)
        return len(text.split())


def _strings(value: object) -> list[str] | None:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return [squash(v) for v in value if squash(v)]


def parse_notes_page(data: object) -> tuple[NotesPage | None, list[str]]:
    """Returns (page, issues). The page is None unless it is complete and within the limits."""
    if not isinstance(data, dict):
        return None, ["notes_page is missing: add the study notes with a title and 3 to 6 sections."]
    issues: list[str] = []
    title = squash(data.get("title"))
    if not title:
        issues.append("notes_page title is empty.")
    elif len(title) > TITLE_MAX:
        issues.append(f"notes_page title is {len(title)} characters; max {TITLE_MAX}.")

    sections: list[Section] = []
    raw_sections = data.get("sections")
    if not isinstance(raw_sections, list):
        raw_sections = []
    for raw in raw_sections:
        if not isinstance(raw, dict):
            issues.append("Every notes_page section needs a heading and paragraphs.")
            continue
        heading = squash(raw.get("heading"))
        paragraphs, bullets = _strings(raw.get("paragraphs")), _strings(raw.get("bullets"))
        if not heading or not paragraphs or bullets is None:
            issues.append("Every notes_page section needs a heading, paragraphs (a list) and optional bullets (a list).")
            continue
        if len(heading) > HEADING_MAX:
            issues.append(f"A notes_page heading is {len(heading)} characters; max {HEADING_MAX}.")
        sections.append(Section(heading, tuple(paragraphs), tuple(bullets)))
    if not SECTIONS_MIN <= len(sections) <= SECTIONS_MAX:
        issues.append(f"notes_page has {len(sections)} sections; it needs {SECTIONS_MIN} to {SECTIONS_MAX}.")

    if issues:
        return None, issues
    page = NotesPage(title, tuple(sections))
    if not WORDS_MIN <= page.words <= WORDS_MAX:
        return None, [f"notes_page is {page.words} words; aim for 250 to 450."]
    return page, []


def build_nodes(page: NotesPage, source_url: str, handle: str) -> list:
    """Telegraph's node format: strings and {tag, attrs, children} objects."""
    nodes: list = []
    for section in page.sections:
        nodes.append({"tag": "h4", "children": [section.heading]})
        nodes.extend({"tag": "p", "children": [paragraph]} for paragraph in section.paragraphs)
        if section.bullets:
            nodes.append({"tag": "ul", "children": [{"tag": "li", "children": [b]} for b in section.bullets]})
    footer: list = []
    if source_url:
        footer += ["Primary source: ", {"tag": "a", "attrs": {"href": source_url}, "children": [source_url]}]
    if handle.startswith("@"):
        link = {"tag": "a", "attrs": {"href": f"https://t.me/{handle[1:]}"}, "children": [handle]}
        footer += ([" | "] if footer else []) + ["More builder notes on ", link]
    if footer:
        nodes.append({"tag": "hr"})
        nodes.append({"tag": "p", "children": footer})
    return nodes


def _call(method: str, payload: dict, post=requests.post, attempts: int = 2) -> dict:
    for attempt in range(1, attempts + 1):
        try:
            response = post(API_URL.format(method=method), data=payload, timeout=HTTP_TIMEOUT)
            data = response.json()
            break
        except (requests.RequestException, ValueError) as exc:  # Telegraph drops a connection now and then
            if attempt == attempts:
                raise NotesError(f"Telegraph {method} failed: {type(exc).__name__}") from None
            log.warning("Telegraph %s failed (%s); retrying once", method, type(exc).__name__)
    if not data.get("ok"):
        raise NotesError(f"Telegraph {method} error: {str(data.get('error'))[:100]}")
    return data["result"]


def create_page(page: NotesPage, *, source_url: str, handle: str, post=requests.post) -> str:
    """Publish the notes and return the page URL. Raises NotesError on any failure."""
    handle_name = re.sub(r"[^0-9A-Za-z]", "", handle) or "Notes"
    account = _call(
        "createAccount",
        {"short_name": handle_name[:32], "author_name": "Agentic AI & Gen AI"[:128]},
        post,
    )
    created = _call(
        "createPage",
        {
            "access_token": account["access_token"],
            "title": page.title,
            "author_name": "Agentic AI & Gen AI",
            "content": json.dumps(build_nodes(page, source_url, handle)),
            "return_content": "false",
        },
        post,
    )
    return str(created["url"])
