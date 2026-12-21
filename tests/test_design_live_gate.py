"""The two-switch gate for the Creative Director in a real (non-dry) run, and a live run through the real `main._execute`.

Gate: DESIGN_ENGINE must be on for any execution. A dry run then works. A live run also needs DESIGN_ENGINE_LIVE. The second
switch alone does nothing. Both are read the same way (1/true/yes/on only) and both are off when unset.

Live runs: the real `_execute` with a fake Telegram, a fake `review` (the admin's approval), a simulated Anthropic SDK and
the real Director client, budget and design engine. Nothing leaves the process: sockets, sleep and the real Anthropic client
are refused. Every Director failure must leave the post flowing to approval with a valid card, approval must stay mandatory,
and with the flags off a live run must be exactly what it was before.
"""
import contextlib
import io
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import anthropic

import main
from autopost.approval import Decision
from autopost.config import Config
from autopost.design import design_step as S
from autopost.pillars import PILLARS
from tests.test_design_anthropic_client import FakeSDK, reply
from tests.test_design_step import make_draft

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2026, 12, 14, 4, 40, tzinfo=timezone.utc)  # Monday 10:10 IST, the morning slot
CHANNEL, ADMIN, HANDLE = "@chan", "42", "@AgenticAIGenAI"
KEY = "sk-ant-TEST-SECRET-KEY-0001"
PNG = b"\x89PNG\r\n\x1a\n"
BOTH = {"DESIGN_ENGINE": "true", "DESIGN_ENGINE_LIVE": "true"}
OFF_VALUES = ("", " ", "0", "false", "no", "off", "maybe", "2", "enabled", "tru", "y")
ON_VALUES = ("1", "true", "yes", "on", "TRUE", "On", " yes ", "\tyes")


