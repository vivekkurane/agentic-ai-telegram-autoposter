"""The checkpoint (D1, D2) and the lesson claim (D8) end to end against real git (S8: E1-E3, E2a, E2b, E6, E7a, E7b,
E7b-1, E8, U14, U32, U45, G44, S5.4).

A bare repository stands in for GitHub and every runner is a real clone. The real `_open_slot` / `_execute`, checkpoint,
claim and merge run, and the save step is the workflow's own script, read from autopost.yml and run with bash. Only
external services are fake: Telegram, drafting, `main.review` (Approve), the Telegraph page stub, and the claim clock
where its 30-second budget would otherwise be waited out. Faults are injected around real git through `gitops.runner`
(GitFaults). Skipped only when git or bash is missing; the GitHub runner always has both.
"""
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import main
from autopost import claim as claim_mod
from autopost import gitops, ledgerdoc
from autopost import ledger as L
from autopost.approval import Decision
from autopost.config import Config
from autopost.ledgerio import canon
from autopost.pillars import PILLARS
from autopost.poll import PollDraft
from tests.lessonfix import REL, ident, owner, record, sup
from tests.test_ledger import FakeTelegram
from tests.test_runalert import step_script

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GIT, BASH = shutil.which("git"), shutil.which("bash")
NOW = datetime(2026, 12, 14, 8, 40, tzinfo=timezone.utc)  # Monday 14:10 IST
LATER = NOW + timedelta(minutes=40)  # the backup cron
LESSON = "p-x-01"
CHANNEL, ADMIN = "@chan", "42"
SAVE_MESSAGE = "chore: update history, ledger and subscriber log [skip ci]"
REAL_REPO_FROM_ENV = claim_mod.repo_from_env

with open(os.path.join(ROOT, ".github", "workflows", "autopost.yml"), encoding="utf-8") as _fh:
    SAVE_SCRIPT = step_script(_fh.read(), "save")

CURRENT: dict = {}  # the running test's GitFaults and stub list, for the fake drafts


def sid(slot: str, day: date = date(2026, 12, 14)) -> str:
    return L.slot_id(day, slot)


def read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def write(path: str, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)


def rmtree(path: str) -> None:
    """shutil.rmtree that also removes git's read-only object files on Windows."""
    def again(func, target, _exc):
        os.chmod(target, 0o700)
        func(target)
    shutil.rmtree(path, onexc=again) if sys.version_info >= (3, 12) else shutil.rmtree(path, onerror=again)


