"""Real-git end-to-end scenarios E4, E5a, E5b, E9 and E10 (spec digest 1, S8).

Same harness as tests/test_checkpoint.py: a bare repository stands in for GitHub, every runner is a real clone, the
real `_open_slot` / `_execute`, checkpoint, claim and merge run, and the save step is the workflow's own script run
with bash. `--resolve-lesson` runs from a separate laptop clone with its own git identity. Only Telegram, drafting,
the review (Approve) and the Telegraph page are fake.
"""
import json
import os
import unittest
from dataclasses import dataclass
from unittest import mock

import main
from autopost import claim as claim_mod
from autopost import ledgerdoc, lessons, resolve
from autopost import ledger as L
from autopost.lessondraft import PAGE_LINE
from autopost.lessondraft import LessonDraft as RealLessonDraft
from autopost.notes_page import LessonPage, LessonSection
from autopost.publisher import PublishError
from tests.test_checkpoint import (ADMIN, CHANNEL, LATER, LESSON, NOW, LessonDraft, RealGitCase, git, read, sid)
from tests.test_ledger import FakeTelegram

LESSONS = {LESSON, "p-x-02"}


class CountingTelegram(FakeTelegram):
    """Channel posts get increasing message IDs (900, 901, ...), so M1 and M2 differ."""

    next_id = 900

    def send_message(self, chat_id, text, reply_markup=None, *, preview=True, silent=False):
        self.sent.append(("message", chat_id, text, silent))
        if chat_id != CHANNEL:
            return 1
        CountingTelegram.next_id += 1
        return CountingTelegram.next_id - 1

    def send_document(self, chat_id, data, filename, caption=""):
        self.sent.append(("document", chat_id, filename, False))
        return 1


@dataclass(frozen=True)
class Rejected(LessonDraft):
    """Telegram refuses the post (a definite rejection): nothing is in the channel."""

    def send(self, tg, chat_id, reply_markup=None):
        raise PublishError("Bad Request: message is too long")


@dataclass(frozen=True)
class NoAnswer(LessonDraft):
    """The request gets no answer and nothing is delivered: an uncertain send."""

    def send(self, tg, chat_id, reply_markup=None):
        exc = PublishError("Telegram did not answer")
        exc.uncertain = True
        raise exc


@dataclass(frozen=True)
class SentThenLost(LessonDraft):
    """Telegram records the post, then the runner is lost before the answer is handled (E4)."""

    def send(self, tg, chat_id, reply_markup=None):
        tg.send_message(chat_id, self.question)
        raise RuntimeError("RunnerLost")


def real_lesson_draft(lesson_id: str = LESSON) -> RealLessonDraft:
    page = LessonPage("Lesson", (LessonSection("A", ("Text.",)),))
    return RealLessonDraft(text=f"🎓 <b>Lesson</b>\n{PAGE_LINE}", headline="Lesson", urls=["https://docs.example.com/a"],
                           lesson_id=lesson_id, series="p-x", part=1, track="build", level="beginner", page=page)


