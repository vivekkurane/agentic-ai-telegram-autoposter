"""Regression tests for the defects found in the P1.2a final audit (C1, H1, M1, M2, M3).

C1: a failed `git show` is never read as an empty file (checkpoint, claim, post-send push, --resolve-lesson, the save
    step's merge).
H1: the suite never inherits the GitHub runner's variables, and no test can push from the real checkout.
M1: an error or a cancel after the claim push still ends our own claim and stubs the lesson page.
M2: a byte-order mark in subscribers.csv no longer stops the save (only ledger.json is read strictly).
M3: a hand-edited `prior` or `attempts` in a slot record does not crash the merge, and nothing in `prior` is lost.
Linux dry run 48763765795: two marks of one attempt in the same second still merge as the later one (`rev`).
Pre-merge: `rev` edge cases (G1-G3), the scanner on non-JSON values (L2), a rival runner and concurrent cleanup (T1).
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest import mock

import main
import tests as test_package
import tests.test_checkpoint as tc
import tests.test_resolve as tr
from autopost import claim as claim_mod
from autopost import evidence, gitops, ledgerdoc, resolve, statefiles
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


# --- Linux dry run 48763765795: two marks of one attempt in the same second ---------------------------------------

STAMP = "2026-12-14T14:11:07+05:30"


class FrozenClock(datetime):
    """The ledger's wall clock stopped at one second, as on a fast runner where a whole run can fit in one."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 14, 8, 41, 7, tzinfo=timezone.utc)


def view(status: str, rev=None, **fields) -> dict:
    rec = slot(status=status, attempts=1, run_id="555", updated_at=STAMP, **fields)
    if rev is not None:
        rec["rev"] = rev
    return rec


class SameSecondMarks(unittest.TestCase):
    def merge(self, a: dict, b: dict) -> dict:
        return ledgerdoc.merge_slot(a, b)

    def test_the_later_mark_wins_within_one_second_in_either_order(self):
        publishing = view("publishing", rev=3)
        failed = view("failed", rev=4, reason=claim_mod.NOT_CONFIRMED, checkpoint_unconfirmed=True)
        for a, b in ((publishing, failed), (failed, publishing)):
            merged = self.merge(a, b)
            self.assertEqual((merged["status"], merged["reason"]), ("failed", claim_mod.NOT_CONFIRMED))

    def test_records_without_rev_keep_the_old_rule(self):
        # Written before `rev` existed: unchanged behaviour (same second, so the higher rank wins).
        merged = self.merge(view("publishing"), view("failed", reason="x"))
        self.assertEqual(merged["status"], "publishing")
        merged = self.merge(view("publishing", rev=3), view("failed", reason="x"))  # only one side has it
        self.assertEqual(merged["status"], "publishing")

    def test_odd_rev_values_are_ignored(self):
        for odd in (True, "9", -1, 2.5, None, [1]):
            with self.subTest(odd=odd):
                merged = self.merge(view("publishing", rev=odd), view("failed", rev=1, reason="x"))
                self.assertEqual(merged["status"], "publishing")  # falls through to the old rule
                self.assertIsNone(ledgerdoc.rev({"rev": odd}))

    def test_resolved_and_send_started_still_come_first(self):
        resolved = view("failed", rev=1, resolved_as="not_published", reason="Resolved by hand: not published")
        self.assertEqual(self.merge(resolved, view("publishing", rev=9))["resolved_as"], "not_published")
        sent = view("publishing", rev=2, send_started=STAMP)
        self.assertEqual(self.merge(sent, view("failed", rev=9, reason="x"))["status"], "publishing")  # G43

    def test_begin_and_mark_count_up_rev(self):
        records: list = []
        now = datetime(2026, 12, 14, 8, 40, tzinfo=timezone.utc)
        rec = L.begin(records, SID, slot="pm", pillar="poll", trigger="schedule", now=now, run_id="1")
        self.assertEqual(rec["rev"], 1)
        L.mark(rec, L.AWAITING, now)
        L.mark(rec, L.PUBLISHING, now)
        self.assertEqual(rec["rev"], 3)
        L.mark(rec, L.FAILED, now, reason="x")
        rec = L.begin(records, SID, slot="pm", pillar="poll", trigger="schedule", now=now, run_id="2")
        self.assertEqual((rec["rev"], rec["attempts"], rec["prior"][0]["rev"]), (1, 2, 4))  # a retry starts again at 1
        odd = slot(status="started", attempts=1, run_id="3", rev="7")
        L.mark(odd, L.AWAITING, now)
        self.assertEqual(odd["rev"], 1)  # a hand-edited value is not trusted


