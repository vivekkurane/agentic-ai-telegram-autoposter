"""Drafting LEARN lessons and BUILD steps from a curriculum blueprint plus official material (P1.2a).

The model writes the teaching text; code inserts the title, series, part and level, so the model cannot change
them. Hard rules (never published while they fail): every cited link is in the material AND on this lesson's
official domains; no link already published (except the narrow docs-URL reuse rule); the caption fits 1024
characters with the lesson-page line already reserved; the page has 400 to 700 words. Model-written code is never
run: BUILD captions carry a fixed line saying so, and every code block on a page is labelled "Illustrative: not run".
"""
from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Callable

from .card import CardSpec, parse_card, squash
from .caption import normalize_hashtags
from .curriculum import Curriculum, Lesson, blueprint
from .drafter import MAX_ATTEMPTS, MAX_TOKENS, DraftError, _format_sources, _source_text, allowed_urls, build_system_prompt, request_options
from .jsonutil import extract_json
from .lessons import LessonSources, on_domains
from .notes_page import LessonPage, parse_lesson_page
from .urls import normalize_url
from .validate import CAPTION_MAX_CHARS, check_markup, extract_urls, footer_for, visible_length

log = logging.getLogger(__name__)

PAGE_LINE = "📖 Read the full lesson"  # reserved in the preview; the link is added after Approve (same visible text)
CODE_LINE = "💻 Code is illustrative and was not run. Check it against the official docs."
PROJECT_NOTES_MAX = 3
COMMAND_RE = re.compile(r"`((?:pip|pip3|uv|npm|npx|pnpm|yarn|python|python3|git|curl|docker|langgraph)\b[^`]*)`")

LEARN_SPEC = """REPLY FORMAT: one JSON object with exactly these fields.
{
  "bullets": ["three short lines (max 14 words each): what the reader learns, in order"],
  "exercise": "one task the reader can do in 10 minutes, with what they should see when it works",
  "sources": ["1 or 2 URLs copied exactly from the material; the first is the main official page"],
  "hashtags": ["#AgenticAI", "2 or 3 in total"],
  "card": {"title": "at most 55 characters", "subtitle": "one line, at most 100 characters", "highlight": ["1 to 3 words from the title"],
           "flow": [], "points": [{"head": "at most 28 characters", "body": "at most 90 characters", "icon": "icon_name"}]},
  "page": {"sections": [
    {"heading": "The problem", "paragraphs": ["..."], "bullets": []},
    {"heading": "How it works", "paragraphs": ["..."], "bullets": ["the blueprint concepts, each explained"]},
    {"heading": "Worked example", "paragraphs": ["..."], "code": "short illustrative code, or empty"},
    {"heading": "Common mistakes", "paragraphs": ["..."], "bullets": ["..."]},
    {"heading": "Exercise", "paragraphs": ["the task and the expected result"]}
  ]}
}
The card has 3 to 5 points and no code (code goes only on the page).
Do not write a title, series, part or level: they are added for you. The page needs 400 to 700 words in 4 to 7 sections."""

BUILD_SPEC = """REPLY FORMAT: one JSON object with exactly these fields.
{
  "so_far": "one line: what the project can already do after the earlier steps",
  "change": "one line: what this step adds",
  "steps": ["2 to 4 short steps; put an exact command in backticks only if it is in the material"],
  "expected": "what the reader sees when the step works",
  "mistake": "the most common mistake in this step",
  "sources": ["1 or 2 URLs copied exactly from the material; the first is the main official page"],
  "hashtags": ["#AgenticAI", "2 or 3 in total"],
  "project_notes": ["up to 3 short lines the next step needs to know (files, names, decisions)"],
  "card": {"title": "at most 55 characters", "subtitle": "one line, at most 100 characters", "highlight": ["1 to 3 words from the title"],
           "flow": [], "points": [{"head": "at most 28 characters", "body": "at most 90 characters", "icon": "icon_name"}]},
  "page": {"sections": [
    {"heading": "Where we are", "paragraphs": ["..."]},
    {"heading": "This step", "paragraphs": ["..."], "bullets": ["..."]},
    {"heading": "The code", "paragraphs": ["..."], "code": "illustrative code for this step"},
    {"heading": "Check it works", "paragraphs": ["the expected result"]},
    {"heading": "Common mistakes", "paragraphs": ["..."], "bullets": ["..."]}
  ]}
}
The card has 3 to 5 points and no code (code goes only on the page).
Do not write a title, series, part or level: they are added for you. Code is illustrative: it will not be run.
The page needs 400 to 700 words in 4 to 7 sections."""