class ScenarioCase(RealGitCase):
    def setUp(self):
        super().setUp()
        CountingTelegram.next_id = 900
        patcher = mock.patch.object(main, "Telegram", CountingTelegram)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pages: list = []
        patcher = mock.patch.object(main.notes_page, "create_lesson_page", lambda *a, **k: self.pages.append(a) or None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.laptop = os.path.join(self.tmp, "laptop")
        self.laptop_ready = False

    def with_draft(self, name, run_id, slot, draft_cls=LessonDraft, lesson=LESSON, **kw):
        r = self.runner(name, run_id, slot)
        self.drafts[run_id] = draft_cls("Lesson: state in LangGraph?", ("a", "b", "c", "d"), lesson_id=lesson, run=run_id, **kw)
        return r

    def resolve(self, lesson=LESSON, **kw):
        if not self.laptop_ready:
            git(self.tmp, "clone", "-q", self.bare, self.laptop)
            self.laptop_ready = True
        git(self.laptop, "pull", "-q", "--ff-only", "origin", "main")
        lines: list = []
        env = {"GIT_AUTHOR_NAME": "Laptop User", "GIT_AUTHOR_EMAIL": "me@example.com",
               "GIT_COMMITTER_NAME": "Laptop User", "GIT_COMMITTER_EMAIL": "me@example.com"}
        with mock.patch.dict(os.environ, env):
            code = resolve.run(resolve.Request(lesson_id=lesson, **kw), self.laptop, lesson_ids=LESSONS, now=LATER,
                               out=lines.append)
        return code, "\n".join(lines)

    def owner_token(self, lesson=LESSON, n=0) -> str:
        rec = self.bare_doc().lessons[lesson]
        return json.loads(sorted(rec.owners)[n])[3]

    def state(self, lesson=LESSON):
        doc = self.bare_doc()
        return lessons.lesson_state(self.bare_history(), ledgerdoc.doc_records(doc, trim=False))

    def view(self):
        return ledgerdoc.view(self.bare_doc())

    def uncertain_alerts(self) -> list:
        return [t for t in self.admin() if "may already be in the channel" in t or "stopped while publishing" in t]


class RunnerLostE4(ScenarioCase):
    def test_e4_post_recorded_then_runner_lost(self):
        a = self.with_draft("a", "555", "mid", SentThenLost)
        _, exc = self.run_slot(a)
        self.assertIsNotNone(exc)
        self.assertEqual(len(self.channel()), 1)
        rmtree_clone = a.path  # the clone is gone: its save never runs
        self.assertTrue(os.path.isdir(rmtree_clone))
        slot = self.bare_slot(sid("mid"))
        self.assertEqual((slot["status"], slot["attempts"]), (L.PUBLISHING, 1))
        # The backup cron (a fresh clone, 40 minutes later): decide refuses, no draft, one alert, `alerted` saved.
        backup = self.runner("backup", "556", "mid")
        drafted = []
        self.drafts["556"] = None
        with mock.patch.object(main, "draft_poll", lambda *a, **k: drafted.append(1)):
            tracker, _ = self.run_slot(backup, event="schedule", now=LATER)
        self.assertIsNone(tracker)
        self.assertEqual(drafted, [])
        self.assertEqual(len(self.channel()), 1)  # total sends 1
        alerts = [t for t in self.admin() if sid("mid") in t and "may already be in the channel" in t]
        self.assertEqual(len(alerts), 1)
        self.save(backup)
        self.assertTrue(self.bare_slot(sid("mid"))["alerted"])
        backup2 = self.runner("backup2", "557", "mid")
        self.run_slot(backup2, event="schedule", now=LATER)
        self.assertEqual(len([t for t in self.admin() if sid("mid") in t and "may already be in the channel" in t]), 1)
        # The lesson is not offered and nothing that depends on it can run.
        state = self.state()
        self.assertIn(LESSON, state.maybe_out)
        self.assertNotIn(LESSON, state.published)
        self.assertFalse(self.view().claimable(LESSON))
        self.assertIn("may already be in the channel", lessons.ensure_publishable(LESSON, self.bare_history(),
                                                                               ledgerdoc.doc_records(self.bare_doc(), trim=False)))


class AlreadyPublishedE9(ScenarioCase):
    def publish_x(self, stale_snapshot: bool):
        """A claims X and is rejected (released); B claims seq 2 and publishes M. Returns a stale clone made while
        GitHub showed B's claim but not yet B's post (B's own `claimed` snapshot plus A's released predecessor)."""
        a = self.with_draft("a", "501", "am", Rejected)
        _, exc = self.run_slot(a)
        self.assertIsInstance(exc, main.RunFailed)
        self.save(a)
        b = self.with_draft("b", "502", "mid")
        with mock.patch.object(main.claim_mod, "push_posted", lambda repo: False):  # the post-send push is held back
            _, exc = self.run_slot(b)
        self.assertIsNone(exc)
        stale = self.runner("stale", "503", "pm") if stale_snapshot else None
        self.save(b)
        return stale

    def assert_published_once(self, m=900):
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.message_id, a.seq, a.open, a.k5), ("published", m, 2, [], False))
        self.assertEqual(len([e for e in self.bare_history() if e.get("lesson_id") == LESSON]), 1)

    def test_e9_case1_ensure_publishable_refuses_before_any_claim(self):
        self.publish_x(stale_snapshot=False)
        self.assert_published_once()
        c = self.runner("c", "504", "pm")
        self.drafts["504"] = real_lesson_draft()  # selection "patched" to return X
        checkpoints = self.subjects().count(claim_mod.CHECKPOINT_MESSAGE)
        sent = len(self.channel())
        _, exc = self.run_slot(c)
        self.assertIsInstance(exc, main.RunFailed)
        self.assertIn("already published (message 900)", str(exc))
        self.assertEqual(len(self.channel()), sent)  # 0 sends
        self.assertEqual(self.pages, [])  # no page
        self.assertEqual(self.subjects().count(claim_mod.CHECKPOINT_MESSAGE), checkpoints)  # no claim commit
        self.save(c)
        self.assertEqual(self.bare_slot(sid("pm"))["status"], L.FAILED)
        self.assert_published_once()
        self.assert_clean()

    def test_e9_case2_the_claim_layer_refuses_on_remote_state(self):
        self.publish_x(stale_snapshot=False)
        c = self.with_draft("c", "504", "pm")  # a draft that skips ensure_publishable: only the claim layer is left
        _, exc = self.run_slot(c)
        self.assertIn("already published (message 900)", str(exc))
        self.assertEqual(len(self.channel()), 1)
        self.assert_published_once()

    def stale_merge(self, stale_first: bool):
        stale = self.publish_x(stale_snapshot=True)
        before = read(stale.ledger)
        self.assertIn(b'"claimed_at"', before)
        if stale_first:  # replay: the stale copy is saved again after GitHub already has the post
            git(stale.path, "commit", "-q", "--allow-empty", "-m", "noop")
        self.save(stale)
        self.assert_published_once()
        code, out = self.resolve(owner=self.owner_token(n=1), not_published=True, yes=True)
        self.assertEqual(code, resolve.REFUSED, out)
        self.assert_clean()

    def test_e9_stale_copies_merge_in_either_order(self):
        self.stale_merge(stale_first=False)

    def test_e9_stale_copies_merge_in_the_other_order(self):
        self.stale_merge(stale_first=True)


