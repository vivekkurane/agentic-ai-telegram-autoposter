"""Lesson-claim conflict alerts (S7; A1-A5, G8): one admin message per lesson and run, remembered in `alerted`.

A1, A3, A4 and A5 use a local ledger file and the real `_execute` (Telegram, drafting and the review are faked). A2
and G8 use real git: a bare repository, real clones, two runs alerting at the same time in threads, and the
workflow's own save script.
"""
import json
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest import mock

import main
from autopost import ledgerdoc
from autopost import ledger as L
from autopost.approval import Decision
from autopost.config import Config
from autopost.pillars import PILLARS
from autopost.poll import PollDraft
from autopost.publisher import PublishError
from tests.lessonfix import REL, ident, owner, record
from tests.test_checkpoint import ADMIN, RealGitCase, Runner, git, read, write
from tests.test_ledger import FakeTelegram

NOW = datetime(2026, 12, 13, 13, 35, tzinfo=timezone.utc)  # Sunday 19:05 IST: the poll slot
THREE_K2 = record("p-x-01", owners=[owner(ident(1), facts=[REL]), owner(ident(2), facts=[REL]), owner(ident(3), facts=[REL])])
K3_K5 = record("p-y-01", owners=[owner(ident(4)), owner(ident(5), seq=2, supersedes=[])])


def open_keys(records, lesson):
    a = ledgerdoc.view(ledgerdoc.doc_from_records(records)).analyses[lesson]
    return a.open, a


def alerts(lesson=None):
    out = [s for s in FakeTelegram.all_sent() if s[1] == ADMIN and "open conflict" in s[2]]
    return [s for s in out if lesson is None or f"Lesson {lesson} " in s[2]]