@dataclass(frozen=True)
class LessonDraft:
    text: str
    headline: str
    urls: list
    lesson_id: str
    series: str
    part: int
    track: str
    level: str
    subtopics: tuple = ()
    page: LessonPage | None = None
    page_url: str = ""
    reused_urls: tuple = ()
    reused_from: str = ""                 # the lesson that first cited the reused URL (preview label)
    project_notes: tuple = ()
    notes: tuple = ()                     # what the lesson teaches (the weekly cheat sheet reads it)
    try_it: str = ""
    card: CardSpec | None = None
    image: bytes | None = None
    image_source: str = "card"
    image_note: str = ""
    design_meta: dict | None = None       # sanitised design-engine metadata (admin and history only, never the caption)
    affiliate: str = ""
    stub_page: Callable | None = field(default=None, repr=False, compare=False)  # set after the page is made

    def send(self, tg, chat_id: str, reply_markup: dict | None = None) -> int:
        if self.image:
            return tg.send_photo(chat_id, self.image, self.text, reply_markup)
        return tg.send_message(chat_id, self.text, reply_markup)


def _e(text: str) -> str:
    return html.escape(text, quote=False)


def _inline(text: str) -> str:
    """Escaped text with `backticked` parts as <code>."""
    parts = re.split(r"`([^`]+)`", text)
    return "".join(_e(p) if i % 2 == 0 else f"<code>{_e(p)}</code>" for i, p in enumerate(parts))


def _strings(data: dict, key: str) -> list[str]:
    value = data.get(key)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [squash(v) for v in value if isinstance(v, str) and squash(v)]


def channel_name(handle: str) -> str:
    return handle.lstrip("@")


def build_caption(cur: Curriculum, lesson: Lesson, data: dict, handle: str, previous: tuple[str, int] | None) -> str:
    series = cur.get_series(lesson.series)
    level = cur.levels[lesson.level].name
    learn = series.track == "learn"
    sources = _strings(data, "sources")
    tags, _count = normalize_hashtags(data.get("hashtags"))
    lines = [f"{'🎓' if learn else '🧩'} <b>{_e(lesson.title)}</b>"]
    if learn:
        lines.append(f"📘 LEARN · {_e(series.title)} · Part {lesson.part}/{series.parts} · {_e(level)}")
        lines.append(f"🎯 {_e(lesson.objective)}")
        lines.append("")
        lines += [f"• {_inline(b)}" for b in _strings(data, "bullets")]
        lines.append("")
        lines.append(f"✍️ <b>Exercise:</b> {_inline(squash(data.get('exercise')))}")
    else:
        lines.append(f"🛠️ BUILD · {_e(series.title)} · Step {lesson.part}/{series.parts} · {_e(level)}")
        lines.append(f"🧱 <b>So far:</b> {_inline(squash(data.get('so_far')))}")
        lines.append(f"➕ <b>Today:</b> {_inline(squash(data.get('change')))}")
        lines.append("")
        lines += [f"{n}. {_inline(s)}" for n, s in enumerate(_strings(data, "steps"), 1)]
        lines.append(f"✅ <b>Expected:</b> {_inline(squash(data.get('expected')))}")
        lines.append(f"⚠️ <b>Common mistake:</b> {_inline(squash(data.get('mistake')))}")
        lines.append(CODE_LINE)
    if previous:
        label, message = previous
        lines.append(f'⬅️ Previous: <a href="https://t.me/{channel_name(handle)}/{message}">{_e(label)}</a>')
    lines.append(PAGE_LINE)
    if sources:
        lines.append(f'🔗 <a href="{html.escape(sources[0], quote=True)}">Official docs</a>')
    if tags:
        lines.append("\n" + " ".join(tags))
    lines.append("\n" + footer_for(handle))
    return "\n".join(lines)


