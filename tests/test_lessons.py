"""Lesson selection, ensure_publishable, the narrow docs-URL reuse rule and official-source search (P1.2a).

SEL-*, UR1-UR5, CT1-CT4 and SAFE-1 of the P1.2a test table. The real curriculum.json is used unless a test says so.
"""
import ast
import os
import unittest
from datetime import date, datetime, timedelta, timezone

from autopost import curriculum as C
from autopost import lessons, pillars
from autopost.history import seen_urls
from autopost.research import Source
from autopost.urls import normalize_url
from autopost.validate import validate_post
from tests.lessonfix import ident, owner, record
from tests.test_resolve import quarantine

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CUR = C.load(os.path.join(ROOT, "curriculum.json"))
NOW = datetime(2027, 1, 11, 4, 30, tzinfo=timezone.utc)  # Monday 10:00 IST
TODAY = date(2027, 1, 11)


def pub(*lesson_ids, day="2027-01-04", start=100):
    return [{"date": day, "slot": "am", "pillar": "lesson", "headline": i, "urls": [], "status": "published",
             "lesson_id": i, "message_id": start + n} for n, i in enumerate(lesson_ids)]


def zero(*parts):
    return [f"zero-{p:02d}" for p in parts]


def skipped(lesson_id, day):
    return {"date": day, "slot": "am", "pillar": "lesson", "headline": lesson_id, "urls": [], "status": "skipped",
            "lesson_id": lesson_id}


def slot_record(lesson_id, status, day="2027-01-08", **extra):
    rec = {"slot_id": f"{day}-1000-IST", "date": day, "slot": "am", "pillar": "lesson", "status": status,
           "lesson_id": lesson_id, "run_id": "7", "attempts": 1}
    rec.update(extra)
    return rec


def select(history=(), records=(), track="learn", now=NOW):
    return lessons.select_lesson(CUR, list(history), list(records), track, now)