class NeverPublishedE10(ScenarioCase):
    def blocked_not_published(self, claimable: bool):
        state = self.state()
        self.assertNotIn(LESSON, state.published)
        self.assertEqual([e for e in self.bare_history() if e.get("lesson_id") == LESSON], [])  # no history entry
        self.assertEqual(self.view().claimable(LESSON), claimable)
        report = "\n".join(resolve.consistency_report(self.bare_doc(), self.bare_history()))
        self.assertNotIn("published 900", report)

    def test_e10a_released_after_a_definite_rejection(self):
        a = self.with_draft("a", "601", "am", Rejected)
        self.run_slot(a)
        self.save(a)
        self.assertEqual(self.view().analyses[LESSON].state, "released")
        self.blocked_not_published(claimable=True)

    def test_e10b_released_after_an_unconfirmed_checkpoint(self):
        a = self.with_draft("a", "602", "am")
        self.faults.land_but_fail, self.faults.fetch_fail_after_landing = 1, 99
        _, exc = self.run_slot(a)
        self.assertIsInstance(exc, main.RunFailed)
        self.assertEqual(self.channel(), [])
        self.faults.land_but_fail, self.faults.fetch_fail_after_landing = 0, 0
        self.save(a)
        self.blocked_not_published(claimable=True)

    def uncertain(self):
        a = self.with_draft("a", "603", "am", NoAnswer)
        _, exc = self.run_slot(a)
        self.assertIsInstance(exc, main.RunFailed)
        self.save(a)
        self.blocked_not_published(claimable=False)  # (c) live: not claimable by others
        b = self.with_draft("b", "604", "mid")
        _, exc = self.run_slot(b)
        self.assertIn("claimed by", str(exc))
        self.assertEqual(self.channel(), [])
        return a

    def test_e10c_live_then_published_by_hand(self):
        self.uncertain()
        stale = self.runner("stale", "605", "pm")  # a clone made before the resolution
        code, out = self.resolve(owner=self.owner_token(), published="777", yes=True)
        self.assertEqual(code, 0, out)
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.message_id), ("published", 777))
        self.assertEqual((self.bare_slot(sid("am"))["status"], self.bare_slot(sid("am"))["message_id"]), (L.PUBLISHED, 777))
        self.assertEqual([e["message_id"] for e in self.bare_history() if e.get("lesson_id") == LESSON], [777])
        self.save(stale)  # the other merge order: an older copy arrives after the resolution
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.message_id, a.open), ("published", 777, []))
        self.assertEqual(self.bare_slot(sid("am"))["status"], L.PUBLISHED)

    def test_e10c_live_then_not_published_by_hand_and_claimed_at_seq_2(self):
        self.uncertain()
        code, out = self.resolve(owner=self.owner_token(), not_published=True, yes=True)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.view().claimable(LESSON))
        c = self.with_draft("c", "606", "pm")
        _, exc = self.run_slot(c)
        self.assertIsNone(exc)
        self.save(c)
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.seq, a.message_id, a.open), ("published", 2, 900, []))
        self.assertEqual(len(self.channel()), 1)


