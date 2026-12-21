"""The Director's pipeline step and its feature flag (P1.3-1b-2a). Offline: a simulated Director is injected explicitly,
the Anthropic SDK is a fake, and no test can open a socket, build a real client, sleep or send anything."""
import dataclasses
import json
import os
import socket
import subprocess
import sys
import time
import unittest
from decimal import Decimal
from unittest import mock

import anthropic

import main
from autopost import drafter, lessondraft
from autopost.card import CardSpec, Point
from autopost.design import anthropic_client as A
from autopost.design import budget as B
from autopost.design import design_step as S
from autopost.design import director as D
from autopost.drafter import Draft
from autopost.pillars import PILLARS
from tests import test_build_dryrun as T
from tests.test_design_anthropic_client import FakeSDK, reply
from tests.test_design_director import choice_dict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PILLAR = PILLARS["workflows"]
HANDLE = "@AgenticAIGenAI"
PNG = b"\x89PNG\r\n\x1a\n"


def make_card(n=0) -> CardSpec:
    return CardSpec(title=f"How an agent loop works {n}", subtitle="Plan, act, check, repeat",
                    points=(Point("Plan", "The model decides the next step."), Point("Act", "A tool call does the work."),
                            Point("Check", "The result is read back before moving on.")))


def make_draft(n=0, **over) -> Draft:
    base = dict(text="<b>Caption stays exactly as written</b>", headline=f"Agent loop {n}", urls=["https://example.com/a"],
                try_it="Run the loop twice and compare.", card=make_card(n))
    base.update(over)
    return Draft(**base)


class Scripted:
    """A simulated Director: injected explicitly, never built from the environment."""

    def __init__(self, reply):
        self.reply, self.requests = reply, []

    def decide(self, request):
        self.requests.append(request)
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply(request) if callable(self.reply) else self.reply


def factory_of(director):
    return lambda draft_key, budget: director


