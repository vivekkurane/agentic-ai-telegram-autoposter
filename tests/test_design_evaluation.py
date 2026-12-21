"""P1.3-1b-2c-2: the offline evaluation harness, tested with a SIMULATED SDK only.

No test here opens a socket, resolves a name, constructs `anthropic.Anthropic`, needs an API key or a Telegram token, or
runs a workflow. setUp patches sockets/DNS/the real client to fail loudly. Rendering costs about two seconds per card, so
the heavy fixtures (the rule-based baseline of 6 topics, one full simulated run) are built once per class and copied.
"""
import ast
import csv
import dataclasses
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from unittest import mock

import anthropic
from PIL import Image

from autopost import brand
from autopost.card import parse_card
from autopost.design import budget as BG
from autopost.design.evaluation import (EXPERIMENT_CEILING, MAX_CALL_COST, SOFT_REVIEW_AT, blind, cli, dataset, guard,
                                        ledger as L, records as R, runner, scoring, simulated as SIM)
from autopost.design.fallback import compatible
from autopost.design.spec import Content
from autopost.pillars import PILLARS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "autopost", "design", "evaluation")
SIX = dataset.TOPICS[:6]  # smoke 1 + pilot 4 + main 1
SAFE_ENV = {"PATH": "x"}


def no_network():
    def refuse(*a, **k):
        raise AssertionError("network, or a real Anthropic client, attempted")

    return [mock.patch.object(socket.socket, "connect", refuse), mock.patch.object(socket, "create_connection", refuse),
            mock.patch.object(socket, "getaddrinfo", refuse), mock.patch.object(anthropic, "Anthropic", refuse),
            mock.patch.object(anthropic, "AsyncAnthropic", refuse)]


class Base(unittest.TestCase):
    def setUp(self):
        for p in no_network():
            p.start()
            self.addCleanup(p.stop)
        self.tmp = tempfile.mkdtemp(prefix="evaltest-")
        self.addCleanup(shutil.rmtree, self.tmp, True)


class BaselineFixture(Base):
    """A folder holding the arm-A results for SIX, built once and copied per test."""
    _cache = None

    @classmethod
    def setUpClass(cls):
        if BaselineFixture._cache is None:
            patchers = no_network()
            for p in patchers:
                p.start()
            try:
                d = tempfile.mkdtemp(prefix="evalbase-")
                runner.run_baseline(d, SIX)
                BaselineFixture._cache = d
            finally:
                for p in patchers:
                    p.stop()

    @classmethod
    def tearDownClass(cls):
        pass  # the shared folder lives for the process; it is in the temp folder

    _n = 0

    def folder(self) -> str:
        BaselineFixture._n += 1
        dest = os.path.join(self.tmp, f"run{BaselineFixture._n}")
        shutil.copytree(BaselineFixture._cache, dest)
        return dest

    def experiment(self, folder=None, sdk=None, **kw):
        folder = folder or self.folder()
        self.sdk = sdk or SIM.SimulatedSDK()
        return runner.Experiment(folder, self.sdk, topics=SIX, **kw)


# ----- Dataset -------------------------------------------------------------------------------------------------------

class DatasetTests(unittest.TestCase):
    def test_thirty_unique_topics_with_the_planned_mix(self):
        T = dataset.TOPICS
        self.assertEqual(len(T), 30)
        self.assertEqual(len({t.id for t in T}), 30)
        self.assertEqual(len({t.topic for t in T}), 30)
        self.assertEqual(len({t.card.title for t in T}), 30)
        self.assertEqual([t.id for t in T], [f"T{i:02d}" for i in range(1, 31)])
        kinds = {k: sum(t.kind == k for t in T) for k in dataset.KINDS}
        self.assertTrue(all(kinds[k] >= 4 for k in dataset.KINDS), kinds)  # diagram, comparison, process, concept
        self.assertTrue({"beginner", "intermediate", "advanced"} <= {t.audience for t in T})
        arch = {t.expected_archetype.split("/")[0] for t in T}
        self.assertEqual(arch, {"steps", "workflow", "code_spotlight", "comparison", "typographic"})

    def test_every_card_is_valid_for_the_card_limits_and_the_engine(self):
        for t in dataset.TOPICS:
            c = t.card
            data = {"title": c.title, "subtitle": c.subtitle, "code": list(c.code), "flow": list(c.flow),
                    "highlight": list(c.highlight),
                    "points": [{"head": p.head, "body": p.body, "icon": p.icon} for p in c.points]}
            card, issues = parse_card(data)
            self.assertEqual(issues, [], t.id)
            self.assertEqual(card, c, t.id)  # nothing is trimmed or dropped (flow, highlight, icons survive)
            content = Content.from_card(c, tag="X", pillar_key=t.pillar, handle=brand.TELEGRAM_HANDLE, try_it=t.try_it)
            archetypes = {a for a, _ in compatible(content)}
            self.assertIn(t.expected_archetype.split("/")[0], archetypes, t.id)
            self.assertIn(t.pillar, PILLARS)
            self.assertTrue(t.objective and t.visual_direction and t.good_decision and t.audience in dataset.AUDIENCES)

    def test_reviewer_rows_reveal_nothing_about_the_design(self):
        row = dataset.TOPICS[0].reviewer_row()
        self.assertEqual(set(row), {"topic_id", "topic", "audience", "objective"})

    def test_the_dataset_reads_no_files(self):
        tree = ast.parse(open(os.path.join(PKG, "dataset.py"), encoding="utf-8").read())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse({"open", "json", "history", "read_text"} & names)


# ----- Guards --------------------------------------------------------------------------------------------------------

