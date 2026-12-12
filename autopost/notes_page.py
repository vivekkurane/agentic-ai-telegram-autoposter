"""Long-form study notes for research posts, published as a free Telegraph page (telegra.ph).

Telegraph needs no key: an account is created for each page, and the page then lives at a public URL.
"""
from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass, field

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


# --- lesson pages (P1.2a): made only after Approve, editable once by this run ---------------------------------------

LESSON_WORDS_MIN, LESSON_WORDS_MAX = 400, 700
LESSON_SECTIONS_MIN, LESSON_SECTIONS_MAX = 4, 7
CODE_MAX_LINES, CODE_MAX_CHARS = 30, 2000
CODE_LABEL = "Illustrative: not run"
STUB_TEXT = "This lesson was not published."


@dataclass(frozen=True)
class LessonSection:
    heading: str
    paragraphs: tuple[str, ...]
    bullets: tuple[str, ...] = ()
    code: str = ""  # model-written code: shown with CODE_LABEL, never run


@dataclass(frozen=True)
class LessonPage:
    title: str
    sections: tuple[LessonSection, ...]
    sources: tuple[str, ...] = ()  # official pages the lesson cites (added by code)

    @property
    def words(self) -> int:
        text = " ".join(" ".join((s.heading, *s.paragraphs, *s.bullets)) for s in self.sections)
        return len(text.split())

    @property
    def contents(self) -> list[str]:
        return [s.heading for s in self.sections]


def parse_lesson_page(data: object, title: str) -> tuple[LessonPage | None, list[str]]:
    """Returns (page, issues). The page title comes from the curriculum, never from the model."""
    if not isinstance(data, dict):
        return None, ["page is missing: add the lesson page with 4 to 7 sections."]
    issues: list[str] = []
    sections: list[LessonSection] = []
    raw_sections = data.get("sections")
    for raw in raw_sections if isinstance(raw_sections, list) else []:
        if not isinstance(raw, dict):
            issues.append("Every page section needs a heading and paragraphs.")
            continue
        heading = squash(raw.get("heading"))
        paragraphs, bullets = _strings(raw.get("paragraphs")), _strings(raw.get("bullets"))
        code = raw.get("code") or ""
        if not isinstance(code, str):
            issues.append("A page section's code must be text.")
            continue
        code = code.strip("\n")
        if not heading or not paragraphs or bullets is None:
            issues.append("Every page section needs a heading, paragraphs (a list) and optional bullets (a list).")
            continue
        if len(heading) > HEADING_MAX:
            issues.append(f"A page heading is {len(heading)} characters; max {HEADING_MAX}.")
        if code and (len(code.splitlines()) > CODE_MAX_LINES or len(code) > CODE_MAX_CHARS):
            issues.append(f"A code block is too long; keep it to {CODE_MAX_LINES} lines.")
        sections.append(LessonSection(heading, tuple(paragraphs), tuple(bullets), code))
    if not LESSON_SECTIONS_MIN <= len(sections) <= LESSON_SECTIONS_MAX:
        issues.append(f"The page has {len(sections)} sections; it needs {LESSON_SECTIONS_MIN} to {LESSON_SECTIONS_MAX}.")
    if issues:
        return None, issues
    page = LessonPage(squash(title)[:TITLE_MAX], tuple(sections))
    if not LESSON_WORDS_MIN <= page.words <= LESSON_WORDS_MAX:
        return None, [f"The page is {page.words} words; it needs {LESSON_WORDS_MIN} to {LESSON_WORDS_MAX}."]
    return page, []


def lesson_nodes(page: LessonPage, handle: str) -> list:
    nodes: list = []
    for section in page.sections:
        nodes.append({"tag": "h4", "children": [section.heading]})
        nodes.extend({"tag": "p", "children": [p]} for p in section.paragraphs)
        if section.bullets:
            nodes.append({"tag": "ul", "children": [{"tag": "li", "children": [b]} for b in section.bullets]})
        if section.code:
            nodes.append({"tag": "p", "children": [{"tag": "em", "children": [CODE_LABEL]}]})
            nodes.append({"tag": "pre", "children": [section.code]})
    if page.sources:
        nodes.append({"tag": "h4", "children": ["Sources"]})
        nodes.append({"tag": "ul", "children": [
            {"tag": "li", "children": [{"tag": "a", "attrs": {"href": u}, "children": [u]}]} for u in page.sources]})
    if handle.startswith("@"):
        link = {"tag": "a", "attrs": {"href": f"https://t.me/{handle[1:]}"}, "children": [handle]}
        nodes += [{"tag": "hr"}, {"tag": "p", "children": ["More lessons on ", link]}]
    return nodes


def lesson_html(page: LessonPage, handle: str) -> bytes:
    """The page as one HTML file, attached to the admin preview (no Telegraph call before Approve)."""
    def render(node) -> str:
        if isinstance(node, str):
            return html.escape(node)
        attrs = "".join(f' {k}="{html.escape(v, quote=True)}"' for k, v in (node.get("attrs") or {}).items())
        inner = "".join(render(c) for c in node.get("children") or [])
        return f"<{node['tag']}{attrs}>{inner}</{node['tag']}>" if node["tag"] != "hr" else "<hr>"
    body = "".join(render(n) for n in lesson_nodes(page, handle))
    return (f"<!doctype html><html><head><meta charset=\"utf-8\"><title>{html.escape(page.title)}</title></head>"
            f"<body><h3>{html.escape(page.title)}</h3>{body}</body></html>\n").encode("utf-8")


@dataclass(frozen=True)
class CreatedPage:
    url: str
    path: str
    token: str = field(repr=False)  # kept in memory only: never logged, saved or put in history (PG5)


def create_lesson_page(page: LessonPage, *, handle: str, post=requests.post) -> CreatedPage:
    """Publish the lesson page; the account token is kept so this run can stub the page if the post is not sent."""
    handle_name = re.sub(r"[^0-9A-Za-z]", "", handle) or "Lessons"
    account = _call("createAccount", {"short_name": handle_name[:32], "author_name": "Agentic AI & Gen AI"}, post)
    created = _call(
        "createPage",
        {"access_token": account["access_token"], "title": page.title, "author_name": "Agentic AI & Gen AI",
         "content": json.dumps(lesson_nodes(page, handle)), "return_content": "false"},
        post,
    )
    return CreatedPage(str(created["url"]), str(created["path"]), str(account["access_token"]))


def stub_lesson_page(created: CreatedPage, title: str, post=requests.post) -> None:
    """Telegraph has no delete: the page is edited down to one line. Raises NotesError on failure."""
    _call("editPage", {"access_token": created.token, "path": created.path, "title": title,
                       "content": json.dumps([{"tag": "p", "children": [STUB_TEXT]}]), "return_content": "false"}, post)
