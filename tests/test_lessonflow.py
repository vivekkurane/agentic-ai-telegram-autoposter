"""The LEARN/BUILD flow in main.py: FL-*, PG1-PG6, EP1/MR5/MR6, D6-1, D6-2 and D9-1 of the P1.2a test table.

Telegram, Telegraph, the model and the review are faked; the curriculum, selection, ledger and history are real.
These runs are laptop runs (GITHUB_ACTIONS unset), so no git is involved: the claim and checkpoint with real git
are in tests/test_checkpoint.py. D9 (lesson posts only from GitHub Actions) is checked in main.run(), so the
real-run tests below call main._open_slot/_execute directly, as main.run() does after its checks.
"""
import json
import logging
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import main
from autopost import ledger as L
from tests.eventenv import fixed_clock, schedule_env
from autopost import lessons, notes_page
from autopost.approval import Decision
from autopost.config import load_config
from autopost.drafter import Draft
from autopost.lessondraft import PAGE_LINE, LessonDraft
from autopost.notes_page import CreatedPage, LessonPage, LessonSection
from autopost.pillars import PILLARS
from autopost.publisher import PublishError
from tests.test_ledger import FakeTelegram

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2027, 1, 11, 4, 35, tzinfo=timezone.utc)  # Monday 10:05 IST
TOKEN = "TELEGRAPH-SECRET-TOKEN"
PAGE_URL = "https://telegra.ph/Lesson-01-11"


class Tg(FakeTelegram):
    reject = None  # a PublishError to raise on the channel send

    def send_document(self, chat_id, data, filename, caption=""):
        self.sent.append(("document", chat_id, filename, False))
        return 901

    def send_message(self, chat_id, text, reply_markup=None, *, preview=True, silent=False):
        if chat_id == "@chan" and Tg.reject is not None:
            raise Tg.reject
        return super().send_message(chat_id, text, reply_markup, preview=preview, silent=silent)


def lesson_page(title):
    return LessonPage(title, (LessonSection("The problem", ("Text.",)), LessonSection("Code", ("Text.",), (), "x = 1")),
                      ("https://docs.anthropic.com/en/docs/intro",))


def uncertain_error():
    exc = PublishError("Telegram did not answer")
    exc.uncertain = True
    return exc