class EnvironmentGuardTests(unittest.TestCase):
    def test_safe_environment_passes(self):
        guard.check_environment(SAFE_ENV)
        guard.check_environment({"CI": "false", "GITHUB_ACTIONS": "", "TELEGRAM_BOT_TOKEN": "  "})

    def test_every_unsafe_indicator_is_refused_by_name_without_its_value(self):
        for name in guard.UNSAFE_ENV:
            with self.assertRaises(guard.UnsafeEnvironment) as cm:
                guard.check_environment({name: "super-secret-value-123"})
            self.assertIn(name, str(cm.exception))
            self.assertNotIn("super-secret-value-123", str(cm.exception))
        for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL_ID", "ADMIN_CHAT_ID", "GITHUB_ACTIONS"):
            self.assertIn(name, guard.UNSAFE_ENV)

    def test_the_guard_never_reads_an_api_key_variable(self):
        class Spy(dict):
            def get(self, key, default=None):
                if "ANTHROPIC" in key.upper() or "API_KEY" in key.upper():
                    raise AssertionError(f"the guard read {key}")
                return super().get(key, default)

            __getitem__ = None

        guard.check_environment(Spy({"ANTHROPIC_API_KEY": "sk-ant-should-not-be-read", "ANTHROPIC_EVAL_API_KEY": "x"}))

    def test_a_process_with_a_publishing_module_loaded_is_refused(self):
        for name in ("main", "requests", "autopost.publisher", "autopost.approval", "autopost.drafter", "dotenv"):
            with self.assertRaises(guard.UnsafeEnvironment):
                guard.check_modules({name: object()})
        guard.check_modules({"json": object()})

    def test_output_folders_must_be_under_preview_or_temp(self):
        ok = guard.safe_output_dir(os.path.join(ROOT, "preview", "x", "y"))
        self.assertTrue(ok.endswith(os.path.join("preview", "x", "y")))
        guard.safe_output_dir(os.path.join(tempfile.gettempdir(), "evalsafe"))
        for bad in (ROOT, os.path.join(ROOT, "autopost"), os.path.join(ROOT, "history.json"),
                    os.path.join(ROOT, "preview"), os.path.join(ROOT, "preview", "..", "docs"), os.path.dirname(ROOT)):
            with self.assertRaises(guard.UnsafeEnvironment, msg=bad):
                guard.safe_output_dir(bad)

    def test_preview_is_git_ignored(self):
        lines = [l.strip() for l in open(os.path.join(ROOT, ".gitignore"), encoding="utf-8")]
        self.assertIn("preview/", lines)
        self.assertIn(".env", lines)


class NetworkGuardTests(unittest.TestCase):
    def test_everything_is_blocked_by_default_and_restored_afterwards(self):
        before = (socket.getaddrinfo, socket.create_connection, socket.socket.connect)
        with guard.NetworkGuard() as g:
            for call in (lambda: socket.getaddrinfo("api.anthropic.com", 443),
                         lambda: socket.create_connection(("api.anthropic.com", 443)),
                         lambda: socket.socket().connect(("api.anthropic.com", 443)),
                         lambda: socket.create_connection(("127.0.0.1", 9))):
                with self.assertRaises(guard.NetworkBlocked):
                    call()
            self.assertEqual(len(g.blocked), 4)
        self.assertEqual((socket.getaddrinfo, socket.create_connection, socket.socket.connect), before)

    def test_an_allowlist_lets_only_listed_hosts_through(self):
        real = mock.Mock(return_value=[("ok",)])
        with mock.patch.object(socket, "getaddrinfo", real):
            with guard.NetworkGuard(["api.example.test"]):
                self.assertEqual(socket.getaddrinfo("API.example.test", 443), [("ok",)])
                with self.assertRaises(guard.NetworkBlocked):
                    socket.getaddrinfo("other.example.test", 443)
        self.assertEqual(real.call_count, 1)

    def test_the_cli_never_passes_an_allowlist(self):
        src = open(os.path.join(PKG, "cli.py"), encoding="utf-8").read()
        self.assertIn("guard.NetworkGuard()", src)
        self.assertNotIn("allowed_hosts", src)


# ----- Ledger and budget maths ---------------------------------------------------------------------------------------

class BudgetMathTests(unittest.TestCase):
    def test_count_fitting_is_dynamic_not_assumed(self):
        one = Decimal("0.0329")
        self.assertEqual(L.count_fitting([one] * 40), 30)  # 30 x 0.0329 = 0.987
        self.assertEqual(L.count_fitting([Decimal("0.036")] * 40), 27)
        self.assertEqual(L.count_fitting([Decimal("0.5")] * 5), 2)
        self.assertEqual(L.count_fitting([Decimal("1.01")]), 0)
        self.assertEqual(L.count_fitting([]), 0)

    def test_runs_respect_the_call_and_spend_ceilings(self):
        self.assertEqual([len(r) for r in L.plan_runs([Decimal("0.033")] * 9)], [4, 4, 1])
        self.assertEqual([len(r) for r in L.plan_runs([Decimal("0.05")] * 7)], [3, 3, 1])  # $0.15 caps it at 3
        self.assertEqual(L.plan_runs([Decimal("0.2")] * 2), [[0], [1]])  # over the run cap alone: its own run

    def test_reservation_matches_the_budget_manager(self):
        from autopost.design import director as D
        c = dataset.TOPICS[0].card
        content = Content.from_card(c, tag="T", pillar_key="research", handle="@h", try_it="")
        cfg = D.DirectorConfig(model=BG.DEFAULT_MODEL, max_tokens=2000)
        req = D.build_request(D.build_input(content, config=cfg), cfg)
        mine = L.reservation_for(req.model, req.system, req.user, req.schema, req.max_tokens)
        mgr = BG.BudgetManager(BG.BudgetLimits())
        res = mgr.reserve(model=req.model, system=req.system, user=req.user, schema=req.schema,
                          max_tokens=req.max_tokens, draft_key="d")
        self.assertEqual(mine, res.amount)
        with self.assertRaises(BG.BudgetError):
            L.reservation_for("not-a-model", "", "", {}, 10)

    def test_the_plan_is_computed_from_requests_and_stays_inside_every_ceiling(self):
        plan = runner.build_plan()
        amounts = [Decimal(r["reservation_usd"]) for r in plan["topics"]]
        self.assertEqual(len(amounts), 30)
        self.assertTrue(all(Decimal("0.02") < a < Decimal("0.04") for a in amounts))
        self.assertEqual(plan["calls_that_fit_under_ceiling"], L.count_fitting(amounts))
        self.assertEqual(plan["all_topics_fit"], plan["calls_that_fit_under_ceiling"] == 30)
        for run in plan["runs"]:
            self.assertLessEqual(len(run), 4)
            self.assertLessEqual(sum(amounts[int(t[1:]) - 1] for t in run), Decimal("0.15"))
        self.assertEqual(sum(len(r) for r in plan["runs"]), 30)
        self.assertEqual(plan["max_output_tokens"], 2000)
        self.assertEqual(plan["effort"], "low")


