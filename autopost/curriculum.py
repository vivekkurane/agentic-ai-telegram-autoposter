"""The channel's learning curriculum: levels, topic categories, learning paths and numbered series of lessons.

P1.1 is read-only planning. Nothing that posts reads this module: only `python main.py --curriculum-report` does.
It loads `curriculum.json`, checks it strictly, works out each series' progress from `history.json` (entries that
carry a `lesson_id`, which only P1.2 will write), tags posts with curriculum subtopics to spot repeated topics, and
shows the weekly plan. Runs choose their post type through `autopost/schedule.py`, which uses the plan only once
`weekly_plan.status` is "live" (P1.2c); until then the legacy table in `autopost/pillars.py` stays in effect.

Lesson order: within a series, part N needs part N-1. A lesson may also list prerequisites anywhere in the curriculum,
including other series and other paths. Prerequisites never point forward in their own series, never point to a
harder level, and never form a cycle.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from typing import Iterable

from .pillars import PILLARS, to_ist

DEFAULT_PATH = "curriculum.json"
VERSION = 1

# Text limits: lesson fields end up in captions, cards and the writer's prompt, so they stay short.
LIMITS = {"title": 60, "problem": 160, "objective": 140, "outcome": 160, "concept": 80, "mistake": 120}
COUNTS = {"concepts": (2, 6), "mistakes": (1, 3), "subtopics": (1, 3), "sources": (1, 4)}
BLUEPRINT_MAX_CHARS = 1800
# weekly_plan.status (G31): "proposed" until P1.2c switches it on. Real lesson and build runs need "live" (D6).
PROPOSED, LIVE = "proposed", "live"
PLAN_STATUSES = (PROPOSED, LIVE)

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
# Pillars that revise the week's lessons on purpose (the same list poll.recent_posts leaves out of "lessons").
RECAP_PILLARS = frozenset({"cheatsheet", "interview", "studynotes", "poll"})
REPORT_WINDOWS = (7, 30)
REPEAT_MIN_POSTS = 2  # a subtopic with this many published posts in one window is shown as repeated
REPEAT_MIN_BY_WINDOW = {7: REPEAT_MIN_POSTS, 30: 4}  # review m7: 2 is noisy over 30 days (P1.2b)
SATURATION_DAYS = 7  # P1.2b: a subtopic with SATURATION_MIN_NEW or more new (non-recap) posts in this window is saturated
SATURATION_MIN_NEW = 2
NEW_POSTS_PER_WEEK = 2  # proposed limit: more new (non-recap) posts than this on one subtopic in 7 days is too many
MAX_TOPIC_LINES = 15

ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")
DOMAIN_RE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$")

ACTIVE, QUEUED, BLOCKED, COMPLETED = "active", "queued", "blocked", "completed"


class CurriculumError(ValueError):
    """The curriculum file is missing a field, has a wrong value, or its lessons cannot be taught in any order."""


@dataclass(frozen=True)
class Level:
    id: str
    name: str
    rank: int


@dataclass(frozen=True)
class Subtopic:
    id: str
    name: str
    category: str
    keywords: tuple[str, ...]
    # One entry per keyword: the patterns that must all match inside one piece of text (headline, or one note).
    patterns: tuple[tuple[re.Pattern, ...], ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True)
class Category:
    id: str
    name: str
    subtopics: tuple[str, ...]


@dataclass(frozen=True)
class Lesson:
    id: str
    series: str
    part: int
    title: str
    level: str
    subtopics: tuple[str, ...]
    problem: str
    objective: str
    outcome: str
    concepts: tuple[str, ...]
    mistakes: tuple[str, ...]
    prerequisites: tuple[str, ...]
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Series:
    id: str
    title: str
    track: str
    path: str
    lessons: tuple[Lesson, ...]

    @property
    def parts(self) -> int:
        return len(self.lessons)


@dataclass(frozen=True)
class Path:
    id: str
    name: str
    series: tuple[str, ...]


@dataclass(frozen=True)
class WeeklyPlan:
    status: str
    slots: tuple[str, ...]
    formats: dict
    days: dict
    target_mix: dict
    outside_mix: tuple[str, ...]

    def counts(self) -> dict[str, int]:
        """Posts per week for each category, from the day table."""
        counts: dict[str, int] = {}
        for day in DAYS:
            for key in self.days[day]:
                category = self.formats[key]["category"]
                counts[category] = counts.get(category, 0) + 1
        return counts

    def mix_total(self) -> int:
        return sum(n for category, n in self.counts().items() if category not in self.outside_mix)


@dataclass(frozen=True)
class Curriculum:
    version: int
    levels: dict
    tracks: dict
    categories: dict
    subtopics: dict
    paths: tuple[Path, ...]
    series: tuple[Series, ...]
    lessons: dict
    weekly_plan: WeeklyPlan

    @property
    def lesson_count(self) -> int:
        return sum(s.parts for s in self.series)

    def get_series(self, series_id: str) -> Series:
        for series in self.series:
            if series.id == series_id:
                return series
        raise KeyError(series_id)

    def requirements(self, lesson_id: str) -> tuple[str, ...]:
        """Everything a lesson needs first: the previous part of its own series, then its listed prerequisites."""
        lesson = self.lessons[lesson_id]
        needed: list[str] = []
        if lesson.part > 1:
            needed.append(self.get_series(lesson.series).lessons[lesson.part - 2].id)
        needed += [p for p in lesson.prerequisites if p not in needed]
        return tuple(needed)

    def all_requirements(self, lesson_id: str) -> tuple[str, ...]:
        """Everything a lesson depends on, transitively (selection rule 4), nearest first, each once."""
        seen: list[str] = []
        todo = list(self.requirements(lesson_id))
        while todo:
            needed = todo.pop(0)
            if needed not in seen:
                seen.append(needed)
                todo.extend(self.requirements(needed))
        return tuple(seen)

    @property
    def live(self) -> bool:
        return self.weekly_plan.status == LIVE

    def level_span(self, series: Series) -> str:
        ranks = sorted({self.levels[lesson.level].rank for lesson in series.lessons})
        names = {level.rank: level.name for level in self.levels.values()}
        return names[ranks[0]] if len(ranks) == 1 else f"{names[ranks[0]]} to {names[ranks[-1]]}"


# ----- loading and validation ---------------------------------------------------------------------------------------


def load(path: str = DEFAULT_PATH) -> Curriculum:
    """Read and check the curriculum file. Raises CurriculumError (or OSError when the file is missing)."""
    with open(path, encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except json.JSONDecodeError as exc:
            raise CurriculumError(f"{path} is not valid JSON: {exc}") from exc
    return parse(data)


def _need(obj, key: str, kind, where: str):
    if not isinstance(obj, dict):
        raise CurriculumError(f"{where}: expected an object")
    if key not in obj:
        raise CurriculumError(f"{where}: missing '{key}'")
    value = obj[key]
    if kind is int and isinstance(value, bool) or not isinstance(value, kind):
        raise CurriculumError(f"{where}: '{key}' must be {getattr(kind, '__name__', kind)}")
    return value


def _text(obj, key: str, where: str, limit: int | None = None) -> str:
    value = _need(obj, key, str, where).strip()
    if not value:
        raise CurriculumError(f"{where}: '{key}' is empty")
    if limit and len(value) > limit:
        raise CurriculumError(f"{where}: '{key}' is {len(value)} characters; the limit is {limit}")
    return value


def _id(obj, where: str) -> str:
    value = _text(obj, "id", where)
    if not ID_RE.match(value):
        raise CurriculumError(f"{where}: id {value!r} must be lowercase letters, digits and hyphens")
    return value


def _texts(obj, key: str, where: str, limit: int, count: tuple[int, int] | None = None) -> tuple[str, ...]:
    values = _need(obj, key, list, where)
    if count and not count[0] <= len(values) <= count[1]:
        raise CurriculumError(f"{where}: '{key}' needs {count[0]} to {count[1]} items, has {len(values)}")
    out = []
    for i, value in enumerate(values, 1):
        if not isinstance(value, str) or not value.strip():
            raise CurriculumError(f"{where}: '{key}' item {i} must be non-empty text")
        if len(value.strip()) > limit:
            raise CurriculumError(f"{where}: '{key}' item {i} is {len(value.strip())} characters; the limit is {limit}")
        out.append(value.strip())
    return tuple(out)


def _unique(ids: Iterable[str], what: str) -> None:
    seen: set[str] = set()
    for value in ids:
        if value in seen:
            raise CurriculumError(f"duplicate {what} id {value!r}")
        seen.add(value)


def _term_pattern(term: str) -> re.Pattern:
    """A keyword term as a whole-word pattern: spaces and hyphens are interchangeable, a plural 's' is allowed,
    and a trailing '*' makes it a prefix ('evaluat*' matches evaluate, evaluating, evaluation)."""
    prefix = term.endswith("*")
    word = term[:-1] if prefix else term
    body = r"[\s-]+".join(re.escape(piece) for piece in re.split(r"[\s-]+", word) if piece)
    tail = r"[a-z0-9]*" if prefix else r"(?:s|es)?"
    return re.compile(rf"(?<![a-z0-9]){body}{tail}(?![a-z0-9])", re.IGNORECASE)


def _keyword_patterns(keyword: str, where: str) -> tuple[re.Pattern, ...]:
    """'rag + evaluat*' means both terms must appear in the same piece of text."""
    terms = [t.strip() for t in keyword.split(" + ")]
    if not keyword.strip() or any(not t or t == "*" or "*" in t[:-1] or "+" in t for t in terms):
        raise CurriculumError(f"{where}: keyword {keyword!r} is not valid (terms joined by ' + ', '*' only at the end)")
    return tuple(_term_pattern(t) for t in terms)


def parse(data: dict) -> Curriculum:
    if not isinstance(data, dict):
        raise CurriculumError("the curriculum must be a JSON object")
    version = _need(data, "version", int, "curriculum")
    if version != VERSION:
        raise CurriculumError(f"curriculum: version {version} is not supported (expected {VERSION})")

    levels: dict[str, Level] = {}
    for i, raw in enumerate(_need(data, "levels", list, "curriculum"), 1):
        where = f"levels[{i}]"
        level = Level(_id(raw, where), _text(raw, "name", where), _need(raw, "rank", int, where))
        if level.id in levels:
            raise CurriculumError(f"duplicate level id {level.id!r}")
        levels[level.id] = level
    if not levels:
        raise CurriculumError("curriculum: 'levels' is empty")
    _unique((str(level.rank) for level in levels.values()), "level rank")

    tracks: dict[str, str] = {}
    for i, raw in enumerate(_need(data, "tracks", list, "curriculum"), 1):
        where = f"tracks[{i}]"
        track_id = _id(raw, where)
        if track_id in tracks:
            raise CurriculumError(f"duplicate track id {track_id!r}")
        tracks[track_id] = _text(raw, "name", where)
    if not tracks:
        raise CurriculumError("curriculum: 'tracks' is empty")

    categories: dict[str, Category] = {}
    subtopics: dict[str, Subtopic] = {}
    for i, raw in enumerate(_need(data, "categories", list, "curriculum"), 1):
        where = f"categories[{i}]"
        category_id = _id(raw, where)
        if category_id in categories:
            raise CurriculumError(f"duplicate category id {category_id!r}")
        ids = []
        for j, sub in enumerate(_need(raw, "subtopics", list, where), 1):
            sub_where = f"{where} ({category_id}) subtopics[{j}]"
            sub_id = _id(sub, sub_where)
            if sub_id in subtopics:
                raise CurriculumError(f"duplicate subtopic id {sub_id!r}")
            keywords = _texts(sub, "keywords", sub_where, 60, (1, 20))
            patterns = tuple(_keyword_patterns(k.lower(), sub_where) for k in keywords)
            subtopics[sub_id] = Subtopic(sub_id, _text(sub, "name", sub_where), category_id, keywords, patterns)
            ids.append(sub_id)
        if not ids:
            raise CurriculumError(f"{where}: category {category_id!r} has no subtopics")
        categories[category_id] = Category(category_id, _text(raw, "name", where), tuple(ids))

    paths: list[Path] = []
    path_of: dict[str, str] = {}
    for i, raw in enumerate(_need(data, "paths", list, "curriculum"), 1):
        where = f"paths[{i}]"
        path_id = _text(raw, "id", where)
        members = _texts(raw, "series", where, 40, (1, 20))
        for series_id in members:
            if series_id in path_of:
                raise CurriculumError(f"{where}: series {series_id!r} is already in path {path_of[series_id]!r}")
            path_of[series_id] = path_id
        paths.append(Path(path_id, _text(raw, "name", where), members))
    _unique((p.id for p in paths), "path")

    series_list: list[Series] = []
    lessons: dict[str, Lesson] = {}
    for i, raw in enumerate(_need(data, "series", list, "curriculum"), 1):
        where = f"series[{i}]"
        series_id = _id(raw, where)
        where = f"series {series_id!r}"
        if any(s.id == series_id for s in series_list):
            raise CurriculumError(f"duplicate series id {series_id!r}")
        track = _text(raw, "track", where)
        if track not in tracks:
            raise CurriculumError(f"{where}: unknown track {track!r}")
        if series_id not in path_of:
            raise CurriculumError(f"{where}: is not in any learning path")
        raw_lessons = _need(raw, "lessons", list, where)
        if not raw_lessons:
            raise CurriculumError(f"{where}: has no lessons")
        series_lessons = []
        for part, lesson_raw in enumerate(raw_lessons, 1):
            lesson = _parse_lesson(lesson_raw, series_id, part, levels, subtopics)
            if lesson.id in lessons:
                raise CurriculumError(f"duplicate lesson id {lesson.id!r}")
            lessons[lesson.id] = lesson
            series_lessons.append(lesson)
        series_list.append(Series(series_id, _text(raw, "title", where, 70), track, path_of[series_id], tuple(series_lessons)))

    known_series = {s.id for s in series_list}
    for path in paths:
        for series_id in path.series:
            if series_id not in known_series:
                raise CurriculumError(f"path {path.id!r}: unknown series {series_id!r}")

    curriculum = Curriculum(
        version=version, levels=levels, tracks=tracks, categories=categories, subtopics=subtopics,
        paths=tuple(paths), series=tuple(series_list), lessons=lessons,
        weekly_plan=_parse_plan(_need(data, "weekly_plan", dict, "curriculum"), tracks),
    )
    _check_prerequisites(curriculum)
    return curriculum


def _parse_lesson(raw, series_id: str, part: int, levels: dict, subtopics: dict) -> Lesson:
    where = f"series {series_id!r} lesson {part}"
    lesson_id = _id(raw, where)
    expected = f"{series_id}-{part:02d}"
    if lesson_id != expected:
        raise CurriculumError(f"{where}: id {lesson_id!r} should be {expected!r} (lessons are numbered in order)")
    where = f"lesson {lesson_id!r}"
    stated = _need(raw, "part", int, where)
    if stated != part:
        raise CurriculumError(f"{where}: 'part' is {stated} but the lesson is number {part} in its series")
    level = _text(raw, "level", where)
    if level not in levels:
        raise CurriculumError(f"{where}: unknown level {level!r}")
    topics = _texts(raw, "subtopics", where, 40, COUNTS["subtopics"])
    for topic in topics:
        if topic not in subtopics:
            raise CurriculumError(f"{where}: unknown subtopic {topic!r}")
    prerequisites = _texts(raw, "prerequisites", where, 40, (0, 6))
    if len(set(prerequisites)) != len(prerequisites):
        raise CurriculumError(f"{where}: a prerequisite is listed twice")
    sources = _texts(raw, "sources", where, 80, COUNTS["sources"])
    for source in sources:
        if not DOMAIN_RE.match(source):
            raise CurriculumError(f"{where}: source {source!r} must be a bare domain such as docs.example.com")
    return Lesson(
        id=lesson_id, series=series_id, part=part,
        title=_text(raw, "title", where, LIMITS["title"]),
        level=level, subtopics=topics,
        problem=_text(raw, "problem", where, LIMITS["problem"]),
        objective=_text(raw, "objective", where, LIMITS["objective"]),
        outcome=_text(raw, "outcome", where, LIMITS["outcome"]),
        concepts=_texts(raw, "concepts", where, LIMITS["concept"], COUNTS["concepts"]),
        mistakes=_texts(raw, "mistakes", where, LIMITS["mistake"], COUNTS["mistakes"]),
        prerequisites=prerequisites, sources=sources,
    )


def _check_prerequisites(curriculum: Curriculum) -> None:
    for lesson in curriculum.lessons.values():
        where = f"lesson {lesson.id!r}"
        for prereq in lesson.prerequisites:
            if prereq == lesson.id:
                raise CurriculumError(f"{where}: lists itself as a prerequisite")
            other = curriculum.lessons.get(prereq)
            if other is None:
                raise CurriculumError(f"{where}: unknown prerequisite {prereq!r}")
            if other.series == lesson.series and other.part > lesson.part:
                raise CurriculumError(f"{where}: prerequisite {prereq!r} comes later in the same series")
        rank = curriculum.levels[lesson.level].rank
        for needed in curriculum.requirements(lesson.id):
            other = curriculum.lessons[needed]
            if curriculum.levels[other.level].rank > rank:
                raise CurriculumError(
                    f"{where} ({lesson.level}) needs {needed!r}, which is harder ({other.level})"
                    + (" and comes before it in the series" if other.series == lesson.series else "")
                )
    cycle = _find_cycle(curriculum)
    if cycle:
        raise CurriculumError("prerequisite cycle: " + " -> ".join(cycle) + " (no lesson in it could ever be taught)")


def _find_cycle(curriculum: Curriculum) -> list[str]:
    """Depth-first search over 'needs' edges (previous part and listed prerequisites). Returns one cycle, or []."""
    state: dict[str, int] = {}  # 1 = on the current path, 2 = finished
    stack: list[str] = []

    def visit(lesson_id: str) -> list[str]:
        state[lesson_id] = 1
        stack.append(lesson_id)
        for needed in curriculum.requirements(lesson_id):
            if state.get(needed) == 1:
                return stack[stack.index(needed):] + [needed]
            if needed not in state:
                found = visit(needed)
                if found:
                    return found
        stack.pop()
        state[lesson_id] = 2
        return []

    for lesson_id in curriculum.lessons:
        if lesson_id not in state:
            found = visit(lesson_id)
            if found:
                return found
    return []


def _parse_plan(raw: dict, tracks: dict) -> WeeklyPlan:
    where = "weekly_plan"
    slots = _texts(raw, "slots", where, 10, (1, 6))
    formats = _need(raw, "formats", dict, where)
    for key, spec in formats.items():
        if not isinstance(key, str) or not key.strip():
            raise CurriculumError(f"{where}: format name {key!r} must be non-empty text")
        spec_where = f"{where} format {key!r}"
        _text(spec, "name", spec_where)
        _text(spec, "category", spec_where)
        pillar, track = spec.get("pillar"), spec.get("track")
        if (pillar is None) == (track is None):
            raise CurriculumError(f"{spec_where}: needs exactly one of 'pillar' (an existing post type) or 'track'")
        for name, value in (("pillar", pillar), ("track", track)):
            if value is not None and not isinstance(value, str):
                raise CurriculumError(f"{spec_where}: '{name}' must be text, not {type(value).__name__}")
        if pillar is not None and pillar not in PILLARS:
            raise CurriculumError(f"{spec_where}: unknown pillar {pillar!r}")
        if track is not None and track not in tracks:
            raise CurriculumError(f"{spec_where}: unknown track {track!r}")
    days = _need(raw, "days", dict, where)
    if set(days) != set(DAYS):
        raise CurriculumError(f"{where}: 'days' must name each day from monday to sunday exactly once")
    for day in DAYS:
        entries = days[day]
        if not isinstance(entries, list) or len(entries) != len(slots):
            raise CurriculumError(f"{where}: {day} needs one format per slot ({len(slots)})")
        for key in entries:
            if not isinstance(key, str):
                raise CurriculumError(f"{where}: {day} entries must be format names (text), not {type(key).__name__}")
            if key not in formats:
                raise CurriculumError(f"{where}: {day} uses unknown format {key!r}")
    target = _need(raw, "target_mix", dict, where)
    if any(not isinstance(k, str) or not k.strip() for k in target):
        raise CurriculumError(f"{where}: every 'target_mix' category must be non-empty text")
    if any(not isinstance(v, int) or isinstance(v, bool) or v <= 0 for v in target.values()):
        raise CurriculumError(f"{where}: every 'target_mix' share must be a positive whole percentage")
    if sum(target.values()) != 100:
        raise CurriculumError(f"{where}: 'target_mix' adds up to {sum(target.values())}%, not 100%")
    outside = _texts(raw, "outside_mix", where, 40, (0, 10))
    status = _text(raw, "status", where)
    if status not in PLAN_STATUSES:
        raise CurriculumError(f"{where}: 'status' must be one of {', '.join(PLAN_STATUSES)}, not {status!r}")
    plan = WeeklyPlan(status, slots, formats, days, target, outside)

    counts = plan.counts()
    for category in counts:
        if category not in target and category not in outside:
            raise CurriculumError(f"{where}: category {category!r} is neither in 'target_mix' nor in 'outside_mix'")
    total = plan.mix_total()
    for category, share in target.items():
        count = counts.get(category, 0)
        if Fraction(count * 100, total or 1) != share:
            raise CurriculumError(
                f"{where}: the days give {category} {count} of {total} posts ({float(Fraction(count * 100, total or 1)):.1f}%), "
                f"but the target is {share}%"
            )
    return plan


# ----- progress -------------------------------------------------------------------------------------------------------


def published_lessons(history: list[dict]) -> set[str]:
    """Lesson IDs of published curriculum posts. Skipped and expired drafts were never seen, so they do not count."""
    return {
        str(entry["lesson_id"]) for entry in history
        if isinstance(entry, dict) and entry.get("lesson_id") and entry.get("status") == "published"
    }


def unknown_lessons(curriculum: Curriculum, history: list[dict]) -> list[str]:
    """Lesson IDs in history that the curriculum no longer has (renamed or removed)."""
    return sorted(published_lessons(history) - set(curriculum.lessons))


@dataclass(frozen=True)
class SeriesState:
    series: Series
    status: str  # active, queued, blocked or completed
    done: int
    next: Lesson | None  # the next lesson to teach (None when completed)
    missing: tuple[str, ...] = ()  # what the next lesson still needs (only when blocked)


def series_states(curriculum: Curriculum, history: list[dict]) -> list[SeriesState]:
    """Every series' status, in curriculum order.

    The next lesson of a series is its first unpublished part. If that lesson still needs a lesson from elsewhere,
    the series is blocked. Of the series that are ready, each track has one active series: the first one already in
    progress, or else the first one in curriculum order. The other ready series are queued.
    """
    done_ids = published_lessons(history)
    raw: list[tuple[Series, int, Lesson | None, tuple[str, ...]]] = []
    for series in curriculum.series:
        done = sum(1 for lesson in series.lessons if lesson.id in done_ids)
        upcoming = next((lesson for lesson in series.lessons if lesson.id not in done_ids), None)
        missing = tuple(r for r in curriculum.requirements(upcoming.id) if r not in done_ids) if upcoming else ()
        raw.append((series, done, upcoming, missing))

    active: dict[str, str] = {}
    for track in curriculum.tracks:
        ready = [(s, done) for s, done, upcoming, missing in raw if s.track == track and upcoming and not missing]
        started = [s for s, done in ready if done]
        if ready:
            active[track] = (started[0] if started else ready[0][0]).id

    states = []
    for series, done, upcoming, missing in raw:
        if upcoming is None:
            status = COMPLETED
        elif missing:
            status = BLOCKED
        else:
            status = ACTIVE if active.get(series.track) == series.id else QUEUED
        states.append(SeriesState(series, status, done, upcoming, missing if status == BLOCKED else ()))
    return states


def next_lesson(curriculum: Curriculum, series_id: str, history: list[dict]) -> Lesson | None:
    """The next lesson of a series if it can be taught now; None when the series is completed or blocked."""
    for state in series_states(curriculum, history):
        if state.series.id == series_id:
            return None if state.status in (BLOCKED, COMPLETED) else state.next
    raise KeyError(series_id)


# ----- topics and repetition ------------------------------------------------------------------------------------------


def tag_texts(curriculum: Curriculum, texts: Iterable[str]) -> set[str]:
    """Subtopic IDs whose keywords match. Every term of a keyword must appear in the same piece of text."""
    pieces = [t for t in texts if isinstance(t, str) and t.strip()]
    found: set[str] = set()
    for subtopic in curriculum.subtopics.values():
        if any(all(p.search(piece) for p in patterns) for patterns in subtopic.patterns for piece in pieces):
            found.add(subtopic.id)
    return found


def entry_subtopics(curriculum: Curriculum, entry: dict) -> set[str]:
    """A history entry's subtopics: the ones it records (lesson posts, from P1.2) or else keyword matches on its
    headline, notes and try-it line. Keyword tags are approximate and only feed this report."""
    recorded = entry.get("subtopics")
    if isinstance(recorded, list) and recorded:
        return {t for t in recorded if t in curriculum.subtopics}
    notes = entry.get("notes") if isinstance(entry.get("notes"), list) else []
    return tag_texts(curriculum, [entry.get("headline", ""), *notes, entry.get("try_it", "")])


@dataclass(frozen=True)
class Coverage:
    days: int  # the window asked for
    covered_days: int  # how many of those days the history actually reaches back to
    published: int  # published posts inside the window

    @property
    def preliminary(self) -> bool:
        return self.covered_days < self.days


@dataclass(frozen=True)
class TopicCount:
    subtopic: str
    new: int = 0  # published posts that are not recaps
    recap: int = 0  # published cheat sheets, interview sets, study notes and polls
    skipped: int = 0  # drafts you skipped (never in the channel)

    @property
    def published(self) -> int:
        return self.new + self.recap


def _entry_date(entry: dict) -> date | None:
    try:
        return date.fromisoformat(str(entry.get("date", "")))
    except ValueError:
        return None


def _window(history: list[dict], now: datetime, days: int) -> list[dict]:
    today = to_ist(now).date()
    start = today - timedelta(days=days - 1)
    return [e for e in history if isinstance(e, dict) and (d := _entry_date(e)) is not None and start <= d <= today]


def coverage(history: list[dict], now: datetime, days: int) -> Coverage:
    today = to_ist(now).date()
    dates = [d for e in history if isinstance(e, dict) and (d := _entry_date(e)) is not None and d <= today]
    if not dates:
        return Coverage(days, 0, 0)
    first = max(min(dates), today - timedelta(days=days - 1))
    published = sum(1 for e in _window(history, now, days) if e.get("status") == "published")
    return Coverage(days, min(days, (today - first).days + 1), published)


def topic_counts(curriculum: Curriculum, history: list[dict], now: datetime, days: int) -> dict[str, TopicCount]:
    counts: dict[str, dict[str, int]] = {}
    for entry in _window(history, now, days):
        status = entry.get("status")
        if status == "published":
            column = "recap" if entry.get("pillar") in RECAP_PILLARS else "new"
        elif status == "skipped":
            column = "skipped"
        else:
            continue
        for subtopic in entry_subtopics(curriculum, entry):
            counts.setdefault(subtopic, {"new": 0, "recap": 0, "skipped": 0})[column] += 1
    return {sid: TopicCount(sid, **c) for sid, c in counts.items()}


def repeats(curriculum: Curriculum, history: list[dict], now: datetime, days: int = 7, min_posts: int = REPEAT_MIN_POSTS) -> list[TopicCount]:
    """Subtopics with at least `min_posts` published posts in the window, most repeated first."""
    found = [c for c in topic_counts(curriculum, history, now, days).values() if c.published >= min_posts]
    return sorted(found, key=lambda c: (-c.published, -c.new, c.subtopic))


def saturated(curriculum: Curriculum, history: list[dict], now: datetime) -> list[TopicCount]:
    """P1.2b: subtopics with 2 or more published non-recap posts (lesson and build posts included) in 7 days.

    News and tool posts are asked to avoid them. Recaps revise on purpose, so they never count here.
    """
    found = [c for c in topic_counts(curriculum, history, now, SATURATION_DAYS).values() if c.new >= SATURATION_MIN_NEW]
    return sorted(found, key=lambda c: (-c.new, c.subtopic))


def matching(curriculum: Curriculum, subtopic_ids: Iterable[str], texts: Iterable[str]) -> list[str]:
    """Which of the given subtopics a draft's texts match, by the same keyword rules as the report."""
    pieces = [t for t in texts if isinstance(t, str) and t.strip()]
    hits = []
    for sid in subtopic_ids:
        subtopic = curriculum.subtopics.get(sid)
        if subtopic and any(all(p.search(piece) for p in patterns) for patterns in subtopic.patterns for piece in pieces):
            hits.append(sid)
    return hits