class RevEdgesG1G3(unittest.TestCase):
    """Pre-merge review of the `rev` fix: boundary values (G1), G43 when both views know the send (G2), and `prior`
    snapshots of one attempt combined by `rev` (G3)."""

    def test_g1_boundary_and_non_finite_revs(self):
        for odd in (float("inf"), float("-inf"), float("nan"), 3.0):
            with self.subTest(odd=odd):
                self.assertIsNone(ledgerdoc.rev({"rev": odd}))
                merged = ledgerdoc.merge_slot(view("publishing", rev=odd), view("failed", rev=1, reason="x"))
                self.assertEqual(merged["status"], "publishing")  # ignored: the old rule decides
        self.assertEqual(ledgerdoc.rev({"rev": 0}), 0)
        big = 10 ** 30
        self.assertEqual(ledgerdoc.rev({"rev": big}), big)
        for a, b in ((view("publishing", rev=0), view("failed", rev=1, reason="x")),
                     (view("publishing", rev=big - 1), view("failed", rev=big, reason="x"))):
            for x, y in ((a, b), (b, a)):
                self.assertEqual(ledgerdoc.merge_slot(x, y)["status"], "failed")
        record = slot(status="started", attempts=1, run_id="555", rev=float("inf"))
        L.mark(record, L.AWAITING, datetime(2026, 12, 14, 8, 40, tzinfo=timezone.utc))
        self.assertEqual(record["rev"], 1)  # an untrusted value restarts the count

    def test_g1_values_read_from_ledger_text(self):
        """The same values as they arrive from ledger.json (Infinity and NaN are what Python's json reads them as)."""
        def text(rev_text: str, status: str, extra: str = "") -> bytes:
            return ('[{"slot_id": "%s", "date": "2026-12-14", "slot": "pm", "status": "%s", "attempts": 1, '
                    '"run_id": "555", "updated_at": "%s", "rev": %s%s}]\n' % (SID, status, STAMP, rev_text, extra)).encode()
        for rev_text in ("Infinity", "NaN", "-Infinity", "1e400", "2.0", "true", "\"9\""):
            with self.subTest(rev=rev_text):
                merged = statefiles.merged_text("ledger.json", text(rev_text, "publishing"),
                                                text("1", "failed", ', "reason": "x"'))
                (rec,) = json.loads(merged.replace("-Infinity", "null").replace("Infinity", "null").replace("NaN", "null"))
                self.assertEqual(rec["status"], "publishing")
        merged = json.loads(statefiles.merged_text("ledger.json", text("123456789012345678901234567890", "failed",
                                                                         ', "reason": "x"'), text("4", "publishing")))
        self.assertEqual(merged[0]["status"], "failed")

    def test_g2_g43_keeps_publishing_when_both_views_know_the_send(self):
        sent_publishing = view("publishing", rev=2, send_started=STAMP)
        sent_failed = view("failed", rev=9, send_started=STAMP, reason="x")  # higher rev, would win without G43
        for a, b in ((sent_publishing, sent_failed), (sent_failed, sent_publishing)):
            self.assertEqual(ledgerdoc.merge_slot(a, b)["status"], "publishing")

    def test_g3_prior_snapshots_of_one_attempt_are_combined_by_rev(self):
        old_publishing = {"attempt": 1, "run_id": "555", "status": "publishing", "updated_at": STAMP, "rev": 3}
        old_failed = {"attempt": 1, "run_id": "555", "status": "failed", "updated_at": STAMP, "rev": 4,
                      "reason": claim_mod.NOT_CONFIRMED}
        a = slot(status="started", attempts=2, run_id="556", rev=1, prior=[old_publishing])
        b = slot(status="awaiting_approval", attempts=2, run_id="556", rev=2, prior=[old_failed])
        for x, y in ((a, b), (b, a)):
            merged = ledgerdoc.merge_slot(x, y)
            self.assertEqual(merged["status"], "awaiting_approval")  # the current attempt: the later mark
            self.assertEqual(merged["prior"], [old_failed])           # one snapshot of attempt 1: the later one


# --- audit L2: the scanner never raises and never calls a non-JSON value evidence-free --------------------------

class ScanNeverRaisesL2(unittest.TestCase):
    def test_values_the_cache_key_cannot_encode_are_incomplete(self):
        deep: list = []
        for _ in range(3000):
            deep = [deep]
        # The deep list stops at a different point depending on the interpreter: where json can encode 3000 levels (3.12 on
        # Linux, whose C recursion limit is 10000) the scanner's own 64-level cap fires first; where it cannot (3.11, and
        # 3.12 on Windows), encoding the cache key fails. Both are "incomplete", never evidence-free and never an exception.
        for item, stops in (({1, 2}, ("unexpected failure",)), (b"x", ("unexpected failure",)),
                            (object(), ("unexpected failure",)), (deep, ("unexpected failure", "DEPTH_MAX"))):
            with self.subTest(kind=type(item).__name__):
                f = evidence.scan(item)  # raised TypeError / RecursionError before the fix
                self.assertTrue(f.incomplete.startswith(stops), f.incomplete)
                self.assertTrue(f.evidence_bearing)

    def test_non_json_values_inside_an_item_are_incomplete(self):
        identity = [SID, "555", 1, "a" * 32]
        for item in ((identity,), {"x": {1}}, [b"x"], {"identity": (1, 2)}):
            with self.subTest(item=repr(item)[:40]):
                f = evidence.scan(item)  # reported as evidence-free before the fix
                self.assertTrue(f.incomplete, "a value the scanner cannot walk must make the scan incomplete")
                self.assertTrue(f.evidence_bearing)
        f = evidence.scan([identity, {"n": None, "b": True, "i": 3, "f": 2.5, "s": "x"}])
        self.assertEqual(f.incomplete, "")  # every JSON type is still walked as before
        self.assertEqual(f.identities, (ledgerdoc.canon(identity),))


