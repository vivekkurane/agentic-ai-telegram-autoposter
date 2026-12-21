"""P1.3-1b-2c-3: the LIVE evaluation runner (autopost/design/evaluation/live.py), tested with FAKE SDK objects only.

No test here sends a request, resolves a real name, needs a real key or spends a cent. Every "key" below is made up. The
fake client behaves like the real SDK where it matters: `with_options(...)` returns a COPY that carries the options, and
the original (unscoped) client keeps the SDK's default retries, so a request that bypassed the scoped copy would be caught.
Sockets and DNS are patched to fail loudly except in the tests that exercise the network allowlist, which patch their own
fakes. The one test that builds a real `anthropic.Anthropic` object only inspects it: construction makes no request.
"""
import ast
import argparse
import io
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import threading
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import anthropic
import httpx2

from autopost.design import budget as BG
from autopost.design import anthropic_client as AC
from autopost.design.evaluation import (EXPERIMENT_CEILING, SOFT_REVIEW_AT, budget_store as BS, cli, guard, ledger as L, live, records,
                                        runner, simulated as SIM)
from tests.test_design_evaluation import SAFE_ENV, SIX, BaselineFixture, no_network

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "autopost", "design", "evaluation")
EVAL_KEY = "sk-ant-api03-EVALKEY" + "a" * 40
PROD_KEY = "sk-ant-api03-PRODKEY" + "b" * 40
GOOD_ENV = {"ANTHROPIC_EVAL_API_KEY": EVAL_KEY, "PATH": "x"}


# ----- Fakes ---------------------------------------------------------------------------------------------------------

class ScopedCopy:
    """What the real SDK's `with_options` returns: a copy that carries the options."""

    def __init__(self, parent, opts):
        self.parent, self.opts = parent, opts
        self.max_retries = opts["max_retries"]
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.parent.scoped_requests.append((self.opts, kw))
        return self.parent.respond(**kw)


class RealShapedClient:
    """Shaped like the real client: `with_options` returns a copy; the original keeps the SDK default of 2 retries and
    must never send a request (it would retry)."""
    max_retries = 2

    def __init__(self, script=None, default="ok"):
        self.sim = SIM.SimulatedSDK(script, default)
        self.options, self.scoped_requests, self.unscoped_requests = [], [], []
        self.messages = SimpleNamespace(create=self._unscoped)

    def with_options(self, **kw):
        self.options.append(kw)
        return ScopedCopy(self, kw)

    def _unscoped(self, **kw):
        self.unscoped_requests.append(kw)
        raise AssertionError("a request went through the UNSCOPED client (default retries, default timeout)")

    def respond(self, **kw):
        return self.sim._create(**kw)

    @property
    def sent(self) -> int:
        return len(self.scoped_requests)


class RaisingClient(RealShapedClient):
    """Every request raises what `factory(request)` returns."""

    def __init__(self, error_factory):
        super().__init__()
        self.error_factory = error_factory

    def respond(self, **kw):
        raise self.error_factory(kw)


class Factory:
    """Stands in for `anthropic.Anthropic`: records the keyword arguments it was built with."""

    def __init__(self, client_cls=RealShapedClient, **client_kw):
        self.cls, self.client_kw, self.calls, self.clients = client_cls, client_kw, [], []

    def __call__(self, **kw):
        self.calls.append(kw)
        client = self.cls(**self.client_kw)
        self.clients.append(client)
        return client

    @property
    def client(self):
        return self.clients[-1]


def status_error(cls, status):
    request = httpx2.Request("POST", "https://simulated.invalid/v1/messages")  # never sent
    return cls("simulated error", response=httpx2.Response(status, request=request, headers={"request-id": "req_x"}), body=None)


class SpyEnv(dict):
    """An environment that fails the test if the production key variable is looked at."""
    FORBIDDEN = "ANTHROPIC_" + "API_KEY"

    def get(self, key, default=None):
        if key == self.FORBIDDEN:
            raise AssertionError("the production key variable was read")
        return super().get(key, default)

    def __getitem__(self, key):
        if key == self.FORBIDDEN:
            raise AssertionError("the production key variable was read")
        return super().__getitem__(key)


def read_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def args(**kw):
    base = dict(stage="smoke", effort="low", confirm_spend=True, acknowledge_review=False)
    base.update(kw)
    return argparse.Namespace(**base)


def all_text(folder: str) -> str:
    chunks = []
    for root, _d, files in os.walk(folder):
        for name in files:
            with open(os.path.join(root, name), "rb") as fh:
                chunks.append(fh.read().decode("latin-1"))
    return "\n".join(chunks)


# ----- The key and the environment -----------------------------------------------------------------------------------

class KeyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evalkey-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "_state")
        BS.BudgetStore.create(self.state)

    def test_a_missing_or_blank_key_is_refused(self):
        for env in ({}, {"ANTHROPIC_EVAL_API_KEY": ""}, {"ANTHROPIC_EVAL_API_KEY": "   "}, {"ANTHROPIC_EVAL_API_KEY": None}):
            with self.assertRaises(live.LiveConfigError) as cm:
                live.read_eval_key(env)
            self.assertEqual(cm.exception.code, "missing_key")

    def test_a_malformed_key_is_refused_and_its_value_is_never_in_the_message(self):
        for bad in ("hello", "sk-ant-", "sk-ant-short", "sk-" + "x" * 50, "SK-ANT-" + "a" * 30, "sk-ant-" + "a" * 20 + " " + "b" * 20,
                    "sk-ant-" + "a" * 20 + "\n" + "b" * 20, '"' + EVAL_KEY + '"', "sk-ant-" + "a" * 20 + "'", "sk-ant-" + "é" * 30,
                    "sk-ant-" + "a" * 500):
            with self.assertRaises(live.LiveConfigError, msg=repr(bad)) as cm:
                live.read_eval_key({"ANTHROPIC_EVAL_API_KEY": bad})
            self.assertEqual(cm.exception.code, "invalid_key")
            tail = bad.strip()[7:]  # what follows "sk-ant-": the message itself names that prefix
            if len(tail) >= 8:
                self.assertNotIn(tail, str(cm.exception))
            self.assertNotIn(bad.strip(), str(cm.exception).replace("sk-ant-", "prefix"))

    def test_a_good_key_is_accepted_with_surrounding_whitespace_removed(self):
        self.assertEqual(live.read_eval_key({"ANTHROPIC_EVAL_API_KEY": f"  {EVAL_KEY}\n"}), EVAL_KEY)

    def test_only_the_dedicated_variable_is_read(self):
        env = SpyEnv({"ANTHROPIC_EVAL_API_KEY": EVAL_KEY, SpyEnv.FORBIDDEN: PROD_KEY})
        self.assertEqual(live.read_eval_key(env), EVAL_KEY)
        live.check_live_environment(env)

    def test_the_production_key_is_never_a_fallback(self):
        for env in ({SpyEnv.FORBIDDEN: PROD_KEY}, {SpyEnv.FORBIDDEN: PROD_KEY, "ANTHROPIC_EVAL_API_KEY": ""}):
            with self.assertRaises(live.LiveConfigError) as cm:
                live.read_eval_key(env)
            self.assertEqual(cm.exception.code, "missing_key")
            self.assertNotIn(PROD_KEY, str(cm.exception))

    def test_scrub_removes_the_key_and_anything_key_shaped(self):
        text = f"error with {EVAL_KEY} and {PROD_KEY} and sk-proj-abcdefghijklmnop and fine text"
        out = live.scrub(text, EVAL_KEY)
        for secret in (EVAL_KEY, PROD_KEY, "sk-proj-abcdefghijklmnop"):
            self.assertNotIn(secret, out)
        self.assertIn("fine text", out)

    def test_variables_that_redirect_authenticate_again_or_log_are_refused_by_name_only(self):
        for name in live.REFUSED_ENV:
            with self.assertRaises(live.LiveConfigError, msg=name) as cm:
                live.check_live_environment({name: "https://elsewhere.example/secret-value"})
            self.assertEqual(cm.exception.code, "refused_environment")
            self.assertIn(name, str(cm.exception))
            self.assertNotIn("secret-value", str(cm.exception))
        for name in ("HTTPS_PROXY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_LOG"):
            self.assertIn(name, live.REFUSED_ENV)
        live.check_live_environment({"PATH": "x", "ANTHROPIC_BASE_URL": ""})  # an empty value is not set

    def test_live_check_reports_readiness_without_the_key(self):
        lines = []
        self.assertEqual(live.check(GOOD_ENV, say=lines.append, state_dir=self.state), live.EXIT_OK)
        text = "\n".join(lines)
        self.assertIn("ready", text)
        self.assertIn("api.anthropic.com", text)
        self.assertNotIn(EVAL_KEY, text)
        lines.clear()
        self.assertEqual(live.check({}, say=lines.append, state_dir=self.state), live.EXIT_UNSAFE)
        self.assertIn("NOT ready", lines[0])
        self.assertEqual(live.check({**GOOD_ENV, "HTTPS_PROXY": "p"}, say=lines.append, state_dir=self.state),
                         live.EXIT_UNSAFE)


# ----- The real client object (inspected, never used) ----------------------------------------------------------------

class ClientBuildTests(unittest.TestCase):
    def setUp(self):
        def refuse(*a, **k):
            raise AssertionError("network attempted while building the client")

        for p in (mock.patch.object(socket.socket, "connect", refuse), mock.patch.object(socket, "create_connection", refuse),
                  mock.patch.object(socket, "getaddrinfo", refuse)):
            p.start()
            self.addCleanup(p.stop)

    def test_the_real_client_is_built_from_the_given_key_only(self):
        poison = {"ANTHROPIC_" + "API_KEY": PROD_KEY, "ANTHROPIC_BASE_URL": "https://elsewhere.example",
                  "ANTHROPIC_AUTH_TOKEN": "token-from-env"}
        with mock.patch.dict(os.environ, poison):
            client = live.build_client(EVAL_KEY)
        self.assertIsInstance(client, anthropic.Anthropic)
        self.assertEqual(client.api_key, EVAL_KEY)
        self.assertNotEqual(client.api_key, PROD_KEY)
        self.assertEqual(str(client.base_url).rstrip("/"), live.API_BASE_URL)
        self.assertEqual(client.max_retries, 0)
        timeout = client.timeout
        self.assertEqual((timeout.read, timeout.connect), (30.0, 5.0))

    def test_the_factory_receives_exactly_the_approved_arguments(self):
        factory = Factory()
        client = live.build_client(EVAL_KEY, factory)
        self.assertIs(client, factory.client)
        (call,) = factory.calls
        self.assertEqual(set(call), {"api_key", "base_url", "max_retries", "timeout"})
        self.assertEqual((call["api_key"], call["base_url"], call["max_retries"]), (EVAL_KEY, "https://api.anthropic.com", 0))


# ----- The network allowlist -----------------------------------------------------------------------------------------