def untagged(curriculum: Curriculum, history: list[dict], now: datetime, days: int) -> int:
    """Published posts in the window that match no subtopic (a sign the keywords need tuning)."""
    return sum(
        1 for e in _window(history, now, days) if e.get("status") == "published" and not entry_subtopics(curriculum, e)
    )


# ----- blueprint (built for P1.2; nothing uses it yet) ----------------------------------------------------------------


@dataclass(frozen=True)
class Blueprint:
    lesson_id: str
    series_title: str
    track: str
    part: int
    parts: int
    level: str
    category: str
    subtopics: tuple[str, ...]
    title: str
    problem: str
    objective: str
    outcome: str
    concepts: tuple[str, ...]
    mistakes: tuple[str, ...]
    builds_on: tuple[str, ...]
    sources: tuple[str, ...]

    def prompt_block(self) -> str:
        """The lesson brief as the writer will receive it in P1.2, in place of a pillar's fixed angle."""
        lines = [
            "LESSON BLUEPRINT",
            f"Series: {self.series_title}, part {self.part} of {self.parts} ({self.track} track)",
            f"Level: {self.level}",
            f"Topic: {self.category}: {', '.join(self.subtopics)}",
            f"Lesson: {self.title}",
            f"Reader's problem: {self.problem}",
            f"Objective (after this the reader can): {self.objective}",
            f"Outcome: {self.outcome}",
            "Must cover:",
            *[f"- {c}" for c in self.concepts],
            "Warn about:",
            *[f"- {m}" for m in self.mistakes],
            "Builds on: " + ("; ".join(self.builds_on) if self.builds_on else "nothing (a starting lesson)"),
            "Take facts, versions and commands only from current official sources such as: " + ", ".join(self.sources),
        ]
        return "\n".join(lines)