def git(cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
    result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {result.stderr.decode(errors='replace')}")
    return result


def completed(args, code: int, out: bytes = b"", err: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args, code, out, err)


class GitFaults:
    """Wraps real git as `gitops.runner`: pushes that land but report failure, pushes that never leave, failing fetches,
    a hook that runs just before a push (interleaving), and a barrier that lines up the first push of two threads."""

    def __init__(self):
        self.events: list[str] = []
        self.land_but_fail = 0          # the next N pushes really land, then report a lost connection
        self.ok_pushes_left = None      # after this many pushes, every push fails without reaching the remote
        self.fetch_fail = 0             # the next N fetches fail
        self.fetch_fail_after_landing = 0
        self.fetch_dead = False         # every fetch fails
        self.fetch_dead_after_landing = False
        self.before_push = None
        self.show_fail = 0              # the next N `git show` calls fail although the file exists (audit C1)
        self.barrier: threading.Barrier | None = None
        self._waited: set = set()
        self._lock = threading.Lock()

    def __call__(self, args, cwd, env, stdin, timeout):
        command = args[1] if len(args) > 1 else ""
        if command == "push":
            return self._push(args, cwd, env, stdin, timeout)
        if command == "show":
            with self._lock:
                failing = self.show_fail > 0
                if failing:
                    self.show_fail -= 1
                    self.events.append("show-failed")
            if failing:
                return completed(args, 128, err=b"fatal: unable to read 4b825dc642cb6eb9a060e54bf8d69288fbee4904")
        if command == "fetch":
            with self._lock:
                failing = self.fetch_dead or self.fetch_fail > 0
                if self.fetch_fail > 0:
                    self.fetch_fail -= 1
                self.events.append("fetch-failed" if failing else "fetch")
            if failing:
                return completed(args, 128, err=b"fatal: unable to access 'https://github.com/o/r.git/': Connection timed out")
        return gitops._default_runner(args, cwd, env, stdin, timeout)

    def _push(self, args, cwd, env, stdin, timeout):
        hook, self.before_push = self.before_push, None
        if hook:
            hook()
        barrier = self.barrier
        if barrier is not None and threading.get_ident() not in self._waited:
            self._waited.add(threading.get_ident())
            barrier.wait(timeout=60)
        with self._lock:
            if self.ok_pushes_left is not None:
                if self.ok_pushes_left <= 0:
                    self.events.append("push-not-sent")
                    return completed(args, 128, err=b"fatal: unable to access 'https://github.com/o/r.git/': Could not resolve host")
                self.ok_pushes_left -= 1
        result = gitops._default_runner(args, cwd, env, stdin, timeout)
        with self._lock:
            if self.land_but_fail and result.returncode == 0:
                self.land_but_fail -= 1
                self.events.append("push-landed-reported-failed")
                if self.fetch_fail_after_landing:
                    self.fetch_fail, self.fetch_fail_after_landing = self.fetch_fail_after_landing, 0
                if self.fetch_dead_after_landing:
                    self.fetch_dead = True
                return completed(args, 128, err=b"fatal: the remote end hung up unexpectedly")
            self.events.append("push-ok" if result.returncode == 0 else "push-rejected")
        return result


@dataclass(frozen=True)
class LessonDraft(PollDraft):
    """A post that carries a lesson ID: _execute takes the claim path for it. Sent as one channel message."""

    lesson_id: str = LESSON
    series: str = "p-x"
    part: int = 1
    page_url: str = "https://telegra.ph/lesson-x"
    run: str = ""
    send_error: str = ""

    def stub_page(self):
        CURRENT["stubs"].append(self.run)

    def send(self, tg, chat_id, reply_markup=None):
        CURRENT["faults"].events.append("send")
        if self.send_error:
            raise RuntimeError(self.send_error)  # the runner dies in the middle of the send
        return tg.send_message(chat_id, self.question)


class Runner:
    """One GitHub runner: a real clone of the bare repository and the environment main.py would see there."""

    def __init__(self, case, name: str, run_id: str, slot: str):
        self.path = os.path.join(case.tmp, name)
        git(case.tmp, "clone", "-q", case.bare, self.path)
        self.run_id, self.slot = run_id, slot
        self.ledger = os.path.join(self.path, "ledger.json")
        self.config = Config(
            anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token="bot", telegram_channel_id=CHANNEL, model="m",
            channel_handle=CHANNEL, history_path=os.path.join(self.path, "history.json"), require_approval=True,
            admin_chat_id=ADMIN, approval_timeout_min=60,
        )

    def env(self, event: str) -> dict:
        return {"LEDGER_PATH": self.ledger, "SUBSCRIBERS_PATH": os.path.join(self.path, "subscribers.csv"),
                "GITHUB_RUN_ID": self.run_id, "GITHUB_EVENT_NAME": event}

    def doc(self) -> ledgerdoc.Doc:
        return ledgerdoc.parse_doc(read(self.ledger))


@unittest.skipIf(GIT is None or BASH is None, "needs git and bash (both always present on the GitHub runner)")
class RealGitCase(unittest.TestCase):
    def setUp(self):
        FakeTelegram.instances = []
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        gitconfig = os.path.join(self.tmp, "gitconfig")
        write(gitconfig, b"")
        self.faults = GitFaults()
        self.stubs: list[str] = []
        CURRENT.update(faults=self.faults, stubs=self.stubs)
        self.drafts: dict = {}
        self.decision = Decision.APPROVED
        base = {
            "GIT_CONFIG_GLOBAL": gitconfig, "GIT_CONFIG_NOSYSTEM": "1",  # no autocrlf or identity from this machine
            "GITHUB_ACTIONS": "true", "GITHUB_REF_NAME": "main", "INSTAGRAM_KIT": "off", "SHARING_KIT": "off",
        }
        for patcher in (
            mock.patch.dict(os.environ, base),
            mock.patch.object(gitops, "runner", self.faults),
            mock.patch.object(main, "Telegram", FakeTelegram),
            mock.patch.object(main.anthropic, "Anthropic", lambda **kw: object()),
            mock.patch.object(main, "draft_poll", self.fake_draft),
            mock.patch.object(main, "review", self.fake_review),
            mock.patch.object(claim_mod, "repo_from_env", self.fast_repo),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.bare = os.path.join(self.tmp, "github.git")
        self.make_bare(b"[]\n")

    def make_bare(self, ledger_bytes: bytes, history_bytes: bytes = b"[]\n") -> None:
        git(self.tmp, "init", "-q", "--bare", "-b", "main", self.bare)
        seed = os.path.join(self.tmp, "seed")
        git(self.tmp, "clone", "-q", self.bare, seed)
        write(os.path.join(seed, ".gitattributes"), b"ledger.json -text\n")
        write(os.path.join(seed, "ledger.json"), ledger_bytes)
        write(os.path.join(seed, "history.json"), history_bytes)
        git(seed, "add", ".")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", "origin", "HEAD:main")

    # --- fakes -----------------------------------------------------------------------------------------------------

    def fake_draft(self, *args, **kwargs):
        run_id = os.environ.get("GITHUB_RUN_ID", "")
        return self.drafts.get(run_id) or PollDraft("Which agent framework do you use?", ("LangGraph", "CrewAI", "AutoGen", "None yet"))

    def fake_review(self, tg, admin_chat_id, draft, regenerate, **kwargs):
        return self.decision, draft

    def fast_repo(self, ledger_path, env=os.environ):
        """The real repo settings, with a clock that only moves when the claim waits (no real 30 s waits)."""
        repo = REAL_REPO_FROM_ENV(ledger_path, env)
        if repo is not None:
            clock = [0.0]
            repo.clock = lambda: clock[0]
            repo.sleep = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        return repo

    # --- runs ------------------------------------------------------------------------------------------------------

    def runner(self, name: str, run_id: str, slot: str, lesson: str | None = None, **draft) -> Runner:
        r = Runner(self, name, run_id, slot)
        if lesson:
            self.drafts[run_id] = LessonDraft("Lesson: state in LangGraph?", ("a", "b", "c", "d"), lesson_id=lesson, run=run_id, **draft)
        return r

    def run_slot(self, r: Runner, *, event: str = "workflow_dispatch", now: datetime = NOW):
        """What main.run() does for a real run: open the slot, execute, and on failure close it the same way."""
        with mock.patch.dict(os.environ, r.env(event)):
            tracker = main._open_slot(r.config, now, r.slot, PILLARS["poll"], False)
            if tracker is None:
                return None, None
            try:
                main._execute(r.config, False, now, r.slot, PILLARS["poll"], tracker)
            except Exception as exc:  # noqa: BLE001 - main.run() closes every failure through _close_failed
                main._close_failed(tracker, str(exc))
                return tracker, exc
            return tracker, None

    def save(self, r: Runner) -> str:
        """The workflow's save step, run with bash in the runner's clone. Returns its log."""
        temp = tempfile.mkdtemp(dir=self.tmp)
        script = os.path.join(temp, "save.sh")
        write(script, SAVE_SCRIPT.encode("utf-8"))
        env = dict(os.environ, GITHUB_REF_NAME="main", RUNNER_TEMP=temp.replace("\\", "/"), PYTHONPATH=ROOT,
                   PATH=os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", ""))
        result = subprocess.run([BASH, "--noprofile", "--norc", "-eo", "pipefail", script.replace("\\", "/")],
                                cwd=r.path, env=env, capture_output=True, timeout=180)
        log = read(os.path.join(temp, "save.log")).decode("utf-8", "replace") if os.path.exists(os.path.join(temp, "save.log")) else ""
        self.assertEqual(result.returncode, 0, log + result.stderr.decode(errors="replace"))
        return log

    # --- the bare repository ("GitHub") ----------------------------------------------------------------------------

    def bare_bytes(self, name: str) -> bytes:
        return git(self.tmp, "--git-dir", self.bare, "show", f"main:{name}", check=False).stdout

    def bare_doc(self) -> ledgerdoc.Doc:
        return ledgerdoc.parse_doc(self.bare_bytes("ledger.json") or b"[]")

    def bare_slot(self, slot_id: str) -> dict | None:
        return claim_mod._slot(self.bare_doc(), slot_id)

    def bare_history(self) -> list:
        return json.loads(self.bare_bytes("history.json") or b"[]")

    def bare_lesson(self, lesson: str = LESSON):
        return ledgerdoc.view(self.bare_doc()).analyses.get(lesson)

    def subjects(self) -> list[str]:
        """Commit subjects on GitHub after the seed, oldest first."""
        out = git(self.tmp, "--git-dir", self.bare, "log", "--reverse", "--format=%s", "main").stdout.decode()
        return out.splitlines()[1:]

    def head(self) -> str:
        return git(self.tmp, "--git-dir", self.bare, "rev-parse", "main").stdout.decode().strip()

    # --- what was sent ---------------------------------------------------------------------------------------------

    def channel(self) -> list:
        return FakeTelegram.to_channel()

    def admin(self) -> list[str]:
        return [item[2] for item in FakeTelegram.all_sent() if item[1] == ADMIN]

    def assert_clean(self, lesson: str = LESSON):
        v = ledgerdoc.view(self.bare_doc())
        a = v.analyses[lesson]
        self.assertEqual((a.open, a.k5, v.quarantine_open), ([], False, []))


class CheckpointE1E3(RealGitCase):
    """Non-lesson posts: the checkpoint is confirmed only by a fresh fetch (D1); D2 is best effort."""

    def test_e1_first_push_lands_but_reports_failure(self):
        a = self.runner("a", "555", "mid")
        self.faults.land_but_fail = 1
        tracker, exc = self.run_slot(a)
        self.assertIsNone(exc)
        self.assertEqual(self.faults.events.count("push-landed-reported-failed"), 1)
        self.assertEqual(self.subjects().count(claim_mod.CHECKPOINT_MESSAGE), 1)  # confirmed; no 2nd checkpoint commit
        self.assertEqual(len(self.channel()), 1)
        log = self.save(a)
        rec = self.bare_slot(sid("mid"))
        self.assertEqual((rec["status"], rec["message_id"]), (L.PUBLISHED, 31))
        published = [e for e in self.bare_history() if e.get("status") == "published"]
        self.assertEqual([(e["message_id"], e["entry_id"]) for e in published], [(31, f"{sid('mid')}/555/1/published")])
        expected = [claim_mod.CHECKPOINT_MESSAGE, claim_mod.POSTED_MESSAGE]
        if "Nothing new to save" not in log:
            expected.append(SAVE_MESSAGE)
        self.assertEqual(self.subjects(), expected)

    def test_e2_push_lands_every_verify_fetch_fails_then_e2a_save(self):
        a = self.runner("a", "555", "mid")
        self.faults.land_but_fail, self.faults.fetch_dead_after_landing = 1, True
        tracker, exc = self.run_slot(a)
        self.assertIsInstance(exc, main.RunFailed)
        self.assertEqual(str(exc), claim_mod.NOT_CONFIRMED)
        self.assertEqual(self.channel(), [])
        self.assertTrue(any("Approved, but not published" in t and "Nothing was sent" in t for t in self.admin()))
        local = claim_mod._slot(a.doc(), sid("mid"))
        self.assertEqual((local["status"], local.get("checkpoint_unconfirmed")), (L.FAILED, True))
        self.assertNotIn("send_started", local)
        self.assertEqual(self.bare_slot(sid("mid"))["status"], L.PUBLISHING)  # the push did land
        # E2a: the save runs with git working again; R3 (same run, same attempt) makes the newer `failed` win.
        self.faults.fetch_dead = False
        self.save(a)
        on_github = self.bare_slot(sid("mid"))
        self.assertEqual((on_github["status"], on_github["reason"]), (L.FAILED, claim_mod.NOT_CONFIRMED))
        verdict = L.decide(ledgerdoc.doc_records(self.bare_doc()), sid("mid"), trigger=L.SCHEDULE, now=LATER)
        self.assertTrue(verdict.run)  # nothing blocked: the backup run retries it

    def test_e2b_clone_deleted_backup_run_refuses_and_alerts_once(self):
        a = self.runner("a", "555", "mid")
        self.faults.land_but_fail, self.faults.fetch_dead_after_landing = 1, True
        self.run_slot(a)
        rmtree(a.path)  # the runner is gone: only the checkpoint reached GitHub
        self.faults.fetch_dead = False
        before = len(self.admin())
        b = self.runner("b", "556", "mid")
        self.assertEqual(self.run_slot(b, event="schedule", now=LATER), (None, None))
        self.save(b)
        c = self.runner("c", "557", "mid")
        self.assertEqual(self.run_slot(c, event="schedule", now=LATER + timedelta(minutes=30)), (None, None))
        alerts = [t for t in self.admin()[before:] if "It was not posted again" in t]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(self.channel(), [])
        self.assertTrue(self.bare_slot(sid("mid")).get("alerted"))
        self.assertEqual(self.bare_slot(sid("mid"))["status"], L.PUBLISHING)

    def test_e3_d2_push_fails_final_save_records_the_post(self):
        a = self.runner("a", "555", "mid")
        self.faults.ok_pushes_left = 1  # the checkpoint lands; the post-send pushes never leave
        with self.assertLogs("autopost.claim", logging.WARNING) as logs:
            tracker, exc = self.run_slot(a)
        self.assertIsNone(exc)
        self.assertTrue(any("Post-send push did not land" in line for line in logs.output))
        self.assertEqual(len(self.channel()), 1)
        self.assertEqual(self.bare_slot(sid("mid"))["status"], L.PUBLISHING)
        self.save(a)
        rec = self.bare_slot(sid("mid"))
        self.assertEqual((rec["status"], rec["message_id"], rec.get("prior", [])), (L.PUBLISHED, 31, []))
        self.assertEqual(len([e for e in self.bare_history() if e.get("status") == "published"]), 1)


class ClaimE6(RealGitCase):
    def test_e6_both_fetch_b_pushes_a_pushes_and_is_rejected_by_real_git(self):
        a = self.runner("a", "555", "mid", lesson=LESSON)
        b = self.runner("b", "556", "pm", lesson=LESSON)

        def b_runs_now():
            # B's whole run happens between A's fetch of T and A's push. B's post-send push is held back (as in E3),
            # so when A rebuilds, GitHub shows B's claim but not yet B's post.
            with mock.patch.object(main.claim_mod, "push_posted", lambda repo: False):
                self.b_result = self.run_slot(b)

        self.faults.before_push = b_runs_now
        with self.assertLogs("autopost.claim", logging.INFO) as logs:
            tracker_a, exc_a = self.run_slot(a)
        pushes = [line.split(": ")[-1] for line in logs.output if "Claim push" in line]
        self.assertEqual(pushes, ["ok", "rejected"])  # B's claim, then A's: refused by git itself
        self.assertIsNone(self.b_result[1])
        self.assertIsInstance(exc_a, main.RunFailed)
        self.assertIn(f"claimed by {sid('pm')}", str(exc_a))
        local_a = claim_mod._slot(a.doc(), sid("mid"))
        self.assertEqual(local_a["status"], L.FAILED)
        self.assertIn(f"claimed by {sid('pm')}", local_a["reason"])
        self.assertIsNone(getattr(tracker_a, "claim_copy", None))  # U14: a definite rejection leaves no owner entry
        self.assertNotIn(LESSON, a.doc().lessons)
        self.assertEqual(self.stubs, ["555"])
        self.assertEqual(len(self.channel()), 1)  # B's post only
        self.save(a)
        self.save(b)
        lesson = self.bare_lesson()
        self.assertEqual((lesson.state, lesson.seq, lesson.message_id), ("published", 1, 900))
        self.assertEqual(json.loads(lesson.owner)[:3], [sid("pm"), "556", 1])
        self.assertEqual(len(self.bare_doc().lessons[LESSON].owners), 1)  # no A claim anywhere
        self.assertEqual(len([e for e in self.bare_history() if e.get("lesson_id") == LESSON]), 1)
        self.assertEqual(self.bare_slot(sid("mid"))["status"], L.FAILED)
        self.assert_clean()

    def test_e6_twenty_real_two_thread_rounds(self):
        a = Runner(self, "a", "0", "am")
        b = Runner(self, "b", "0", "pm")
        quiet = Config(anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token=None, telegram_channel_id=CHANNEL,
                       model="m", channel_handle=CHANNEL, history_path=os.path.join(self.tmp, "h.json"), require_approval=True,
                       admin_chat_id=None, approval_timeout_min=60)
        rejected_by_server = 0
        for i in range(20):
            lesson, day = f"race-{i:02d}", date(2026, 12, 1) + timedelta(days=i)
            self.faults.barrier = threading.Barrier(2)  # both have fetched T and built their commit before either pushes
            self.faults._waited = set()
            results: dict = {}

            def go(r: Runner, slot: str, run_id: str):
                records = L.load(r.ledger)
                rec = L.begin(records, sid(slot, day), slot=slot, pillar="poll", trigger=L.MANUAL, now=NOW, run_id=run_id)
                L.save(r.ledger, records)
                tracker = L.Tracker(r.ledger, records, rec)
                draft = LessonDraft("q?", ("a", "b"), lesson_id=lesson, run=run_id)
                try:
                    results[run_id] = ("confirmed", main._secure_before_send(quiet, tracker, draft, PILLARS["poll"]), tracker)
                except main.RunFailed as exc:
                    results[run_id] = ("refused", str(exc), tracker)

            with self.assertLogs("autopost.claim", logging.INFO) as logs:
                threads = [threading.Thread(target=go, args=(a, "am", str(1000 + 2 * i))),
                           threading.Thread(target=go, args=(b, "pm", str(1001 + 2 * i)))]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(120)
            kinds = sorted(r[0] for r in results.values())
            self.assertEqual(kinds, ["confirmed", "refused"], (i, results))  # exactly one verified claimant
            winner = next(r for r in results.values() if r[0] == "confirmed")
            loser = next(r for r in results.values() if r[0] == "refused")
            self.assertIn(f"claimed by {winner[2].slot_id}", loser[1])
            self.assertIsNone(getattr(loser[2], "claim_copy", None))
            rejected_by_server += sum("rejected" in line for line in logs.output)
            # The winner sends (once) and records the post the way _execute does.
            tracker = winner[2]
            tracker.mark(L.PUBLISHING, send_started=L.stamp(tracker.clock()))
            main._claim_fact(tracker, main.lessonrec_published(2000 + i))
            tracker.mark(L.PUBLISHED, message_id=2000 + i)
            self.faults.barrier = None
            self.assertTrue(claim_mod.push_posted(winner[1]))
        self.faults.barrier = None
        for r in (a, b):
            self.save(r)
        v = ledgerdoc.view(self.bare_doc())
        for i in range(20):
            lesson = v.analyses[f"race-{i:02d}"]
            self.assertEqual((lesson.state, lesson.message_id, lesson.seq, lesson.open, lesson.k5), ("published", 2000 + i, 1, [], False))
            self.assertEqual(len(self.bare_doc().lessons[f"race-{i:02d}"].owners), 1)  # never a conflict
        self.assertEqual(v.quarantine_open, [])
        self.assertEqual(rejected_by_server, 20)


class ClaimE7(RealGitCase):
    def test_e7a_verify_fetches_fail_twice_then_succeed(self):
        a = self.runner("a", "555", "mid", lesson=LESSON)
        self.faults.land_but_fail, self.faults.fetch_fail_after_landing = 1, 2
        tracker, exc = self.run_slot(a)
        self.assertIsNone(exc)
        events = self.faults.events
        landed = events.index("push-landed-reported-failed")
        self.assertEqual(events[landed + 1:landed + 4], ["fetch-failed", "fetch-failed", "fetch"])
        self.assertEqual(events.index("send"), landed + 4)  # nothing is sent before the successful verify
        self.assertEqual(events.count("send"), 1)
        self.assertEqual(self.subjects().count(claim_mod.CHECKPOINT_MESSAGE), 1)  # no second claim commit
        self.save(a)
        lesson = self.bare_lesson()
        self.assertEqual((lesson.state, lesson.seq, lesson.message_id), ("published", 1, 900))
        self.assert_clean()

    def test_e7b_every_fetch_fails_then_b_is_refused_then_e7b1_release_and_seq_2(self):
        a = self.runner("a", "555", "mid", lesson=LESSON)
        self.faults.land_but_fail, self.faults.fetch_dead_after_landing = 1, True
        tracker, exc = self.run_slot(a)
        self.assertIsInstance(exc, main.RunFailed)
        self.assertEqual(self.channel(), [])
        self.assertTrue(any("Approved, but not published" in t for t in self.admin()))
        local = claim_mod._slot(a.doc(), sid("mid"))
        self.assertEqual((local["status"], local.get("checkpoint_unconfirmed")), (L.FAILED, True))
        rec = a.doc().lessons[LESSON]
        (only,) = rec.owners.values()  # U14: ambiguous keeps the owner entry, released; never a second claim
        self.assertIn("released", [f["kind"] for f in only.facts.values()])
        self.assertEqual(self.subjects().count(claim_mod.CHECKPOINT_MESSAGE), 1)
        self.assertEqual(self.stubs, ["555"])
        on_github = self.bare_lesson()
        self.assertEqual(len(on_github.live), 1)  # GitHub still shows A's live claim
        # Run B is refused at the eligibility step: no claim commit, nothing sent.
        self.faults.fetch_dead = False
        b = self.runner("b", "556", "pm", lesson=LESSON)
        head = self.head()
        _, exc_b = self.run_slot(b)
        self.assertIn(f"claimed by {sid('mid')}", str(exc_b))
        self.assertEqual((self.head(), self.channel()), (head, []))
        # E7b-1: A's save lands the release; the next run claims seq 2 and sends once.
        self.save(a)
        self.assertEqual(self.bare_lesson().live, [])
        c = self.runner("c", "557", "pm", lesson=LESSON)
        _, exc_c = self.run_slot(c)
        self.assertIsNone(exc_c)
        self.save(c)
        lesson = self.bare_lesson()
        self.assertEqual((lesson.state, lesson.seq, len(self.channel())), ("published", 2, 1))
        self.assertEqual(json.loads(lesson.owner)[:2], [sid("pm"), "557"])
        self.assert_clean()


class ClaimE8(RealGitCase):
    def stale_clone_refused(self, b_sends_ok: bool):
        s = self.runner("s", "555", "mid", lesson=LESSON)  # the stale clone, made at T0
        b = self.runner("b", "556", "pm", lesson=LESSON, send_error="" if b_sends_ok else "runner lost")
        _, exc_b = self.run_slot(b)
        if b_sends_ok:
            self.assertIsNone(exc_b)
            self.save(b)
        else:
            self.assertIsNotNone(exc_b)  # B died mid-send: its claim stays live on GitHub, its clone is gone
        sent_before = len(self.channel())
        lesson_before = self.bare_bytes("ledger.json")
        history_before = self.bare_history()
        checkpoints = self.subjects().count(claim_mod.CHECKPOINT_MESSAGE)
        _, exc = self.run_slot(s)
        self.assertIsInstance(exc, main.RunFailed)
        self.assertEqual(len(self.channel()), sent_before)  # 0 sends by S
        self.assertEqual(self.subjects().count(claim_mod.CHECKPOINT_MESSAGE), checkpoints)  # no claim commit
        self.assertEqual(self.stubs, ["555"])
        self.save(s)
        before, after = ledgerdoc.parse_doc(lesson_before), self.bare_doc()
        self.assertEqual(ledgerdoc.dumps(ledgerdoc.doc_records(before, trim=False)[-1:]),
                         ledgerdoc.dumps(ledgerdoc.doc_records(after, trim=False)[-1:]))  # the claim record is untouched
        self.assertEqual(self.bare_history(), history_before)
        new_slots = [r for r in after.slots if r not in before.slots]
        self.assertEqual([(r["slot_id"], r["status"]) for r in new_slots], [(sid("mid"), L.FAILED)])  # only S `failed`
        return exc

    def test_e8_b_published(self):
        exc = self.stale_clone_refused(b_sends_ok=True)
        self.assertIn("already published (message 900)", str(exc))

    def test_e8_variant_b_live_not_published(self):
        exc = self.stale_clone_refused(b_sends_ok=False)
        self.assertIn(f"claimed by {sid('pm')}", str(exc))


class SelfCheckU32U45(RealGitCase):
    """The claim self-check refuses before any commit: no push, no send, slot `failed`, admin told."""

    def seeded(self, *elements) -> None:
        rmtree(self.bare)
        rmtree(os.path.join(self.tmp, "seed"))
        self.make_bare((json.dumps(list(elements), indent=2) + "\n").encode())

    def refused(self, name: str) -> str:
        a = self.runner(name, "555", "mid", lesson=LESSON)
        head = self.head()
        _, exc = self.run_slot(a)
        self.assertIsInstance(exc, main.RunFailed)
        self.assertIn("claim self-check failed", str(exc))
        self.assertEqual((self.head(), self.channel()), (head, []))
        self.assertEqual(claim_mod._slot(a.doc(), sid("mid"))["status"], L.FAILED)
        self.assertTrue(any("claim self-check failed" in t for t in self.admin()))
        return str(exc)

    def test_u32_supersedes_builder_patched(self):
        o1 = ident(1, slot="2026-12-01-1000-IST")
        self.seeded(record(LESSON, owners=[owner(o1, seq=1, facts=[REL])]))
        real = claim_mod.new_owner
        for name, change in (("empty", lambda e: dict(e, supersedes=[])), ("skip", lambda e: dict(e, seq=e["seq"] + 1))):
            with self.subTest(name), mock.patch.object(claim_mod, "new_owner", lambda *a, **k: change(real(*a, **k))):
                self.refused(name)

    def test_u45_token_generator_returns_a_used_token(self):
        o1, o2 = ident(1, slot="2026-12-01-1000-IST"), ident(2, slot="2026-12-02-1000-IST")
        released_chain = record(LESSON, owners=[owner(o2, seq=2, supersedes=sup((o1, 1)), facts=[REL]), owner(o1, seq=1, facts=[REL])])
        other = record("other", malformed=['{"token": "%s"}' % ("9" * 32)])
        for name, elements, token in (
            ("owner", [record(LESSON, owners=[owner(o1, seq=1, facts=[REL])])], o1[3]),
            ("previous and supersedes", [released_chain], o1[3]),
            ("malformed", [other], "9" * 32),
        ):
            with self.subTest(name):
                FakeTelegram.instances = []
                self.seeded(*elements)
                with mock.patch.object(claim_mod.secrets, "token_hex", lambda n: token):
                    self.assertIn("token already used", self.refused(name.replace(" ", "-")))


class ClaimCopyShape(unittest.TestCase):
    """B.3.2 checks I-S per copy: the claim copy and every later fact copy must carry the predecessors they name."""

    def test_seq_2_copies_carry_their_released_predecessor(self):
        o1 = ident(1, slot="2026-12-01-1000-IST")
        doc_t = ledgerdoc.parse_doc(json.dumps([record(LESSON, owners=[owner(o1, seq=1, facts=[REL])])]))
        o2 = ident(2, slot="2026-12-02-1000-IST")
        entry = claim_mod.new_owner(doc_t, LESSON, o2, "2026-12-02T10:00:00+05:30", "c" * 40)
        self.assertEqual((entry["seq"], len(entry["supersedes"])), (2, 1))
        copy = claim_mod.lesson_copy(LESSON, entry, claim_mod.predecessors(doc_t, LESSON, entry))
        for element in (copy, claim_mod.with_fact(copy, main.lessonrec_released()),
                        claim_mod.with_fact(copy, main.lessonrec_published(7))):
            alone = ledgerdoc.parse_doc(json.dumps([element])).lessons[LESSON]
            facts = [f["kind"] for o in alone.owners.values() for f in o.facts.values()]
            self.assertNotIn("integrity_error", facts)
        bare_copy = claim_mod.lesson_copy(LESSON, entry)  # the shape that failed E7b-1 before the fix
        alone = ledgerdoc.parse_doc(json.dumps([bare_copy])).lessons[LESSON]
        self.assertIn("integrity_error", [f["kind"] for o in alone.owners.values() for f in o.facts.values()])
        merged = ledgerdoc.merge_docs(doc_t, ledgerdoc.parse_doc(json.dumps([claim_mod.with_fact(copy, main.lessonrec_published(7))])))
        a = ledgerdoc.view(merged).analyses[LESSON]
        self.assertEqual((a.state, a.seq, a.message_id, a.open), ("published", 2, 7, []))

    def test_a_predecessor_released_by_hand_brings_its_resolution_along_verbatim(self):
        """E10c / E5a: after --not-published on a live owner, the seq 2 copy must carry that state resolution."""
        o1, other = ident(1, slot="2026-12-01-1000-IST"), ident(3, slot="2026-11-30-1000-IST")
        notpub = {"kind": "not_published"}
        rec = record(LESSON, owners=[owner(o1, seq=1)], resolutions={canon(o1): [notpub], canon(other): [notpub]})
        doc_t = ledgerdoc.parse_doc(json.dumps([rec]))
        o2 = ident(2, slot="2026-12-02-1000-IST")
        entry = claim_mod.new_owner(doc_t, LESSON, o2, "2026-12-02T10:00:00+05:30", "c" * 40)
        carried = claim_mod.predecessor_resolutions(doc_t, LESSON, entry)
        self.assertEqual(carried, {canon(o1): [notpub]})  # only the named predecessor's, copied unchanged
        copy = claim_mod.lesson_copy(LESSON, entry, claim_mod.predecessors(doc_t, LESSON, entry), carried)
        alone = ledgerdoc.parse_doc(json.dumps([copy])).lessons[LESSON]
        self.assertNotIn("integrity_error", [f["kind"] for o in alone.owners.values() for f in o.facts.values()])
        without = claim_mod.lesson_copy(LESSON, entry, claim_mod.predecessors(doc_t, LESSON, entry))
        alone = ledgerdoc.parse_doc(json.dumps([without])).lessons[LESSON]
        self.assertIn("integrity_error", [f["kind"] for o in alone.owners.values() for f in o.facts.values()])
        merged = ledgerdoc.merge_docs(doc_t, ledgerdoc.parse_doc(json.dumps([claim_mod.with_fact(copy, main.lessonrec_published(8))])))
        a = ledgerdoc.view(merged).analyses[LESSON]
        self.assertEqual((a.state, a.seq, a.message_id, a.open), ("published", 2, 8, []))
        self.assertEqual(merged.lessons[LESSON].resolutions_of(canon(other)), [notpub])  # nothing lost or changed


class PushResultG44(unittest.TestCase):
    """The porcelain classifier, including the server-side compare-and-swap rejection real git gives a racing push."""

    def classify(self, out: str, code: int = 1):
        fake = lambda args, cwd, env, stdin, timeout: completed(args, code, out.encode(), b"")  # noqa: E731
        with mock.patch.object(gitops, "runner", fake):
            return gitops.push(".", "origin", "c" * 40, "main").kind

    def test_definite_rejections(self):
        line = "!\t{}:refs/heads/main\t{}\n"
        for summary in ("[rejected] (non-fast-forward)", "[rejected] (fetch first)",
                        "[remote rejected] (incorrect old value provided)",
                        "[remote rejected] (cannot lock ref 'refs/heads/main': is at a but expected b)"):
            self.assertEqual(self.classify(line.format("c" * 40, summary)), gitops.REJECTED, summary)

    def test_anything_else_is_ambiguous_or_ok(self):
        line = "{}\t{}:refs/heads/main\t{}\n"
        self.assertEqual(self.classify(line.format(" ", "c" * 40, "a..c"), 0), gitops.OK)
        self.assertEqual(self.classify(line.format("!", "c" * 40, "[remote rejected] (pre-receive hook declined)")), gitops.AMBIGUOUS)
        self.assertEqual(self.classify(line.format("!", "c" * 40, "[remote failure] (remote failed to report status)")), gitops.AMBIGUOUS)
        self.assertEqual(self.classify(""), gitops.AMBIGUOUS)
        self.assertEqual(self.classify(line.format(" ", "c" * 40, "a..c"), 1), gitops.AMBIGUOUS)  # exit code disagrees


class NoForceS54(unittest.TestCase):
    def test_force_is_refused_by_the_git_wrapper(self):
        for args in (["git", "push", "--force", "origin", "x"], ["git", "push", "-f", "origin", "x"],
                     ["git", "push", "--force-with-lease", "origin", "x"], ["git", "push", "origin", "+c:refs/heads/main"]):
            with self.assertRaises(gitops.GitError):
                gitops.run(args, ".")

    def test_no_forced_push_anywhere(self):
        paths = [os.path.join(ROOT, "main.py"), os.path.join(ROOT, ".github", "workflows", "autopost.yml")]
        paths += [os.path.join(ROOT, "autopost", n) for n in os.listdir(os.path.join(ROOT, "autopost")) if n.endswith(".py")]
        for path in paths:
            with open(path, encoding="utf-8") as fh:
                for number, line in enumerate(fh, 1):
                    if "push" in line and ("git" in line or '"push"' in line):
                        self.assertNotRegex(line, r"--force|\s-f\b|\"-f\"|['\"]\+|:\+|\s\+\S*:", f"{path}:{number}")


if __name__ == "__main__":
    unittest.main()