class AllowlistTests(unittest.TestCase):
    def fakes(self):
        lookups, connects = [], []
        info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.7", 443))]

        def fake_lookup(host, *a, **k):
            lookups.append(host)
            return info

        def fake_create(address, *a, **k):
            connects.append(("create", address))
            return "socket"

        def fake_connect(self_, address, *a, **k):
            connects.append(("connect", address))

        def fake_connect_ex(self_, address, *a, **k):
            connects.append(("connect_ex", address))
            return 0

        for p in (mock.patch.object(socket, "getaddrinfo", fake_lookup), mock.patch.object(socket, "create_connection", fake_create),
                  mock.patch.object(socket.socket, "connect", fake_connect),
                  mock.patch.object(socket.socket, "connect_ex", fake_connect_ex)):
            p.start()
            self.addCleanup(p.stop)
        return lookups, connects

    def test_the_live_allowlist_is_one_host(self):
        self.assertEqual(live.ALLOWED_HOSTS, ("api.anthropic.com",))
        self.assertEqual(live.API_BASE_URL, "https://api.anthropic.com")

    def test_only_the_listed_host_and_the_address_it_resolved_to_are_reachable(self):
        lookups, connects = self.fakes()
        with guard.NetworkGuard(live.ALLOWED_HOSTS) as g:
            for host in ("example.com", "api.anthropic.com.evil.example", "203.0.113.7", "127.0.0.1", "localhost"):
                with self.assertRaises(guard.NetworkBlocked, msg=host):
                    socket.getaddrinfo(host, 443)
                with self.assertRaises(guard.NetworkBlocked, msg=host):
                    socket.create_connection((host, 443))
            with self.assertRaises(guard.NetworkBlocked):  # an address nobody resolved is not reachable by number
                socket.socket().connect(("203.0.113.7", 443))
            self.assertEqual(lookups, [])
            self.assertTrue(socket.getaddrinfo("API.Anthropic.com", 443))
            self.assertEqual(lookups, ["API.Anthropic.com"])
            self.assertEqual(socket.create_connection(("api.anthropic.com", 443)), "socket")
            socket.socket().connect(("203.0.113.7", 443))  # now the resolved address is allowed
            self.assertEqual(socket.socket().connect_ex(("203.0.113.7", 443)), 0)
            for other in ("203.0.113.8", "198.51.100.1"):
                with self.assertRaises(guard.NetworkBlocked, msg=other):
                    socket.socket().connect((other, 443))
                with self.assertRaises(guard.NetworkBlocked, msg=other):
                    socket.socket().connect_ex((other, 443))
            self.assertTrue(g.blocked)
        self.assertEqual([c[0] for c in connects], ["create", "connect", "connect_ex"])

    def test_the_guard_is_restored_and_forgets_addresses_afterwards(self):
        self.fakes()
        before = (socket.getaddrinfo, socket.create_connection, socket.socket.connect, socket.socket.connect_ex)
        with guard.NetworkGuard(live.ALLOWED_HOSTS) as g:
            socket.getaddrinfo("api.anthropic.com", 443)
            self.assertTrue(g._ips)
        self.assertEqual((socket.getaddrinfo, socket.create_connection, socket.socket.connect, socket.socket.connect_ex), before)
        self.assertEqual(g._ips, set())

    def test_the_default_guard_still_blocks_everything(self):
        self.fakes()
        with guard.NetworkGuard():
            for call in (lambda: socket.getaddrinfo("api.anthropic.com", 443),
                         lambda: socket.create_connection(("api.anthropic.com", 443)),
                         lambda: socket.socket().connect(("203.0.113.7", 443)),
                         lambda: socket.socket().connect_ex(("203.0.113.7", 443))):
                with self.assertRaises(guard.NetworkBlocked):
                    call()

    def test_the_cli_names_no_host_and_only_live_py_builds_a_guard_with_one(self):
        self.assertNotIn("allowed_hosts", read_text(os.path.join(PKG, "cli.py")))
        for name in sorted(os.listdir(PKG)):
            if name.endswith(".py") and name not in ("live.py", "guard.py"):
                src = read_text(os.path.join(PKG, name))
                self.assertNotIn("ALLOWED_HOSTS", src, name)
                self.assertNotIn("NetworkGuard(", src.replace("guard.NetworkGuard()", ""), name)


# ----- Running a stage -----------------------------------------------------------------------------------------------