class SelectionSEL(unittest.TestCase):
    def test_starting_state_learn_begins_with_zero_01_and_build_waits(self):
        self.assertEqual(select().lesson.id, "zero-01")
        build = select(track="build")
        self.assertIsNone(build.lesson)
        self.assertEqual(build.reason, "Fallback: BUILD is waiting for zero-01")

    def test_next_part_only_and_published_is_never_offered_again(self):
        self.assertEqual(select(pub(*zero(1, 2))).lesson.id, "zero-03")
        # a later part published by hand does not skip the earlier one; it is never re-offered either
        history = pub(*zero(1, 2, 4))
        self.assertEqual(select(history).lesson.id, "zero-03")
        self.assertEqual(select(history + pub("zero-03", start=300)).lesson.id, "zero-05")

    def test_the_whole_dependency_chain_must_be_published(self):
        self.assertEqual(CUR.all_requirements("graph-01")[:2], ("zero-05", "zero-04"))
        only_05 = pub("zero-05")
        self.assertEqual(select(only_05).lesson.id, "zero-01")
        # zero-02 may be in the channel: zero waits, and graph-01 is still not eligible (zero-02 is not published)
        held = [slot_record("zero-02", "publishing")]
        sel = select(pub(*zero(1, 3, 4, 5)), held)
        self.assertIsNone(sel.lesson)
        self.assertIn("waiting for zero-02", sel.reason)
        self.assertIn("--resolve-lesson", sel.reason)

    def test_skipped_once_is_offered_again_twice_is_parked_seven_days_then_first(self):
        once = [skipped("zero-01", "2027-01-08")]
        sel = select(once)
        self.assertEqual((sel.lesson.id, sel.attempt), ("zero-01", 2))
        twice = once + [skipped("zero-01", "2027-01-10")]
        sel = select(twice)
        self.assertIsNone(sel.lesson)  # nothing else in LEARN is ready without zero-01
        self.assertEqual(sel.reason, "Fallback: zero-01 parked after 2 skips (until 2027-01-17)")
        later = select(twice, now=datetime(2027, 1, 17, 4, 30, tzinfo=timezone.utc))
        self.assertEqual(later.lesson.id, "zero-01")

    def test_a_parked_lesson_lets_the_next_eligible_series_run(self):
        done = pub(*zero(*range(1, 11)))
        first = select(done)
        self.assertEqual(first.lesson.id, "rag-01")
        parked = done + [skipped("rag-01", "2027-01-08"), skipped("rag-01", "2027-01-09")]
        sel = select(parked)
        self.assertEqual(sel.lesson.id, "mcp-01")
        self.assertEqual(sel.notes, ("rag-01 parked after 2 skips (until 2027-01-16)",))

    def test_expired_counts_like_skipped_and_old_misses_do_not(self):
        records = [slot_record("zero-01", "expired", day="2027-01-08"), slot_record("zero-01", "expired", day="2027-01-10")]
        self.assertIsNone(select((), records).lesson)
        old = [skipped("zero-01", "2026-12-20"), skipped("zero-01", "2026-12-21")]  # outside the 14 days
        self.assertEqual(select(old).lesson.id, "zero-01")
        # an earlier attempt of the same slot (prior) counts too
        prior = [slot_record("zero-01", "failed", day="2027-01-09", prior=[{"status": "expired", "lesson_id": "zero-01"}]),
                 slot_record("zero-01", "expired", day="2027-01-10")]
        self.assertEqual(lessons.missed_offers("zero-01", [], prior, TODAY), [date(2027, 1, 9), date(2027, 1, 10)])

    def test_uncertain_lessons_are_never_offered(self):
        self.assertIsNone(select((), [slot_record("zero-01", "publishing")]).lesson)
        resolved = slot_record("zero-01", "publishing", resolved_as="not_published")
        self.assertEqual(select((), [resolved]).lesson.id, "zero-01")
        live = record("zero-01", owners=[owner(ident(1))])  # a live claim on GitHub
        sel = select((), [live])
        self.assertIsNone(sel.lesson)
        self.assertIn("a live claim on GitHub", sel.reason)

    def test_an_open_quarantine_blocks_every_lesson(self):
        sel = select((), [quarantine({"junk": 1})])
        self.assertIsNone(sel.lesson)
        self.assertEqual(sel.reason, "Fallback: LEARN is blocked (lesson-quarantine has an open key)")
        self.assertIsNone(select(pub("zero-01"), [quarantine({"junk": 1})], track="build").lesson)

    def test_tracks_are_independent(self):
        history = pub("zero-01")
        self.assertEqual(select(history).lesson.id, "zero-02")
        self.assertEqual(select(history, track="build").lesson.id, "p-research-01")
        self.assertEqual(select(history + pub("p-research-01", start=200)).lesson.id, "zero-02")

    def test_build_after_an_unpublished_morning_tutorial_falls_back(self):
        history = pub("zero-01", "p-research-01")  # p-research-02 needs zero-03 (and zero-02)
        sel = select(history, track="build")
        self.assertIsNone(sel.lesson)
        self.assertEqual(sel.reason, "Fallback: BUILD is waiting for zero-03")

    def test_no_lessons_left(self):
        everything = pub(*[l.id for l in CUR.lessons.values() if CUR.get_series(l.series).track == "learn"])
        self.assertEqual(select(everything).reason, "Fallback: LEARN has no lessons left")

    def test_a_started_series_comes_first(self):
        done = pub(*zero(*range(1, 11)), "mcp-01")
        self.assertEqual(select(done).lesson.id, "mcp-02")  # not rag-01, which is earlier in the file


class EnsurePublishable(unittest.TestCase):
    def test_published_in_history_or_ledger_is_refused(self):
        self.assertEqual(lessons.ensure_publishable("zero-01", pub("zero-01"), []),
                         "Lesson zero-01 is already published (message 100); not sent again")
        self.assertIn("already published (message 77)",
                      lessons.ensure_publishable("zero-01", [], [slot_record("zero-01", "published", message_id=77)]))

    def test_publishing_is_refused_until_resolved(self):
        self.assertIn("may already be in the channel (slot 2027-01-08-1000-IST is publishing)",
                      lessons.ensure_publishable("zero-01", [], [slot_record("zero-01", "publishing")]))
        resolved = slot_record("zero-01", "publishing", resolved_as="not_published")
        self.assertEqual(lessons.ensure_publishable("zero-01", [], [resolved]), "")
        self.assertEqual(lessons.ensure_publishable("zero-01", [skipped("zero-01", "2027-01-08")], []), "")


class PreviousLink(unittest.TestCase):
    def test_previous_part_or_first_prerequisite_needs_a_message_id(self):
        self.assertEqual(lessons.previous_link(CUR, CUR.lessons["zero-02"], pub("zero-01"), []),
                         (f"Part 1: {CUR.lessons['zero-01'].title}", 100))
        self.assertIsNone(lessons.previous_link(CUR, CUR.lessons["zero-02"], [], []))
        first = CUR.lessons["p-research-01"]
        label, message = lessons.previous_link(CUR, first, pub("zero-01"), [])
        self.assertEqual(message, 100)
        self.assertIn("part 1", label)
        no_id = [dict(pub("zero-01")[0], message_id=None)]
        self.assertIsNone(lessons.previous_link(CUR, CUR.lessons["zero-02"], no_id, []))