def blueprint(curriculum: Curriculum, lesson_id: str) -> Blueprint:
    lesson = curriculum.lessons[lesson_id]
    series = curriculum.get_series(lesson.series)
    first = curriculum.subtopics[lesson.subtopics[0]]
    return Blueprint(
        lesson_id=lesson.id, series_title=series.title, track=curriculum.tracks[series.track],
        part=lesson.part, parts=series.parts, level=curriculum.levels[lesson.level].name,
        category=curriculum.categories[first.category].name,
        subtopics=tuple(curriculum.subtopics[t].name for t in lesson.subtopics),
        title=lesson.title, problem=lesson.problem, objective=lesson.objective, outcome=lesson.outcome,
        concepts=lesson.concepts, mistakes=lesson.mistakes,
        builds_on=tuple(f"{r} {curriculum.lessons[r].title}" for r in curriculum.requirements(lesson.id)),
        sources=lesson.sources,
    )


# ----- report ---------------------------------------------------------------------------------------------------------


def _topic_name(curriculum: Curriculum, subtopic_id: str) -> str:
    return f"{curriculum.subtopics[subtopic_id].category}/{subtopic_id}"


def _series_line(curriculum: Curriculum, state: SeriesState) -> list[str]:
    series = state.series
    head = f"    {series.id:<14} {series.title} ({curriculum.level_span(series)}, path {series.path}): {state.done}/{series.parts}"
    if state.status in (ACTIVE, QUEUED) and state.next:
        return [head, f"        next: {state.next.id} {state.next.title}"]
    if state.status == BLOCKED and state.next:
        waits = ", ".join(f"{m} ({curriculum.lessons[m].title})" for m in state.missing)
        return [head, f"        next: {state.next.id}, waiting for {waits}"]
    return [head]