class LiveBase(BaselineFixture):
    def setUp(self):
        super().setUp()
        self.out = self.folder()
        self.lines: list[str] = []
        self.factory = Factory()
        self.state = os.path.join(self.tmp, "_state")  # the experiment-wide budget, outside every output folder
        patcher = mock.patch.object(live, "STATE_DIR", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = BS.BudgetStore.create(self.state)

    def run_live(self, stage="smoke", *, env=None, factory=None, topics=SIX, folder=None, **kw):
        self.factory = factory or self.factory
        return live.run(args(stage=stage, **kw), folder or self.out, GOOD_ENV if env is None else env,
                        client_factory=self.factory, say=self.lines.append, topics=topics)

    def budget(self) -> BS.StoreState:
        """The experiment-wide budget as it is on disk now."""
        return BS.BudgetStore.inspect(self.state)

    def store_path(self) -> str:
        return os.path.join(self.state, BS.STORE_FILE)

    def edit_store(self, **changes) -> None:
        with open(self.store_path(), encoding="utf-8") as fh:
            raw = json.load(fh)
        raw.update(changes)
        with open(self.store_path(), "w", encoding="utf-8", newline="\n") as fh:
            json.dump(raw, fh)

    def reset_budget(self) -> None:
        """A brand-new experiment budget (for tests that run several unrelated scenarios in turn)."""
        BS._write(self.store_path(), BS.StoreState(os.urandom(16).hex()))

    def fresh_folder(self) -> str:
        """A new output folder holding only the arm-A baseline (what `baseline --out` makes)."""
        return self.folder()

    def text(self) -> str:
        return "\n".join(self.lines)

    def ledger(self, folder=None) -> L.ExperimentLedger:
        return L.ExperimentLedger.open(folder or self.out, mode="live")

    def seed(self, *, spent=None, stages=None, folder=None, **store_fields):
        """Put the experiment-wide budget (and this folder's ledger) into a given state, as earlier runs would have."""
        if spent is not None or store_fields:
            changes = {name: str(value) if isinstance(value, Decimal) else value for name, value in store_fields.items()}
            if spent is not None:
                changes["spent"] = str(spent)
            self.edit_store(**changes)
        led = L.ExperimentLedger.open(folder or self.out, mode=live.LIVE_MODE, shared=BS.BudgetStore.open(self.state))
        if stages:
            led.stages.update(stages)
            led.save()
        return led


class StageFlowTests(LiveBase):
    def test_a_clean_smoke_runs_through_the_scoped_copy_under_every_approved_parameter(self):
        code = self.run_live("smoke")
        self.assertEqual(code, live.EXIT_OK, self.text())
        client = self.factory.client
        self.assertEqual((client.sent, len(client.unscoped_requests)), (1, 0))
        (opts, request), = client.scoped_requests
        self.assertEqual((opts["max_retries"], opts["timeout"].read, opts["timeout"].connect), (0, 30.0, 5.0))
        self.assertEqual(request["model"], "claude-sonnet-5-5")
        self.assertLessEqual(request["max_tokens"], 2000)
        self.assertEqual(request["output_config"]["effort"], "low")
        self.assertEqual(set(request), {"model", "max_tokens", "system", "messages", "output_config"})
        self.assertEqual(len(request["messages"]), 1)
        led = self.ledger()
        self.assertEqual((led.mode, led.ceiling, led.review_at, led.calls), ("live", EXPERIMENT_CEILING, SOFT_REVIEW_AT, 1))
        self.assertEqual(led.stages, {"smoke": "passed"})
        self.assertEqual(led.pending, {})
        self.assertLess(led.spent, Decimal("0.0321"))
        self.assertIn("LIVE stage smoke: up to 1 call(s)", self.text())
        self.assertIn("host api.anthropic.com only", self.text())
        self.assertIn("stage smoke: passed", self.text())

    def test_the_cost_and_the_ceiling_are_printed_before_anything_is_sent(self):
        order = []
        real = runner.Experiment.run_stage

        def spy(self_, stage):
            order.append(("run_stage", len(self.lines)))
            return real(self_, stage)

        with mock.patch.object(runner.Experiment, "run_stage", spy):
            self.run_live("smoke")
        self.assertEqual(order, [("run_stage", 1)])  # exactly the plan line was printed first
        self.assertRegex(self.lines[0], r"worst case \$0\.03\d+; experiment spent \$0\.000000 of \$1\.000000")

    def test_the_three_stages_run_in_order_one_call_per_draft_and_within_every_ceiling(self):
        for stage, expected in (("smoke", 1), ("pilot", 4), ("main", 1)):
            self.assertEqual(self.run_live(stage), live.EXIT_OK, self.text())
        self.assertEqual(len(self.factory.calls), 3)  # a new client per command, built once each
        recs = [r for r in records.load(self.out) if r.arm == "B"]
        self.assertEqual(len(recs), 6)
        self.assertTrue(all(r.call_made for r in recs))
        led = self.ledger()
        self.assertEqual(led.calls, 6)
        self.assertEqual(led.stages, {"smoke": "passed", "pilot": "passed", "main": "passed"})
        self.assertLessEqual(led.spent, EXPERIMENT_CEILING)
        per_run: dict = {}
        for r in recs:
            per_run.setdefault(r.run_id, []).append(r)
        for run_id, group in per_run.items():
            self.assertLessEqual(len(group), BG.HARD_MAX_CALLS_PER_RUN, run_id)
            self.assertLessEqual(sum((Decimal(r.reservation_usd) for r in group), Decimal(0)), BG.HARD_MAX_RUN_SPEND, run_id)
        self.assertEqual(len({r.topic_id for r in recs}), 6)  # never the same draft twice

    def test_each_command_builds_its_own_client_and_the_key_goes_only_to_the_factory(self):
        self.run_live("smoke")
        (call,) = self.factory.calls
        self.assertEqual(call["api_key"], EVAL_KEY)
        self.assertEqual((call["base_url"], call["max_retries"]), ("https://api.anthropic.com", 0))

    def test_the_production_key_is_never_read_and_never_used(self):
        env = SpyEnv({"ANTHROPIC_EVAL_API_KEY": EVAL_KEY, SpyEnv.FORBIDDEN: PROD_KEY})
        self.assertEqual(self.run_live("smoke", env=env), live.EXIT_OK)
        self.assertNotIn(PROD_KEY, repr(self.factory.calls))
        self.assertNotIn(PROD_KEY, all_text(self.out))
        self.assertNotIn(PROD_KEY, self.text())

    def test_without_the_dedicated_key_nothing_is_built_written_or_sent(self):
        env = SpyEnv({SpyEnv.FORBIDDEN: PROD_KEY})
        for stage in ("smoke", "pilot", "main"):
            self.assertEqual(self.run_live(stage, env=env), live.EXIT_UNSAFE)
        self.assertEqual(self.factory.calls, [])
        self.assertFalse(os.path.exists(os.path.join(self.out, "ledger.json")))
        self.assertIn("missing_key", self.text())
        self.assertNotIn(PROD_KEY, self.text())

    def test_an_invalid_key_stops_before_the_client_is_built(self):
        self.assertEqual(self.run_live("smoke", env={"ANTHROPIC_EVAL_API_KEY": "not-a-key-123"}), live.EXIT_UNSAFE)
        self.assertEqual(self.factory.calls, [])
        self.assertIn("invalid_key", self.text())
        self.assertNotIn("not-a-key-123", self.text())

    def test_a_forbidden_variable_stops_it_before_the_key_is_used(self):
        self.assertEqual(self.run_live("smoke", env={**GOOD_ENV, "HTTPS_PROXY": "http://p.example:1"}), live.EXIT_UNSAFE)
        self.assertEqual(self.factory.calls, [])
        self.assertIn("HTTPS_PROXY", self.text())
        self.assertNotIn("p.example", self.text())

    def test_the_spend_confirmation_is_required(self):
        self.assertEqual(self.run_live("smoke", confirm_spend=False), live.EXIT_UNSAFE)
        self.assertEqual(self.factory.calls, [])
        self.assertIn("--confirm-spend", self.text())
        self.assertFalse(os.path.exists(os.path.join(self.out, "ledger.json")))

    def test_only_the_three_stages_exist_and_never_all(self):
        self.assertEqual(live.LIVE_STAGES, ("smoke", "pilot", "main"))
        self.assertEqual(self.run_live("all"), live.EXIT_UNSAFE)
        self.assertEqual(self.factory.calls, [])

    def test_order_baseline_and_repeats_are_enforced_before_any_call(self):
        self.assertEqual(self.run_live("pilot"), live.EXIT_REFUSED)  # the smoke gate has not passed
        self.assertEqual(self.run_live("smoke"), live.EXIT_OK)
        first = self.factory.client
        self.assertEqual(self.run_live("smoke"), live.EXIT_REFUSED)  # a stage never runs twice
        self.assertEqual((first.sent, self.factory.client.sent), (1, 0))
        empty = os.path.join(self.tmp, "nobaseline")
        os.makedirs(empty)
        self.assertEqual(self.run_live("smoke", folder=empty), live.EXIT_REFUSED)
        self.assertIn("baseline", self.text())
        self.assertEqual(self.factory.client.sent, 0)  # the newest client sent nothing

    def test_a_simulated_folder_is_never_continued_as_live(self):
        L.ExperimentLedger.open(self.out, mode="simulated").save()
        self.assertEqual(self.run_live("smoke"), live.EXIT_REFUSED)
        self.assertIn("simulated", self.text())
        self.assertEqual(self.factory.client.sent, 0)


class BudgetTests(LiveBase):
    def test_a_reservation_that_does_not_fit_is_refused_and_nothing_is_sent(self):
        self.seed(spent=Decimal("0.99"))
        code = self.run_live("smoke")
        self.assertEqual(code, live.EXIT_NOT_PASSED)
        self.assertEqual(self.factory.client.sent, 0)
        led = self.ledger()
        self.assertEqual((led.halt, led.pending, led.calls), ("experiment_ceiling", {}, 0))
        self.assertEqual(led.spent, Decimal("0.99"))
        self.assertIn("halt=experiment_ceiling", self.text())

    def test_the_reservation_is_on_disk_before_the_request_is_made(self):
        seen = {}

        class Peek(RealShapedClient):
            def respond(inner, **kw):
                seen["pending"] = json.load(open(os.path.join(self.out, "ledger.json")))["pending"]
                return super().respond(**kw)

        self.run_live("smoke", factory=Factory(Peek))
        (topic_id, amount), = seen["pending"].items()
        self.assertEqual(topic_id, SIX[0].id)
        self.assertGreater(Decimal(amount), Decimal("0.031"))
        self.assertLess(Decimal(amount), Decimal("0.033"))
        self.assertEqual(self.ledger().pending, {})

    def test_the_review_pause_stops_the_stage_and_resumes_without_resending(self):
        self.seed(spent=Decimal("0.598"), stages={"smoke": "passed"})
        client_factory = Factory()
        self.assertEqual(self.run_live("pilot", factory=client_factory), live.EXIT_NOT_PASSED)
        self.assertIn("paused", self.text())
        self.assertEqual(self.ledger().halt, L.REVIEW)
        sent_before = client_factory.client.sent
        self.assertEqual(sent_before, 1)
        self.lines.clear()
        self.assertEqual(self.run_live("pilot", factory=Factory(), acknowledge_review=True), live.EXIT_OK, self.text())
        self.assertEqual(self.factory.client.sent, 3)  # the three topics not yet attempted; the first is never resent
        self.assertEqual(self.ledger().calls, 4)

    def test_an_unacknowledged_pause_blocks_the_next_stage(self):
        self.seed(spent=Decimal("0.598"), stages={"smoke": "passed"})
        self.run_live("pilot")
        self.assertEqual(self.run_live("main", factory=Factory()), live.EXIT_REFUSED)
        self.assertEqual(self.factory.client.sent, 0)

    def test_the_ceiling_and_the_pause_cannot_be_raised_from_the_command_line(self):
        for flag in ("--ceiling", "--budget", "--max-spend", "--max-calls", "--retries", "--timeout", "--model"):
            with self.assertRaises(SystemExit, msg=flag):
                with mock.patch("sys.stderr", io.StringIO()):
                    cli.build_parser().parse_args(["live", "--stage", "smoke", "--confirm-spend", flag, "9"])
        self.assertEqual((EXPERIMENT_CEILING, SOFT_REVIEW_AT), (Decimal("1.00"), Decimal("0.60")))
        self.assertEqual((BG.HARD_MAX_CALLS_PER_DRAFT, BG.HARD_MAX_CALLS_PER_RUN, BG.HARD_MAX_OUTPUT_TOKENS,
                          BG.HARD_MAX_INPUT_TOKENS, BG.HARD_MAX_RUN_SPEND, BG.HARD_MAX_TIMEOUT_SECONDS),
                         (1, 4, 2000, 8000, Decimal("0.15"), 30))

    def test_environment_overrides_cannot_raise_the_production_limits(self):
        poison = {"DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "5", "DESIGN_DIRECTOR_MAX_CALLS_PER_RUN": "99",
                  "DESIGN_DIRECTOR_MAX_OUTPUT_TOKENS": "64000", "DESIGN_ENGINE": "0"}
        with mock.patch.dict(os.environ, poison):
            self.assertEqual(self.run_live("smoke", env={**GOOD_ENV, **poison}), live.EXIT_OK)
        self.assertLessEqual(self.factory.client.scoped_requests[0][1]["max_tokens"], 2000)


class FailureTests(LiveBase):
    def test_a_failed_call_is_never_retried_and_is_charged_in_full(self):
        for kind in ("timeout", "overloaded", "bad_json", "malformed"):
            out = self.folder()
            factory = Factory(script={1: kind})
            self.run_live("smoke", folder=out, factory=factory)
            self.assertEqual(factory.client.sent, 1, kind)
            self.assertEqual(len(factory.client.unscoped_requests), 0, kind)
            self.assertTrue(all(o["max_retries"] == 0 for o in factory.client.options), kind)

    def test_a_timeout_is_charged_at_the_full_reservation_and_the_card_falls_back(self):
        self.run_live("smoke", factory=Factory(script={1: "timeout"}))
        (rec,) = [r for r in records.load(self.out) if r.arm == "B"]
        self.assertEqual(rec.outcome, "timeout")
        self.assertEqual(rec.source, "rules")
        self.assertTrue(rec.rendered)
        self.assertGreater(Decimal(rec.cost_usd), Decimal("0.031"))
        self.assertIn("smoke call outcome is timeout", self.text())

    def test_authentication_permission_and_billing_errors_halt_for_good(self):
        cases = (("api_authentication", lambda kw: status_error(anthropic.AuthenticationError, 401)),
                 ("api_permission", lambda kw: status_error(anthropic.PermissionDeniedError, 403)),
                 ("api_billing", lambda kw: status_error(anthropic.APIStatusError, 402)))
        for halt, make in cases:
            with self.subTest(halt=halt):
                out = self.folder()
                self.reset_budget()
                self.lines.clear()
                factory = Factory(RaisingClient, error_factory=make)
                self.assertEqual(self.run_live("smoke", folder=out, factory=factory), live.EXIT_NOT_PASSED)
                self.assertEqual(factory.client.sent, 1)
                led = self.ledger(out)
                self.assertEqual(led.halt, halt)
                self.assertEqual(led.stages, {"smoke": "failed"})
                spent = led.spent
                # sticky: nothing runs again in this folder, in any stage, with any flag
                for stage in ("smoke", "pilot", "main"):
                    again = Factory()
                    self.assertEqual(self.run_live(stage, folder=out, factory=again, acknowledge_review=True), live.EXIT_REFUSED)
                    self.assertEqual(again.clients[0].sent, 0)
                self.assertEqual(self.ledger(out).spent, spent)
                self.assertEqual(self.ledger(out).halt, halt)

    def test_a_billing_halt_from_the_simulated_kinds_matches(self):
        factory = Factory(script={1: "billing"})
        self.run_live("smoke", factory=factory)
        self.assertEqual(self.ledger().halt, "api_billing")
        factory = Factory(script={1: "rate_limited"})
        out = self.folder()
        self.reset_budget()
        self.run_live("smoke", folder=out, factory=factory)
        self.assertEqual(self.ledger(out).halt, "api_rate_limited")

    def test_a_rejected_first_request_stops_the_experiment(self):
        factory = Factory(script={1: "invalid_request"})
        self.run_live("smoke", factory=factory)
        self.assertEqual(self.ledger().halt, "request_rejected_on_first_call")
        self.assertEqual(factory.client.sent, 1)

    def test_a_truncated_reply_fails_the_smoke_gate_and_is_charged_actual_usage(self):
        factory = Factory(script={1: "truncated"})
        self.assertEqual(self.run_live("smoke", factory=factory), live.EXIT_NOT_PASSED)
        (rec,) = [r for r in records.load(self.out) if r.arm == "B"]
        self.assertEqual((rec.outcome, rec.stop_reason, rec.output_tokens), ("truncated", "max_tokens", 2000))
        self.assertLess(Decimal(rec.cost_usd), Decimal("0.0321"))
        self.assertIn("stop_reason is max_tokens", self.text())
        self.assertEqual(self.ledger().stages, {"smoke": "failed"})
        self.assertEqual(self.run_live("pilot", factory=Factory()), live.EXIT_REFUSED)

    def test_missing_usage_is_charged_in_full_and_halts(self):
        factory = Factory(script={1: "missing_usage"})
        self.assertEqual(self.run_live("smoke", factory=factory), live.EXIT_NOT_PASSED)
        led = self.ledger()
        self.assertEqual(led.halt, "missing_usage")
        self.assertGreater(led.spent, Decimal("0.031"))
        self.assertIn("halt=missing_usage", self.text())

    def test_a_refusal_is_one_isolated_failure_not_a_retry(self):
        factory = Factory(script={2: "refusal"})
        self.run_live("smoke", factory=Factory())
        self.run_live("pilot", factory=factory)
        self.assertEqual((factory.client.sent, len(factory.client.unscoped_requests)), (4, 0))  # one request per draft
        self.assertEqual(sum(1 for r in records.load(self.out) if r.arm == "B" and r.call_made), 5)

    def test_a_request_outside_the_approved_shape_never_reaches_the_client(self):
        class Drifting(RealShapedClient):
            def with_options(self_, **kw):
                return super().with_options(**dict(kw, max_retries=3))

        factory = Factory(Drifting)
        self.assertEqual(self.run_live("smoke", factory=factory), live.EXIT_NOT_PASSED)
        self.assertEqual(self.ledger().halt, "configuration_drift")
        self.assertEqual(factory.client.sent, 0)

    def test_a_scoped_copy_that_would_retry_is_refused(self):
        class RetryingCopy(RealShapedClient):
            def with_options(self_, **kw):
                copy = super().with_options(**kw)
                copy.max_retries = 2
                return copy

        factory = Factory(RetryingCopy)
        self.run_live("smoke", factory=factory)
        self.assertEqual(self.ledger().halt, "configuration_drift")
        self.assertEqual(factory.client.sent, 0)

    def test_an_unexpected_error_prints_its_type_only(self):
        def boom(self_, stage):
            raise ValueError(f"surprise containing {EVAL_KEY}")

        with mock.patch.object(runner.Experiment, "run_stage", boom):
            self.assertEqual(self.run_live("smoke"), live.EXIT_UNEXPECTED)
        self.assertIn("ValueError", self.text())
        self.assertNotIn("surprise", self.text())
        self.assertNotIn(EVAL_KEY, self.text())

    def test_a_crash_with_a_call_in_flight_is_charged_in_full_on_resume(self):
        with mock.patch.object(runner.DesignStep, "apply", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_live("smoke")
        led = self.ledger()
        self.assertEqual(led.halt, "interrupted_call")
        self.assertGreater(led.spent, Decimal("0.031"))
        self.assertEqual(self.run_live("smoke", factory=Factory()), live.EXIT_REFUSED)


class NetworkInRunTests(LiveBase):
    def test_a_request_can_reach_only_the_listed_host_during_a_live_run(self):
        reached = []

        class Probe(RealShapedClient):
            def respond(self_, **kw):
                try:
                    socket.getaddrinfo("example.com", 443)
                except guard.NetworkBlocked:
                    reached.append("blocked:example.com")
                socket.getaddrinfo("api.anthropic.com", 443)
                reached.append("allowed:api.anthropic.com")
                return super().respond(**kw)

        info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.7", 443))]
        with mock.patch.object(socket, "getaddrinfo", lambda host, *a, **k: info):
            code = self.run_live("smoke", factory=Factory(Probe))
        self.assertEqual(code, live.EXIT_OK, self.text())
        self.assertEqual(reached, ["blocked:example.com", "allowed:api.anthropic.com"])

    def test_the_run_uses_a_guard_with_exactly_one_host_and_other_commands_use_none(self):
        used = []
        real = guard.NetworkGuard

        class Spy(real):
            def __init__(self_, allowed_hosts=()):
                used.append(tuple(allowed_hosts))
                super().__init__(allowed_hosts)

        with mock.patch.object(guard, "NetworkGuard", Spy):
            self.run_live("smoke")
            with mock.patch("sys.stdout", io.StringIO()):
                cli.main(["plan", "--out", os.path.join(self.tmp, "p")], SAFE_ENV)
        self.assertEqual(used, [("api.anthropic.com",), ()])

    def test_the_network_is_blocked_again_after_the_run(self):
        before = (socket.getaddrinfo, socket.create_connection, socket.socket.connect, socket.socket.connect_ex)
        self.run_live("smoke")
        self.assertEqual((socket.getaddrinfo, socket.create_connection, socket.socket.connect, socket.socket.connect_ex), before)


# ----- Nothing leaks -------------------------------------------------------------------------------------------------

class LeakTests(LiveBase):
    def test_an_error_that_quotes_the_key_reaches_no_output_file_log_or_record(self):
        captured = io.StringIO()
        handler = logging.StreamHandler(captured)
        handler.setLevel(logging.DEBUG)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(lambda: (root.removeHandler(handler), root.setLevel(old_level)))
        factory = Factory(RaisingClient, error_factory=lambda kw: RuntimeError(f"upstream said {EVAL_KEY} {PROD_KEY}"))
        self.run_live("smoke", factory=factory)
        for secret in (EVAL_KEY, PROD_KEY):
            self.assertNotIn(secret, all_text(self.out))
            self.assertNotIn(secret, self.text())
            self.assertNotIn(secret, captured.getvalue())

    def test_a_clean_run_writes_the_key_nowhere(self):
        self.run_live("smoke")
        self.assertNotIn(EVAL_KEY, all_text(self.out))
        self.assertNotIn(EVAL_KEY[8:], all_text(self.out))
        self.assertNotIn(EVAL_KEY, self.text())

    def test_every_printed_line_is_scrubbed_even_if_something_quotes_the_key(self):
        with mock.patch.object(live, "_call_lines", lambda folder, stage, topics=None: [f"leaky line {EVAL_KEY}"]):
            self.run_live("smoke")
        self.assertIn("leaky line [redacted]", self.text())
        self.assertNotIn(EVAL_KEY, self.text())

    def test_the_leak_scan_finds_a_key_in_any_file_and_reports_names_only(self):
        folder = os.path.join(self.tmp, "scan")
        os.makedirs(os.path.join(folder, "arm_b"))
        with open(os.path.join(folder, "arm_b", "note.txt"), "w") as fh:
            fh.write("x " + EVAL_KEY)
        with open(os.path.join(folder, "clean.json"), "w") as fh:
            fh.write("{}")
        with open(os.path.join(folder, "binary.png"), "wb") as fh:
            fh.write(b"\x89PNG" + EVAL_KEY.encode() + b"\x00")
        self.assertEqual(sorted(live.leak_scan(folder, EVAL_KEY)), sorted([os.path.join("arm_b", "note.txt"), "binary.png"]))
        self.assertEqual(live.leak_scan(os.path.join(self.tmp, "nothing-here"), EVAL_KEY), [])

    def test_a_key_found_in_the_output_turns_the_exit_code_and_names_files_only(self):
        with mock.patch.object(live, "leak_scan", lambda folder, key: ["results.jsonl"]):
            self.assertEqual(self.run_live("smoke"), live.EXIT_LEAK)
        self.assertIn("SECURITY", self.text())
        self.assertIn("results.jsonl", self.text())
        self.assertNotIn(EVAL_KEY, self.text())


# ----- The command line ----------------------------------------------------------------------------------------------

class CliLiveTests(LiveBase):
    def run_cli(self, *argv, env=None):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            code = cli.main(list(argv), GOOD_ENV if env is None else env)
        return code, buf.getvalue()

    def test_live_needs_a_stage_and_has_no_key_option(self):
        parser = cli.build_parser()
        for argv in (["live"], ["live", "--stage", "all"], ["live", "--stage", "smoke", "--api-key", "x"],
                     ["live", "--stage", "smoke", "--key", "x"], ["live", "--stage", "smoke", "--eval-key", "x"]):
            with self.assertRaises(SystemExit, msg=argv):
                with mock.patch("sys.stderr", io.StringIO()):
                    parser.parse_args(argv)
        ns = parser.parse_args(["live", "--stage", "pilot", "--confirm-spend"])
        self.assertEqual((ns.stage, ns.effort, ns.confirm_spend, ns.acknowledge_review), ("pilot", None, True, False))

    def test_the_unconfirmed_command_refuses_before_any_client_exists(self):
        with mock.patch.object(live, "build_client", side_effect=AssertionError("a client was built")):
            code, out = self.run_cli("live", "--stage", "smoke", "--out", self.out)
        self.assertEqual(code, live.EXIT_UNSAFE)
        self.assertIn("--confirm-spend", out)

    def test_unsafe_environments_refuse_live_too(self):
        for extra in ({"TELEGRAM_BOT_TOKEN": "123"}, {"GITHUB_ACTIONS": "true"}, {"CI": "1"}, {"ADMIN_CHAT_ID": "9"}):
            self.assertTrue(set(extra) <= set(guard.UNSAFE_ENV))
            with mock.patch.object(live, "build_client", side_effect=AssertionError("a client was built")):
                code, out = self.run_cli("live", "--stage", "smoke", "--confirm-spend", "--out", self.out,
                                         env={**GOOD_ENV, **extra})
            self.assertEqual(code, 3, extra)
            self.assertIn("refusing to run", out)
            self.assertNotIn(EVAL_KEY, out)

    def test_live_output_must_be_under_preview(self):
        code, out = self.run_cli("live", "--stage", "smoke", "--confirm-spend", "--out", os.path.join(ROOT, "docs"))
        self.assertEqual(code, 3)
        self.assertIn("refusing to write", out)

    def test_the_command_runs_end_to_end_through_main_with_an_injected_client(self):
        def fake_build(key, factory=None):
            return self.factory(api_key=key, base_url=live.API_BASE_URL, max_retries=0, timeout=None)

        with mock.patch.object(live, "build_client", fake_build):
            code, out = self.run_cli("live", "--stage", "smoke", "--confirm-spend", "--out", self.out)
        self.assertEqual(code, live.EXIT_OK, out)
        self.assertIn("stage smoke: passed", out)
        self.assertNotIn(EVAL_KEY, out)
        self.assertEqual(self.factory.client.sent, 1)

    def test_live_check_sends_and_writes_nothing(self):
        before = set(os.listdir(self.tmp))
        stored = open(self.store_path(), "rb").read()
        code, out = self.run_cli("live-check")
        self.assertEqual(code, 0)
        self.assertIn("ready", out)
        self.assertIn("spent $0.000000 of $1.000000", out)
        self.assertNotIn(EVAL_KEY, out)
        self.assertEqual(set(os.listdir(self.tmp)), before)
        with open(self.store_path(), "rb") as fh:
            self.assertEqual(fh.read(), stored)
        code, out = self.run_cli("live-check", env={})
        self.assertEqual(code, live.EXIT_UNSAFE)
        code, out = self.run_cli("live-check", env={**GOOD_ENV, "TELEGRAM_BOT_TOKEN": "1"})
        self.assertEqual(code, 3)


# ----- The offline harness is unchanged ------------------------------------------------------------------------------

class OfflineUnchangedTests(BaselineFixture):
    def test_the_simulated_arm_still_runs_with_the_scoped_copy_audit(self):
        exp = self.experiment()
        self.assertEqual(exp.mode, "simulated")
        self.assertEqual(exp.run_stage("smoke")["verdict"], "passed")
        self.assertEqual(len(self.sdk.created), 1)

    def test_a_simulated_sdk_that_scopes_itself_in_place_still_passes_the_audit(self):
        inner = SIM.SimulatedSDK()
        audited = SIM.AuditedSDK(inner, model=BG.DEFAULT_MODEL, effort="low", max_output_tokens=2000, timeout_seconds=30)
        self.assertIs(inner.with_options(max_retries=0), inner)
        audited.with_options(max_retries=0, timeout=anthropic.Timeout(30.0, connect=5.0))
        self.assertIs(audited._scoped, inner)

    def test_a_request_goes_through_the_copy_the_sdk_returned_not_the_original(self):
        client = RealShapedClient()
        audited = SIM.AuditedSDK(client, model=BG.DEFAULT_MODEL, effort="low", max_output_tokens=2000, timeout_seconds=30)
        scoped = audited.with_options(max_retries=0, timeout=anthropic.Timeout(30.0, connect=5.0))
        good = dict(model=BG.DEFAULT_MODEL, max_tokens=2000, system="s", messages=[{"role": "user", "content": json.dumps(
            {"post": {"title": "t"}, "recent_designs": [], "catalogue": {"archetypes": [
                {"archetype": "steps", "variants": ["list"], "fit": "good"}], "palettes": [{"id": "graphite"}],
                "moods_and_backgrounds": {"editorial": ["glow"]}, "intensity": ["low"], "emphasis": ["marker"]}})}],
                    output_config={"effort": "low", "format": {"type": "json_schema", "schema": {}}})
        scoped.messages.create(**good)
        self.assertEqual((client.sent, len(client.unscoped_requests)), (1, 0))

    def test_the_offline_commands_still_use_an_empty_allowlist_and_need_no_key(self):
        used = []
        real = guard.NetworkGuard

        class Spy(real):
            def __init__(self_, allowed_hosts=()):
                used.append(tuple(allowed_hosts))
                super().__init__(allowed_hosts)

        with mock.patch.object(guard, "NetworkGuard", Spy), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["plan", "--out", os.path.join(self.tmp, "p")], SAFE_ENV), 0)
            self.assertEqual(cli.main(["simulate", "--out", self.folder(), "--stage", "smoke"], SAFE_ENV), 0)
        self.assertEqual(used, [(), ()])

    def test_the_offline_parser_still_has_no_real_client_options(self):
        parser = cli.build_parser()
        for argv in (["simulate", "--client", "real"], ["real"], ["run"], ["simulate", "--api-key", "x"],
                     ["simulate", "--confirm-spend"]):
            with self.assertRaises(SystemExit):
                with mock.patch("sys.stderr", io.StringIO()):
                    parser.parse_args(argv)