def add_page_link(caption: str, url: str) -> str:
    """Puts the page URL on the reserved line; the visible text does not change."""
    if PAGE_LINE not in caption:
        raise ValueError("the reserved lesson-page line is missing")
    return caption.replace(PAGE_LINE, f'📖 <a href="{html.escape(url, quote=True)}">Read the full lesson</a>', 1)


def build_user_prompt(cur: Curriculum, lesson: Lesson, material: LessonSources, project_so_far: list[str]) -> str:
    learn = cur.get_series(lesson.series).track == "learn"
    parts = [
        blueprint(cur, lesson.id).prompt_block(),
        "",
        "Write a LEARN lesson." if learn else "Write the next BUILD step of the project.",
        "Use only facts, versions, links and commands from the MATERIAL below. Cite only its URLs.",
    ]
    if not learn:
        parts += ["", "PROJECT SO FAR (notes from the earlier steps):"]
        parts += [f"- {n}" for n in project_so_far] or ["- (this is the first step)"]
    parts += ["", "MATERIAL (official documentation):", _format_sources(material.sources), "", LEARN_SPEC if learn else BUILD_SPEC]
    return "\n".join(parts)


@dataclass
class _Check:
    hard: list = field(default_factory=list)
    soft: list = field(default_factory=list)


def check_reply(cur: Curriculum, lesson: Lesson, data: dict, caption: str, page: LessonPage | None, page_issues: list,
                material: LessonSources, seen: set) -> _Check:
    c = _Check()
    learn = cur.get_series(lesson.series).track == "learn"
    c.hard += check_markup(caption)
    if visible_length(caption) > CAPTION_MAX_CHARS:
        c.hard.append(f"The caption is {visible_length(caption)} characters with the lesson-page line; the limit is "
                      f"{CAPTION_MAX_CHARS}. Shorten the bullets or steps.")
    c.hard += page_issues
    allowed = allowed_urls(material.sources)
    sources = _strings(data, "sources")
    if not sources:
        c.hard.append("Give at least one source URL from the material.")
    if len(sources) > 2:
        c.hard.append("Give at most 2 source URLs.")
    reused, fresh = [], []
    for url in sources:
        key = normalize_url(url)
        if not on_domains(url, lesson.sources):
            c.hard.append(f"Link is not on this lesson's official domains ({', '.join(lesson.sources)}): {url}")
        elif key not in allowed:
            c.hard.append(f"Link not found in the material: {url}. Use only provided URLs.")
        elif key in seen and key not in material.reusable:
            c.hard.append(f"Already published: {url}. Choose a different page.")
        elif key in seen:
            reused.append(url)
        else:
            fresh.append(url)
    if len(reused) > 1:
        c.hard.append("Cite at most one page that was already used in this series.")
    if reused and material.unseen and not fresh:
        c.hard.append("Also cite the new official page from the material.")
    page_text = " ".join(" ".join((s.heading, *s.paragraphs, *s.bullets, s.code)) for s in page.sections) if page else ""
    for url in set(extract_urls(caption)) | {u.rstrip(".,;)") for u in re.findall(r"https?://\S+", page_text)}:
        host = normalize_url(url).split("/", 1)[0]
        if host in ("t.me", "telegra.ph"):
            continue
        if not on_domains(url, lesson.sources) or normalize_url(url) not in allowed:
            c.hard.append(f"Link not allowed (only this lesson's official pages from the material): {url}")
    if learn:
        if len(_strings(data, "bullets")) != 3:
            c.soft.append("Give exactly 3 bullets.")
        if not squash(data.get("exercise")):
            c.hard.append("The exercise is missing.")
    else:
        steps = _strings(data, "steps")
        if not 2 <= len(steps) <= 4:
            c.soft.append("Give 2 to 4 steps.")
        for name in ("so_far", "change", "expected", "mistake"):
            if not squash(data.get(name)):
                c.hard.append(f"'{name}' is missing.")
        if len(_strings(data, "project_notes")) > PROJECT_NOTES_MAX:
            c.soft.append(f"Give at most {PROJECT_NOTES_MAX} project notes.")
    source_text = _source_text(material.sources)
    for command in COMMAND_RE.findall(caption.replace("<code>", "`").replace("</code>", "`")):
        if re.sub(r"\s+", " ", html.unescape(command)).strip().lower() not in source_text:
            c.soft.append(f"The command `{command}` is not in the material; copy it exactly or describe the step instead.")
    _tags, count = normalize_hashtags(data.get("hashtags"))
    if not 2 <= count <= 3:
        c.soft.append(f"Give 2 or 3 hashtags, not {count}.")
    return c