class GateTests(unittest.TestCase):
    """DesignStep.from_env on its own: no pipeline, no SDK."""

    def build(self, env, dry_run):
        return S.DesignStep.from_env(object(), dry_run=dry_run, env=env)

    def test_the_second_switch_is_read_exactly_like_the_first(self):
        for value in ON_VALUES:
            self.assertTrue(S.design_engine_live_requested({"DESIGN_ENGINE_LIVE": value}), repr(value))
        for value in OFF_VALUES + (None,):
            self.assertFalse(S.design_engine_live_requested({"DESIGN_ENGINE_LIVE": value}), repr(value))
        self.assertFalse(S.design_engine_live_requested({}))
        self.assertEqual(S.FLAG_LIVE, "DESIGN_ENGINE_LIVE")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(S.design_engine_live_requested())
        with mock.patch.dict(os.environ, {"DESIGN_ENGINE_LIVE": "on"}, clear=True):
            self.assertTrue(S.design_engine_live_requested())

    def test_both_switches_on_gives_a_step_in_a_live_run(self):
        for value in ON_VALUES:
            step = self.build({"DESIGN_ENGINE": value, "DESIGN_ENGINE_LIVE": value}, dry_run=False)
            self.assertIsNotNone(step, value)
            self.assertEqual(step.unavailable, "")
            self.assertEqual((step.settings.model, step.settings.effort), ("claude-sonnet-5-5", "low"))

    def test_a_live_run_without_the_second_switch_builds_nothing_and_says_so(self):
        for second in (None,) + OFF_VALUES:
            env = {"DESIGN_ENGINE": "true"}
            if second is not None:
                env["DESIGN_ENGINE_LIVE"] = second
            with self.assertLogs("autopost.design.design_step", "WARNING") as logs:
                self.assertIsNone(self.build(env, dry_run=False), repr(second))
            self.assertIn(S.DESIGN_IGNORED, "\n".join(logs.output))
        self.assertIn("DESIGN_ENGINE_LIVE", S.DESIGN_IGNORED)

    def test_the_second_switch_alone_does_nothing_anywhere(self):
        for dry_run in (True, False):
            for value in ON_VALUES:
                self.assertIsNone(self.build({"DESIGN_ENGINE_LIVE": value}, dry_run=dry_run), (dry_run, value))
                for first in (None,) + OFF_VALUES:
                    env = {"DESIGN_ENGINE_LIVE": value}
                    if first is not None:
                        env["DESIGN_ENGINE"] = first
                    self.assertIsNone(self.build(env, dry_run=dry_run), (dry_run, value, first))

    def test_a_dry_run_needs_only_the_first_switch(self):
        for second in (None, "", "off", "0", "true"):
            env = {"DESIGN_ENGINE": "1"}
            if second is not None:
                env["DESIGN_ENGINE_LIVE"] = second
            self.assertIsNotNone(self.build(env, dry_run=True), repr(second))

    def test_neither_switch_means_no_step_in_a_dry_run_or_a_live_run(self):
        for dry_run in (True, False):
            self.assertIsNone(self.build({}, dry_run=dry_run))
            self.assertIsNone(self.build({"DESIGN_ENGINE": "off", "DESIGN_ENGINE_LIVE": "off"}, dry_run=dry_run))

    def test_the_default_is_the_process_environment(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(S.DesignStep.from_env(object(), dry_run=False))
        with mock.patch.dict(os.environ, {"DESIGN_ENGINE": "on"}, clear=True), self.assertLogs("autopost.design.design_step", "WARNING"):
            self.assertIsNone(S.DesignStep.from_env(object(), dry_run=False))
        with mock.patch.dict(os.environ, BOTH, clear=True):
            self.assertIsNotNone(S.DesignStep.from_env(object(), dry_run=False))

    def test_unusable_settings_in_a_live_run_leave_the_director_unavailable_not_the_post_failed(self):
        for bad in ({"DESIGN_DIRECTOR_EFFORT": "max"}, {"DESIGN_DIRECTOR_MODEL": "gpt-unknown"},
                    {"DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "5"}, {"DESIGN_DIRECTOR_TIMEOUT_SECONDS": "999"}):
            with self.assertLogs("autopost.design.design_step", "WARNING"):
                step = self.build({**BOTH, **bad}, dry_run=False)
            self.assertIsNotNone(step)
            self.assertNotEqual(step.unavailable, "")
            self.assertIn("not available", step.report_lines()[0])

    def test_the_pipeline_expression_and_the_workflow_are_unchanged(self):
        with open(os.path.join(ROOT, "main.py"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("design_step.DesignStep.from_env(client, dry_run=dry_run)", source)
        self.assertNotIn('"DESIGN_ENGINE_LIVE"', source)  # the flags are read only inside design_step.py
        with open(os.path.join(ROOT, ".github", "workflows", "autopost.yml"), encoding="utf-8") as fh:
            workflow = fh.read()
        self.assertNotIn("DESIGN_ENGINE", workflow, "this step must not switch the Director on in any workflow")


class FakeTelegram:
    """Stands in for publisher.Telegram: remembers what was sent where, in order."""

    instances: list = []
    events: list = []

    def __init__(self, token="t"):
        self.sent: list[tuple] = []
        FakeTelegram.instances.append(self)

    def _note(self, kind, chat_id, payload, extra=""):
        self.sent.append((kind, chat_id, payload, extra))
        FakeTelegram.events.append(("send", kind, chat_id))
        return 900 + len(self.sent)

    def send_message(self, chat_id, text, reply_markup=None, *, preview=True, silent=False):
        return self._note("message", chat_id, text)

    def send_photo(self, chat_id, image, caption, reply_markup=None):
        return self._note("photo", chat_id, image, caption)

    def get_member_count(self, chat_id):
        return 68

    def clear_keyboard(self, *args, **kwargs):
        return None


class LiveRunCase(unittest.TestCase):
    """main._execute for a normal (research) pillar, with only the outside world faked."""

    def setUp(self):
        def refuse(*a, **k):
            raise AssertionError("network, sleep or a real Anthropic client was attempted")

        self.tmp = tempfile.mkdtemp(prefix="design-live-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.history_path = os.path.join(self.tmp, "history.json")
        self.preview = os.path.join(self.tmp, "preview")
        self.config = Config(
            anthropic_api_key=KEY, tavily_api_keys=("t",), telegram_bot_token="bot", telegram_channel_id=CHANNEL,
            model="m", channel_handle=HANDLE, history_path=self.history_path, require_approval=True,
            admin_chat_id=ADMIN, approval_timeout_min=60)
        self.base_env = {
            "SUBSCRIBERS_PATH": os.path.join(self.tmp, "subscribers.csv"), "HISTORY_PATH": self.history_path,
            "LEDGER_PATH": os.path.join(self.tmp, "ledger.json"), "INSTAGRAM_KIT": "off", "SHARING_KIT": "off",
            "SVG_CARDS": "off", "DEEP_SOURCES": "off", "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        }
        self.sdk = FakeSDK(reply())
        self.drafted = 0
        self.reviews: list[dict] = []
        self.decision, self.regens = Decision.APPROVED, 0
        for patcher in (
            mock.patch.object(socket.socket, "connect", refuse), mock.patch.object(socket, "create_connection", refuse),
            mock.patch.object(socket, "getaddrinfo", refuse), mock.patch.object(time, "sleep", refuse),
            mock.patch.object(main, "Telegram", FakeTelegram),
            mock.patch.object(main.anthropic, "Anthropic", lambda **kw: self.sdk),
            mock.patch.object(main, "gather_sources", lambda *a, **k: ["a source"]),
            mock.patch.object(main, "draft_post", self.fake_draft_post),
            mock.patch.object(main, "with_affiliate", lambda draft, *a, **k: draft),
            mock.patch.object(main, "review", self.fake_review),
            mock.patch.object(main, "PREVIEW_DIR", self.preview),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    # --- fakes -----------------------------------------------------------------------------------------------------

    def fake_draft_post(self, client, **kwargs):
        self.drafted += 1
        return make_draft(self.drafted - 1)

    def fake_review(self, tg, admin_chat_id, draft, regenerate, **kwargs):
        FakeTelegram.events.append(("review", len(self.reviews)))
        for _ in range(self.regens):
            draft = regenerate([draft])
        self.reviews.append({"image_source": getattr(draft, "image_source", None), "note": getattr(draft, "image_note", ""),
                             "headline": draft.headline, "has_image": bool(draft.image)})
        if draft.image:  # what the real review shows the admin first
            tg.send_photo(admin_chat_id, draft.image, draft.text)
        return self.decision, draft

    # --- one run ---------------------------------------------------------------------------------------------------

    def run_post(self, flags=None, *, decision=Decision.APPROVED, dry_run=False, sdk=None, regens=0, report_boom=False,
                 seed_history=None):
        self.sdk = sdk if sdk is not None else FakeSDK(reply())
        self.decision, self.regens, self.drafted, self.reviews = decision, regens, 0, []
        FakeTelegram.instances, FakeTelegram.events = [], []
        if os.path.exists(self.history_path):
            os.remove(self.history_path)
        if seed_history is not None:  # a history file that already exists when the run starts
            with open(self.history_path, "w", encoding="utf-8") as fh:
                json.dump(seed_history, fh)
        out = io.StringIO()
        extra = [mock.patch.object(S.DesignStep, "report_lines", side_effect=RuntimeError("SECRET-BODY"))] if report_boom else []
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {**self.base_env, **(flags or {})}, clear=True))
            for patcher in extra:
                stack.enter_context(patcher)
            logs = stack.enter_context(self.assertLogs(level="DEBUG"))
            stack.enter_context(contextlib.redirect_stdout(out))
            code = main._execute(self.config, dry_run, NOW, "am", PILLARS["workflows"], None)
        history = []
        if os.path.exists(self.history_path):
            with open(self.history_path, encoding="utf-8") as fh:
                history = json.load(fh)
        sent = [item for tg in FakeTelegram.instances for item in tg.sent]
        return SimpleNamespace(
            code=code, stdout=out.getvalue(), log="\n".join(r.getMessage() for r in logs.records), history=history,
            events=list(FakeTelegram.events), calls=len(self.sdk.created),
            channel=[s for s in sent if s[1] == CHANNEL],
            admin=[s for s in sent if s[1] == ADMIN])

    def channel_photos(self, run):
        return [s for s in run.channel if s[0] == "photo"]

    def assert_approved_then_one_channel_post(self, run):
        self.assertEqual(run.code, 0)
        self.assertEqual(len(self.reviews), 1, "the admin's review ran exactly once")
        photos = self.channel_photos(run)
        self.assertEqual(len(photos), 1, "exactly one post reached the channel")
        order = [e for e in run.events if e[0] == "review" or (e[0] == "send" and e[2] == CHANNEL)]
        self.assertEqual([e[0] for e in order], ["review", "send"], "the channel send came after the review")
        self.assertTrue(photos[0][2].startswith(PNG))
        self.assertEqual(photos[0][3], "<b>Caption stays exactly as written</b>", "the words are never touched")
        self.assertEqual([h["status"] for h in run.history], ["published"])


class LiveRunWithTheDirector(LiveRunCase):
    def test_both_switches_on_a_live_run_uses_the_director_and_still_goes_through_approval(self):
        run = self.run_post(BOTH)
        self.assert_approved_then_one_channel_post(run)
        self.assertEqual(run.calls, 1, "one Director call for one draft")
        self.assertEqual(self.sdk.options[0]["max_retries"], 0)
        self.assertEqual(self.reviews[0]["image_source"], "design")
        self.assertIn("Design engine (director)", self.reviews[0]["note"])
        entry = run.history[0]
        self.assertEqual(entry["image_source"], "design")
        self.assertEqual(entry["design"]["director"], "director")

    def test_the_run_log_gets_a_sanitised_director_report(self):
        run = self.run_post(BOTH)
        self.assertIn("Design Director: 1/4 call(s), spend $0.007800 of $0.150000", run.log)
        self.assertIn("design: steps/list, graphite, source=director", run.log)
        report = [line for line in run.log.splitlines() if line.startswith(("Design Director:", "  design:"))]
        self.assertEqual(len(report), 2)
        for line in report:  # no post content, no Director reply text, no key
            for secret in (KEY, "How an agent loop works", "Plan", "Run the loop twice", "Caption stays", "A calm explainer",
                           "Steps suit a list", "Agent loop"):
                self.assertNotIn(secret, line)

    def test_no_log_line_or_message_exposes_the_key_or_the_directors_reply(self):
        run = self.run_post(BOTH)
        telegram = repr([s[:2] + (s[3],) for s in run.admin + run.channel])
        everything = run.log + run.stdout + json.dumps(run.history) + telegram
        self.assertNotIn(KEY, everything, "the key is in no log, message or saved record")
        for text in ("A calm explainer", "Steps suit a list."):
            # The Director's own words stay out of the run log, the printed output and every Telegram message. (history.json
            # keeps the short sanitised design metadata, as it has since P1.3-1b-2a.)
            self.assertNotIn(text, run.log + run.stdout + telegram)

    def test_the_report_is_logged_once_after_the_review_and_covers_every_regenerate(self):
        run = self.run_post(BOTH, regens=1)
        self.assertEqual(run.calls, 2)
        reports = [l for l in run.log.splitlines() if l.startswith("Design Director:")]
        self.assertEqual(reports, ["Design Director: 2/4 call(s), spend $0.015600 of $0.150000 (model claude-sonnet-5-5, effort low)"])
        self.assertEqual(run.history[0]["headline"], "Agent loop 1", "the regenerated draft is what was posted")

    def test_a_regenerate_makes_one_new_call_and_the_run_never_exceeds_four_calls(self):
        run = self.run_post(BOTH, regens=5)  # six drafts in one run
        self.assertEqual(run.calls, 4)
        self.assertEqual(run.code, 0)
        self.assertEqual(len(self.channel_photos(run)), 1)
        self.assertIn("4/4 call(s)", run.log)
        self.assertEqual(run.history[0]["design"]["director_fallback"], "client_call_limit_run")
        self.assertEqual(run.history[0]["image_source"], "design", "the later drafts still got a valid rule-based card")

    def test_a_skipped_post_is_never_sent_to_the_channel(self):
        run = self.run_post(BOTH, decision=Decision.SKIPPED)
        self.assertEqual(run.code, 0)
        self.assertEqual(self.channel_photos(run), [])
        self.assertEqual([h["status"] for h in run.history], ["skipped"])
        self.assertEqual(run.calls, 1)

    def test_an_unanswered_approval_publishes_nothing(self):
        run = self.run_post(BOTH, decision=Decision.EXPIRED)
        self.assertEqual(run.code, 0)
        self.assertEqual(self.channel_photos(run), [])
        self.assertEqual(run.history, [])

    def test_the_director_output_cannot_publish_by_itself(self):
        with mock.patch.object(main, "review", lambda *a, **k: (Decision.SKIPPED, a[2])):
            run = self.run_post(BOTH)
        self.assertEqual(run.channel, [])
        self.assertEqual(run.calls, 1)


class LiveRunFailuresFallBack(LiveRunCase):
    """Every Director failure leaves the post flowing to approval with a valid card and a visible note."""

    def assert_posted_with_a_rule_based_card(self, run, reason_prefix):
        self.assert_approved_then_one_channel_post(run)
        self.assertEqual(self.reviews[0]["image_source"], "design")
        self.assertIn("Director not used", self.reviews[0]["note"])
        meta = run.history[0]["design"]
        self.assertEqual(meta["director"], "rules")
        self.assertTrue(meta["director_fallback"].startswith(reason_prefix), meta)
        return meta

    def test_an_api_failure_falls_back_to_the_rule_based_design(self):
        run = self.run_post(BOTH, sdk=FakeSDK(RuntimeError("SECRET-BODY")))
        self.assert_posted_with_a_rule_based_card(run, "client_")
        self.assertEqual(run.calls, 1, "a failed call is never repeated")
        self.assertNotIn("SECRET-BODY", run.log + run.stdout + json.dumps(run.history) + self.reviews[0]["note"])
        self.assertNotIn(KEY, run.log)

    def test_a_typed_api_error_is_contained(self):
        err = anthropic.APIConnectionError(request=mock.Mock())
        run = self.run_post(BOTH, sdk=FakeSDK(err))
        self.assert_posted_with_a_rule_based_card(run, "client_")
        self.assertEqual(run.calls, 1)

    def test_a_stalled_request_falls_back_at_the_deadline_and_is_not_repeated(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def stall(kwargs):
            gate.wait(10)
            return reply()

        t0 = time.monotonic()
        run = self.run_post({**BOTH, "DESIGN_DIRECTOR_TIMEOUT_SECONDS": "1"}, sdk=FakeSDK(stall))
        self.assertLess(time.monotonic() - t0, 8.0, "the run did not wait for the stalled request")
        meta = self.assert_posted_with_a_rule_based_card(run, "client_timeout")
        self.assertEqual(meta["director_fallback"], "client_timeout")
        self.assertEqual(run.calls, 1)
        gate.set()
        for worker in threading.enumerate():
            if worker.name == "design-director-request":
                worker.join(5)

    def test_an_invalid_reply_falls_back_after_one_call(self):
        for text in ("this is not json", "[]", json.dumps({"archetype": "nonsense"})):
            run = self.run_post(BOTH, sdk=FakeSDK(reply(text)))
            self.assert_posted_with_a_rule_based_card(run, "")
            self.assertEqual(run.calls, 1, text)

    def test_a_truncated_reply_falls_back(self):
        run = self.run_post(BOTH, sdk=FakeSDK(reply(stop="max_tokens")))
        self.assert_posted_with_a_rule_based_card(run, "")
        self.assertEqual(run.calls, 1)

    def test_a_reply_with_no_usage_is_charged_and_stops_further_calls(self):
        run = self.run_post(BOTH, regens=1, sdk=FakeSDK(reply(usage=None)))
        self.assertEqual(run.code, 0)
        self.assertEqual(run.calls, 1, "after unusable usage the budget locks and no second call is made")
        self.assertEqual(len(self.channel_photos(run)), 1)

    def test_an_exhausted_budget_means_no_call_and_a_rule_based_card(self):
        run = self.run_post({**BOTH, "DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "0.001"})
        self.assert_posted_with_a_rule_based_card(run, "client_spend_limit")
        self.assertEqual(run.calls, 0)
        self.assertIn("spend $0.000000", run.log)

    def test_the_call_limit_can_only_be_lowered(self):
        run = self.run_post({**BOTH, "DESIGN_DIRECTOR_MAX_CALLS_PER_RUN": "1"}, regens=1)
        self.assertEqual(run.calls, 1)
        self.assertEqual(run.history[0]["design"]["director_fallback"], "client_call_limit_run")
        run = self.run_post({**BOTH, "DESIGN_DIRECTOR_MAX_CALLS_PER_RUN": "9"})  # above the ceiling: unusable, never larger
        self.assertEqual(run.calls, 0)
        self.assertEqual(run.code, 0)
        self.assertEqual(len(self.channel_photos(run)), 1, "the post still went out")
        self.assertEqual(run.history[0]["design"]["director_fallback"], "client_bad_config")
        self.assertEqual(run.history[0]["design"]["director"], "rules", "the rule-based design, never a larger budget")

    def test_an_unusable_configuration_still_posts_with_the_rule_based_card(self):
        run = self.run_post({**BOTH, "DESIGN_DIRECTOR_EFFORT": "max"})
        meta = self.assert_posted_with_a_rule_based_card(run, "client_bad_config")
        self.assertEqual(run.calls, 0, "no Anthropic call is made with an unusable configuration")
        self.assertEqual(meta["director"], "rules")
        self.assertIn("not available (bad_config)", run.log)

    def test_when_the_design_engine_itself_fails_the_standard_card_follows_and_the_admin_is_told(self):
        with mock.patch("autopost.design.telegram.design_card", side_effect=RuntimeError("SECRET-BODY")):
            run = self.run_post(BOTH)
        self.assert_approved_then_one_channel_post(run)
        self.assertEqual(self.reviews[0]["image_source"], "card")
        self.assertIn("Design engine skipped (RuntimeError)", self.reviews[0]["note"])
        self.assertNotIn("SECRET-BODY", run.log + run.stdout + self.reviews[0]["note"])
        self.assertEqual(run.history[0]["image_source"], "card")  # recorded exactly as for any standard card
        self.assertNotIn("design", run.history[0])

    def test_a_design_that_cannot_be_drawn_falls_back_to_the_standard_card_with_a_note(self):
        with mock.patch("autopost.design.telegram.design_card", return_value=(None, "No design passed", {})):
            run = self.run_post(BOTH)
        self.assert_approved_then_one_channel_post(run)
        self.assertEqual(self.reviews[0]["image_source"], "card")
        self.assertIn("No design passed; using the standard card", self.reviews[0]["note"])

    def test_a_failure_while_logging_the_report_never_stops_the_post(self):
        run = self.run_post(BOTH, report_boom=True)
        self.assert_approved_then_one_channel_post(run)
        self.assertIn("Could not log the design report (RuntimeError)", run.log)
        self.assertNotIn("SECRET-BODY", run.log)


class LiveRunWithTheSwitchesOff(LiveRunCase):
    """With the flags off or half on, a live run is exactly what it was before this change."""

    def test_flags_off_posts_with_the_standard_card_and_touches_nothing_of_the_director(self):
        run = self.run_post({})
        self.assert_approved_then_one_channel_post(run)
        self.assertEqual(run.calls, 0)
        self.assertEqual(self.sdk.options, [])
        self.assertEqual(self.reviews[0]["image_source"], "card")
        self.assertNotIn("Design Director", run.log)
        self.assertNotIn("DESIGN_ENGINE", run.log)
        self.assertEqual(run.history[0]["image_source"], "card")  # what a standard card has always recorded
        self.assertNotIn("design", run.history[0])
        self.assertEqual(self.reviews[0]["note"], "")

    def test_half_on_settings_are_byte_identical_to_off(self):
        off = self.run_post({})
        off_photo, off_entry = self.channel_photos(off)[0][2], dict(off.history[0])
        for flags in ({"DESIGN_ENGINE_LIVE": "true"}, {"DESIGN_ENGINE_LIVE": "on", "DESIGN_ENGINE": "off"}):
            run = self.run_post(flags)
            self.assert_approved_then_one_channel_post(run)
            self.assertEqual(run.calls, 0)
            self.assertEqual(self.channel_photos(run)[0][2], off_photo, flags)
            self.assertEqual(run.history[0], off_entry, flags)
            self.assertNotIn("Design Director", run.log)

    def test_the_first_switch_alone_in_a_live_run_is_ignored_and_says_so(self):
        off = self.run_post({})
        run = self.run_post({"DESIGN_ENGINE": "true"})
        self.assert_approved_then_one_channel_post(run)
        self.assertEqual(run.calls, 0)
        self.assertIn(S.DESIGN_IGNORED, run.log)
        self.assertEqual(self.channel_photos(run)[0][2], self.channel_photos(off)[0][2])

    def test_a_dry_run_still_needs_only_the_first_switch_and_publishes_nothing(self):
        run = self.run_post({"DESIGN_ENGINE": "true"}, dry_run=True)
        self.assertEqual(run.code, 0)
        self.assertEqual(run.calls, 1)
        self.assertEqual(FakeTelegram.instances, [])
        self.assertEqual(self.reviews, [])
        self.assertEqual(run.history, [])
        self.assertIn("Design Director: 1/4 call(s)", run.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.preview, "workflows-am.png")))

    def test_both_switches_in_a_dry_run_behave_the_same_as_the_first_alone(self):
        first = self.run_post({"DESIGN_ENGINE": "true"}, dry_run=True)
        both = self.run_post(BOTH, dry_run=True)
        self.assertEqual(first.stdout.replace("\r\n", "\n"), both.stdout.replace("\r\n", "\n"))
        self.assertEqual((first.calls, both.calls), (1, 1))


if __name__ == "__main__":
    unittest.main()
