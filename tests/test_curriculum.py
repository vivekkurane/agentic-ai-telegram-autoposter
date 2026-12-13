import copy
import ast
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import main
from autopost import curriculum as C
from autopost import pillars

ROOT = Path(__file__).resolve().parent.parent
REAL_PATH = ROOT / "curriculum.json"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)  # 17:30 IST on 10 Dec

# The series table approved for P1.1. Adding or removing a series or lesson must update this on purpose.
APPROVED_PARTS = {
    "zero": 10, "p-research": 4, "rag": 8, "mcp": 6, "graph": 8,
    "p-docs": 5, "p-mcp": 4, "p-graph": 6, "evals": 6, "prodagents": 8, "p-evalharness": 4, "p-prod": 5,
}


def lesson(series, part, level="beginner", prereq=(), subtopics=("alpha",)):
    return {
        "id": f"{series}-{part:02d}", "part": part, "title": f"Lesson {series} {part}", "level": level,
        "subtopics": list(subtopics), "problem": "A problem.", "objective": "An objective.", "outcome": "An outcome.",
        "concepts": ["First idea", "Second idea"], "mistakes": ["A mistake."], "prerequisites": list(prereq),
        "sources": ["docs.example.com"],
    }


def minimal():
    """A small valid curriculum: a (learn, A) -> b (build, A, needs a-02) and c (learn, path B, needs a-03)."""
    return {
        "version": 1,
        "levels": [
            {"id": "beginner", "name": "Beginner", "rank": 1},
            {"id": "intermediate", "name": "Intermediate", "rank": 2},
            {"id": "advanced", "name": "Advanced", "rank": 3},
        ],
        "tracks": [{"id": "learn", "name": "LEARN"}, {"id": "build", "name": "BUILD"}],
        "categories": [
            {"id": "cat", "name": "Category", "subtopics": [
                {"id": "alpha", "name": "Alpha", "keywords": ["alpha"]},
                {"id": "rag-basics", "name": "RAG", "keywords": ["rag"]},
                {"id": "rag-evaluation", "name": "RAG evaluation", "keywords": ["rag + evaluat*", "ragas"]},
                {"id": "multi-agent", "name": "Multi-agent", "keywords": ["multi-agent"]},
            ]},
        ],
        "paths": [{"id": "A", "name": "Path A", "series": ["a", "b"]}, {"id": "B", "name": "Path B", "series": ["c"]}],
        "series": [
            {"id": "a", "title": "Series A", "track": "learn", "lessons": [lesson("a", 1), lesson("a", 2), lesson("a", 3)]},
            {"id": "b", "title": "Series B", "track": "build", "lessons": [lesson("b", 1, prereq=["a-02"]), lesson("b", 2)]},
            {"id": "c", "title": "Series C", "track": "learn", "lessons": [
                lesson("c", 1, level="intermediate", prereq=["a-03"]), lesson("c", 2, level="intermediate"),
            ]},
        ],
        "weekly_plan": {
            "status": "proposed",
            "slots": ["10:00", "19:00"],
            "formats": {
                "t": {"name": "Tutorial", "category": "tutorials", "track": "learn"},
                "s": {"name": "Study notes", "category": "notes", "pillar": "studynotes"},
                "p": {"name": "Poll", "category": "extra", "pillar": "poll"},
            },
            "days": {day: ["t", "s"] for day in C.DAYS[:6]} | {"sunday": ["t", "p"]},
            "target_mix": {"tutorials": 50, "notes": 50},
            "outside_mix": ["extra"],
        },
    }


def fix_plan(data):
    """minimal()'s plan has 7 tutorials and 6 notes, which is not 50/50: 6 and 6, plus 2 polls outside the mix."""
    data["weekly_plan"]["days"] = {day: ["t", "s"] for day in C.DAYS[:6]} | {"sunday": ["p", "p"]}
    return data


def valid():
    return fix_plan(minimal())


def entry(lesson_id=None, status="published", date="2026-12-10", pillar="lesson", headline="A post", **extra):
    item = {"date": date, "slot": "am", "pillar": pillar, "headline": headline, "urls": [], "status": status, **extra}
    if lesson_id:
        item["lesson_id"] = lesson_id
    return item


def published(*lesson_ids):
    return [entry(lid) for lid in lesson_ids]


class RealCurriculumTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cur = C.load(str(REAL_PATH))
        with open(REAL_PATH, encoding="utf-8") as fh:
            cls.raw = json.load(fh)

    def test_the_curriculum_file_loads_and_passes_every_check(self):
        self.assertIsInstance(self.cur, C.Curriculum)

    def test_the_lesson_count_is_computed_from_the_series_and_matches_the_approved_table(self):
        counted_in_file = sum(len(series["lessons"]) for series in self.raw["series"])
        self.assertEqual({s.id: s.parts for s in self.cur.series}, APPROVED_PARTS)
        self.assertEqual(self.cur.lesson_count, sum(APPROVED_PARTS.values()))
        self.assertEqual(self.cur.lesson_count, counted_in_file)
        self.assertEqual(self.cur.lesson_count, len(self.cur.lessons))
        self.assertEqual(self.cur.lesson_count, 74)
        self.assertNotIn("lesson_count", json.dumps(self.raw))  # never stored, always counted

    def test_track_and_level_counts_add_up(self):
        learn = sum(s.parts for s in self.cur.series if s.track == "learn")
        build = sum(s.parts for s in self.cur.series if s.track == "build")
        self.assertEqual((learn, build), (46, 28))
        by_level = [sum(1 for l in self.cur.lessons.values() if l.level == lv) for lv in ("beginner", "intermediate", "advanced")]
        self.assertEqual(sum(by_level), self.cur.lesson_count)

    def test_every_lesson_can_be_taught_in_some_order(self):
        done: list[str] = []
        while True:
            history = published(*done)
            ready = [s.next.id for s in C.series_states(self.cur, history) if s.status in (C.ACTIVE, C.QUEUED)]
            if not ready:
                break
            done += ready
        self.assertEqual(sorted(done), sorted(self.cur.lessons))
        self.assertTrue(all(s.status == C.COMPLETED for s in C.series_states(self.cur, published(*done))))

    def test_prerequisites_cross_series_and_paths(self):
        cross_series = [(l.id, p) for l in self.cur.lessons.values() for p in l.prerequisites if self.cur.lessons[p].series != l.series]
        self.assertGreaterEqual(len(cross_series), 10)
        path_of = {s.id: s.path for s in self.cur.series}
        cross_path = [(a, b) for a, b in cross_series if path_of[self.cur.lessons[a].series] != path_of[self.cur.lessons[b].series]]
        self.assertIn(("p-docs-01", "p-research-04"), cross_path)
        self.assertIn(("rag-01", "zero-07"), cross_path)

    def test_the_starting_state_has_one_active_learn_series_and_build_waiting_for_zero(self):
        states = {s.series.id: s for s in C.series_states(self.cur, [])}
        self.assertEqual(states["zero"].status, C.ACTIVE)
        self.assertEqual(states["zero"].next.id, "zero-01")
        self.assertEqual(states["p-research"].status, C.BLOCKED)
        self.assertEqual(states["p-research"].missing, ("zero-01",))
        self.assertEqual(states["rag"].missing, ("zero-07",))
        self.assertEqual(states["prodagents"].missing, ("graph-04", "zero-09"))
        self.assertFalse([s for s in states.values() if s.series.track == "build" and s.status == C.ACTIVE])

    def test_the_build_track_starts_once_its_first_prerequisite_is_published(self):
        states = {s.series.id: s for s in C.series_states(self.cur, published("zero-01"))}
        self.assertEqual(states["p-research"].status, C.ACTIVE)
        self.assertEqual(C.next_lesson(self.cur, "p-research", published("zero-01")).id, "p-research-01")
        self.assertIsNone(C.next_lesson(self.cur, "p-research", published("zero-01", "p-research-01")))  # needs zero-03

    def test_advanced_evals_needs_intermediate_rag_not_only_the_beginner_path(self):
        self.assertEqual(self.cur.requirements("evals-01"), ("zero-10", "rag-04"))
        beginner = [f"zero-{n:02d}" for n in range(1, 11)]
        states = {s.series.id: s for s in C.series_states(self.cur, published(*beginner))}
        self.assertEqual(states["evals"].status, C.BLOCKED)
        self.assertEqual(states["evals"].missing, ("rag-04",))
        self.assertIsNone(C.next_lesson(self.cur, "evals", published(*beginner)))
        self.assertIsNone(C.next_lesson(self.cur, "evals", published(*beginner, "rag-01", "rag-02", "rag-03")))
        after_rag = published(*beginner, "rag-01", "rag-02", "rag-03", "rag-04")
        self.assertEqual(C.next_lesson(self.cur, "evals", after_rag).id, "evals-01")
        self.assertEqual({s.series.id: s.status for s in C.series_states(self.cur, after_rag)}["evals"], C.QUEUED)

    def test_every_blueprint_has_its_fields_and_fits_the_prompt_limit(self):
        for lesson_id, lesson in self.cur.lessons.items():
            block = C.blueprint(self.cur, lesson_id).prompt_block()
            self.assertLessEqual(len(block), C.BLUEPRINT_MAX_CHARS, lesson_id)
            for text in (lesson.title, lesson.problem, lesson.objective, lesson.outcome, *lesson.concepts, *lesson.mistakes, *lesson.sources):
                self.assertIn(text, block, lesson_id)
            for needed in self.cur.requirements(lesson_id):
                self.assertIn(needed, block, lesson_id)

    def test_the_weekly_plan_has_21_slots_and_the_approved_mix(self):
        plan = self.cur.weekly_plan
        counts = plan.counts()
        self.assertEqual(sum(counts.values()), 21)
        self.assertEqual(plan.mix_total(), 20)
        self.assertEqual(
            {k: counts[k] * 100 // 20 for k in plan.target_mix},
            {"cheatsheets-notes": 25, "tutorials": 25, "code-projects": 20, "tools-workflows": 15, "interview": 10, "news": 5},
        )
        self.assertEqual(counts["practice-extra"], 1)

    def test_every_series_belongs_to_one_path_and_every_path_exists(self):
        self.assertEqual(sorted(s for p in self.cur.paths for s in p.series), sorted(APPROVED_PARTS))


class NotConnectedToPostingTests(unittest.TestCase):
    def test_the_live_schedule_is_unchanged(self):
        self.assertEqual(pillars.SLOT_SCHEDULE, {
            0: ("repos", "research", "workflows"),
            1: ("workflows", "research", "interview"),
            2: ("research", "repos", "studynotes"),
            3: ("repos", "workflows", "interview"),
            4: ("workflows", "research", "studynotes"),
            5: ("roundup", "repos", "interview"),
            6: ("cheatsheet", "research", "poll"),
        })
        monday_10 = datetime(2026, 12, 14, 10, 0, tzinfo=pillars.IST)
        self.assertEqual([pillars.pillar_for(monday_10, s).key for s in pillars.SLOTS], ["repos", "research", "workflows"])

    def test_only_the_lesson_branch_reads_the_curriculum(self):
        # G32: narrowed on purpose in P1.2a. pillars.py and the slot/ledger helpers stay curriculum-free. Since P1.2c-1
        # run() also reads it through autopost/schedule.py, which keeps the legacy table while the plan is proposed
        # (pinned in tests/test_schedule.py).
        tree = ast.parse(inspect.getsource(pillars))
        imported = [a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                    for a in n.names] + [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        self.assertFalse([name for name in imported if "curriculum" in name or "lessons" in name])
        for function in (pillars.pillar_for, pillars.slot_for, main._open_slot, main._resolve_pillar, main._record):
            self.assertNotIn("curriculum", inspect.getsource(function), function.__name__)
        execute = inspect.getsource(main._execute)
        self.assertNotIn("load_curriculum", execute)
        self.assertIn("if pillar.track:", execute)  # the only way in: _choose_lesson, for lesson/build pillars
        self.assertEqual([k for k, p in pillars.PILLARS.items() if p.track], ["lesson", "build"])
        for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
            self.assertNotIn("curriculum", workflow.read_text(encoding="utf-8"), workflow.name)


class ValidationTests(unittest.TestCase):
    def assertRejected(self, data, *fragments):
        with self.assertRaises(C.CurriculumError) as ctx:
            C.parse(data)
        for fragment in fragments:
            self.assertIn(fragment, str(ctx.exception))

    def test_the_fixture_is_valid(self):
        cur = C.parse(valid())
        self.assertEqual(cur.lesson_count, 7)
        self.assertEqual(cur.requirements("b-01"), ("a-02",))
        self.assertEqual(cur.requirements("b-02"), ("b-01",))
        self.assertEqual(cur.requirements("c-01"), ("a-03",))

    def test_a_missing_field_is_named(self):
        data = valid()
        del data["series"][0]["lessons"][1]["objective"]
        self.assertRejected(data, "lesson 'a-02'", "missing 'objective'")

    def test_lessons_must_be_numbered_in_order(self):
        data = valid()
        data["series"][0]["lessons"][1]["id"] = "a-03"
        self.assertRejected(data, "should be 'a-02'")
        data = valid()
        data["series"][0]["lessons"][1]["part"] = 5
        self.assertRejected(data, "'part' is 5")

    def test_duplicate_ids_are_rejected(self):
        data = valid()
        data["series"].append(copy.deepcopy(data["series"][0]))
        self.assertRejected(data, "duplicate series id 'a'")
        data = valid()
        data["categories"][0]["subtopics"].append({"id": "alpha", "name": "Again", "keywords": ["x"]})
        self.assertRejected(data, "duplicate subtopic id 'alpha'")
        data = valid()
        data["paths"][1]["series"].append("a")
        self.assertRejected(data, "already in path 'A'")

    def test_unknown_references_are_rejected(self):
        cases = [
            (lambda d: d["series"][0]["lessons"][0].update(level="expert"), "unknown level 'expert'"),
            (lambda d: d["series"][0].update(track="watch"), "unknown track 'watch'"),
            (lambda d: d["series"][0]["lessons"][0].update(subtopics=["nope"]), "unknown subtopic 'nope'"),
            (lambda d: d["paths"][1]["series"].append("zzz"), "unknown series 'zzz'"),
            (lambda d: d["paths"].pop(1), "series 'c': is not in any learning path"),
            (lambda d: d["series"][1]["lessons"][0].update(prerequisites=["a-09"]), "unknown prerequisite 'a-09'"),
        ]
        for change, fragment in cases:
            data = valid()
            change(data)
            self.assertRejected(data, fragment)

    def test_lengths_counts_and_sources_are_checked(self):
        cases = [
            (lambda d: d["series"][0]["lessons"][0].update(title="x" * 61), "'title' is 61 characters"),
            (lambda d: d["series"][0]["lessons"][0].update(sources=[]), "'sources' needs 1 to 4 items"),
            (lambda d: d["series"][0]["lessons"][0].update(sources=["https://docs.example.com/page"]), "must be a bare domain"),
            (lambda d: d["series"][0]["lessons"][0].update(concepts=["only one"]), "'concepts' needs 2 to 6 items"),
            (lambda d: d["series"][0]["lessons"][0].update(mistakes=[""]), "'mistakes' item 1 must be non-empty"),
            (lambda d: d["series"][0]["lessons"][0].update(prerequisites=["a-01", "a-01"]), "listed twice"),
            (lambda d: d["categories"][0]["subtopics"][0].update(keywords=["rag + "]), "is not valid"),
            (lambda d: d["categories"][0]["subtopics"][0].update(keywords=["ev*al"]), "is not valid"),
            (lambda d: d.update(version=2), "version 2 is not supported"),
        ]
        for change, fragment in cases:
            data = valid()
            change(data)
            self.assertRejected(data, fragment)

    def test_a_prerequisite_cannot_be_itself_or_later_in_its_series(self):
        data = valid()
        data["series"][0]["lessons"][1]["prerequisites"] = ["a-02"]
        self.assertRejected(data, "lists itself")
        data = valid()
        data["series"][0]["lessons"][0]["prerequisites"] = ["a-03"]
        self.assertRejected(data, "'a-03' comes later in the same series")

    def test_a_prerequisite_cannot_be_harder_across_series(self):
        data = valid()
        data["series"][0]["lessons"][2]["prerequisites"] = ["c-02"]  # beginner a-03 needs intermediate c-02
        self.assertRejected(data, "lesson 'a-03' (beginner) needs 'c-02', which is harder (intermediate)")

    def test_a_series_cannot_drop_back_to_an_easier_level(self):
        data = valid()
        data["series"][2]["lessons"][1]["level"] = "beginner"  # c-02 beginner after intermediate c-01
        self.assertRejected(data, "lesson 'c-02' (beginner) needs 'c-01'", "comes before it in the series")

    def test_a_cycle_across_series_is_found(self):
        data = valid()
        data["series"][0]["lessons"][0]["prerequisites"] = ["b-01"]  # a-01 -> b-01 -> a-02 -> a-01
        self.assertRejected(data, "prerequisite cycle", "a-01", "b-01", "a-02")

    def test_a_cycle_across_learning_paths_is_found(self):
        data = valid()
        for item in data["series"][2]["lessons"]:
            item["level"] = "beginner"
        data["series"][0]["lessons"][2]["prerequisites"] = ["c-02"]  # a-03 -> c-02 -> c-01 -> a-03 (path A <-> B)
        self.assertRejected(data, "prerequisite cycle", "a-03", "c-02", "c-01")

    def test_the_weekly_plan_is_checked(self):
        cases = [
            (lambda p: p["days"].pop("sunday"), "each day from monday to sunday"),
            (lambda p: p["days"].update(monday=["t"]), "monday needs one format per slot (2)"),
            (lambda p: p["days"].update(monday=["t", "x"]), "unknown format 'x'"),
            (lambda p: p["formats"]["s"].update(pillar="lessons"), "unknown pillar 'lessons'"),
            (lambda p: p["formats"]["s"].update(track="learn"), "exactly one of 'pillar'"),
            (lambda p: p["formats"]["t"].update(track="watch"), "unknown track 'watch'"),
            (lambda p: p.update(target_mix={"tutorials": 60, "notes": 50}), "adds up to 110%"),
            (lambda p: p.update(target_mix={"tutorials": 60, "notes": 40}), "the days give tutorials 6 of 12 posts (50.0%), but the target is 60%"),
            (lambda p: p.update(outside_mix=[]), "category 'extra' is neither"),
        ]
        for change, fragment in cases:
            data = valid()
            change(data["weekly_plan"])
            self.assertRejected(data, fragment)

    def test_wrongly_typed_weekly_plan_values_are_rejected_cleanly(self):
        cases = [
            (lambda p: p["days"].update(monday=[["t"], "s"]), "monday entries must be format names (text), not list"),
            (lambda p: p["days"].update(monday=[{"t": 1}, "s"]), "monday entries must be format names (text), not dict"),
            (lambda p: p["days"].update(monday=[7, "s"]), "monday entries must be format names (text), not int"),
            (lambda p: p["days"].update(monday={"t": "s"}), "monday needs one format per slot"),
            (lambda p: p["days"].update({1: ["t", "s"]}), "each day from monday to sunday"),
            (lambda p: p["formats"]["s"].update(pillar=["studynotes"]), "'pillar' must be text, not list"),
            (lambda p: p["formats"]["s"].update(pillar={"a": 1}), "'pillar' must be text, not dict"),
            (lambda p: p["formats"]["t"].update(track=["learn"]), "'track' must be text, not list"),
            (lambda p: p["formats"]["t"].update(track={"learn": True}), "'track' must be text, not dict"),
            (lambda p: p["formats"].update({3: {"name": "x", "category": "notes", "pillar": "studynotes"}}), "format name 3"),
            (lambda p: p["formats"].update(t=["not", "an", "object"]), "format 't': expected an object"),
            (lambda p: p["formats"]["t"].update(category=["tutorials"]), "'category' must be str"),
            (lambda p: p.update(target_mix={("tutorials",): 50, "notes": 50}), "every 'target_mix' category must be non-empty text"),
            (lambda p: p.update(target_mix={"tutorials": [50], "notes": 50}), "positive whole percentage"),
            (lambda p: p.update(days=[["t", "s"]] * 7), "'days' must be dict"),
            (lambda p: p.update(formats=["t", "s"]), "'formats' must be dict"),
            (lambda p: p.update(outside_mix=[["extra"]]), "'outside_mix' item 1 must be non-empty text"),
        ]
        for change, fragment in cases:
            with self.subTest(fragment=fragment):
                data = valid()
                change(data["weekly_plan"])
                self.assertRejected(data, fragment)

    def test_the_original_fixture_plan_is_rejected_because_its_mix_is_off(self):
        self.assertRejected(minimal(), "the days give tutorials 7 of 13 posts")

    def test_a_broken_file_is_reported_not_crashed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "curriculum.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            with self.assertRaises(C.CurriculumError) as ctx:
                C.load(path)
            self.assertIn("is not valid JSON", str(ctx.exception))


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.cur = C.parse(valid())

    def states(self, history):
        return {s.series.id: s for s in C.series_states(self.cur, history)}

    def test_with_no_history_the_first_series_is_active_and_the_others_wait(self):
        states = self.states([])
        self.assertEqual((states["a"].status, states["a"].next.id), (C.ACTIVE, "a-01"))
        self.assertEqual((states["b"].status, states["b"].missing), (C.BLOCKED, ("a-02",)))
        self.assertEqual((states["c"].status, states["c"].missing), (C.BLOCKED, ("a-03",)))

    def test_progress_moves_through_parts_and_unblocks_another_series(self):
        states = self.states(published("a-01", "a-02"))
        self.assertEqual(states["a"].next.id, "a-03")
        self.assertEqual((states["b"].status, states["b"].next.id), (C.ACTIVE, "b-01"))
        self.assertEqual(states["c"].status, C.BLOCKED)

    def test_a_finished_series_unblocks_one_in_another_learning_path(self):
        states = self.states(published("a-01", "a-02", "a-03"))
        self.assertEqual(states["a"].status, C.COMPLETED)
        self.assertEqual((states["c"].status, states["c"].next.id), (C.ACTIVE, "c-01"))

    def test_skipped_and_expired_lessons_are_offered_again(self):
        history = [entry("a-01", status="skipped"), entry("a-01", status="expired")]
        self.assertEqual(C.next_lesson(self.cur, "a", history).id, "a-01")
        self.assertEqual(C.published_lessons(history), set())

    def test_parts_are_taught_in_order_even_if_a_later_one_was_posted(self):
        self.assertEqual(C.next_lesson(self.cur, "a", published("a-02")).id, "a-01")

    def test_blocked_and_completed_series_have_no_next_lesson(self):
        self.assertIsNone(C.next_lesson(self.cur, "b", []))
        self.assertIsNone(C.next_lesson(self.cur, "a", published("a-01", "a-02", "a-03")))
        with self.assertRaises(KeyError):
            C.next_lesson(self.cur, "nope", [])

    def test_one_active_series_per_track_and_a_started_one_wins(self):
        data = valid()
        data["series"].append({"id": "d", "title": "Series D", "track": "learn", "lessons": [lesson("d", 1), lesson("d", 2)]})
        data["paths"][1]["series"].append("d")
        cur = C.parse(data)
        states = {s.series.id: s.status for s in C.series_states(cur, [])}
        self.assertEqual((states["a"], states["d"]), (C.ACTIVE, C.QUEUED))
        states = {s.series.id: s.status for s in C.series_states(cur, published("d-01"))}
        self.assertEqual((states["a"], states["d"]), (C.QUEUED, C.ACTIVE))

    def test_posts_without_a_lesson_id_are_ignored_and_unknown_ids_are_listed(self):
        history = [entry(), entry("a-01"), entry("old-07")]
        self.assertEqual(C.published_lessons(history), {"a-01", "old-07"})
        self.assertEqual(C.unknown_lessons(self.cur, history), ["old-07"])
        self.assertIn("History has lessons the curriculum does not: old-07", C.report(self.cur, history, NOW))


class TaggingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.real = C.load(str(REAL_PATH))
        cls.fixture = C.parse(valid())

    def test_real_headlines_get_the_expected_subtopics(self):
        cases = {
            "Evaluate Agentic RAG on Three Layers, Not One Score": {"rag-evaluation", "agentic-rag"},
            "Study notes: evaluating agentic RAG in layers": {"rag-evaluation", "agentic-rag"},
            "Bound Your LangGraph Agent Loops Before They Burn Tokens": {"agent-loop", "frameworks", "tokens-context"},
            "LLM Sandbox: Run AI-Generated Code Safely via MCP": {"sandboxing", "mcp"},
        }
        for headline, expected in cases.items():
            self.assertTrue(expected <= C.tag_texts(self.real, [headline]), headline)

    def test_whole_words_only(self):
        self.assertEqual(C.tag_texts(self.fixture, ["Drag the slider to leverage storage"]), set())
        self.assertEqual(C.tag_texts(self.fixture, ["Why RAG fails"]), {"rag-basics"})
        self.assertEqual(C.tag_texts(self.fixture, ["Three RAGs compared"]), {"rag-basics"})

    def test_spaces_and_hyphens_match_each_other(self):
        self.assertEqual(C.tag_texts(self.fixture, ["Multi agent teams"]), {"multi-agent"})
        self.assertEqual(C.tag_texts(self.fixture, ["Multi-Agent teams"]), {"multi-agent"})

    def test_all_terms_of_a_keyword_must_be_in_the_same_text(self):
        apart = C.entry_subtopics(self.fixture, entry(headline="RAG pipeline basics", notes=["Evaluate weekly"]))
        self.assertNotIn("rag-evaluation", apart)
        together = C.entry_subtopics(self.fixture, entry(headline="Basics", notes=["Evaluating your RAG answers"]))
        self.assertIn("rag-evaluation", together)

    def test_recorded_subtopics_are_used_as_they_are(self):
        item = entry(headline="Multi-agent RAG", subtopics=["alpha", "not-a-topic"])
        self.assertEqual(C.entry_subtopics(self.fixture, item), {"alpha"})


# Five of the real posts of 9 and 10 Dec: one topic (RAG evaluation) came back three times in about a day.
DEC_HISTORY = [
    entry(date="2026-12-09", pillar="research", headline="Fujitsu PHOTON: Up to 10x Faster Transformer LLMs"),
    entry(date="2026-12-09", pillar="workflows", headline="Evaluate Agentic RAG on Three Layers, Not One Score"),
    entry(date="2026-12-09", pillar="studynotes", headline="Study notes: evaluating agentic RAG in layers"),
    entry(date="2026-12-10", pillar="workflows", headline="Bound Your LangGraph Agent Loops Before They Burn Tokens"),
    entry(date="2026-12-10", pillar="workflows", status="skipped", headline="Evaluate RAG Retrieval and Generation Separately with Promptfoo"),
]


class RepetitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cur = C.load(str(REAL_PATH))

    def test_the_december_rag_evaluation_repeat_is_found(self):
        found = {c.subtopic: c for c in C.repeats(self.cur, DEC_HISTORY, NOW, 7)}
        self.assertIn("rag-evaluation", found)
        self.assertEqual((found["rag-evaluation"].new, found["rag-evaluation"].recap, found["rag-evaluation"].skipped), (1, 1, 1))
        self.assertNotIn("agent-loop", found)  # one post is not a repeat

    def test_recaps_are_counted_apart_from_new_posts(self):
        counts = C.topic_counts(self.cur, DEC_HISTORY, NOW, 7)
        self.assertEqual(counts["rag-evaluation"].published, 2)
        self.assertEqual(counts["rag-evaluation"].recap, 1)

    def test_too_many_new_posts_on_one_subtopic_are_flagged(self):
        history = [entry(date=f"2026-12-{d:02d}", pillar="repos", headline=f"MCP server number {d}") for d in (6, 8, 10)]
        report = C.report(self.cur, history, NOW)
        self.assertIn("tools/mcp: 3 (new 3, recap 0; 0 more skipped); over the proposed limit of 2 new posts a week", report)

    def test_posts_outside_the_window_are_not_counted(self):
        old = [entry(date="2026-12-01", pillar="repos", headline="MCP server one"), entry(date="2026-12-02", pillar="repos", headline="MCP server two")]
        self.assertEqual(C.repeats(self.cur, old, NOW, 7), [])
        self.assertEqual([c.subtopic for c in C.repeats(self.cur, old, NOW, 30)], ["mcp"])

    def test_untagged_posts_are_counted(self):
        self.assertEqual(C.untagged(self.cur, DEC_HISTORY, NOW, 7), 1)  # the PHOTON post


class CoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cur = C.load(str(REAL_PATH))

    def test_two_days_of_history_is_preliminary(self):
        cover = C.coverage(DEC_HISTORY, NOW, 7)
        self.assertEqual((cover.covered_days, cover.published), (2, 4))
        self.assertTrue(cover.preliminary)
        report = C.report(self.cur, DEC_HISTORY, NOW)
        self.assertIn("Topics in the last 7 days: 4 published posts. PRELIMINARY: history only covers 2 of these 7 days", report)
        self.assertIn("PRELIMINARY: history only covers 2 of these 30 days", report)

    def test_enough_history_is_not_marked_preliminary(self):
        start = NOW - timedelta(days=9)
        history = [entry(date=(start + timedelta(days=i)).date().isoformat(), headline=f"Post {i}") for i in range(10)]
        self.assertFalse(C.coverage(history, NOW, 7).preliminary)
        self.assertTrue(C.coverage(history, NOW, 30).preliminary)
        report = C.report(self.cur, history, NOW)
        line_7 = next(line for line in report.splitlines() if line.startswith("Topics in the last 7 days"))
        line_30 = next(line for line in report.splitlines() if line.startswith("Topics in the last 30 days"))
        self.assertNotIn("PRELIMINARY", line_7)
        self.assertIn("PRELIMINARY: history only covers 10 of these 30 days", line_30)

    def test_no_history_is_preliminary_with_zero_days(self):
        cover = C.coverage([], NOW, 7)
        self.assertEqual((cover.covered_days, cover.published, cover.preliminary), (0, 0, True))


class ReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cur = C.load(str(REAL_PATH))

    def test_the_report_shows_counts_tracks_and_every_status(self):
        report = C.report(self.cur, [], NOW)
        self.assertIn(f"{self.cur.lesson_count} lessons", report)
        self.assertIn("LEARN 46 lessons in 6 series, BUILD 28 lessons in 6 series", report)
        for heading in ("LEARN track", "BUILD track"):
            self.assertIn(heading, report)
        for label in ("Active:", "Queued:", "Blocked by prerequisites:", "Completed:"):
            self.assertEqual(report.count(f"  {label}"), 2, label)  # once per track
        self.assertIn("next: p-research-01, waiting for zero-01 (What an LLM actually does)", report)

    def test_completed_queued_and_active_series_appear_in_both_tracks(self):
        history = published(*(f"zero-{n:02d}" for n in range(1, 11)), "p-research-01", "p-research-02", "p-research-03", "p-research-04")
        states = {s.series.id: s.status for s in C.series_states(self.cur, history)}
        self.assertEqual((states["zero"], states["p-research"]), (C.COMPLETED, C.COMPLETED))
        self.assertEqual((states["rag"], states["mcp"], states["graph"]), (C.ACTIVE, C.QUEUED, C.QUEUED))
        self.assertEqual(states["evals"], C.BLOCKED)  # Advanced evals also needs rag-04, not only the Beginner path
        self.assertEqual((states["p-docs"], states["p-mcp"], states["p-evalharness"]), (C.ACTIVE, C.BLOCKED, C.BLOCKED))
        report = C.report(self.cur, history, NOW)
        self.assertIn("Lessons published: 14 of 74", report)
        self.assertIn("A. GenAI from Zero: 14/14 lessons", report)
        self.assertEqual(report.count("  Completed: 1"), 2)

    def test_the_weekly_plan_is_shown_as_data_only(self):
        report = C.report(self.cur, [], NOW)
        # P1.2c-1 changed the wording on purpose (runs now read the status through autopost/schedule.py); still proposed.
        self.assertIn("Weekly plan: proposed (not in effect: runs use the legacy autopost/pillars.py SLOT_SCHEDULE until it is live)", report)
        self.assertEqual(self.cur.weekly_plan.status, C.PROPOSED)  # P1.2c makes it live, not P1.2a
        self.assertFalse(self.cur.live)
        self.assertIn("tutorials" + " " * 10 + "5/20 = 25% (target 25%)", report)
        self.assertIn("practice-extra" + " " * 5 + "1 (outside the mix)", report)


SCRIPT = r"""
import atexit, socket, sys
repo = sys.argv[1]
calls = []
def blocked(*args, **kwargs):
    calls.append(args)
    raise OSError("network is disabled in this test")
socket.socket.connect = blocked
socket.socket.connect_ex = blocked
socket.create_connection = blocked
socket.getaddrinfo = blocked
atexit.register(lambda: print(f"NETWORK-CALLS {len(calls)}", file=sys.stderr))
try:
    import dotenv
    dotenv.load_dotenv = lambda *a, **k: False  # a developer's own .env must not supply anything
except ImportError:
    pass
sys.path.insert(0, repo)
sys.argv = ["main.py", "--curriculum-report"]
import runpy
runpy.run_path(repo + "/main.py", run_name="__main__")
"""


def _snapshot(folder: str) -> dict[str, bytes]:
    out = {}
    for base, _dirs, files in os.walk(folder):
        for name in files:
            path = os.path.join(base, name)
            with open(path, "rb") as fh:
                out[os.path.relpath(path, folder)] = fh.read()
    return out


class CommandTests(unittest.TestCase):
    def test_the_report_runs_without_environment_network_or_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("curriculum.json", "history.json", "ledger.json"):
                if (ROOT / name).exists():
                    shutil.copy(ROOT / name, os.path.join(tmp, name))
            before = _snapshot(tmp)
            env = {"PATH": os.environ.get("PATH", "")}
            # Only what is needed to start Python, never credentials: Windows needs SYSTEMROOT, and on GitHub's Linux
            # runner the setup-python interpreter finds its shared library through LD_LIBRARY_PATH.
            for name in ("SYSTEMROOT", "LD_LIBRARY_PATH"):
                if os.environ.get(name):
                    env[name] = os.environ[name]
            self.assertLessEqual(set(env), {"PATH", "SYSTEMROOT", "LD_LIBRARY_PATH"})
            result = subprocess.run(
                [sys.executable, "-c", SCRIPT, str(ROOT)], cwd=tmp, env=env,
                capture_output=True, text=True, encoding="utf-8", timeout=120,
            )
            after = _snapshot(tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Curriculum v1:", result.stdout)
        self.assertIn(f"{C.load(str(REAL_PATH)).lesson_count} lessons", result.stdout)
        self.assertIn("NETWORK-CALLS 0", result.stderr)
        self.assertEqual(after, before)  # nothing written, nothing created

    def test_a_broken_curriculum_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "curriculum.json")
            data = valid()
            data["series"][0]["lessons"][0]["prerequisites"] = ["b-01"]
            with open(bad, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            with mock.patch.dict(os.environ, {"CURRICULUM_PATH": bad, "HISTORY_PATH": os.path.join(tmp, "none.json")}):
                with self.assertLogs("autopost", level="ERROR") as logs:
                    self.assertEqual(main._curriculum_report(), 2)
        self.assertIn("prerequisite cycle", "\n".join(logs.output))

    def test_a_missing_history_file_counts_as_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"CURRICULUM_PATH": str(REAL_PATH), "HISTORY_PATH": os.path.join(tmp, "none.json")}):
                with mock.patch("sys.stdout") as out:
                    self.assertEqual(main._curriculum_report(), 0)
        printed = "".join(call.args[0] for call in out.write.call_args_list if call.args)
        self.assertIn("Lessons published: 0 of 74", printed)


if __name__ == "__main__":
    unittest.main()