def draft_lesson(client, *, model: str, handle: str, cur: Curriculum, lesson: Lesson, material: LessonSources,
                 seen: set, previous: tuple[str, int] | None, project_so_far: list[str]) -> LessonDraft:
    series = cur.get_series(lesson.series)
    system = build_system_prompt(handle)
    messages: list[dict] = [{"role": "user", "content": build_user_prompt(cur, lesson, material, project_so_far)}]
    last = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = client.messages.create(model=model, max_tokens=MAX_TOKENS, system=system, messages=messages,
                                          **request_options(model))
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        try:
            data = extract_json(raw)
        except ValueError as exc:
            last = _Check(hard=[f"Reply was not usable JSON ({exc})."])
            messages = messages[:1]
            continue
        page, page_issues = parse_lesson_page(data.get("page"), lesson.title)
        caption = build_caption(cur, lesson, data, handle, previous)
        check = check_reply(cur, lesson, data, caption, page, page_issues, material, seen)
        if getattr(response, "stop_reason", None) == "max_tokens":
            check.hard.append("Reply was cut off at the token limit.")
        card, card_issues = parse_card(data.get("card"))
        check.soft += card_issues
        last = check
        issues = check.hard + check.soft
        if not issues or (attempt == MAX_ATTEMPTS and not check.hard):
            if issues:
                log.warning("Publishing the lesson with unresolved style issues: %s", " | ".join(check.soft))
            sources = _strings(data, "sources")
            reused = tuple(u for u in sources if normalize_url(u) in seen)
            page = replace(page, sources=tuple(sources))
            return LessonDraft(
                text=caption, headline=lesson.title, urls=sources, lesson_id=lesson.id, series=series.id,
                part=lesson.part, track=series.track, level=lesson.level, subtopics=tuple(lesson.subtopics),
                page=page, reused_urls=reused,
                reused_from=material.reusable.get(normalize_url(reused[0]), "") if reused else "",
                project_notes=tuple(_strings(data, "project_notes")[:PROJECT_NOTES_MAX]) if series.track == "build" else (),
                notes=tuple(_strings(data, "bullets") or _strings(data, "steps")),
                card=replace(card, code=()) if card else None,  # code appears only on the page, labelled
            )
        log.warning("Lesson draft attempt %d issues: %s", attempt, " | ".join(issues))
        if attempt < MAX_ATTEMPTS:
            messages = messages[:1] + [
                {"role": "assistant", "content": raw.strip() or "(empty)"},
                {"role": "user", "content": "Fix these problems and reply with the complete corrected JSON only:\n- "
                 + "\n- ".join(issues)},
            ]
    raise DraftError("Lesson draft failed validation: " + " | ".join(last.hard if last else ["no reply"]))