class UncertainThenRetryE5(ScenarioCase):
    """E5a: attempt 1 delivers nothing and gets no answer; the channel is checked; --not-published; attempt 2
    publishes M2. E5b: afterwards X is never offered again, and a run patched to select X is refused."""

    def e5a(self, stale_last: bool):
        a = self.with_draft("a", "701", "mid", NoAnswer)
        _, exc = self.run_slot(a)
        self.assertIsInstance(exc, main.RunFailed)
        stale = self.runner("stale", "702", "pm")  # clone A's state is saved later (stale)
        if not stale_last:
            self.save(a)
        backup = self.runner("backup", "703", "mid")
        tracker, _ = self.run_slot(backup, event="schedule", now=LATER)  # the backup cron
        self.assertIsNone(tracker)
        self.assertEqual(len(self.uncertain_alerts()), 1)  # one uncertain alert
        self.save(backup)
        nxt = self.with_draft("next", "704", "pm")  # the next lesson run for X: blocked
        _, exc = self.run_slot(nxt)
        self.assertIn("claimed by", str(exc))
        self.save(nxt)
        slot = self.bare_slot(sid("mid"))
        self.assertFalse([k for k in slot if k.startswith("resolved_")])  # no resolved_* before the command
        before = self.bare_bytes("ledger.json")
        code, out = self.resolve(owner=self.owner_token(), not_published=True)  # preview
        self.assertEqual(code, 0, out)
        self.assertEqual(self.bare_bytes("ledger.json"), before)
        code, out = self.resolve(owner=self.owner_token(), not_published=True, yes=True)
        self.assertEqual(code, 0, out)
        retry = self.with_draft("retry", "705", "mid")  # attempt 2 of the same slot
        _, exc = self.run_slot(retry, event="workflow_dispatch", now=LATER)
        self.assertIsNone(exc)
        self.save(retry)
        if stale_last:
            self.save(a)
        self.save(stale)
        return a

    def assert_e5a_final(self):
        slot = self.bare_slot(sid("mid"))
        self.assertEqual((slot["status"], slot["attempts"], slot["message_id"]), (L.PUBLISHED, 2, 900))
        self.assertEqual([p.get("resolved_as") for p in slot["prior"]], ["not_published"])
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.seq, a.message_id, a.open, a.k5), ("published", 2, 900, [], False))
        self.assertEqual(len(self.channel()), 1)  # delivered for X = 1
        entries = [e for e in self.bare_history() if e.get("lesson_id") == LESSON]
        self.assertEqual([e["message_id"] for e in entries], [900])
        self.assertEqual(entries[0]["entry_id"], f"{sid('mid')}/705/2/published")
        before = self.bare_bytes("ledger.json")
        code, out = self.resolve(owner=self.owner_token(n=0), not_published=True, yes=True)  # re-push: nothing changes
        self.assertEqual(code, resolve.REFUSED, out)
        self.assertEqual(self.bare_bytes("ledger.json"), before)

    def test_e5a_stale_clone_saves_first(self):
        self.e5a(stale_last=False)
        self.assert_e5a_final()

    def test_e5a_stale_clone_saves_last(self):
        self.e5a(stale_last=True)
        self.assert_e5a_final()

    def test_e5b_x_is_never_offered_again(self):
        self.e5a(stale_last=True)
        records = ledgerdoc.doc_records(self.bare_doc(), trim=False)
        self.assertIn(LESSON, lessons.lesson_state(self.bare_history(), records).published)
        s3 = self.runner("s3", "801", "pm")
        self.drafts["801"] = real_lesson_draft()  # selection patched to return X at S3
        checkpoints = self.subjects().count(claim_mod.CHECKPOINT_MESSAGE)
        _, exc = self.run_slot(s3)
        self.assertIn("already published (message 900)", str(exc))
        self.assertEqual(len(self.channel()), 1)
        self.assertEqual(self.pages, [])
        self.assertEqual(self.subjects().count(claim_mod.CHECKPOINT_MESSAGE), checkpoints)
        before = ledgerdoc.parse_doc(self.bare_bytes("ledger.json"))
        self.save(s3)
        after = self.bare_doc()
        new = [r for r in after.slots if r not in before.slots]
        self.assertEqual([(r["slot_id"], r["status"]) for r in new], [(sid("pm"), L.FAILED)])  # only S3 `failed`
        self.assertEqual(self.bare_slot(sid("pm")).get("checkpoint"), None)
        code, out = self.resolve(owner=self.owner_token(n=0), not_published=True, yes=True)
        self.assertEqual(code, resolve.REFUSED, out)
        self.assertEqual(len([e for e in self.bare_history() if e.get("lesson_id") == LESSON]), 1)
        report = resolve.consistency_report(self.bare_doc(), self.bare_history())
        self.assertIn("Problems: 0", "\n".join(report))


if __name__ == "__main__":
    unittest.main()
