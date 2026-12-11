"""Approval can never be bypassed (AP2, AP3, AP5) and --start-here is fenced off (SH1-SH5): P1.2 rev 2 §A, D3, G29, G30.

AP1 and AP4 are in test_logic.ConfigTests.
"""
import ast
import inspect
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import main
from autopost import ledger as L
from autopost import starthere
from autopost.approval import Decision
from autopost.config import APPROVAL_IGNORED, load_config
from autopost.pillars import PILLARS
from autopost.poll import PollDraft
from tests.test_ledger import FakeTelegram

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2026, 12, 13, 13, 35, tzinfo=timezone.utc)  # Sunday 19:05 IST


class ApprovalOffIsIgnoredAP2AP3(unittest.TestCase):
    """A real run with REQUIRE_APPROVAL=false still goes through the admin review; only APPROVED is ever sent."""

    def setUp(self):
        FakeTelegram.instances = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger_path = os.path.join(self.tmp.name, "ledger.json")
        self.events: list = []
        env = {
            "ANTHROPIC_API_KEY": "a", "TAVILY_API_KEY": "t", "TELEGRAM_BOT_TOKEN": "b", "TELEGRAM_CHANNEL_ID": "@chan",
            "ADMIN_CHAT_ID": "42", "REQUIRE_APPROVAL": "false", "HISTORY_PATH": os.path.join(self.tmp.name, "history.json"),
            "LEDGER_PATH": self.ledger_path, "SUBSCRIBERS_PATH": os.path.join(self.tmp.name, "subscribers.csv"),
            "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ID": "555", "INSTAGRAM_KIT": "off", "SHARING_KIT": "off",
        }
        self.draft = PollDraft("Which agent framework do you use?", ("LangGraph", "CrewAI", "AutoGen", "None yet"))
        self.decision = Decision.EXPIRED
        for patcher in (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(main, "Telegram", FakeTelegram),
            mock.patch.object(main.anthropic, "Anthropic", lambda **kw: object()),
            mock.patch.object(main, "draft_poll", lambda *a, **kw: self.draft),
            mock.patch.object(main, "review", self.fake_review),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertLogs("autopost.config", "WARNING"):
            self.config = load_config(False)

    def fake_review(self, tg, admin_chat_id, draft, regenerate, **kwargs):
        self.events.append(("review", admin_chat_id, kwargs["label"]))
        return self.decision, draft

    def run_slot(self):
        tracker = main._open_slot(self.config, NOW, "pm", PILLARS["poll"], False)
        main._execute(self.config, False, NOW, "pm", PILLARS["poll"], tracker)
        return L.load(self.ledger_path)[-1]

    def test_ap2_timeout_publishes_nothing(self):
        record = self.run_slot()
        self.assertEqual([e[:2] for e in self.events], [("review", "42")])  # the admin preview
        self.assertEqual(FakeTelegram.to_channel(), [])
        self.assertEqual(record["status"], L.EXPIRED)

    def test_ap3_label_warns_and_send_follows_approval(self):
        self.decision = Decision.APPROVED
        record = self.run_slot()
        self.assertIn(APPROVAL_IGNORED, self.events[0][2])
        self.assertEqual(len(FakeTelegram.to_channel()), 1)
        self.assertEqual(record["status"], L.PUBLISHED)

    def test_skip_publishes_nothing(self):
        self.decision = Decision.SKIPPED
        self.assertEqual(self.run_slot()["status"], L.SKIPPED)
        self.assertEqual(FakeTelegram.to_channel(), [])

    def test_no_warning_in_the_label_when_the_variable_is_not_off(self):
        os.environ["REQUIRE_APPROVAL"] = "true"
        self.decision = Decision.APPROVED
        self.run_slot()
        self.assertNotIn(APPROVAL_IGNORED, self.events[0][2])


def _source(name: str) -> str:
    return inspect.getsource(getattr(main, name))


class SendSitesAP5SH5(unittest.TestCase):
    """Source tests: the channel is reached from exactly two places, each behind its own guard."""

    def test_ap5_the_only_send_in_execute_follows_approval_and_the_checkpoint(self):
        body = _source("_execute")
        self.assertEqual(body.count(".send("), 1)
        send = body.index("draft.send(tg, config.telegram_channel_id)")
        self.assertLess(body.index("decision is not Decision.APPROVED"), send)
        self.assertLess(body.index("_secure_before_send("), send)
        self.assertLess(body.index("decision, draft = review("), body.index("decision is not Decision.APPROVED"))
        with open(os.path.join(ROOT, "main.py"), encoding="utf-8") as fh:
            self.assertNotIn("require_approval:", fh.read())  # no branch may skip the review

    def test_sh5_only_two_channel_sends_in_main(self):
        """Every call in main.py whose name starts with `send` (or is starthere.publish), with where it goes (X5)."""
        with open(os.path.join(ROOT, "main.py"), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        functions = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        owner = {}
        for name, fn in functions.items():
            for node in ast.walk(fn):
                owner.setdefault(id(node), name)
        channel, publish, other = [], [], []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            text = ast.unparse(node)
            where = owner.get(id(node), "<module>")
            if node.func.attr == "publish" and ast.unparse(node.func.value) == "starthere":
                publish.append(where)
            elif node.func.attr.startswith("send"):
                (channel if "channel_id" in text.replace("growth", "") else other).append((where, text))
        self.assertEqual(channel, [("_execute", "draft.send(tg, config.telegram_channel_id)")])
        self.assertEqual(publish, ["_start_here"])
        for where, text in other:  # every other send goes to the admin chat
            self.assertTrue("admin_chat_id" in text or "target" in text or where in ("_tell_admin",), (where, text))


class StartHereGuardsSH1SH4(unittest.TestCase):
    def setUp(self):
        self.constructed: list = []
        test = self

        class CountingTelegram(FakeTelegram):
            def __init__(self, token="t"):
                test.constructed.append(token)
                super().__init__(token)

            def pin_message(self, chat_id, message_id):
                self.sent.append(("pin", chat_id, message_id, False))

        def must_not_run(*a, **k):
            raise AssertionError("must not be called by --start-here")

        FakeTelegram.instances = []
        self.env = {"TELEGRAM_BOT_TOKEN": "bot", "TELEGRAM_CHANNEL_ID": "@chan", "ADMIN_CHAT_ID": "42"}
        for patcher in (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch("dotenv.load_dotenv", lambda *a, **k: None),
            mock.patch.object(main, "Telegram", CountingTelegram),
            mock.patch.object(main, "_execute", must_not_run),
            mock.patch.object(main, "_open_slot", must_not_run),
            mock.patch.object(main, "draft_post", must_not_run),
            mock.patch.object(main, "review", must_not_run),
            mock.patch.object(main.ledger, "load", must_not_run),
            mock.patch.object(main.ledger, "save", must_not_run),
            mock.patch.object(main.history_mod, "load_history", must_not_run),
            mock.patch.object(main.history_mod, "save_history", must_not_run),
            mock.patch.object(main, "with_notes_page", must_not_run),
            mock.patch("builtins.print"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self, *argv):
        with mock.patch.object(main.sys, "argv", ["main.py", *argv]):
            return main.run()

    def test_sh1_publish_alone_is_refused(self):
        with self.assertLogs("autopost", "ERROR"):
            self.assertEqual(self.run_main("--publish"), 2)
        self.assertEqual(self.constructed, [])

    def test_sh2_start_here_with_any_other_option_is_refused(self):
        options = [["--dry-run"], ["--pillar", "poll"], ["--slot", "am"], ["--force"], ["--sharing-kit"], ["--record-manual"],
                   ["--headline", "h"], ["--url", "u"], ["--reel"], ["--reel-count", "2"], ["--no-send"], ["--growth-report"],
                   ["--ledger-report"], ["--curriculum-report"]]
        for option in options:
            with self.subTest(option), self.assertLogs("autopost", "ERROR"):
                self.assertEqual(self.run_main("--start-here", "--publish", *option), 2)
        for name, value in (("DRY_RUN", "true"), ("FORCE_SLOT", "am"), ("FORCE_PILLAR", "poll"), ("FORCE_EXTRA", "true")):
            with self.subTest(name), mock.patch.dict(os.environ, {name: value}), self.assertLogs("autopost", "ERROR"):
                self.assertEqual(self.run_main("--start-here", "--publish"), 2)
        self.assertEqual(self.constructed, [])

    def test_sh2_defaults_in_the_environment_are_allowed(self):
        with mock.patch.dict(os.environ, {"DRY_RUN": "false", "FORCE_SLOT": "", "FORCE_PILLAR": "", "FORCE_EXTRA": "false"}):
            self.assertEqual(self.run_main("--start-here"), 0)  # preview only

    def test_sh3_publish_sends_exactly_the_fixed_text_and_pins_it(self):
        self.assertEqual(self.run_main("--start-here", "--publish"), 0)
        to_channel = FakeTelegram.to_channel()
        self.assertEqual([item[0] for item in to_channel], ["message", "pin"])
        self.assertEqual(to_channel[0][2], starthere.build_text(main.instagram.DEFAULT_HANDLE))
        self.assertEqual(len(FakeTelegram.all_sent()), 2)

    def test_sh4_no_workflow_runs_manual_commands(self):
        folder = os.path.join(ROOT, ".github", "workflows")
        for name in os.listdir(folder):
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                text = fh.read()
            for flag in ("--start-here", "--publish", "--resolve-lesson"):
                self.assertNotIn(flag, text, name)
        with open(os.path.join(folder, "autopost.yml"), encoding="utf-8") as fh:
            text = fh.read()
        post = text[text.index("id: post\n"):text.index("id: save\n")]
        self.assertEqual(re.findall(r"exec python [^\n]*", post), ["exec python main.py"])


if __name__ == "__main__":
    unittest.main()