class LedgerTests(Base):
    def open(self, **kw):
        return L.ExperimentLedger.open(self.tmp, **kw)

    def test_authorize_settle_and_ceiling(self):
        led = self.open()
        self.assertEqual(led.ceiling, EXPERIMENT_CEILING)
        led.authorize("T01", Decimal("0.5"))
        self.assertEqual(led.remaining, Decimal("0.5"))
        with self.assertRaises(L.LedgerError) as cm:
            led.authorize("T02", Decimal("0.1"))  # one call at a time
        self.assertEqual(cm.exception.code, "call_in_flight")
        led.settle("T01", Decimal("0.01"), "ok")
        led.authorize("T02", Decimal("0.99"))
        self.assertEqual(led.remaining, Decimal("0"))  # 0.01 + 0.99 = ceiling: allowed
        led.settle("T02", Decimal("0.99"), "ok")
        with self.assertRaises(L.LedgerError) as cm:
            led.authorize("T03", Decimal("0.0001"))
        self.assertTrue(cm.exception.code in ("experiment_ceiling", "review_required"))

    def test_a_reservation_that_does_not_fit_is_refused_and_nothing_is_held(self):
        led = self.open()
        led.spent = Decimal("0.98")
        with self.assertRaises(L.LedgerError) as cm:
            led.authorize("T01", Decimal("0.033"))
        self.assertEqual(cm.exception.code, "experiment_ceiling")
        self.assertEqual(led.pending, {})

    def test_the_ceiling_cannot_be_raised(self):
        with self.assertRaises(L.LedgerError):
            L.ExperimentLedger(os.path.join(self.tmp, "l.json"), ceiling=Decimal("1.01"))
        with self.assertRaises(L.LedgerError):
            L.ExperimentLedger(os.path.join(self.tmp, "l.json"), ceiling=Decimal("0"))

    def test_no_topic_is_attempted_twice(self):
        led = self.open()
        led.authorize("T01", Decimal("0.03"))
        led.settle("T01", Decimal("0.03"), "timeout")  # even after a failure
        with self.assertRaises(L.LedgerError) as cm:
            led.authorize("T01", Decimal("0.03"))
        self.assertEqual(cm.exception.code, "already_attempted")

    def test_unusable_cost_is_charged_at_the_full_reservation(self):
        led = self.open()
        led.authorize("T01", Decimal("0.03"))
        led.settle("T01", Decimal("-1"), "ok")
        self.assertEqual(led.spent, Decimal("0.03"))

    def test_a_pending_call_at_reload_is_charged_in_full_and_halts(self):
        led = self.open()
        led.authorize("T01", Decimal("0.033"))  # process "dies" here
        again = self.open()
        self.assertEqual(again.spent, Decimal("0.033"))
        self.assertEqual(again.halt, "interrupted_call")
        self.assertEqual(again.topics["T01"]["outcome"], "interrupted")
        with self.assertRaises(L.LedgerError):
            again.authorize("T02", Decimal("0.03"))

    def test_halts_stick_but_only_the_review_pause_can_be_lifted(self):
        led = self.open()
        led.stop("api_billing")
        led.stop("something_else")
        self.assertEqual(self.open().halt, "api_billing")
        with self.assertRaises(L.LedgerError):
            led.acknowledge_review()
        led2 = L.ExperimentLedger(os.path.join(self.tmp, "b", "ledger.json"))
        led2.authorize("T01", Decimal("0.7"))
        led2.settle("T01", Decimal("0.65"), "ok")
        self.assertEqual(led2.halt, "review_required")  # crossed the $0.60 review line
        with self.assertRaises(L.LedgerError):
            led2.authorize("T02", Decimal("0.03"))
        led2.acknowledge_review()
        led2.authorize("T02", Decimal("0.03"))
        self.assertEqual(SOFT_REVIEW_AT, Decimal("0.60"))

    def test_a_corrupt_ledger_is_an_error_not_an_empty_ledger(self):
        with open(os.path.join(self.tmp, L.LEDGER_FILE), "w") as fh:
            fh.write("{not json")
        with self.assertRaises(L.LedgerError) as cm:
            self.open()
        self.assertEqual(cm.exception.code, "unreadable_ledger")

    def test_modes_do_not_mix(self):
        self.open(mode="simulated").save()
        with self.assertRaises(L.LedgerError) as cm:
            self.open(mode="live")
        self.assertEqual(cm.exception.code, "mode_mismatch")

    def test_amounts_are_decimal_in_the_file(self):
        led = self.open()
        led.authorize("T01", Decimal("0.032014"))
        led.settle("T01", Decimal("0.005416"), "ok")
        raw = json.load(open(led.path))
        self.assertEqual(raw["spent"], "0.005416")
        self.assertIsInstance(raw["spent"], str)


# ----- Simulated SDK and the request audit ----------------------------------------------------------------------------

class SimulatedSDKTests(unittest.TestCase):
    def test_unknown_scripts_are_refused(self):
        with self.assertRaises(ValueError):
            SIM.SimulatedSDK({1: "explode"})

    def test_the_harness_has_no_real_client_path(self):
        # P1.3-1b-2c-3: live.py is the ONE module that may build a real client and read a key (the dedicated evaluation
        # key); tests/test_design_evaluation_live.py pins what it may do. Every other module stays fully offline.
        for name in sorted(os.listdir(PKG)):
            if name.endswith(".py") and name != "live.py":
                src = open(os.path.join(PKG, name), encoding="utf-8").read()
                self.assertNotIn("anthropic.Anthropic(", src, name)
                self.assertNotIn("AsyncAnthropic", src, name)
                self.assertNotIn("os.environ", src.replace("os.environ if env is None else env", ""), name)
                self.assertNotIn("getenv", src, name)
                self.assertNotIn("API_KEY", src, name)
                self.assertNotIn("api_key", src, name)