def report(curriculum: Curriculum, history: list[dict], now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    states = series_states(curriculum, history)
    done_ids = published_lessons(history) & set(curriculum.lessons)
    by_track = {t: [s for s in curriculum.series if s.track == t] for t in curriculum.tracks}
    level_counts = {
        level.name: sum(1 for lesson in curriculum.lessons.values() if lesson.level == level.id)
        for level in sorted(curriculum.levels.values(), key=lambda lv: lv.rank)
    }

    lines = [
        f"Curriculum v{curriculum.version}: {len(curriculum.paths)} learning paths, {len(curriculum.series)} series, "
        f"{curriculum.lesson_count} lessons",
        "  " + ", ".join(
            f"{curriculum.tracks[t]} {sum(s.parts for s in members)} lessons in {len(members)} series"
            for t, members in by_track.items()
        ),
        "  Levels: " + ", ".join(f"{name} {count}" for name, count in level_counts.items()),
        f"  Lessons published: {len(done_ids)} of {curriculum.lesson_count}"
        + ("" if done_ids else " (no history entry has a lesson_id yet)"),
        "",
    ]

    for track, name in curriculum.tracks.items():
        lines.append(f"{name} track")
        track_states = [s for s in states if s.series.track == track]
        for status, label in ((ACTIVE, "Active"), (QUEUED, "Queued"), (BLOCKED, "Blocked by prerequisites"), (COMPLETED, "Completed")):
            group = [s for s in track_states if s.status == status]
            lines.append(f"  {label}: {'none' if not group else len(group)}")
            for state in group:
                lines += _series_line(curriculum, state)
        lines.append("")

    lines.append("Learning paths")
    for path in curriculum.paths:
        members = [curriculum.get_series(s) for s in path.series]
        total = sum(s.parts for s in members)
        done = sum(1 for s in members for lesson in s.lessons if lesson.id in done_ids)
        lines.append(f"  {path.id}. {path.name}: {done}/{total} lessons ({', '.join(path.series)})")
    lines.append("")

    for days in REPORT_WINDOWS:
        cover = coverage(history, now, days)
        title = f"Topics in the last {days} days: {cover.published} published posts"
        if cover.preliminary:
            title += (
                f". PRELIMINARY: history only covers {cover.covered_days} of these {days} days, "
                "so repeats can be missed or look bigger than they are"
            )
        lines.append(title)
        counts = sorted(topic_counts(curriculum, history, now, days).values(), key=lambda c: (-c.published, -c.skipped, c.subtopic))
        if not counts:
            lines.append("  no post matched a curriculum subtopic")
        for count in counts[:MAX_TOPIC_LINES]:
            lines.append(
                f"  {_topic_name(curriculum, count.subtopic):<30} new {count.new}  recap {count.recap}  skipped {count.skipped}"
            )
        if len(counts) > MAX_TOPIC_LINES:
            lines.append(f"  ... and {len(counts) - MAX_TOPIC_LINES} more subtopics")
        loose = untagged(curriculum, history, now, days)
        if loose:
            lines.append(f"  {loose} published post(s) matched no subtopic")
        threshold = REPEAT_MIN_BY_WINDOW.get(days, REPEAT_MIN_POSTS)
        found = repeats(curriculum, history, now, days, threshold)
        if found:
            lines.append(f"  Repeated ({threshold}+ published posts on one subtopic):")
            for count in found:
                note = ""
                if days == 7 and count.new > NEW_POSTS_PER_WEEK:
                    note = f"; over the proposed limit of {NEW_POSTS_PER_WEEK} new posts a week"
                lines.append(
                    f"    {_topic_name(curriculum, count.subtopic)}: {count.published} "
                    f"(new {count.new}, recap {count.recap}; {count.skipped} more skipped){note}"
                )
        else:
            lines.append("  Repeated: none")
        lines.append("")

    unknown = unknown_lessons(curriculum, history)
    if unknown:
        lines += ["History has lessons the curriculum does not: " + ", ".join(unknown), ""]

    plan = curriculum.weekly_plan
    lines.append(f"Weekly plan: {plan.status}" + ("" if plan.status == LIVE else
                 " (not in effect: runs use the legacy autopost/pillars.py SLOT_SCHEDULE until it is live)"))
    lines.append("  " + " " * 11 + "".join(f"{slot:<28}" for slot in plan.slots).rstrip())
    for day in DAYS:
        lines.append(f"  {day.title():<11}" + "".join(f"{plan.formats[key]['name']:<28}" for key in plan.days[day]).rstrip())
    counts = plan.counts()
    total = plan.mix_total()
    lines.append(f"  Mix of the {total} posts in the target:")
    for category, share in plan.target_mix.items():
        count = counts.get(category, 0)
        actual = float(Fraction(count * 100, total)) if total else 0.0
        lines.append(f"    {category:<18} {count}/{total} = {actual:g}% (target {share}%)")
    for category in plan.outside_mix:
        lines.append(f"    {category:<18} {counts.get(category, 0)} (outside the mix)")
    return "\n".join(lines).rstrip()