DOC = "https://docs.anthropic.com/en/docs/intro"


def cited(url, lesson_id=None, pillar="lesson"):
    e = {"date": "2027-01-04", "slot": "am", "pillar": pillar, "headline": "x", "urls": [url], "status": "published"}
    if lesson_id:
        e["lesson_id"] = lesson_id
    return e


class NarrowReuseUR(unittest.TestCase):
    def test_ur1_a_repos_post_citing_a_lesson_url_is_already_published(self):
        seen = seen_urls([cited(DOC, "zero-01")])
        post = f'🚀 <b>Repo</b>\n\nText.\n\n🔗 <a href="{DOC}">Source</a>'
        self.assertTrue(any("Already published" in h for h in validate_post(post, pillars.PILLARS["repos"], seen).hard))

    def test_same_series_reuse_is_allowed(self):
        self.assertEqual(lessons.reusable_urls(CUR, CUR.lessons["zero-04"], [cited(DOC, "zero-03")]),
                         {normalize_url(DOC): "zero-03"})

    def test_ur2_another_series_blocks_reuse(self):
        lesson = CUR.lessons["graph-03"]
        domain = lesson.sources[0]
        url = f"https://{domain}/docs/x"
        self.assertEqual(lessons.reusable_urls(CUR, lesson, [cited(url, "rag-02")]), {})
        self.assertEqual(lessons.reusable_urls(CUR, lesson, [cited(url, "graph-01")]), {normalize_url(url): "graph-01"})

    def test_ur3_a_non_curriculum_use_blocks_reuse(self):
        self.assertEqual(lessons.reusable_urls(CUR, CUR.lessons["zero-04"], [cited(DOC, "zero-03"), cited(DOC, pillar="research")]), {})

    def test_ur4_a_fourth_use_is_blocked(self):
        three = [cited(DOC, "zero-01"), cited(DOC, "zero-02"), cited(DOC, "zero-03")]
        self.assertEqual(lessons.reusable_urls(CUR, CUR.lessons["zero-04"], three[:2]), {normalize_url(DOC): "zero-01"})
        self.assertEqual(lessons.reusable_urls(CUR, CUR.lessons["zero-04"], three), {})

    def test_ur5_off_domain_is_blocked(self):
        off = "https://example.com/blog/agents"
        self.assertEqual(lessons.reusable_urls(CUR, CUR.lessons["zero-04"], [cited(off, "zero-03")]), {})
        self.assertFalse(lessons.on_domains(off, CUR.lessons["zero-04"].sources))
        self.assertTrue(lessons.on_domains("https://sub.docs.anthropic.com/x", ("docs.anthropic.com",)))
        self.assertFalse(lessons.on_domains("https://evil-docs.anthropic.com.example/x", ("docs.anthropic.com",)))


class FakePool:
    def __init__(self, results):
        self.results = results
        self.calls = []
        self.extracts = []

    def search(self, **kwargs):
        self.calls.append(kwargs)
        return {"results": self.results}

    def extract(self, **kwargs):
        self.extracts.append(kwargs["urls"][0])
        return {"results": [{"url": kwargs["urls"][0], "raw_content": "FULL PAGE " * 200}]}


def result(url, title="Page"):
    return {"url": url, "title": title, "content": "snippet", "score": 0.5}