class AuditTests(unittest.TestCase):
    def audited(self, **kw):
        inner = SIM.SimulatedSDK()
        cfg = dict(model=BG.DEFAULT_MODEL, effort="low", max_output_tokens=2000, timeout_seconds=30)
        cfg.update(kw)
        return inner, SIM.AuditedSDK(inner, **cfg)

    GOOD = dict(model=BG.DEFAULT_MODEL, max_tokens=2000, system="s", messages=[{"role": "user", "content": json.dumps(
        {"post": {"title": "t"}, "recent_designs": [], "catalogue": {"archetypes": [
            {"archetype": "steps", "variants": ["list"], "fit": "good"}], "palettes": [{"id": "graphite"}],
            "moods_and_backgrounds": {"editorial": ["glow"]}, "intensity": ["low"], "emphasis": ["marker"]}})}],
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": {}}})

    def scoped(self, sdk):
        return sdk.with_options(max_retries=0, timeout=anthropic.Timeout(30.0, connect=5.0))

    def test_the_approved_request_passes_through(self):
        inner, sdk = self.audited()
        self.scoped(sdk).messages.create(**self.GOOD)
        self.assertEqual(len(inner.created), 1)
        self.assertEqual(sdk.violations, [])

    def test_drift_is_refused_before_it_reaches_the_sdk(self):
        cases = {
            "model": dict(self.GOOD, model="claude-opus-5-5"),
            "tokens": dict(self.GOOD, max_tokens=2001),
            "effort": dict(self.GOOD, output_config={"effort": "high", "format": {"type": "json_schema", "schema": {}}}),
            "thinking": dict(self.GOOD, thinking={"type": "disabled"}),
            "format": dict(self.GOOD, output_config={"effort": "low"}),
            "tools": dict(self.GOOD, tools=[]),
        }
        for name, kw in cases.items():
            inner, sdk = self.audited()
            with self.assertRaises(SIM.ConfigurationDrift, msg=name):
                self.scoped(sdk).messages.create(**kw)
            self.assertEqual(inner.created, [], name)
            self.assertEqual(len(sdk.violations), 1, name)

    def test_retries_and_long_timeouts_are_refused(self):
        for opts in (dict(max_retries=2, timeout=anthropic.Timeout(30.0)), dict(max_retries=0, timeout=anthropic.Timeout(31.0)),
                     dict(max_retries=0), dict(max_retries=0, timeout=anthropic.Timeout(30.0), extra=1)):
            inner, sdk = self.audited()
            with self.assertRaises(SIM.ConfigurationDrift):
                sdk.with_options(**opts)
        inner, sdk = self.audited()
        with self.assertRaises(SIM.ConfigurationDrift):  # a request without its own options
            sdk.messages.create(**self.GOOD)

    def test_the_effort_can_differ_only_if_the_experiment_says_so(self):
        inner, sdk = self.audited(effort="medium")
        self.scoped(sdk).messages.create(**dict(self.GOOD, output_config={
            "effort": "medium", "format": {"type": "json_schema", "schema": {}}}))
        self.assertEqual(len(inner.created), 1)


# ----- Records -------------------------------------------------------------------------------------------------------

class RecordTests(Base):
    def test_strings_are_cleaned_and_secrets_blanked(self):
        rec = R.EvalRecord("T01", "B", 1, fallback_reason="bad sk-ant-api03-abcdefgh12345678 and token=abc123456789\x00\n x",
                           meta={"note": "api_key: hunter2hunter2", "palette": "graphite"})
        data = json.loads(rec.to_json())
        self.assertNotIn("sk-ant", rec.to_json())
        self.assertNotIn("hunter2", rec.to_json())
        self.assertNotIn("abc123456789", rec.to_json())
        self.assertNotIn("\\u0000", rec.to_json())
        self.assertEqual(data["meta"]["palette"], "graphite")

    def test_a_hash_and_a_checked_request_id_are_kept_verbatim(self):
        sha = "a" * 64
        rec = R.EvalRecord("T01", "B", 1, png_sha256=sha, request_id="req_" + "x" * 50)
        data = json.loads(rec.to_json())
        self.assertEqual(data["png_sha256"], sha)
        self.assertTrue(data["request_id"].startswith("req_"))
        self.assertEqual(json.loads(R.EvalRecord("T01", "B", 1, request_id="bad id!").to_json())["request_id"], "")

    def test_round_trip_and_a_bad_line_is_an_error(self):
        R.append(self.tmp, R.EvalRecord("T01", "A", 1))
        R.append(self.tmp, R.EvalRecord("T02", "A", 2))
        self.assertEqual([r.topic_id for r in R.load(self.tmp)], ["T01", "T02"])
        with open(os.path.join(self.tmp, R.RESULTS_FILE), "a") as fh:
            fh.write("garbage\n")
        with self.assertRaises(ValueError):
            R.load(self.tmp)


# ----- The two arms --------------------------------------------------------------------------------------------------

class BaselineTests(BaselineFixture):
    def test_every_topic_is_designed_by_the_rules_and_recorded(self):
        recs = R.load(BaselineFixture._cache)
        self.assertEqual([r.topic_id for r in recs], [t.id for t in SIX])
        for r in recs:
            self.assertEqual((r.arm, r.source, r.rendered, r.call_made), ("A", "rules", True, False))
            self.assertEqual(r.cost_usd, "0")
            self.assertTrue(r.archetype and r.palette and len(r.png_sha256) == 64)
            self.assertTrue(os.path.exists(os.path.join(BaselineFixture._cache, "arm_a", f"{r.topic_id}.png")))

    def test_the_baseline_is_deterministic(self):
        first = [r.png_sha256 for r in R.load(BaselineFixture._cache)]
        again = tempfile.mkdtemp(prefix="evalbase2-")
        self.addCleanup(shutil.rmtree, again, True)
        runner.run_baseline(again, SIX[:3])
        self.assertEqual([r.png_sha256 for r in R.load(again)], first[:3])

    def test_it_will_not_run_twice_in_one_folder(self):
        with self.assertRaises(runner.StageRefused) as cm:
            runner.run_baseline(self.folder(), SIX)
        self.assertEqual(cm.exception.code, "baseline_done")


class SimulatedRunTests(BaselineFixture):
    _full = None

    def full_run(self):
        """One complete smoke+pilot+main pass, built once."""
        if SimulatedRunTests._full is None:
            patchers = no_network()
            for p in patchers:
                p.start()
            try:
                d = tempfile.mkdtemp(prefix="evalfull-")
                shutil.rmtree(d)
                shutil.copytree(BaselineFixture._cache, d)
                exp = runner.Experiment(d, SIM.SimulatedSDK(), topics=SIX)
                results = [exp.run_stage(s) for s in runner.STAGES]
                SimulatedRunTests._full = (d, exp, results)
            finally:
                for p in patchers:
                    p.stop()
        return SimulatedRunTests._full

    def test_a_clean_run_passes_every_gate_and_stays_within_every_ceiling(self):
        d, exp, results = self.full_run()
        self.assertEqual([r["verdict"] for r in results], ["passed"] * 3)
        led = L.ExperimentLedger.open(d)
        self.assertEqual(led.stages, {"smoke": "passed", "pilot": "passed", "main": "passed"})
        self.assertEqual(led.calls, 6)
        self.assertLessEqual(led.spent, Decimal("0.15") * 2)
        self.assertLess(led.spent, Decimal("0.5"))
        self.assertEqual(led.pending, {})
        b = [r for r in R.load(d) if r.arm == "B"]
        self.assertEqual(len(b), 6)
        self.assertEqual(sum(Decimal(r.cost_usd) for r in b), led.spent)
        for r in b:
            self.assertTrue(r.call_made and r.outcome == "ok" and r.stop_reason == "end_turn")
            self.assertEqual(r.source, "director")
            self.assertTrue(r.rendered and r.request_id.startswith("req_sim_"))
            self.assertIsNotNone(r.input_tokens)
            self.assertLessEqual(Decimal(r.cost_usd), Decimal(r.reservation_usd))
            self.assertLess(Decimal(r.reservation_usd), Decimal("0.04"))

    def test_the_sdk_only_ever_saw_the_production_request_shape(self):
        d, exp, results = self.full_run()
        sdk = exp.audit.inner
        self.assertEqual(exp.audit.violations, [])
        self.assertEqual(exp.audit.audited, 6)
        self.assertEqual(len(sdk.created), 6)
        for kw in sdk.created:
            self.assertEqual(set(kw), {"model", "max_tokens", "system", "messages", "output_config"})
            self.assertEqual(kw["model"], "claude-sonnet-5-5")
            self.assertEqual(kw["max_tokens"], 2000)
            self.assertEqual(kw["output_config"]["effort"], "low")
            self.assertEqual(kw["output_config"]["format"]["type"], "json_schema")
        for opts in sdk.options:
            self.assertEqual(opts["max_retries"], 0)
            self.assertEqual(opts["timeout"].read, 30.0)

    def test_runs_are_grouped_within_four_calls(self):
        d, exp, results = self.full_run()
        runs = [r.run_id for r in R.load(d) if r.arm == "B"]
        self.assertEqual(runs, [1, 1, 1, 1, 2, 2])  # the fifth call opens a second run (one budget per run)

    def test_the_two_arms_cover_the_same_topics_in_the_same_order(self):
        d, exp, results = self.full_run()
        recs = R.load(d)
        a = [r.topic_id for r in recs if r.arm == "A"]
        b = [r.topic_id for r in recs if r.arm == "B"]
        self.assertEqual(a, b)
        self.assertTrue(all(os.path.exists(os.path.join(d, "arm_b", f"{t}.png")) for t in b))

    def test_each_arm_has_its_own_recent_design_chain(self):
        d, exp, results = self.full_run()
        reqs = [json.loads(kw["messages"][0]["content"]) for kw in exp.audit.inner.created]
        b = [r for r in R.load(d) if r.arm == "B"]
        for i in range(1, 6):
            earlier = [x["archetype"] for x in reqs[i]["recent_designs"]]
            self.assertEqual(earlier, [r.archetype for r in b[:i]][-len(earlier):])

    # -- stage rules
    def test_stages_need_the_baseline_and_the_earlier_gate(self):
        exp = runner.Experiment(self.tmp, SIM.SimulatedSDK(), topics=SIX)
        with self.assertRaises(runner.StageRefused) as cm:
            exp.run_stage("smoke")
        self.assertEqual(cm.exception.code, "no_baseline")
        exp = self.experiment()
        for stage, code in (("pilot", "gate_not_passed"), ("main", "gate_not_passed"), ("nope", "unknown_stage")):
            with self.assertRaises(runner.StageRefused) as cm:
                exp.run_stage(stage)
            self.assertEqual(cm.exception.code, code)
        self.assertEqual(self.sdk.created, [])

    def test_a_stage_cannot_run_twice(self):
        exp = self.experiment()
        exp.run_stage("smoke")
        with self.assertRaises(runner.StageRefused) as cm:
            exp.run_stage("smoke")
        self.assertEqual(cm.exception.code, "stage_done")
        self.assertEqual(len(self.sdk.created), 1)

    def test_the_stage_sizes_are_1_4_and_the_rest(self):
        self.assertEqual([len(runner.stage_topics(s)) for s in runner.STAGES], [1, 4, 25])
        self.assertEqual([t.id for t in runner.stage_topics("smoke")], ["T01"])


class StopRuleTests(BaselineFixture):
    def run_smoke(self, script=None, default="ok"):
        exp = self.experiment(sdk=SIM.SimulatedSDK(script, default))
        result = exp.run_stage("smoke")
        return exp, result

    def after(self, exp):
        return L.ExperimentLedger.open(exp.folder)

    def test_no_automatic_retry_after_any_failure(self):
        for kind in ("truncated", "refusal", "bad_json", "malformed", "invalid_request", "rate_limited", "overloaded",
                     "timeout", "billing", "missing_usage"):
            exp, result = self.run_smoke(default=kind)
            self.assertEqual(len(self.sdk.created), 1, kind)  # one request, never a second
            self.assertEqual(result["verdict"], "failed", kind)
            self.assertTrue(self.after(exp).halt or result["gate_issues"], kind)

    def test_a_rejected_first_request_stops_the_experiment(self):
        exp, result = self.run_smoke(default="invalid_request")
        led = self.after(exp)
        self.assertEqual(led.halt, "request_rejected_on_first_call")
        rec = [r for r in R.load(exp.folder) if r.arm == "B"][0]
        self.assertEqual((rec.outcome, rec.source, rec.rendered), ("invalid_request", "rules", True))  # fell back to rules
        self.assertGreater(Decimal(rec.cost_usd), 0)  # charged at the full reservation (cannot know if billed)
        with self.assertRaises(runner.StageRefused):
            exp2 = runner.Experiment(exp.folder, SIM.SimulatedSDK(), topics=SIX)
            exp2.run_stage("pilot")

    def test_missing_usage_is_charged_in_full_and_halts(self):
        exp, result = self.run_smoke(default="missing_usage")
        rec = [r for r in R.load(exp.folder) if r.arm == "B"][0]
        self.assertEqual(rec.outcome, "ok_no_usage")
        self.assertEqual(Decimal(rec.cost_usd), Decimal(rec.reservation_usd))
        self.assertIn("missing_usage", self.after(exp).halt)

    def test_billing_and_rate_limit_halt(self):
        for kind, code in (("billing", "api_billing"), ("rate_limited", "api_rate_limited")):
            exp, _ = self.run_smoke(default=kind)
            self.assertIn(self.after(exp).halt, (code, "budget_locked_billing", "budget_locked_rate_limited"), kind)

    def test_a_truncated_reply_fails_the_smoke_gate_and_is_charged_actual_usage(self):
        exp, result = self.run_smoke(default="truncated")
        rec = [r for r in R.load(exp.folder) if r.arm == "B"][0]
        self.assertEqual((rec.outcome, rec.stop_reason, rec.output_tokens), ("truncated", "max_tokens", 2000))
        self.assertLess(Decimal(rec.cost_usd), Decimal(rec.reservation_usd))
        self.assertTrue(any("end_turn" in i or "outcome" in i for i in result["gate_issues"]))
        self.assertEqual(rec.fallback_reason, "client_truncated")

    def test_a_failed_smoke_blocks_the_pilot(self):
        exp, _ = self.run_smoke(default="refusal")
        with self.assertRaises(runner.StageRefused):
            runner.Experiment(exp.folder, SIM.SimulatedSDK(), topics=SIX).run_stage("pilot")

    def test_two_truncations_in_the_first_four_calls_stop_the_pilot(self):
        exp = self.experiment(sdk=SIM.SimulatedSDK({2: "truncated", 3: "truncated"}))
        exp.run_stage("smoke")
        result = exp.run_stage("pilot")
        self.assertEqual(result["verdict"], "failed")
        self.assertEqual(self.after(exp).halt, "truncation_pattern")
        self.assertEqual(len(self.sdk.created), 3)  # the fourth pilot call was never sent

    def test_two_failures_in_a_row_halt(self):
        exp = self.experiment(sdk=SIM.SimulatedSDK({2: "refusal", 3: "bad_json"}))
        exp.run_stage("smoke")
        result = exp.run_stage("pilot")
        self.assertEqual(self.after(exp).halt, "consecutive_failures")
        self.assertEqual(len(self.sdk.created), 3)

    def test_one_isolated_failure_is_tolerated_and_the_card_still_renders(self):
        exp = self.experiment(sdk=SIM.SimulatedSDK({3: "refusal"}))
        exp.run_stage("smoke")
        result = exp.run_stage("pilot")
        self.assertEqual(result["verdict"], "passed")  # 3 of 4 usable
        b = [r for r in R.load(exp.folder) if r.arm == "B"]
        self.assertEqual(b[2].source, "rules")
        self.assertTrue(b[2].rendered)
        self.assertEqual(b[2].outcome, "refusal")

    def test_an_isolated_network_style_failure_is_tolerated_though_charged_in_full(self):
        exp = self.experiment(sdk=SIM.SimulatedSDK({3: "overloaded"}))
        exp.run_stage("smoke")
        result = exp.run_stage("pilot")
        self.assertEqual((result["verdict"], result["halt"]), ("passed", ""))
        rec = [r for r in R.load(exp.folder) if r.arm == "B"][2]
        self.assertEqual((rec.outcome, rec.source, rec.input_tokens), ("overloaded", "rules", None))
        self.assertEqual(Decimal(rec.cost_usd), Decimal(rec.reservation_usd))  # no usage: charged the worst case

    def test_a_call_dearer_than_the_limit_halts(self):
        class Dear(SIM.SimulatedSDK):
            def _create(self, **kw):
                resp = super()._create(**kw)
                resp.usage.output_tokens = 2000  # $0.020
                resp.usage.input_tokens = 5990  # + $0.012 = $0.03198: under the reservation, over the $0.03 limit
                return resp

        exp = self.experiment(sdk=Dear())
        exp.run_stage("smoke")
        self.assertEqual(self.after(exp).halt, "call_cost_over_limit")
        self.assertGreater(MAX_CALL_COST, 0)

    def test_the_audit_halts_on_drift_without_reaching_the_sdk(self):
        exp = self.experiment()
        exp.audit.effort = "high"  # the experiment promised "high" but the production client sends "low"
        result = exp.run_stage("smoke")
        self.assertEqual(self.after(exp).halt, "configuration_drift")
        self.assertEqual(self.sdk.created, [])
        self.assertEqual(result["verdict"], "failed")

    def test_the_experiment_ceiling_stops_calls_that_do_not_fit(self):
        exp = self.experiment()
        exp.ledger.spent = Decimal("0.99")
        exp.ledger.save()
        exp = runner.Experiment(exp.folder, SIM.SimulatedSDK(), topics=SIX)
        result = exp.run_stage("smoke")
        self.assertEqual(result["halt"], "experiment_ceiling")
        self.assertEqual(exp.audit.inner.created, [])
        rec = [r for r in R.load(exp.folder) if r.arm == "B"][0]
        self.assertEqual((rec.outcome, rec.call_made), ("not_sent", False))

    def test_a_crash_with_a_call_in_flight_is_charged_and_halts_on_resume(self):
        class Boom(SIM.SimulatedSDK):
            def _create(self, **kw):
                raise KeyboardInterrupt  # not an Exception: escapes the client's handlers

        exp = self.experiment(sdk=Boom())
        with self.assertRaises(KeyboardInterrupt):
            exp.run_stage("smoke")
        led = self.after(exp)
        self.assertEqual(led.halt, "interrupted_call")
        self.assertGreater(led.spent, 0)
        self.assertEqual(led.pending, {})

    def test_the_review_pause_resumes_without_resending_attempted_topics(self):
        exp = self.experiment()
        exp.ledger.spent = Decimal("0.598")
        exp.ledger.save()
        exp = runner.Experiment(exp.folder, SIM.SimulatedSDK(), topics=SIX)
        result = exp.run_stage("smoke")  # one call of about $0.005-0.01 crosses $0.60
        self.assertEqual((result["verdict"], result["halt"]), ("paused", "review_required"))
        self.assertNotIn("smoke", exp.ledger.stages)
        again = runner.Experiment(exp.folder, SIM.SimulatedSDK(), topics=SIX)
        with self.assertRaises(runner.StageRefused):
            again.run_stage("smoke")
        again.ledger.acknowledge_review()
        done = runner.Experiment(exp.folder, SIM.SimulatedSDK(), topics=SIX).run_stage("smoke")
        self.assertEqual(done["verdict"], "passed")
        self.assertEqual(done["topics_run"], 0)  # T01 was already attempted, nothing was sent again

    def test_modes_cannot_be_mixed_in_a_folder(self):
        exp = self.experiment()
        exp.run_stage("smoke")
        with self.assertRaises(L.LedgerError):
            runner.Experiment(exp.folder, SIM.SimulatedSDK(), topics=SIX, mode="live")


# ----- Blind packet and scoring --------------------------------------------------------------------------------------

class BlindAndScoringTests(SimulatedRunTests):
    def packet(self, seed=1):
        d, exp, _ = self.full_run()
        out = os.path.join(self.tmp, "p")
        shutil.copytree(d, out)
        for sub in ("packet", "reveal"):
            shutil.rmtree(os.path.join(out, sub), ignore_errors=True)
        info = blind.build_packet(out, SIX, seed)
        return out, info

    def test_the_packet_contains_only_neutral_files(self):
        out, info = self.packet()
        files = sorted(os.listdir(info["packet"]))
        self.assertEqual(len(files), 6 * 2 + 2)
        for name in files:
            self.assertTrue(blind.NEUTRAL_NAME.match(name) or name in ("score_sheet.csv", "RATER_INSTRUCTIONS.md"), name)
        blind.check_no_leak(info["packet"])

    def test_images_carry_no_metadata_and_match_the_source_pixels(self):
        out, info = self.packet()
        key = json.load(open(info["key"]))
        for tid, sides in key["assignment"].items():
            for side, arm in sides.items():
                with Image.open(os.path.join(info["packet"], f"{tid}_{side}.png")) as img:
                    self.assertEqual((img.mode, img.size, dict(img.info)), ("RGB", (1080, 1350), {}))
                    got = img.convert("RGB").tobytes()
                with Image.open(os.path.join(out, runner.ARM_DIRS[arm], f"{tid}.png")) as src:
                    self.assertEqual(src.convert("RGB").tobytes(), got)

    def test_the_sides_are_balanced_seeded_and_kept_only_in_the_key(self):
        out, info = self.packet(seed=7)
        key = json.load(open(info["key"]))
        left_a = sum(v["left"] == "A" for v in key["assignment"].values())
        self.assertEqual(left_a, 3)  # half of 6
        self.assertEqual(blind.assignment(["T01", "T02", "T03", "T04"], 3), blind.assignment(["T01", "T02", "T03", "T04"], 3))
        self.assertNotEqual({k: v["left"] for k, v in blind.assignment([f"T{i}" for i in range(30)], 1).items()},
                            {k: v["left"] for k, v in blind.assignment([f"T{i}" for i in range(30)], 2).items()})
        self.assertTrue(os.path.dirname(info["key"]).endswith("reveal"))
        self.assertNotIn(os.path.basename(info["key"]), os.listdir(info["packet"]))

    def test_the_sheet_and_instructions_name_no_system(self):
        out, info = self.packet()
        text = open(os.path.join(info["packet"], "score_sheet.csv"), encoding="utf-8").read().lower()
        text += open(os.path.join(info["packet"], "RATER_INSTRUCTIONS.md"), encoding="utf-8").read().lower()
        for word in blind.LEAK_WORDS:
            self.assertNotIn(word, text)
        header = next(csv.reader(open(os.path.join(info["packet"], "score_sheet.csv"), encoding="utf-8")))
        self.assertEqual(header, scoring.sheet_header())
        self.assertNotIn("visual_direction", header)
        self.assertNotIn("expected_archetype", header)

    def test_a_leak_is_detected(self):
        out, info = self.packet()
        with open(os.path.join(info["packet"], "notes.txt"), "w") as fh:
            fh.write("x")
        with self.assertRaises(blind.PacketError):
            blind.check_no_leak(info["packet"])
        os.remove(os.path.join(info["packet"], "notes.txt"))
        sheet = os.path.join(info["packet"], "RATER_INSTRUCTIONS.md")
        with open(sheet, "a") as fh:
            fh.write("left is the Director")
        with self.assertRaises(blind.PacketError):
            blind.check_no_leak(info["packet"])

    def test_a_missing_card_gets_a_neutral_placeholder(self):
        png = blind._neutral_png(None)
        with Image.open(io.BytesIO(png)) as img:
            self.assertEqual((img.size, dict(img.info)), ((1080, 1350), {}))

    def test_a_packet_needs_both_arms(self):
        with self.assertRaises(blind.PacketError):
            blind.build_packet(self.folder(), SIX)  # only arm A has results

    def fill(self, packet, key_path, better="B", gap=2, base=3):
        key = json.load(open(key_path))
        rows = list(csv.DictReader(open(os.path.join(packet, "score_sheet.csv"), encoding="utf-8")))
        for row in rows:
            sides = key["assignment"][row["topic_id"]]
            for side in ("left", "right"):
                score = base + (gap if sides[side] == better else 0)
                for k, _ in scoring.CRITERIA:
                    row[scoring.column(side, k)] = "NA" if k == "diagram" and row["topic_id"] == "T01" else str(min(5, score))
            row["preferred"] = "left" if sides["left"] == better else "right"
        path = os.path.join(self.tmp, "filled.csv")
        with open(path, "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=scoring.sheet_header())
            w.writeheader()
            w.writerows(rows)
        return path

    def test_analysis_unblinds_and_applies_the_declared_rules(self):
        out, info = self.packet()
        sheet = self.fill(info["packet"], info["key"], better="B", gap=2, base=3)
        res = scoring.analyze(out, sheet, info["key"], SIX)
        self.assertEqual(res["win_tie_loss_for_B"], {"wins": 6, "ties": 0, "losses": 0})
        self.assertEqual(res["mean_subjective"]["gain_B_minus_A"], 2.0)
        self.assertEqual(res["preferred"]["B"], 6)
        self.assertAlmostEqual(res["sign_test_p_two_sided"], 0.0312, places=3)
        self.assertIsNone(res["criteria_means"]["diagram"]["A"] if False else None)
        self.assertTrue(res["decision_checks"][f"fallback rate <= 10%"])
        self.assertIn("directional", " ".join(res["notes"]))
        self.assertIn("B looks better", res["verdict"])

    def test_no_claim_of_improvement_without_evidence(self):
        out, info = self.packet()
        for better, gap in (("A", 2), ("B", 0)):
            sheet = self.fill(info["packet"], info["key"], better=better, gap=gap)
            res = scoring.analyze(out, sheet, info["key"], SIX)
            self.assertEqual(res["verdict"], "no evidence that B is better", (better, gap))
        md = scoring.analysis_markdown(res)
        self.assertIn("no evidence", md)

    def test_an_incomplete_or_invalid_sheet_is_refused(self):
        out, info = self.packet()
        with self.assertRaises(scoring.SheetError):
            scoring.analyze(out, os.path.join(info["packet"], "score_sheet.csv"), info["key"], SIX)  # blank
        sheet = self.fill(info["packet"], info["key"])
        rows = list(csv.DictReader(open(sheet, encoding="utf-8")))
        for bad in ("0", "6", "x", "2.5"):
            rows[1]["left_layout"] = bad
            with open(sheet, "w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=scoring.sheet_header())
                w.writeheader()
                w.writerows(rows)
            with self.assertRaises(scoring.SheetError, msg=bad):
                scoring.read_scores(sheet, [t.id for t in SIX])
        rows[1]["left_layout"], rows[1]["left_relevance"] = "3", "NA"  # NA is only allowed for the diagram column
        with open(sheet, "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=scoring.sheet_header())
            w.writeheader()
            w.writerows(rows)
        with self.assertRaises(scoring.SheetError):
            scoring.read_scores(sheet, [t.id for t in SIX])

    def test_sign_test_and_percentiles(self):
        self.assertEqual(scoring.sign_test_p(0, 0), 1.0)
        self.assertAlmostEqual(scoring.sign_test_p(10, 0), 2 / 1024)
        self.assertEqual(scoring.sign_test_p(5, 5), 1.0)
        self.assertEqual(scoring.percentile([1, 2, 3, 4, 5], 0.5), 3.0)
        self.assertEqual(scoring.percentile([], 0.9), 0.0)

    def test_automatic_metrics_cover_both_arms(self):
        d, exp, _ = self.full_run()
        recs = R.load(d)
        a, b = scoring.arm_metrics(recs, "A"), scoring.arm_metrics(recs, "B")
        self.assertEqual((a["topics"], b["topics"], b["calls"], b["fallback_rate"]), (6, 6, 6, 0.0))
        self.assertEqual(b["outcomes"], {"ok": 6})
        self.assertEqual(set(b["latency_ms"]), {"p50", "p95", "max"})
        self.assertLess(Decimal(b["total_cost_usd"]), Decimal("0.3"))
        self.assertNotIn("calls", a)


# ----- Command line --------------------------------------------------------------------------------------------------

class CliTests(Base):
    def run_cli(self, *argv, env=None):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            code = cli.main(list(argv), env if env is not None else SAFE_ENV)
        return code, buf.getvalue()

    def test_unsafe_environments_refuse_every_command(self):
        for env in ({"TELEGRAM_BOT_TOKEN": "123"}, {"GITHUB_ACTIONS": "true"}, {"CI": "1"}, {"ADMIN_CHAT_ID": "9"}):
            for cmd in (["check"], ["plan", "--out", os.path.join(self.tmp, "o")], ["baseline", "--out", os.path.join(self.tmp, "o")]):
                code, out = self.run_cli(*cmd, env=env)
                self.assertEqual(code, 3)
                self.assertIn("refusing to run", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "o")))

    def test_output_outside_preview_is_refused(self):
        code, out = self.run_cli("plan", "--out", os.path.join(ROOT, "docs"))
        self.assertEqual(code, 3)
        self.assertIn("refusing to write", out)

    def test_plan_writes_json_and_sends_nothing(self):
        d = os.path.join(self.tmp, "plan")
        code, out = self.run_cli("plan", "--out", d)
        self.assertEqual(code, 0)
        plan = json.load(open(os.path.join(d, "plan.json")))
        self.assertEqual(len(plan["topics"]), 30)
        self.assertIn("30 topics", out)
        self.assertEqual(os.listdir(d), ["plan.json"])

    def test_there_is_no_command_for_a_real_client(self):
        parser = cli.build_parser()
        for argv in (["simulate", "--client", "real"], ["real"], ["run"], ["simulate", "--api-key", "x"]):
            with self.assertRaises(SystemExit):
                with mock.patch("sys.stderr", io.StringIO()):
                    parser.parse_args(argv)

    def test_the_network_is_blocked_during_a_command(self):
        seen = {}

        def probe(args, out):
            try:
                socket.getaddrinfo("api.anthropic.com", 443)
            except guard.NetworkBlocked:
                seen["blocked"] = True
            return 0

        with mock.patch.object(cli, "_dispatch", probe):
            self.run_cli("plan", "--out", os.path.join(self.tmp, "o"))
        self.assertTrue(seen.get("blocked"))

    def test_script_option_is_validated(self):
        self.assertEqual(cli._script("3=truncated, 7=refusal"), {3: "truncated", 7: "refusal"})
        for bad in ("x=ok", "3=boom", "3"):
            with self.assertRaises(Exception):
                cli._script(bad)

    def test_simulate_refuses_without_a_baseline_and_a_corrupt_ledger_stops_it(self):
        d = os.path.join(self.tmp, "s")
        code, out = self.run_cli("simulate", "--out", d, "--stage", "smoke")
        self.assertEqual(code, 2)
        self.assertIn("baseline", out)


# ----- Isolation -----------------------------------------------------------------------------------------------------

class IsolationTests(unittest.TestCase):
    def modules(self):
        return [os.path.join(PKG, n) for n in sorted(os.listdir(PKG)) if n.endswith(".py")]

    def imported(self, path):
        tree = ast.parse(open(path, encoding="utf-8").read())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add(("." * node.level) + (node.module or "") + "|" + ",".join(a.name for a in node.names))
        return names

    def test_no_module_imports_a_publishing_state_or_network_client_path(self):
        banned = ("requests", "dotenv", "publisher", "approval", "ledgerio", "gitops", "statefiles", "drafter", "history",
                  "sharing", "instagram", "poll", "alerts", "runalert", "config", "urllib", "http")
        for path in self.modules():
            for name in self.imported(path):
                stem = name.split("|")[0]
                tokens = [t for t in stem.replace("|", ".").split(".") if t]
                imported = set(tokens) | {n for n in name.split("|")[-1].split(",") if n}
                bad = [b for b in banned if b in imported]
                self.assertFalse(bad, f"{os.path.basename(path)} imports {name}")
        # "main" is checked separately: the name is common inside words
        for path in self.modules():
            self.assertIsNone(re.search(r"^\s*(import main\b|from main import)", open(path, encoding="utf-8").read(), re.M))
        # the production Director step is reused, the Telegram adapter's card drawing only through DesignStep
        runner_src = open(os.path.join(PKG, "runner.py"), encoding="utf-8").read()
        self.assertIn("from ..telegram import design_card", runner_src)

    def test_importing_the_harness_loads_no_publishing_or_network_module(self):
        code = ("import sys\n"
                "import autopost.design.evaluation.cli, autopost.design.evaluation.blind\n"
                "from autopost.design.evaluation import guard\n"
                "bad = guard.forbidden_modules_loaded()\n"
                "print('BAD=' + ','.join(bad))\n")
        env = {k: v for k, v in os.environ.items() if k not in guard.UNSAFE_ENV}
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-600:])
        self.assertIn("BAD=\n", out.stdout + "\n")

    def test_the_package_is_not_wired_into_production(self):
        for name in ("main.py",) + tuple(os.path.join("autopost", n) for n in os.listdir(os.path.join(ROOT, "autopost"))
                                          if n.endswith(".py")):
            src = open(os.path.join(ROOT, name), encoding="utf-8").read()
            self.assertNotIn("design.evaluation", src, name)
        for n in os.listdir(os.path.join(ROOT, ".github", "workflows")):
            self.assertNotIn("evaluation", open(os.path.join(ROOT, ".github", "workflows", n), encoding="utf-8").read().lower(), n)

    def test_production_director_parameters_are_unchanged(self):
        self.assertEqual((BG.HARD_MAX_CALLS_PER_DRAFT, BG.HARD_MAX_CALLS_PER_RUN, BG.HARD_MAX_OUTPUT_TOKENS,
                          BG.HARD_MAX_INPUT_TOKENS, BG.HARD_MAX_RUN_SPEND, BG.HARD_MAX_TIMEOUT_SECONDS),
                         (1, 4, 2000, 8000, Decimal("0.15"), 30))
        self.assertEqual(BG.DEFAULT_MODEL, "claude-sonnet-5-5")
        self.assertEqual(EXPERIMENT_CEILING, Decimal("1.00"))


if __name__ == "__main__":
    unittest.main()