# --- T1: a released claim against a rival runner and concurrent cleanup ------------------------------------------

class RivalCleanupT1(tc.RealGitCase):
    def owner_of(self, run_id: str):
        rec = self.bare_doc().lessons[tc.LESSON]
        (entry,) = [o for key, o in rec.owners.items() if json.loads(key)[1] == run_id]
        return {f["kind"] for f in entry.facts.values()}

    def concurrent_saves(self, *runners) -> list[str]:
        logs, errors = {}, []

        def one(r):
            try:
                logs[r.run_id] = self.save(r)
            except BaseException as exc:  # noqa: BLE001 - reported on the main thread
                errors.append(f"{r.run_id}: {exc}")

        threads = [threading.Thread(target=one, args=(r,)) for r in runners]
        for t in threads:
            t.start()
        for t in threads:
            t.join(240)
        self.assertEqual(errors, [])
        return [logs[r.run_id] for r in runners]

    def test_cleanup_releases_only_our_owner_and_never_a_newer_claim(self):
        # A: the claim push lands, then verification fails (M1): nothing is sent, A's own owner is released locally.
        a = self.runner("a", "811", "mid", lesson=tc.LESSON)
        with mock.patch.object(claim_mod, "verify", side_effect=ValueError("remote ledger unreadable")), \
                self.assertLogs("autopost", "WARNING"):
            _, exc_a = self.run_slot(a)
        self.assertEqual(str(exc_a), claim_mod.NOT_CONFIRMED)
        self.assertEqual(self.bare_lesson().live and len(self.bare_lesson().live), 1)  # A still live on GitHub
        # B, a rival for the same lesson, is refused while A's release has not landed: no claim, nothing sent.
        b = self.runner("b", "812", "pm", lesson=tc.LESSON)
        head = self.head()
        _, exc_b = self.run_slot(b)
        self.assertIn(f"claimed by {tc.sid('mid')}", str(exc_b))
        self.assertEqual((self.head(), self.channel()), (head, []))
        # Concurrent cleanup: A's and B's save steps run at the same time against the same branch. Each fetches,
        # merges and pushes without force; a rejected push is retried from a fresh fetch. Both must land.
        self.concurrent_saves(a, b)
        doc = self.bare_doc()
        self.assertEqual(self.bare_lesson().live, [])
        self.assertEqual(self.owner_of("811"), {"released"})
        self.assertEqual(claim_mod._slot(doc, tc.sid("mid"))["status"], L.FAILED)
        self.assertEqual(claim_mod._slot(doc, tc.sid("pm"))["status"], L.FAILED)  # B's record survived A's merge
        # C claims next, sends once and saves: a newer claim on GitHub.
        c = self.runner("c", "813", "pm", lesson=tc.LESSON)
        _, exc_c = self.run_slot(c)
        self.assertIsNone(exc_c)
        self.save(c)
        self.assertEqual(self.owner_of("813"), {"published"})
        # A stale cleanup arrives after the newer claim (a retried or late save of A's and B's old copies, together):
        # it merges into a tip that holds C's claim and must neither release C nor drop anything of C's.
        before = self.bare_lesson()
        self.concurrent_saves(a, b)
        lesson = self.bare_lesson()
        self.assertEqual((lesson.state, lesson.seq, lesson.message_id), (before.state, before.seq, before.message_id))
        self.assertEqual((lesson.state, lesson.seq), ("published", 2))
        self.assertEqual(json.loads(lesson.owner)[:2], [tc.sid("pm"), "813"])
        self.assertEqual(self.owner_of("813"), {"published"})  # never released by A's or B's cleanup
        self.assertEqual(self.owner_of("811"), {"released"})
        self.assertEqual(len(self.channel()), 1)               # exactly one send in the whole scenario
        self.assert_clean()


class SameSecondRealGit(unittest.TestCase):
    """The two real-git scenarios that failed on the Linux runner, run with every ledger mark in one second."""

    NAMES = [
        "tests.test_checkpoint.CheckpointE1E3.test_e2_push_lands_every_verify_fetch_fails_then_e2a_save",
        "tests.test_checkpoint.ClaimE7.test_e7b_every_fetch_fails_then_b_is_refused_then_e7b1_release_and_seq_2",
        "tests.test_auditfixes.StopsAfterTheClaimPushM1",
    ]

    def test_the_unconfirmed_checkpoint_and_the_m1_release_land_within_one_second(self):
        result = unittest.TestResult()
        with mock.patch.object(L, "datetime", FrozenClock):
            unittest.defaultTestLoader.loadTestsFromNames(self.NAMES).run(result)
        problems = [f"{test.id()}: {text.strip().splitlines()[-1]}" for test, text in result.failures + result.errors]
        self.assertEqual(problems, [])
        self.assertEqual(result.testsRun, 5)


if __name__ == "__main__":
    unittest.main()
