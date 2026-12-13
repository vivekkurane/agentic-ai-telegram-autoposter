"""`python main.py --domain-preflight [--preflight-limit N]`: the official-domain pre-flight check (rev 1 §7, rev 2 §D).

For each lesson it runs the same Tavily search a lesson run would make (the lesson's title and subtopics, limited to
the lesson's `sources` domains, no recency filter) and counts the results that really are on those domains. A lesson
passes when at least one result is. It is a gate for activation (P1.2c-2), not part of any posting run.

Read-only: it reads `curriculum.json` and calls Tavily search. It reads no page in full, writes no file, touches no
ledger or history, sends nothing to Telegram and calls no model. It spends Tavily credits (one search per lesson).
"""
from __future__ import annotations

from dataclasses import dataclass

from . import lessons as lessons_mod
from .curriculum import Curriculum


@dataclass(frozen=True)
class LessonCheck:
    lesson_id: str
    domains: tuple[str, ...]
    hits: int = 0  # results on the lesson's own domains
    hit_domains: tuple[str, ...] = ()
    error: str = ""  # the error class only (never a key or a message that could quote one)

    @property
    def passed(self) -> bool:
        return not self.error and self.hits > 0


def lesson_order(cur: Curriculum) -> list:
    """Every lesson in curriculum order (series by series, part by part)."""
    return [lesson for series in cur.series for lesson in series.lessons]


def check_lesson(cur: Curriculum, lesson, pool) -> LessonCheck:
    domains = tuple(lesson.sources)
    try:
        results = pool.search(query=lessons_mod._query(cur, lesson), search_depth="advanced", topic="general",
                              max_results=lessons_mod.RESULTS, include_domains=list(domains)).get("results", [])
    except Exception as exc:
        return LessonCheck(lesson.id, domains, error=type(exc).__name__)
    urls = [str(item.get("url") or "") for item in results if isinstance(item, dict)]
    on = [u for u in urls if u and lessons_mod.on_domains(u, domains)]
    hit = tuple(d for d in domains if any(lessons_mod.on_domains(u, (d,)) for u in on))
    return LessonCheck(lesson.id, domains, len(on), hit)


def run(cur: Curriculum, pool, limit: int | None = None) -> list[LessonCheck]:
    chosen = lesson_order(cur)
    if limit is not None:
        chosen = chosen[:limit]
    return [check_lesson(cur, lesson, pool) for lesson in chosen]


def report(checks: list[LessonCheck]) -> str:
    lines = []
    for c in checks:
        if c.error:
            lines.append(f"FAIL  {c.lesson_id}: search failed ({c.error}); domains {', '.join(c.domains)}")
        elif c.hits:
            missing = [d for d in c.domains if d not in c.hit_domains]
            extra = f"; no result on {', '.join(missing)}" if missing else ""
            lines.append(f"ok    {c.lesson_id}: {c.hits} result(s) on {', '.join(c.hit_domains)}{extra}")
        else:
            lines.append(f"FAIL  {c.lesson_id}: no result on {', '.join(c.domains)}")
    failed = [c for c in checks if not c.passed]
    lines.append("")
    lines.append(f"Domain pre-flight: {len(checks) - len(failed)} of {len(checks)} lessons passed"
                 + (f"; failed: {', '.join(c.lesson_id for c in failed)}" if failed else "") + ".")
    return "\n".join(lines)