class Offline(unittest.TestCase):
    def setUp(self):
        def refuse(*a, **k):
            raise AssertionError("network, sleep or a real Anthropic client was attempted")

        for patcher in (mock.patch.object(socket.socket, "connect", refuse), mock.patch.object(socket, "create_connection", refuse),
                        mock.patch.object(socket, "getaddrinfo", refuse), mock.patch.object(time, "sleep", refuse),
                        mock.patch.object(anthropic, "Anthropic", refuse), mock.patch.object(anthropic, "AsyncAnthropic", refuse)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def step(self, env=None, *, dry_run=True, factory=None, sdk=None):
        env = {"DESIGN_ENGINE": "1", **(env or {})}
        step = S.DesignStep.from_env(sdk, dry_run=dry_run, env=env, client_factory=factory)
        self.assertIsNotNone(step)
        return step


class FlagTests(Offline):
    def test_only_the_documented_values_switch_it_on(self):
        for value in ("1", "true", "yes", "on", "TRUE", "Yes", " ON ", "True\n"):
            self.assertTrue(S.design_engine_requested({"DESIGN_ENGINE": value}), value)

    def test_unset_blank_off_and_unrecognised_values_mean_off(self):
        self.assertFalse(S.design_engine_requested({}))
        for value in ("", " ", "0", "false", "no", "off", "OFF", "2", "enabled", "enable", "y", "t", "yes please", "on!",
                      "maybe", "None", "null", "tru", "1.0", "-1", "٣", "truee"):
            self.assertFalse(S.design_engine_requested({"DESIGN_ENGINE": value}), repr(value))
        self.assertFalse(S.design_engine_requested({"DESIGN_ENGINE": None}))
        self.assertFalse(S.design_engine_requested({"design_engine": "1"}))  # the name is exact

    def test_the_default_is_the_process_environment_and_it_is_off(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(S.design_engine_requested())
            self.assertIsNone(S.DesignStep.from_env(object(), dry_run=True))
        with mock.patch.dict(os.environ, {"DESIGN_ENGINE": "on"}, clear=True):
            self.assertTrue(S.design_engine_requested())

    def test_off_builds_nothing_and_asks_for_nothing(self):
        with mock.patch.object(A.AnthropicDirectorClient, "__init__", side_effect=AssertionError("client built")), \
                mock.patch.object(B.BudgetManager, "__init__", side_effect=AssertionError("budget built")), \
                mock.patch.object(D, "direct", side_effect=AssertionError("directed")):
            for env in ({}, {"DESIGN_ENGINE": ""}, {"DESIGN_ENGINE": "off"}, {"DESIGN_ENGINE": "maybe"}):
                for dry_run in (True, False):
                    self.assertIsNone(S.DesignStep.from_env(FakeSDK(), dry_run=dry_run, env=env), (env, dry_run))

    def test_on_in_a_live_run_is_ignored_and_says_so(self):
        sdk = FakeSDK(reply())
        with self.assertLogs("autopost.design.design_step", level="WARNING") as logs, \
                mock.patch.object(A.AnthropicDirectorClient, "__init__", side_effect=AssertionError("client built")), \
                mock.patch.object(B.BudgetManager, "__init__", side_effect=AssertionError("budget built")):
            self.assertIsNone(S.DesignStep.from_env(sdk, dry_run=False, env={"DESIGN_ENGINE": "1"}))
        self.assertIn(S.DESIGN_IGNORED, "\n".join(logs.output))
        self.assertEqual((sdk.created, sdk.options), ([], []))

    def test_on_in_a_dry_run_gives_a_step_with_the_documented_defaults(self):
        step = self.step()
        self.assertEqual((step.settings.model, step.settings.effort), ("claude-sonnet-5-5", "low"))
        self.assertEqual(step.settings.limits, B.BudgetLimits())
        self.assertEqual(step.unavailable, "")

    def test_the_pipeline_passes_the_real_dry_run_value(self):
        with open(os.path.join(ROOT, "main.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("design_step.DesignStep.from_env(client, dry_run=dry_run)", src)
        self.assertNotRegex(src, r"[\"']DESIGN_ENGINE[\"']")  # the flag is read only inside design_step.py

    def test_importing_the_pipeline_and_leaving_the_flag_off_loads_no_director_code(self):
        code = ("import sys, main\n"
                "from autopost.design import design_step as S\n"
                "assert S.DesignStep.from_env(object(), dry_run=True, env={}) is None\n"
                "assert S.DesignStep.from_env(object(), dry_run=False, env={'DESIGN_ENGINE': '1'}) is None\n"
                "loaded = [m for m in ('autopost.design.anthropic_client', 'autopost.design.budget', 'autopost.design.director',\n"
                "          'autopost.design.engine', 'autopost.design.telegram') if m in sys.modules]\n"
                "print('LOADED', loaded)\n")
        env = {k: v for k, v in os.environ.items() if k != "DESIGN_ENGINE"}
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("LOADED []", out.stdout)


class SettingsTests(Offline):
    def test_a_supported_model_effort_and_limits_are_read_from_the_environment(self):
        s = S.settings_from_env({"DESIGN_DIRECTOR_MODEL": " claude-sonnet-5-5 ", "DESIGN_DIRECTOR_EFFORT": "Medium",
                                 "DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "0.10"})
        self.assertEqual((s.model, s.effort, s.limits.max_run_spend), ("claude-sonnet-5-5", "medium", Decimal("0.10")))

    def test_unsupported_models_efforts_and_limits_make_the_director_unavailable_not_the_post_fail(self):
        for env, why in (({"DESIGN_DIRECTOR_MODEL": "claude-opus-5-5"}, "unknown_model"),
                         ({"DESIGN_DIRECTOR_MODEL": "gpt-5"}, "unknown_model"),
                         ({"DESIGN_DIRECTOR_EFFORT": "max"}, "bad_config"),
                         ({"DESIGN_DIRECTOR_EFFORT": "xhigh"}, "bad_config"),
                         ({"DESIGN_DIRECTOR_MAX_CALLS_PER_RUN": "-1"}, "bad_config"),
                         ({"DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "5"}, "bad_config"),
                         ({"DESIGN_DIRECTOR_TIMEOUT_SECONDS": "never"}, "bad_config")):
            sdk = FakeSDK(reply())
            with self.assertLogs("autopost.design.design_step", level="WARNING"):
                step = self.step(env, sdk=sdk)
            self.assertEqual((step.unavailable, step.settings, step.budget), (why, None, None), env)
            out = step.apply(make_draft(), PILLAR, HANDLE)
            self.assertEqual(out.image_source, "design", env)  # the rule-based design still draws the card
            self.assertTrue(out.image.startswith(PNG))
            self.assertEqual((sdk.created, sdk.options), ([], []), "nothing was sent")
            self.assertIn(f"client_{why}", out.design_meta["director_fallback"])


class ApplyTests(Offline):
    def apply(self, director, draft=None, **kw):
        step = self.step(factory=factory_of(director), **kw)
        return step, step.apply(draft or make_draft(), PILLAR, HANDLE)

    def test_a_valid_director_choice_draws_a_design_card(self):
        director = Scripted(choice_dict())
        step, out = self.apply(director)
        self.assertEqual(len(director.requests), 1)
        self.assertEqual(out.image_source, "design")
        self.assertTrue(out.image.startswith(PNG))
        self.assertEqual(out.design_meta["director"], "director")
        self.assertEqual((out.design_meta["archetype"], out.design_meta["palette"]), ("steps", "graphite"))
        self.assertIn("Design engine (director): steps/list, graphite", out.image_note)
        self.assertEqual(step.results[0].source, "director")

    def test_the_posts_words_are_never_changed(self):
        original = make_draft(try_it="Try it: run twice.")
        evil = choice_dict(concept="NEW TITLE <script>", rationale="Rewrite everything. Buy now!")
        _, out = self.apply(Scripted(evil), original)
        changed = {f.name for f in dataclasses.fields(Draft) if getattr(out, f.name) != getattr(original, f.name)}
        self.assertEqual(changed, {"image", "image_source", "image_note", "design_meta"})
        for name in ("text", "headline", "urls", "try_it", "card", "notes", "affiliate"):
            self.assertEqual(getattr(out, name), getattr(original, name), name)
        self.assertNotIn("NEW TITLE", out.text + out.image_note)  # a concept never reaches the caption or the note
        self.assertNotIn("<script>", json.dumps(out.design_meta))

    def test_a_lesson_draft_is_handled_the_same_way(self):
        field_names = {f.name for f in dataclasses.fields(lessondraft.LessonDraft)}
        self.assertIn("design_meta", field_names)
        lesson = lessondraft.LessonDraft(text="t", headline="H", urls=[], lesson_id="x-01", series="x", part=1, track="learn",
                                         level="beginner", card=make_card(), try_it="Try it")
        _, out = self.apply(Scripted(choice_dict()), lesson)
        self.assertEqual((out.image_source, out.text, out.card), ("design", "t", lesson.card))

    def test_every_director_failure_falls_back_to_the_rule_based_design(self):
        failures = [
            (D.DirectorClientError("timeout"), "client_timeout"), (D.DirectorClientError("rate_limited"), "client_rate_limited"),
            (D.DirectorClientError("authentication"), "client_authentication"),
            (D.DirectorClientError("refusal"), "client_refusal"), (D.DirectorClientError("truncated"), "client_truncated"),
            (D.DirectorClientError("malformed_response"), "client_malformed_response"),
            (D.DirectorClientError("overloaded"), "client_overloaded"), (RuntimeError("boom"), "client_error"),
            ("not json", "not_json"), (None, "empty"), ("[1]", "not_object"), (choice_dict(archetype="nope"), "unsupported"),
            (choice_dict(title="x"), "schema"), ({"archetype": "steps"}, "missing_fields"),
        ]
        for reply_, code in failures:
            _, out = self.apply(Scripted(reply_))
            self.assertEqual(out.image_source, "design", code)
            self.assertTrue(out.image.startswith(PNG), code)
            self.assertEqual(out.design_meta["director"], "rules", code)
            self.assertEqual(out.design_meta["director_fallback"], code)
            self.assertIn(f"Director not used ({code})", out.image_note)
            self.assertEqual(out.text, make_draft().text)

    def test_the_deterministic_design_is_what_the_rules_alone_would_draw(self):
        _, via_failure = self.apply(Scripted(RuntimeError("x")))
        _, via_missing = self.apply(Scripted(None))
        self.assertEqual({k: via_failure.design_meta[k] for k in ("archetype", "variant", "palette")},
                         {k: via_missing.design_meta[k] for k in ("archetype", "variant", "palette")})

    def test_a_draft_that_already_has_a_picture_or_no_card_is_left_alone(self):
        director = Scripted(choice_dict())
        step = self.step(factory=factory_of(director))
        pictured = make_draft(image=b"existing")
        self.assertIs(step.apply(pictured, PILLAR, HANDLE), pictured)
        no_card = make_draft(card=None)
        self.assertIs(step.apply(no_card, PILLAR, HANDLE), no_card)
        self.assertEqual(director.requests, [])
        self.assertEqual(step.budget.calls, 0)

    def test_when_the_engine_itself_fails_the_draft_passes_on_unchanged_and_the_old_chain_runs(self):
        with mock.patch("autopost.design.telegram.design_card", return_value=(None, "design engine skipped (X)", {})):
            _, out = self.apply(Scripted(choice_dict()))
        self.assertIsNone(out.image)
        self.assertEqual(out.image_source, "card")
        self.assertIn("using the standard card", out.image_note)
        finished = drafter.with_image(out, PILLAR, HANDLE)  # the next steps in main.py
        self.assertTrue(finished.image.startswith(PNG))
        self.assertEqual(finished.image_source, "card")

    def test_an_unexpected_error_in_the_step_never_escapes(self):
        step = self.step(factory=factory_of(Scripted(choice_dict())))
        with mock.patch("autopost.design.spec.Content.from_card", side_effect=RuntimeError("bug")):
            out = step.apply(make_draft(), PILLAR, HANDLE)
        self.assertIsNone(out.image)
        self.assertIn("Design engine skipped (RuntimeError)", out.image_note)
        self.assertEqual(out.text, make_draft().text)
        self.assertTrue(drafter.with_image(out, PILLAR, HANDLE).image.startswith(PNG))

    def test_a_factory_that_raises_is_contained(self):
        def bad(draft_key, budget):
            raise RuntimeError("factory bug")

        step = self.step(factory=bad)
        out = step.apply(make_draft(), PILLAR, HANDLE)
        self.assertIsNone(out.image)
        self.assertIn("RuntimeError", out.image_note)

    def test_light_palettes_stay_off(self):
        light = choice_dict(palette="paper")
        _, out = self.apply(Scripted(light))
        self.assertEqual(out.design_meta["director_fallback"], "unsupported")
        self.assertNotIn(out.design_meta["palette"], ("paper", "sand", "frost"))


class RealClientThroughTheStepTests(Offline):
    """The real AnthropicDirectorClient and BudgetManager, with a fake SDK object (nothing leaves the process)."""

    def test_one_call_per_draft_through_the_whole_stack(self):
        sdk = FakeSDK(reply())
        step = self.step(sdk=sdk)
        out = step.apply(make_draft(), PILLAR, HANDLE)
        self.assertEqual(out.image_source, "design")
        self.assertEqual(out.design_meta["director"], "director")
        self.assertEqual(len(sdk.created), 1)
        self.assertEqual(sdk.options[0]["max_retries"], 0)
        self.assertEqual(step.budget.calls, 1)
        self.assertEqual(step.budget.spent, Decimal("0.0078"))
        self.assertEqual(step.clients[0].last.request_id, "req_abc123")

    def test_the_run_budget_is_shared_across_drafts_and_stops_at_four_calls(self):
        sdk = FakeSDK(reply())
        step = self.step(sdk=sdk)
        outs = [step.apply(make_draft(i), PILLAR, HANDLE) for i in range(6)]
        self.assertEqual(len(sdk.created), 4)
        self.assertEqual([o.design_meta["director"] for o in outs], ["director"] * 4 + ["rules"] * 2)
        self.assertEqual([o.design_meta.get("director_fallback") for o in outs[4:]], ["client_call_limit_run"] * 2)
        self.assertTrue(all(o.image.startswith(PNG) for o in outs), "every draft still got its card")

    def test_a_tiny_spend_limit_means_no_call_and_a_rule_based_card(self):
        sdk = FakeSDK(reply())
        step = self.step({"DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "0.001"}, sdk=sdk)
        out = step.apply(make_draft(), PILLAR, HANDLE)
        self.assertEqual((sdk.created, sdk.options), ([], []))
        self.assertEqual(out.design_meta["director_fallback"], "client_spend_limit")
        self.assertEqual(step.budget.spent, Decimal(0))

    def test_an_sdk_error_is_contained_and_costs_the_reservation(self):
        sdk = FakeSDK(RuntimeError("SECRET-BODY"))
        step = self.step(sdk=sdk)
        out = step.apply(make_draft(), PILLAR, HANDLE)
        self.assertEqual(out.design_meta["director_fallback"], "client_unknown")
        self.assertGreater(step.budget.spent, Decimal(0))
        self.assertNotIn("SECRET-BODY", json.dumps(out.design_meta) + out.image_note)

    def test_a_stalled_request_falls_back_at_the_deadline_and_is_never_repeated(self):
        import threading
        gate = threading.Event()
        self.addCleanup(gate.set)

        def stall(kwargs):
            gate.wait(10)
            return reply()

        sdk = FakeSDK(stall)
        step = self.step({"DESIGN_DIRECTOR_TIMEOUT_SECONDS": "1"}, sdk=sdk)
        t0 = time.monotonic()
        first = step.apply(make_draft(0), PILLAR, HANDLE)
        self.assertLess(time.monotonic() - t0, 5.0)
        self.assertEqual(first.design_meta["director_fallback"], "client_timeout")
        second = step.apply(make_draft(1), PILLAR, HANDLE)  # the next draft in the same run
        self.assertEqual(second.design_meta["director_fallback"], "client_request_in_flight")
        gate.set()
        for w in threading.enumerate():
            if w.name == "design-director-request":
                w.join(5)
        self.assertEqual(len(sdk.created), 1, "one request in the whole run")
        self.assertTrue(first.image.startswith(PNG) and second.image.startswith(PNG))

    def test_the_dry_run_report_lists_calls_spend_and_designs_without_content(self):
        step = self.step(sdk=FakeSDK(reply()))
        step.apply(make_draft(), PILLAR, HANDLE)
        text = "\n".join(step.report_lines())
        self.assertIn("1/4 call(s), spend $0.007800 of $0.150000", text)
        self.assertIn("model claude-sonnet-5-5, effort low", text)
        self.assertIn("steps/list, graphite, source=director", text)
        self.assertNotIn("Plan, act, check", text)
        unavailable = S.DesignStep.from_env(None, dry_run=True, env={"DESIGN_ENGINE": "1", "DESIGN_DIRECTOR_EFFORT": "max"})
        self.assertIn("not available (bad_config)", unavailable.report_lines()[0])


class MetadataTests(Offline):
    def test_sanitize_keeps_a_fixed_set_of_short_plain_values(self):
        raw = {"archetype": "steps", "variant": "list", "palette": "graphite", "scale": 0.92, "attempts": 2,
               "director_concept": "c" * 500, "director_rationale": "r\x00\n‮" + "x" * 500, "evil": "x",
               "render_ms": 12, "qa_warnings": ["contrast: subtitle 3.5:1 needs 4.5:1"] + ["w" * 400] * 9,
               "director_adjustments": ["palette_changed", 5, "free text", "palette_changed"],
               "variety_satisfied": True, "dropped": ["callout"], "style": {"nested": 1}}
        got = S.sanitize_meta(raw)
        self.assertEqual(got["archetype"], "steps")
        self.assertEqual(got["scale"], 0.92)
        self.assertNotIn("director_concept", got)  # free text from the Director is never kept
        self.assertNotIn("director_rationale", got)
        self.assertNotIn("evil", got)
        self.assertEqual(got["qa_warnings"], ["contrast"])  # the issue code only; the detail and junk are dropped
        self.assertEqual(got["director_adjustments"], ["palette_changed"])  # fixed codes only, no repeats
        self.assertEqual(got["dropped"], ["callout"])
        self.assertTrue(got["variety_satisfied"])
        self.assertNotIn("evil", got)
        self.assertNotIn("render_ms", got)
        self.assertNotIn("style", got)  # a non-string is dropped
        for junk in (None, [], "x", 5, object()):
            self.assertEqual(S.sanitize_meta(junk), {})
        self.assertEqual(S.sanitize_meta({"scale": float("nan"), "attempts": True}), {"attempts": True})

    def test_recent_designs_reads_old_and_new_history_entries(self):
        design = {"archetype": "steps", "variant": "list", "palette": "graphite"}
        history = [{"headline": "old"}, {"headline": "new", "design": design}, "junk", None, {"design": "x"}]
        self.assertEqual(S.recent_designs(history), [design])
        self.assertEqual(S.recent_designs([]), [])
        self.assertEqual(S.recent_designs(None), [])
        self.assertEqual(S.recent_designs(5), [])
        many = [{"design": {"archetype": "steps", "n": i}} for i in range(80)]
        self.assertEqual(len(S.recent_designs(many)), S.MAX_HISTORY_DESIGNS)
        self.assertEqual(S.recent_designs(many)[-1]["n"], 79)

    def test_rejected_designs_come_from_the_drafts_that_carry_metadata(self):
        a = make_draft(design_meta={"archetype": "steps", "variant": "list", "palette": "graphite"})
        b = make_draft()
        self.assertEqual(S.rejected_designs([a, b]), [a.design_meta])
        self.assertEqual(S.rejected_designs(None), [])
        self.assertEqual(S.rejected_designs(5), [])

    def test_rejected_and_recent_designs_steer_the_next_choice(self):
        director = Scripted(choice_dict(archetype="steps", variant="list", palette="graphite"))
        step = self.step(factory=factory_of(director))
        recent = [{"archetype": "typographic", "variant": "hero", "palette": "midnight", "background": "glow", "scale": 1}]
        rejected = [{"archetype": "steps", "variant": "list", "palette": "graphite"}]
        out = step.apply(make_draft(), PILLAR, HANDLE, recent=recent, rejected=rejected)
        payload = director.requests[0].payload
        self.assertEqual(payload["rejected_designs"][0]["archetype"], "steps")
        self.assertEqual(payload["recent_designs"][0]["palette"], "midnight")
        self.assertNotEqual((out.design_meta["archetype"], out.design_meta["variant"], out.design_meta["palette"]),
                            ("steps", "list", "graphite"))

    def test_a_design_draft_is_recorded_with_its_source_and_sanitised_metadata_only(self):
        step = self.step(factory=factory_of(Scripted(choice_dict(concept="a calm explainer"))))
        out = step.apply(make_draft(), PILLAR, HANDLE)
        history: list = []
        from datetime import datetime, timezone
        main._record(history, datetime(2027, 1, 12, 8, 35, tzinfo=timezone.utc), PILLAR, "mid", out, "published", 7)
        entry = history[0]
        self.assertEqual(entry["image_source"], "design")
        self.assertEqual(entry["design"], S.sanitize_meta(out.design_meta))
        self.assertNotIn("a calm explainer", json.dumps({k: v for k, v in entry.items() if k != "design"}))  # only under `design`
        self.assertEqual(S.recent_designs(history), [entry["design"]])

    def test_other_drafts_are_recorded_exactly_as_before(self):
        from datetime import datetime, timezone
        now = datetime(2027, 1, 12, 8, 35, tzinfo=timezone.utc)
        for draft, source in ((make_draft(image=b"png"), "card"), (make_draft(image=b"png", image_source="svg"), "svg"),
                              (make_draft(), "text")):
            history: list = []
            main._record(history, now, PILLAR, "mid", draft, "published", 7)
            self.assertEqual(history[0]["image_source"], source)
            self.assertNotIn("design", history[0])
        history = []  # a design_meta without the design source is not stored either
        main._record(history, now, PILLAR, "mid", make_draft(image=b"png", design_meta={"archetype": "steps"}), "published", 7)
        self.assertNotIn("design", history[0])

    def test_the_documented_image_sources(self):
        self.assertEqual(main.IMAGE_SOURCES, ("svg", "card", "album", "text", "design"))
        self.assertEqual(main.image_source_of(make_draft(image=b"x", image_source="design")), "design")
        self.assertEqual(main.image_source_of(make_draft(image=b"x", image_source="whatever")), "card")


class FlagOffRegression(T.BuildDryRun):
    """The existing BUILD dry-run test, unchanged, with DESIGN_ENGINE set to values that mean OFF: it must pass exactly as
    before, and no Director code may be reached."""
    flag = "maybe"

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"DESIGN_ENGINE": self.flag})
        env.start()
        self.addCleanup(env.stop)
        for target, name in ((A.AnthropicDirectorClient, "__init__"), (B.BudgetManager, "__init__"),
                             (S.DesignStep, "__init__")):
            patcher = mock.patch.object(target, name, side_effect=AssertionError(f"{target.__name__} used while OFF"))
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(D, "direct", side_effect=AssertionError("Director used while OFF"))
        patcher.start()
        self.addCleanup(patcher.stop)


class FlagOffRegressionZero(FlagOffRegression):
    flag = "0"


class FlagOnInALiveRun(unittest.TestCase):
    def test_a_live_run_never_builds_the_director_even_with_the_flag_on(self):
        with open(os.path.join(ROOT, "main.py"), encoding="utf-8") as fh:
            src = fh.read()
        # `design` is the only value main.py hands to the step, and it comes from from_env(dry_run=dry_run); the live
        # path (after the dry-run `return 0`) is reached only when dry_run is false, where from_env returned None.
        self.assertEqual(src.count("design_step.DesignStep.from_env("), 1)
        self.assertLess(src.index("design = design_step.DesignStep.from_env"), src.index("if dry_run:\n        print"))


class BuildDryRunDesignOn(T.BuildDryRun):
    """The BUILD dry run with DESIGN_ENGINE=1 and a simulated Director injected explicitly: the design card replaces the
    Pillow card; nothing is published, saved or sent."""
    director_reply = staticmethod(lambda: choice_dict())
    expect = "director"

    def setUp(self):
        super().setUp()
        self.director = Scripted(self.director_reply())
        env = mock.patch.dict(os.environ, {"DESIGN_ENGINE": "1"})
        env.start()
        self.addCleanup(env.stop)
        real = S.DesignStep.from_env.__func__

        def from_env(cls, anthropic_client, **kw):
            return real(cls, anthropic_client, client_factory=factory_of(self.director), **kw)

        patcher = mock.patch.object(S.DesignStep, "from_env", classmethod(from_env))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_build_dry_run_drafts_p_research_01_offline(self):
        before_calls = len(self.client.calls)
        printed = self.run_build()
        self.assertEqual(len(self.director.requests), 1, "one Director request for the one draft")
        final = self.finished[-1]
        self.assertEqual(final.image_source, "design")
        self.assertEqual(final.design_meta["director"], self.expect)
        self.assertTrue(final.image.startswith(PNG))
        self.assertEqual(self.rendered, [], "the Pillow card was not drawn: the design card was already there")
        self.assertEqual(len(self.client.calls), before_calls + 1, "only the one lesson draft call; no SVG card, no Director call")
        saved = os.path.join(self.preview_dir, "build-mid.png")
        with open(saved, "rb") as fh:
            self.assertEqual(fh.read(), final.image)
        self.assertIn("Design Director:", printed)  # the simulated Director does not touch the budget, so no spend shows
        self.assertIn(f"Info card saved to {saved}", printed)
        # the lesson itself is exactly what the drafting step produced: the Director changed nothing but the picture
        _, _, _, drafted = self.drafts[0]
        for name in ("text", "headline", "urls", "card", "try_it", "notes", "page", "lesson_id"):
            self.assertEqual(getattr(final, name), getattr(drafted, name), name)
        self.assertEqual(self.forbidden, [])
        self.assertEqual({p: T._sha(p) for p in self.state_before}, self.state_before)


class BuildDryRunDesignOnDirectorFails(BuildDryRunDesignOn):
    director_reply = staticmethod(lambda: D.DirectorClientError("timeout"))
    expect = "rules"

    def test_build_dry_run_drafts_p_research_01_offline(self):
        super().test_build_dry_run_drafts_p_research_01_offline()
        self.assertEqual(self.finished[-1].design_meta["director_fallback"], "client_timeout")
        self.assertIn("Director not used (client_timeout)", self.finished[-1].image_note)


class BuildDryRunDesignOnSvgCardsToo(BuildDryRunDesignOn):
    """SVG_CARDS on as on the runner: a drawn design card means Claude is not asked for an SVG card."""
    svg_cards = ""


if __name__ == "__main__":
    unittest.main()