# ----- Static facts about live.py and the rest of the package --------------------------------------------------------

class SourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = read_text(os.path.join(PKG, "live.py"))
        cls.tree = ast.parse(cls.src)

    def strings(self):
        return [n.value for n in ast.walk(self.tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]

    def test_the_production_key_variable_is_not_named_anywhere_in_live_py(self):
        needle = "ANTHROPIC_" + "API_KEY"
        self.assertNotIn(needle, self.src)
        self.assertFalse([s for s in self.strings() if s == needle])

    def test_the_dedicated_variable_is_the_only_key_variable_read(self):
        self.assertEqual(live.EVAL_KEY_VAR, "ANTHROPIC_EVAL_API_KEY")
        keyish = {s for s in self.strings() if re.fullmatch(r"[A-Z][A-Z0-9_]*(KEY|TOKEN)[A-Z0-9_]*", s)}
        self.assertEqual(keyish, {"ANTHROPIC_EVAL_API_KEY", "ANTHROPIC_AUTH_TOKEN"})  # the second is only in the refusal list
        self.assertIn("ANTHROPIC_AUTH_TOKEN", live.REFUSED_ENV)

    def test_live_py_reads_no_process_environment_and_loads_no_other_network_client(self):
        for forbidden in ("os.environ", "getenv", "dotenv", "requests", "urllib", "httpx", "http.client", "subprocess"):
            self.assertNotIn(forbidden, self.src, forbidden)

    def test_the_sdk_is_imported_and_the_client_built_in_one_function_only(self):
        top = [n for n in self.tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        names = {a.name for n in top for a in n.names} | {n.module or "" for n in top if isinstance(n, ast.ImportFrom)}
        self.assertNotIn("anthropic", names)
        builders = [f.name for f in ast.walk(self.tree) if isinstance(f, ast.FunctionDef)
                    and any(isinstance(n, ast.Import) and any(a.name == "anthropic" for a in n.names) for n in ast.walk(f))]
        self.assertEqual(builders, ["build_client"])

    def test_no_other_module_builds_a_client_or_reads_a_key(self):
        for name in sorted(os.listdir(PKG)):
            if name.endswith(".py") and name != "live.py":
                src = read_text(os.path.join(PKG, name))
                self.assertNotIn("anthropic.Anthropic(", src, name)
                self.assertNotIn("os.environ.get(", src, name)

    def test_no_retry_or_parallelism_in_live_py(self):
        for word in ("retry(", "while True", "ThreadPool", "asyncio", "concurrent", "threading", "time.sleep"):
            self.assertNotIn(word, self.src, word)
        self.assertIn("max_retries=0", self.src)

    def test_production_code_and_workflows_cannot_reach_the_live_runner(self):
        autopost = os.path.join(ROOT, "autopost")
        paths = [os.path.join(ROOT, "main.py")] + [os.path.join(autopost, n) for n in os.listdir(autopost) if n.endswith(".py")]
        paths += [os.path.join(autopost, "design", n) for n in os.listdir(os.path.join(autopost, "design")) if n.endswith(".py")]
        for path in paths:
            text = read_text(path)
            self.assertNotIn("design.evaluation", text, path)
            self.assertNotIn("EVAL_API_KEY", text, path)
        workflows = os.path.join(ROOT, ".github", "workflows")
        for n in os.listdir(workflows):
            text = read_text(os.path.join(workflows, n))
            # DESIGN_ENGINE is deliberately passed through autopost.yml (default off); tests/test_design_workflow_vars.py guards that.
            for word in ("EVAL_API_KEY", "design.evaluation"):
                self.assertNotIn(word, text, n)

    def test_the_design_engine_gate_for_production_is_untouched(self):
        from autopost.design import design_step as DS
        self.assertIsNone(DS.DesignStep.from_env(object(), dry_run=False, env={"DESIGN_ENGINE": "1"}))
        self.assertIsNone(DS.DesignStep.from_env(object(), dry_run=True, env={}))
        self.assertFalse(DS.design_engine_requested({"ANTHROPIC_EVAL_API_KEY": EVAL_KEY}))

    def test_the_runner_refuses_to_run_in_ci(self):
        for name in ("CI", "GITHUB_ACTIONS"):
            with mock.patch("sys.stdout", io.StringIO()):
                code = cli.main(["live", "--stage", "smoke", "--confirm-spend", "--out", os.path.join(
                    tempfile.gettempdir(), "evaltest-ci-refusal")], {**GOOD_ENV, name: "true"})
            self.assertEqual(code, 3, name)


if __name__ == "__main__":
    unittest.main()