class GatherSources(unittest.TestCase):
    def gather(self, results, history=(), seen=()):
        pool = FakePool(results)
        got = lessons.gather_lesson_sources((), CUR, CUR.lessons["zero-04"], list(history), set(seen), pool=pool,
                                            get=lambda *a, **k: (_ for _ in ()).throw(OSError("no network")))
        return pool, got

    def test_search_is_limited_to_the_official_domains_without_recency(self):
        pool, got = self.gather([result("https://docs.anthropic.com/a"), result("https://example.com/b"),
                                 result("https://platform.openai.com/c"), result("https://docs.anthropic.com/d")])
        call = pool.calls[0]
        self.assertEqual(call["include_domains"], list(CUR.lessons["zero-04"].sources))
        self.assertNotIn("time_range", call)
        self.assertNotIn("days", call)
        self.assertEqual([s.url for s in got.sources], ["https://docs.anthropic.com/a", "https://platform.openai.com/c",
                                                        "https://docs.anthropic.com/d"])
        self.assertEqual(pool.extracts, ["https://docs.anthropic.com/a", "https://platform.openai.com/c"])  # top 2 in full
        self.assertEqual((got.unseen, got.reusable, got.note), (3, {}, ""))

    def test_seen_pages_are_dropped_and_reuse_only_when_fewer_than_two_unseen(self):
        history = [cited("https://docs.anthropic.com/a", "zero-03")]
        seen = seen_urls(history)
        _, got = self.gather([result("https://docs.anthropic.com/a"), result("https://docs.anthropic.com/b")], history, seen)
        self.assertEqual(got.unseen, 1)
        self.assertEqual(got.reusable, {normalize_url("https://docs.anthropic.com/a"): "zero-03"})
        self.assertIn("one docs URL from this series may be cited again", got.note)
        _, got = self.gather([result("https://docs.anthropic.com/a"), result("https://docs.anthropic.com/b"),
                              result("https://docs.anthropic.com/c")], history, seen)
        self.assertEqual((got.unseen, got.reusable), (2, {}))
        self.assertNotIn("https://docs.anthropic.com/a", [s.url for s in got.sources])


class CurriculumContentCT(unittest.TestCase):
    def test_ct1_counts(self):
        self.assertEqual(CUR.lesson_count, 74)
        self.assertEqual(sum(s.parts for s in CUR.series if s.track == "build"), 28)
        self.assertEqual({s.id: s.parts for s in CUR.series}["p-graph"], 6)
        self.assertEqual({s.id: s.parts for s in CUR.series}["p-prod"], 5)

    def test_ct3_plan_not_live_and_the_live_schedule_unchanged(self):
        self.assertEqual(CUR.weekly_plan.status, "proposed")
        self.assertFalse(CUR.live)
        self.assertFalse(hasattr(pillars, "schedule_for"))  # G32: no schedule_for in P1.2a
        self.assertNotIn("lesson", {k for day in pillars.SLOT_SCHEDULE.values() for k in day})
        self.assertNotIn("build", {k for day in pillars.SLOT_SCHEDULE.values() for k in day})

    def test_ct4_p_prod_prerequisites(self):
        self.assertNotIn("p-evalharness-04", CUR.lessons["p-prod-01"].prerequisites)
        self.assertIn("prodagents-08", CUR.lessons["p-prod-05"].prerequisites)

    def test_ct2_pacing_simulation(self):
        """Rev 4 §5: LEARN Mon-Fri 10:00, BUILD Mon/Wed/Fri/Sat 14:00, every slot approved, nothing published at start."""
        history: list = []
        start = datetime(2027, 1, 4, tzinfo=pillars.IST)  # a Monday
        fallbacks = {"learn": [], "build": []}
        message = 1
        for week in range(12):
            count = {"learn": 0, "build": 0}
            for day in range(7):
                for track, hour, days in (("learn", 10, {0, 1, 2, 3, 4}), ("build", 14, {0, 2, 4, 5})):
                    if day not in days:
                        continue
                    when = (start + timedelta(days=7 * week + day)).replace(hour=hour)
                    sel = lessons.select_lesson(CUR, history, [], track, when.astimezone(timezone.utc))
                    if sel.lesson is None:
                        count[track] += 1
                        continue
                    history.append({"date": when.date().isoformat(), "lesson_id": sel.lesson.id, "status": "published",
                                    "message_id": message, "urls": []})
                    message += 1
            for track in count:
                fallbacks[track].append(count[track])
        self.assertEqual(fallbacks["learn"], [0, 0, 0, 0, 0, 0, 0, 0, 0, 4, 5, 5])
        self.assertEqual(fallbacks["build"], [0, 3, 2, 0, 2, 0, 0, 1, 1, 3, 4, 4])
        self.assertEqual(len({e["lesson_id"] for e in history}), 74)  # every lesson once, none twice
        self.assertEqual(len(history), 74)


class SafetySAFE1(unittest.TestCase):
    def test_new_modules_never_run_code(self):
        for name in ("lessons.py", "lessondraft.py", "notes_page.py", "curriculum.py"):
            with open(os.path.join(ROOT, "autopost", name), encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            imported |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
            self.assertFalse(imported & {"subprocess", "os", "importlib", "runpy", "ctypes"}, name)
            called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            self.assertFalse(called & {"exec", "eval", "compile", "__import__"}, name)


if __name__ == "__main__":
    unittest.main()