class LocalAlertCase(unittest.TestCase):
    def setUp(self):
        FakeTelegram.instances = []
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ledger_path = os.path.join(self.tmp, "ledger.json")
        self.config = Config(
            anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token="bot", telegram_channel_id="@chan",
            model="m", channel_handle="@chan", history_path=os.path.join(self.tmp, "history.json"),
            require_approval=True, admin_chat_id=ADMIN, approval_timeout_min=60,
        )
        env = {"LEDGER_PATH": self.ledger_path, "SUBSCRIBERS_PATH": os.path.join(self.tmp, "s.csv"),
               "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ID": "1", "INSTAGRAM_KIT": "off", "SHARING_KIT": "off"}
        self.decision = Decision.EXPIRED
        for patcher in (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(main, "Telegram", FakeTelegram),
            mock.patch.object(main.anthropic, "Anthropic", lambda **kw: object()),
            mock.patch.object(main, "draft_poll", lambda *a, **k: PollDraft("Q?", ("A", "B"))),
            mock.patch.object(main, "review", lambda tg, chat, draft, regen, **kw: (self.decision, draft)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def seed(self, *records):
        L.save(self.ledger_path, list(records))

    def run_slot(self, run_id="1"):
        os.environ["GITHUB_RUN_ID"] = run_id
        tracker = main._open_slot(self.config, NOW, "pm", PILLARS["poll"], True)
        main._execute(self.config, False, NOW, "pm", PILLARS["poll"], tracker)
        return tracker

    def claim(self, lesson):
        return next(r for r in L.load(self.ledger_path) if r.get("slot_id") == f"lesson:{lesson}")


class AlertsA1A3A4A5(LocalAlertCase):
    def test_a1_sequential_runs_alert_once_and_persist_the_keys(self):
        self.seed(THREE_K2)
        keys, _ = open_keys([THREE_K2], "p-x-01")
        self.run_slot("1")
        self.assertEqual(len(alerts()), 1)
        for key in keys:
            self.assertIn(f"<code>{key}</code>", alerts()[0][2])  # exactly as --acknowledge-conflict takes it
        self.assertIn("--resolve-lesson p-x-01", alerts()[0][2])
        self.assertEqual(self.claim("p-x-01")["alerted"], sorted(keys))
        self.run_slot("2")
        self.run_slot("3")
        self.assertEqual(len(alerts()), 1)  # later runs: 0
        # the claim state is unchanged: still blocked, same keys
        self.assertEqual(open_keys(L.load(self.ledger_path), "p-x-01")[0], keys)

    def test_a5_three_new_keys_go_in_one_message(self):
        self.seed(THREE_K2)
        self.run_slot()
        self.assertEqual(len(alerts()), 1)
        self.assertEqual(alerts()[0][2].count('<code>["K2"'), 3)
        self.assertIn("3 open conflicts", alerts()[0][2])
        self.assertEqual(len(self.claim("p-x-01")["alerted"]), 3)

    def test_one_message_per_lesson_and_k5_has_its_alert_key(self):
        self.seed(THREE_K2, K3_K5)
        self.run_slot()
        self.assertEqual((len(alerts("p-x-01")), len(alerts("p-y-01"))), (1, 1))
        alerted = self.claim("p-y-01")["alerted"]
        self.assertEqual(len([k for k in alerted if k.startswith("K5:")]), 1)
        self.assertEqual(len([k for k in alerted if k.startswith('["K3')]), 2)
        self.run_slot("2")
        self.assertEqual(len(alerts()), 2)

    def test_a3_a_failed_alert_is_not_recorded_and_the_next_run_alerts(self):
        self.seed(THREE_K2)
        before = read(self.ledger_path)

        class Refuses(FakeTelegram):
            def send_message(self, chat_id, text, reply_markup=None, **kw):
                if "open conflict" in text:
                    raise PublishError("Too Many Requests")
                return super().send_message(chat_id, text, reply_markup, **kw)

        with mock.patch.object(main, "Telegram", Refuses), self.assertLogs("autopost", "WARNING"):
            self.run_slot("1")
        self.assertEqual(alerts(), [])
        self.assertEqual(self.claim("p-x-01")["alerted"], [])
        claim_before = [r for r in json.loads(before) if r.get("slot_id") == "lesson:p-x-01"][0]
        self.assertEqual(self.claim("p-x-01"), claim_before)  # claim state unchanged
        self.assertEqual(FakeTelegram.to_channel(), [])
        self.run_slot("2")
        self.assertEqual(len(alerts()), 1)

    def test_a4_delivered_then_the_save_fails_so_the_next_run_alerts_again(self):
        self.seed(THREE_K2)
        real_save = L.save
        calls = []

        def save_fails_once(path, records):
            calls.append(path)
            if len(calls) == 1:
                raise OSError("disk full")
            return real_save(path, records)

        tracker = main._open_slot(self.config, NOW, "pm", PILLARS["poll"], True)
        with mock.patch.object(main.ledger, "save", save_fails_once), self.assertLogs("autopost", "WARNING"):
            self.assertEqual(main._alert_conflicts(self.config, tracker), 1)
        self.assertEqual(len(alerts()), 1)
        self.assertEqual(self.claim("p-x-01")["alerted"], [])  # the save failed: not persisted
        self.run_slot("2")
        self.assertEqual(len(alerts()), 2)  # alerted again
        self.run_slot("3")
        self.assertEqual(len(alerts()), 2)  # after its save: 0

    def test_dry_runs_and_runs_without_conflicts_send_no_alert(self):
        self.seed(record("p-z-01", owners=[owner(ident(1), facts=[{"kind": "published", "by": "bot", "message_id": 5}])]))
        self.run_slot()
        self.assertEqual(alerts(), [])
        self.seed(THREE_K2)
        with mock.patch("builtins.print"):
            main._execute(self.config, True, NOW, "pm", PILLARS["poll"], None)
        self.assertEqual(alerts(), [])


class ConcurrentAlertsA2G8(RealGitCase):
    """Two runs detect the same conflict before either save lands: 1 or 2 alerts, the key stored once, a third run 0."""

    def test_a2_g8_two_concurrent_runs_then_the_save_script(self):
        git_seed = os.path.join(self.tmp, "seed")
        write(os.path.join(git_seed, "ledger.json"), ledgerdoc.dumps([THREE_K2]).encode("utf-8"))
        git(git_seed, "commit", "-q", "-am", "conflict")
        git(git_seed, "push", "-q", "origin", "HEAD:main")
        keys, _ = open_keys([THREE_K2], "p-x-01")
        a, b = Runner(self, "a", "201", "pm"), Runner(self, "b", "202", "pm")
        trackers = []
        for r in (a, b):
            with mock.patch.dict(os.environ, r.env("schedule")):
                trackers.append((r, main._open_slot(r.config, NOW, "pm", PILLARS["poll"], True)))
        barrier = threading.Barrier(2)
        sent = []

        def alert(r, tracker):
            barrier.wait()
            sent.append(main._alert_conflicts(r.config, tracker))

        threads = [threading.Thread(target=alert, args=pair) for pair in trackers]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertIn(sum(sent), (1, 2))
        self.assertEqual(len(alerts()), sum(sent))
        for r, _ in trackers:
            self.save(r)
        stored = [x for x in self.bare_doc().lessons["p-x-01"].alerted]
        self.assertEqual(sorted(stored), sorted(keys))  # stored once (a set), every key
        c = Runner(self, "c", "203", "pm")
        with mock.patch.dict(os.environ, c.env("schedule")):
            tracker = main._open_slot(c.config, NOW, "pm", PILLARS["poll"], True)
            self.assertEqual(main._alert_conflicts(c.config, tracker), 0)  # a third run sends 0
        self.assertEqual(len(alerts()), sum(sent))
        self.assertEqual(self.bare_doc().lessons["p-x-01"].alerted.keys(), set(keys))


if __name__ == "__main__":
    unittest.main()