class LessonFlowCase(unittest.TestCase):
    live = False

    def setUp(self):
        Tg.instances, Tg.reject = [], None
        FakeTelegram.instances = Tg.instances
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ledger_path = os.path.join(self.tmp, "ledger.json")
        self.history_path = os.path.join(self.tmp, "history.json")
        curriculum = os.path.join(self.tmp, "curriculum.json")
        with open(os.path.join(ROOT, "curriculum.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        if self.live:
            data["weekly_plan"]["status"] = "live"
        with open(curriculum, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.env = {
            "ANTHROPIC_API_KEY": "a", "TAVILY_API_KEY": "t", "TELEGRAM_BOT_TOKEN": "b", "TELEGRAM_CHANNEL_ID": "@chan",
            "ADMIN_CHAT_ID": "42", "HISTORY_PATH": self.history_path, "LEDGER_PATH": self.ledger_path,
            "SUBSCRIBERS_PATH": os.path.join(self.tmp, "subscribers.csv"), "CURRICULUM_PATH": curriculum,
            "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ID": "555", "INSTAGRAM_KIT": "off", "SHARING_KIT": "off",
            "SVG_CARDS": "off", "CHANNEL_HANDLE": "@AgenticAIGenAI",
        }
        self.decisions = [Decision.APPROVED]
        self.drafted: list = []
        self.reviews: list = []
        self.created: list = []
        self.stubbed: list = []
        self.page_fails = 0
        self.searched: list = []
        for patcher in (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(main, "Telegram", Tg),
            mock.patch.object(main.anthropic, "Anthropic", lambda **kw: object()),
            mock.patch.object(main, "review", self.fake_review),
            mock.patch.object(main.lessons, "gather_lesson_sources", self.fake_sources),
            mock.patch.object(main.lessondraft, "draft_lesson", self.fake_draft),
            mock.patch.object(main.notes_page, "create_lesson_page", self.fake_create),
            mock.patch.object(main.notes_page, "stub_lesson_page", self.fake_stub),
            mock.patch.object(main, "gather_sources", self.fake_research),
            mock.patch.object(main, "prepare_sources", lambda client, model, pillar, sources, keys: sources),
            mock.patch.object(main, "draft_post", self.fake_post),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config = load_config(False)

    # --- fakes -----------------------------------------------------------------------------------------------------

    def fake_sources(self, keys, cur, lesson, history, seen, pool=None, get=None):
        self.searched.append(lesson.id)
        return lessons.LessonSources([object()], 2, {})

    def fake_draft(self, client, *, model, handle, cur, lesson, material, seen, previous, project_so_far):
        self.drafted.append((lesson.id, tuple(project_so_far), previous))
        series = cur.get_series(lesson.series)
        notes = ("notes.md holds the notes",) if series.track == "build" else ()
        text = getattr(self, "caption", None) or f"🎓 <b>{lesson.title}</b>\n{PAGE_LINE}\n\n📲 Join @AgenticAIGenAI"
        return LessonDraft(text=text, headline=lesson.title, urls=["https://docs.anthropic.com/en/docs/intro"],
                           lesson_id=lesson.id, series=series.id, part=lesson.part, track=series.track,
                           level=lesson.level, subtopics=tuple(lesson.subtopics), page=lesson_page(lesson.title),
                           project_notes=notes, notes=("one", "two"))

    def fake_create(self, page, *, handle, post=None):
        if self.page_fails:
            self.page_fails -= 1
            raise notes_page.NotesError("Telegraph createPage failed: ConnectionError")
        self.created.append(page.title)
        return CreatedPage(PAGE_URL, "Lesson-01-11", TOKEN)

    def fake_stub(self, created, title, post=None):
        self.assertEqual(created.token, TOKEN)
        self.stubbed.append(created.url)

    def fake_research(self, keys, pillar, seen):
        return ["a source"]

    def fake_post(self, client, *, model, handle, pillar, sources, history, now):
        self.drafted.append(("post", pillar.key))
        return Draft(text="🔧 <b>Fallback post</b>", headline="Fallback post", urls=["https://example.com/tool"])

    def fake_review(self, tg, admin_chat_id, draft, regenerate, **kwargs):
        self.reviews.append((draft.headline, kwargs["label"]))
        decision = self.decisions.pop(0)
        while decision == "regenerate":
            draft = regenerate([draft])
            decision = self.decisions.pop(0)
        return decision, draft

    # --- helpers ---------------------------------------------------------------------------------------------------

    def seed_history(self, entries):
        with open(self.history_path, "w", encoding="utf-8") as fh:
            json.dump(entries, fh)

    def run_slot(self, pillar="lesson", force=False):
        tracker = main._open_slot(self.config, NOW, "am", PILLARS[pillar], force)
        try:
            main._execute(self.config, False, NOW, "am", PILLARS[pillar], tracker)
        except Exception as exc:  # noqa: BLE001 - main.run() closes every failure through _close_failed
            return main._close_failed(tracker, str(exc)), exc
        return None, None

    def record(self):
        return L.load(self.ledger_path)[-1]

    def history(self):
        if not os.path.exists(self.history_path):
            return []
        with open(self.history_path, encoding="utf-8") as fh:
            return json.load(fh)

    def channel(self):
        return [s for tg in Tg.instances for s in tg.sent if s[1] == "@chan"]

    def admin(self):
        return [s for tg in Tg.instances for s in tg.sent if s[1] == "42"]

    def files_text(self):
        out = ""
        for path in (self.ledger_path, self.history_path):
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    out += fh.read()
        return out


def published(*ids):
    return [{"date": "2027-01-04", "slot": "am", "pillar": "lesson", "headline": i, "urls": [], "status": "published",
             "lesson_id": i, "message_id": 100 + n} for n, i in enumerate(ids)]


class FlowFL(LessonFlowCase):
    def test_published_lesson_records_history_and_ledger_fields(self):
        _, exc = self.run_slot()
        self.assertIsNone(exc)
        self.assertEqual(self.drafted[0][0], "zero-01")
        self.assertEqual(len(self.channel()), 1)
        self.assertIn(f'<a href="{PAGE_URL}">Read the full lesson</a>', self.channel()[0][2])
        rec = self.record()
        self.assertEqual((rec["status"], rec["lesson_id"], rec["page_url"], rec["message_id"]),
                         (L.PUBLISHED, "zero-01", PAGE_URL, 900))
        entry = self.history()[-1]
        for name, value in (("lesson_id", "zero-01"), ("series", "zero"), ("part", 1), ("track", "learn"),
                            ("page_url", PAGE_URL), ("message_id", 900), ("status", "published")):
            self.assertEqual(entry[name], value, name)
        self.assertIn("level", entry)
        self.assertIn("subtopics", entry)
        self.assertEqual(self.created, [entry["headline"]])
        self.assertEqual(self.stubbed, [])
        # the admin saw the lesson page as a file before the review, and the label names the lesson
        self.assertIn(("document", "42", "lesson-page.html", False), self.admin())
        self.assertIn("Lesson zero-01", self.reviews[0][1])
        self.assertIn("part 1/10", self.reviews[0][1])

    def test_build_passes_project_notes_on(self):
        self.seed_history(published("zero-01", "zero-02", "zero-03") + [dict(published("p-research-01")[0],
                          project_notes=["agent.py answers one question"], message_id=150)])
        self.run_slot("build")
        lesson, project, previous = self.drafted[0]
        self.assertEqual(lesson, "p-research-02")
        self.assertEqual(project, ("Step 1: agent.py answers one question",))
        self.assertEqual(previous[1], 150)
        self.assertEqual(self.history()[-1]["project_notes"], ["notes.md holds the notes"])

    def test_skip_records_a_skipped_entry_and_no_page(self):
        self.decisions = [Decision.SKIPPED]
        self.run_slot()
        self.assertEqual(self.channel(), [])
        self.assertEqual((self.record()["status"], self.record()["lesson_id"]), (L.SKIPPED, "zero-01"))
        self.assertEqual((self.history()[-1]["status"], self.history()[-1]["lesson_id"]), ("skipped", "zero-01"))
        self.assertEqual(self.created, [])  # PG1

    def test_timeout_is_expired_nothing_sent_and_no_page(self):
        self.decisions = [Decision.EXPIRED]
        self.run_slot()
        self.assertEqual(self.channel(), [])
        self.assertEqual((self.record()["status"], self.record()["lesson_id"]), (L.EXPIRED, "zero-01"))
        self.assertEqual(self.created, [])  # PG1
        self.assertEqual(lessons.missed_offers("zero-01", [], L.load(self.ledger_path), NOW.date()), [NOW.date()])

    def test_regenerate_drafts_the_same_lesson_and_resends_the_page_file(self):
        self.decisions = ["regenerate", "regenerate", Decision.SKIPPED]
        self.run_slot()
        self.assertEqual([d[0] for d in self.drafted], ["zero-01"] * 3)
        self.assertEqual(sum(1 for s in self.admin() if s[0] == "document"), 3)
        self.assertEqual(self.created, [])  # PG1

    def test_dry_run_drafts_but_records_and_creates_nothing(self):
        with mock.patch("builtins.print"):
            main._execute(self.config, True, NOW, "am", PILLARS["lesson"], None)
        self.assertEqual(self.drafted[0][0], "zero-01")
        self.assertFalse(os.path.exists(self.ledger_path))
        self.assertFalse(os.path.exists(self.history_path))
        self.assertEqual((self.created, Tg.instances), ([], []))  # PG1, D6-2: no page, nothing sent

    def test_fallback_runs_the_track_pillar_with_the_reason(self):
        _, exc = self.run_slot("build")  # nothing published: BUILD waits for zero-01
        self.assertIsNone(exc)
        self.assertEqual(self.drafted, [("post", "repos")])
        self.assertIn("Fallback: BUILD is waiting for zero-01", self.reviews[0][1])
        self.assertEqual(self.record()["pillar"], "repos")
        self.assertNotIn("lesson_id", self.record())
        self.assertNotIn("lesson_id", self.history()[-1])

    def test_no_official_source_falls_back_and_tells_the_admin(self):
        self.fake_sources = lambda *a, **k: lessons.LessonSources([], 0, {})
        with mock.patch.object(main.lessons, "gather_lesson_sources", self.fake_sources):
            self.run_slot()
        self.assertEqual(self.drafted, [("post", "workflows")])
        self.assertTrue(any("no official source found for zero-01" in s[2] for s in self.admin() if s[0] == "message"))
        self.assertIn("Fallback: no official source found for zero-01", self.reviews[0][1])

    def test_no_official_source_in_a_dry_run_sends_nothing(self):
        empty = lambda *a, **k: lessons.LessonSources([], 0, {})  # noqa: E731
        with mock.patch.object(main.lessons, "gather_lesson_sources", empty), mock.patch("builtins.print"):
            main._execute(self.config, True, NOW, "am", PILLARS["lesson"], None)
        self.assertEqual(self.drafted, [("post", "workflows")])
        self.assertEqual(Tg.instances, [])

    def test_other_pillars_are_unchanged(self):
        self.run_slot("repos")
        self.assertEqual(self.drafted, [("post", "repos")])
        self.assertEqual(self.searched, [])
        self.assertFalse([s for s in self.admin() if s[0] == "document"])


class PagesPG(LessonFlowCase):
    def test_pg2_page_creation_fails_nothing_sent_and_the_lesson_stays_next(self):
        self.page_fails = 2
        outcome, exc = self.run_slot()
        self.assertIsInstance(exc, main.RunFailed)
        self.assertIn("lesson page could not be created", str(exc))
        self.assertEqual(self.channel(), [])
        rec = self.record()
        self.assertEqual(rec["status"], L.FAILED)
        self.assertTrue(rec["reason"].startswith("lesson page could not be created"), rec["reason"])
        self.assertIn("Nothing was published", outcome)
        self.assertEqual(lessons.missed_offers("zero-01", self.history(), L.load(self.ledger_path), NOW.date()), [])
        self.assertEqual(lessons.select_lesson(main.load_curriculum(), self.history(), L.load(self.ledger_path),
                                               "learn", NOW).lesson.id, "zero-01")

    def test_pg3_definite_rejection_stubs_the_page_and_names_it(self):
        Tg.reject = PublishError("Bad Request: chat not found")
        outcome, exc = self.run_slot()
        self.assertEqual(self.stubbed, [PAGE_URL])
        rec = self.record()
        self.assertEqual((rec["status"], rec["orphan_page"]), (L.FAILED, PAGE_URL))
        self.assertIn(PAGE_URL, str(exc))
        self.assertIn(PAGE_URL, outcome)
        self.assertEqual(self.channel(), [])

    def test_pg4_uncertain_send_leaves_the_page_and_the_slot_publishing(self):
        Tg.reject = uncertain_error()
        outcome, exc = self.run_slot()
        self.assertIsInstance(exc, main.RunFailed)
        self.assertEqual(self.stubbed, [])
        self.assertEqual(self.record()["status"], L.PUBLISHING)
        self.assertEqual(self.record()["page_url"], PAGE_URL)
        self.assertNotIn("Nothing was published", outcome)
        # the lesson is never offered again automatically
        self.assertIsNone(lessons.select_lesson(main.load_curriculum(), [], L.load(self.ledger_path), "learn", NOW).lesson)

    def test_pg5_the_telegraph_token_is_never_written_or_logged(self):
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("autopost").debug("start")
            self.run_slot()
            Tg.reject = PublishError("Bad Request")
            self.run_slot()
        self.assertNotIn(TOKEN, self.files_text())
        self.assertNotIn(TOKEN, "\n".join(logs.output))
        self.assertNotIn(TOKEN, json.dumps([s for tg in Tg.instances for s in tg.sent], default=str))

    def test_pg6_caption_over_1024_with_the_link_fails_closed_and_stubs(self):
        self.caption = f"🎓 <b>Long</b>\n{'x' * 1100}\n{PAGE_LINE}"
        outcome, exc = self.run_slot()
        self.assertIn("over 1024 characters with the lesson-page link", str(exc))
        self.assertEqual(self.channel(), [])
        self.assertEqual(self.stubbed, [PAGE_URL])
        self.assertEqual((self.record()["status"], self.record()["orphan_page"]), (L.FAILED, PAGE_URL))


class EnsurePublishableEP1(LessonFlowCase):
    def test_ep1_mr6_selection_returns_a_published_lesson_and_approve_refuses_it(self):
        self.seed_history(published("zero-01"))
        cur = main.load_curriculum()
        real = lessons.ensure_publishable
        calls = []

        def at_selection_only(lesson_id, history, records):
            calls.append(lesson_id)
            return "" if len(calls) == 1 else real(lesson_id, history, records)

        with mock.patch.object(main.lessons, "select_lesson", lambda *a: lessons.Selection(cur.lessons["zero-01"])), \
                mock.patch.object(main.lessons, "ensure_publishable", at_selection_only):
            outcome, exc = self.run_slot()
        self.assertEqual(calls, ["zero-01", "zero-01"])
        self.assertIn("already published (message 100)", str(exc))
        self.assertEqual(self.channel(), [])
        self.assertEqual(self.created, [])
        rec = self.record()
        self.assertEqual(rec["status"], L.FAILED)
        self.assertIn("already published (message 100)", rec["reason"])
        self.assertIn("Nothing was published", outcome)

    def test_a_published_lesson_is_refused_at_selection_too(self):
        self.seed_history(published("zero-01"))
        cur = main.load_curriculum()
        with mock.patch.object(main.lessons, "select_lesson", lambda *a: lessons.Selection(cur.lessons["zero-01"])):
            self.run_slot()
        self.assertEqual(self.drafted, [("post", "workflows")])
        self.assertIn("Lesson zero-01 is already published", self.reviews[0][1])


class ManualRunsMR(LessonFlowCase):
    live = True

    def test_mr5_a_published_lesson_is_never_drafted_by_any_kind_of_run(self):
        self.seed_history(published("zero-01"))
        for event, force in (("schedule", False), ("workflow_dispatch", False), ("workflow_dispatch", True)):
            os.environ["GITHUB_EVENT_NAME"] = event
            if os.path.exists(self.ledger_path):
                os.remove(self.ledger_path)
            self.seed_history(published("zero-01"))  # each run starts from the same state (no skips counted)
            self.drafted.clear()
            self.decisions = [Decision.SKIPPED]
            self.run_slot(force=force)
            self.assertEqual(self.drafted[0][0], "zero-02", (event, force))
        self.drafted.clear()
        with mock.patch("builtins.print"):
            main._execute(self.config, True, NOW, "am", PILLARS["lesson"], None)
        self.assertEqual(self.drafted[0][0], "zero-02")

    def test_mr1_there_is_no_input_that_names_a_lesson(self):
        with open(os.path.join(ROOT, ".github", "workflows", "autopost.yml"), encoding="utf-8") as fh:
            workflow = fh.read()
        self.assertNotIn("lesson_id", workflow)
        self.assertIn("options: [auto, repos, workflows, research, roundup, cheatsheet, interview, studynotes, poll, lesson, build]",
                      workflow)
        with mock.patch.object(main.sys, "argv", ["main.py", "--lesson", "zero-05"]), mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                main.parse_args()


class RunGuardsD6D9(LessonFlowCase):
    def run_main(self, *argv):
        # P1.2c: at NOW (Monday 10:05 IST); a scheduled run carries the payload of its cron (30 4, 5 min late).
        event = schedule_env(self.tmp, NOW) if os.environ.get("GITHUB_EVENT_NAME") == "schedule" else {}
        with mock.patch.object(main.sys, "argv", ["main.py", *argv]), mock.patch.object(main, "datetime", fixed_clock(NOW)), \
                mock.patch.dict(os.environ, event):
            return main.run()

    def assert_nothing_happened(self):
        self.assertFalse(os.path.exists(self.ledger_path))
        self.assertFalse(os.path.exists(self.history_path))
        self.assertEqual(self.drafted, [])
        self.assertEqual([s for tg in Tg.instances for s in tg.sent if s[1] == "@chan"], [])

    def test_d6_1_real_lesson_runs_wait_for_a_live_plan(self):
        os.environ.update(GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch")
        for argv, env in ((("--pillar", "lesson"), {}), (("--pillar", "build"), {}), ((), {"FORCE_PILLAR": "build"})):
            with mock.patch.dict(os.environ, env):
                with self.assertLogs("autopost", "ERROR") as logs:
                    self.assertEqual(self.run_main(*argv), 2)
            self.assertIn("lesson posts start when the weekly plan is live", "\n".join(logs.output))
            self.assert_nothing_happened()

    def test_d6_2_a_dry_run_drafts_the_next_lesson_while_proposed(self):
        with mock.patch("builtins.print"):
            self.assertEqual(self.run_main("--pillar", "lesson", "--dry-run"), 0)
        self.assertEqual(self.drafted[0][0], "zero-01")
        self.assertFalse(os.path.exists(self.ledger_path))
        self.assertFalse(os.path.exists(self.history_path))
        self.assertEqual(self.created, [])


class RunGuardsLive(LessonFlowCase):
    live = True

    def run_main(self, *argv):
        # P1.2c: at NOW (Monday 10:05 IST); a scheduled run carries the payload of its cron (30 4, 5 min late).
        event = schedule_env(self.tmp, NOW) if os.environ.get("GITHUB_EVENT_NAME") == "schedule" else {}
        with mock.patch.object(main.sys, "argv", ["main.py", *argv]), mock.patch.object(main, "datetime", fixed_clock(NOW)), \
                mock.patch.dict(os.environ, event):
            return main.run()

    def test_d9_1_a_live_plan_still_publishes_only_from_github_actions(self):
        for env in ({"GITHUB_EVENT_NAME": ""}, {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": ""},
                    {"GITHUB_ACTIONS": "false", "GITHUB_EVENT_NAME": "schedule"}):
            with mock.patch.dict(os.environ, env):
                with self.assertLogs("autopost", "ERROR") as logs:
                    self.assertEqual(self.run_main("--pillar", "lesson"), 2)
            self.assertIn("lesson posts publish only from GitHub Actions", "\n".join(logs.output))
        self.assertFalse(os.path.exists(self.ledger_path))
        self.assertFalse(os.path.exists(self.history_path))
        self.assertEqual(self.drafted, [])
        self.assertEqual(Tg.instances, [])

    def test_the_guard_answers(self):
        actions = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "schedule"}
        self.assertEqual(main.lesson_run_problem(False, actions), "")
        self.assertEqual(main.lesson_run_problem(False, {}), "lesson posts publish only from GitHub Actions.")
        self.assertEqual(main.lesson_run_problem(True, {}), "")


if __name__ == "__main__":
    unittest.main()
