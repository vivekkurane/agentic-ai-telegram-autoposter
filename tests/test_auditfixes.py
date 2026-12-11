"""Regression tests for the defects found in the P1.2a final audit (C1, H1, M1, M2, M3).

C1: a failed `git show` is never read as an empty file (checkpoint, claim, post-send push, --resolve-lesson, the save
    step's merge).
H1: the suite never inherits the GitHub runner's variables, and no test can push from the real checkout.
M1: an error or a cancel after the claim push still ends our own claim and stubs the lesson page.
M2: a byte-order mark in subscribers.csv no longer stops the save (only ledger.json is read strictly).
M3: a hand-edited `prior` or `attempts` in a slot record does not crash the merge, and nothing in `prior` is lost.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import main
import tests as test_package
import tests.test_checkpoint as tc
import tests.test_resolve as tr
from autopost import claim as claim_mod
from autopost import gitops, ledgerdoc, resolve, statefiles
from autopost import ledger as L
from autopost.pillars import PILLARS
from tests.lessonfix import owner, record
from tests.test_ledger import FakeTelegram

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SID = "2026-12-14-1900-IST"


# --- C1 --------------------------------------------------------------------------------------------------------

class ShowReadsC1(tc.RealGitCase):
    def seed_path(self) -> str:
        return os.path.join(self.tmp, "seed")

    def test_show_tells_a_missing_file_from_a_failed_read(self):
        repo = self.seed_path()
        self.assertEqual(gitops.show(repo, "HEAD", "ledger.json"), b"[]\n")
        self.assertIsNone(gitops.show(repo, "HEAD", "no-such-file.json"))  # missing: None, as before
        self.faults.show_fail = 1
        with self.assertRaises(gitops.GitError):  # the file is there but could not be read: never "empty"
            gitops.show(repo, "HEAD", "ledger.json")
        with self.assertRaises(gitops.GitError):  # an unknown commit is an error too
            gitops.show(repo, "f" * 40, "ledger.json")

    def test_a_stale_clone_whose_reads_fail_never_sends_a_published_lesson_again(self):
        """The audit's reproduction: before the fix run B sent the lesson a second time and replaced A's records."""
        a = self.runner("a", "401", "am", lesson=tc.LESSON)
        b = self.runner("b", "402", "pm", lesson=tc.LESSON)  # cloned now: stale once A has published
        self.run_slot(a)
        self.save(a)
        self.assertEqual(len(FakeTelegram.to_channel()), 1)
        before = git_tip(self)
        a_owner = self.bare_lesson().owner
        self.faults.show_fail = 4
        tracker, exc = self.run_slot(b)
        self.assertIsInstance(exc, main.RunFailed)
        self.assertIn("nothing was sent", str(exc))
        self.assertEqual(len(FakeTelegram.to_channel()), 1)  # still one send
        self.assertEqual(git_tip(self), before)  # B pushed nothing
        self.assertEqual(self.bare_lesson().owner, a_owner)
        self.assertTrue(self.bare_lesson().published)
        self.assertEqual(tracker.status, L.FAILED)

    def test_a_checkpoint_whose_reads_fail_sends_nothing_and_pushes_nothing(self):
        r = self.runner("a", "501", "pm")
        before = git_tip(self)
        self.faults.show_fail = 99
        tracker, exc = self.run_slot(r)
        self.assertEqual(str(exc), claim_mod.NOT_CONFIRMED)
        self.assertEqual(FakeTelegram.to_channel(), [])
        self.assertEqual(git_tip(self), before)

    def test_the_post_send_push_is_skipped_when_a_read_fails(self):
        r = self.runner("a", "601", "pm")
        with open(r.ledger, "wb") as fh:
            fh.write(b'[{"slot_id": "x"}]\n')  # something new to push
        before = git_tip(self)
        self.faults.show_fail = 99
        with self.assertLogs("autopost", "WARNING"):
            self.assertFalse(claim_mod.push_posted(claim_mod.Repo(r.path)))
        self.assertEqual(git_tip(self), before)

    def test_the_save_step_merge_stops_instead_of_writing_over_github(self):
        r = self.runner("a", "701", "pm")
        with open(r.ledger, "wb") as fh:
            fh.write(b'[{"slot_id": "local-only"}]\n')
        before = tc.read(r.ledger)
        cwd = os.getcwd()
        os.chdir(r.path)
        self.addCleanup(os.chdir, cwd)
        git_out = tc.git(r.path, "fetch", "-q", "origin", "main")
        self.assertEqual(git_out.returncode, 0)
        self.faults.show_fail = 1
        with self.assertRaises(gitops.GitError):
            statefiles.merge_with("FETCH_HEAD", r.path)
        self.assertEqual(tc.read(r.ledger), before)  # nothing rewritten


def git_tip(case) -> str:
    return tc.git(case.tmp, "--git-dir", case.bare, "rev-parse", "main").stdout.decode().strip()


class ResolveReadsC1(tr.ResolveCase):
    def test_a_failed_read_on_the_tip_is_refused_and_writes_nothing(self):
        self.seed([record("x", owners=[owner(tr.X1)])])
        self.faults.show_fail = 1
        out = self.refused("x", owner=tr.X1[3], published="7", yes=True)
        self.assertIn("could not read the state on GitHub", out)
        # without the fault the same command writes
        self.written("x", owner=tr.X1[3], published="7")


# --- H1 --------------------------------------------------------------------------------------------------------

class SuiteIsolationH1(unittest.TestCase):
    def test_the_runner_variables_never_reach_the_tests(self):
        for name in ("GITHUB_ACTIONS", "GITHUB_EVENT_NAME", "GITHUB_RUN_ID", "GITHUB_REF_NAME"):
            self.assertNotIn(name, os.environ, name)

    def test_no_test_can_push_from_the_real_checkout(self):
        outside = os.path.dirname(test_package.TEMP_ROOT)  # always outside the temp folder, wherever the repo lives
        real = mock.Mock(side_effect=AssertionError("real git was reached"))
        with mock.patch.object(test_package, "_real_runner", real):
            self.assertIs(gitops.runner, test_package._guarded_runner)
            with self.assertRaisesRegex(AssertionError, "outside the temp folder"):
                gitops.push(outside, "origin", "HEAD", "never-used")
        real.assert_not_called()
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(test_package.inside_temp(temp))
        self.assertFalse(test_package.inside_temp(outside))

    def test_the_publishing_tests_pass_with_the_runner_variables_set(self):
        """The audit found 12 failures in these classes under GITHUB_ACTIONS=true; they ran only as a laptop."""
        env = dict(os.environ, GITHUB_ACTIONS="true", CI="true", GITHUB_EVENT_NAME="schedule", GITHUB_RUN_ID="999",
                   GITHUB_REF_NAME="main", PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_ledger.RunFlowTests", "tests.test_ledger.CancellationTests",
             "tests.test_ledger.CancelDuringSendTests"],
            cwd=ROOT, env=env, capture_output=True, timeout=600,
        )
        tail = result.stderr.decode("utf-8", "replace")[-2000:]
        self.assertEqual(result.returncode, 0, tail)
        self.assertIn("OK", tail)


# --- M1 --------------------------------------------------------------------------------------------------------

class StopsAfterTheClaimPushM1(tc.RealGitCase):
    def assert_released_on_github(self):
        a = self.bare_lesson()
        self.assertEqual(a.live, [])
        self.assertTrue(ledgerdoc.view(self.bare_doc()).claimable(tc.LESSON))

    def test_an_unreadable_tip_during_verification_releases_our_claim(self):
        r = self.runner("a", "801", "pm", lesson=tc.LESSON)
        with mock.patch.object(claim_mod, "verify", side_effect=ValueError("remote ledger unreadable")), \
                self.assertLogs("autopost", "WARNING"):
            tracker, exc = self.run_slot(r)
        self.assertEqual(str(exc), claim_mod.NOT_CONFIRMED)
        self.assertEqual(FakeTelegram.to_channel(), [])
        self.assertEqual(tracker.status, L.FAILED)
        self.save(r)
        self.assert_released_on_github()

    def test_an_unexpected_error_during_verification_releases_our_claim(self):
        r = self.runner("a", "802", "pm", lesson=tc.LESSON)
        with mock.patch.object(claim_mod, "verify", side_effect=TypeError("bug")), self.assertLogs("autopost", "WARNING"):
            tracker, exc = self.run_slot(r)
        self.assertEqual(str(exc), claim_mod.NOT_CONFIRMED)
        self.assertEqual(FakeTelegram.to_channel(), [])
        self.save(r)
        self.assert_released_on_github()

    def test_a_cancel_during_verification_releases_our_claim(self):
        r = self.runner("a", "803", "pm", lesson=tc.LESSON)
        with mock.patch.dict(os.environ, r.env("workflow_dispatch")):
            tracker = main._open_slot(r.config, tc.NOW, r.slot, PILLARS["poll"], False)
            with mock.patch.object(claim_mod, "verify", side_effect=KeyboardInterrupt), \
                    self.assertLogs("autopost", "WARNING"):
                try:
                    main._execute(r.config, False, tc.NOW, r.slot, PILLARS["poll"], tracker)
                    code = None
                except KeyboardInterrupt as exc:
                    code = main._stop_cancelled(tracker, exc)
        self.assertEqual(code, 130)
        self.assertEqual(FakeTelegram.to_channel(), [])
        self.assertEqual(tracker.status, L.FAILED)
        self.save(r)
        self.assert_released_on_github()


class PageStubsM1(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def tracker(self, **fields) -> L.Tracker:
        rec = {"slot_id": SID, "date": "2026-12-14", "slot": "pm", "attempts": 1, "page_url": "https://telegra.ph/x",
               **fields}
        return L.Tracker(os.path.join(self.tmp, "ledger.json"), [rec], rec)

    def test_the_page_is_stubbed_once_however_many_paths_ask(self):
        calls = []
        with mock.patch.object(main.notes_page, "stub_lesson_page", lambda created, title: calls.append(title)):
            stub = main._page_stubber(object(), "Lesson")
            stub()
            stub()
        self.assertEqual(calls, ["Lesson"])

    def test_close_failed_stubs_the_page_only_when_nothing_was_sent(self):
        cases = [
            ({"status": L.AWAITING}, 1, "Nothing was published."),
            ({"status": L.PUBLISHING, "checkpoint": True}, 1, "Nothing was published."),
            ({"status": L.PUBLISHING, "checkpoint": True, "send_started": "t"}, 0, "may or may not"),
            ({"status": L.PUBLISHED, "message_id": 5}, 0, "WAS published"),
        ]
        for fields, stubs, said in cases:
            with self.subTest(fields=fields):
                tracker = self.tracker(**fields)
                stub = mock.Mock()
                tracker.stub_page = stub
                self.assertIn(said, main._close_failed(tracker, "boom"))
                self.assertEqual(stub.call_count, stubs)

    def test_a_failing_stub_never_hides_the_outcome(self):
        tracker = self.tracker(status=L.AWAITING)
        tracker.stub_page = mock.Mock(side_effect=RuntimeError("telegraph down"))
        with self.assertLogs("autopost", "WARNING"):
            out = main._close_failed(tracker, "boom")
        self.assertIn("https://telegra.ph/x", out)
        self.assertEqual(tracker.status, L.FAILED)


# --- M2 --------------------------------------------------------------------------------------------------------

class SubscriberBomM2(unittest.TestCase):
    BOM = b"\xef\xbb\xbf"

    def test_a_csv_with_a_byte_order_mark_still_merges(self):
        theirs = self.BOM + b"date,count\n2026-12-01,5\n"
        ours = b"date,count\n2026-12-02,6\n"
        want = "date,count\n2026-12-01,5\n2026-12-02,6\n"
        self.assertEqual(statefiles.merged_text("subscribers.csv", theirs, ours), want)
        self.assertEqual(statefiles.merged_text("subscribers.csv", ours, theirs), want)

    def test_the_ledger_is_still_read_strictly(self):
        with self.assertRaisesRegex(ValueError, "byte-order mark"):
            statefiles.merged_text("ledger.json", self.BOM + b"[]\n", b"[]\n")


# --- M3 --------------------------------------------------------------------------------------------------------

def slot(**fields) -> dict:
    return {"slot_id": SID, "date": "2026-12-14", "slot": "pm", **fields}


class OddSlotFieldsM3(unittest.TestCase):
    def merge(self, a: dict, b: dict) -> list:
        text = statefiles.merged_text("ledger.json", json.dumps([a]).encode(), json.dumps([b]).encode())
        return json.loads(text)

    def test_prior_that_is_not_a_list_is_kept_and_does_not_crash(self):
        a = slot(status="failed", attempts=1, run_id="1", prior=5)
        b = slot(status="failed", attempts=2, run_id="2")
        for x, y in ((a, b), (b, a)):
            merged = self.merge(x, y)
            self.assertEqual(len(merged), 1)
            self.assertIn(5, merged[0]["prior"])
        self.assertEqual(self.merge(a, b), self.merge(b, a))

    def test_non_snapshot_items_in_prior_are_never_dropped(self):
        a = slot(status="failed", attempts=2, run_id="2", prior=["note: token aaaa", {"attempt": 1, "run_id": "1"}])
        b = slot(status="failed", attempts=2, run_id="2")
        prior = self.merge(a, b)[0]["prior"]
        self.assertIn("note: token aaaa", prior)
        self.assertIn({"attempt": 1, "run_id": "1"}, prior)
        self.assertEqual(self.merge(a, b), self.merge(b, a))

    def test_infinite_attempts_does_not_crash(self):
        theirs = ('[{"slot_id": "%s", "date": "2026-12-14", "slot": "pm", "status": "failed", '
                  '"attempts": Infinity}]\n' % SID).encode()
        ours = json.dumps([slot(status="failed", attempts=2, run_id="2")]).encode()
        merged = json.loads(statefiles.merged_text("ledger.json", theirs, ours).replace("Infinity", "null"))
        self.assertEqual([r["slot_id"] for r in merged], [SID])

    def test_a_retry_keeps_an_odd_prior(self):
        rec = slot(status="failed", attempts=1, run_id="1", prior="hand note")
        records = [rec]
        now = datetime(2026, 12, 14, 13, 40, tzinfo=timezone.utc)
        L.begin(records, SID, slot="pm", pillar="poll", trigger="schedule", now=now, run_id="2")
        self.assertEqual(rec["prior"][0], "hand note")
        self.assertEqual(rec["prior"][1]["run_id"], "1")
        self.assertEqual(L.attempt_problems(rec), [])


if __name__ == "__main__":
    unittest.main()
