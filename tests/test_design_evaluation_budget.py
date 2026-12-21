"""P1.3-1b-2c-3 remediation: the experiment-wide budget, the pinned effort, the real SDK over a mock transport, and the
error-path / live-check / exhaustion tests. Fake objects and `httpx.MockTransport` only: no socket, no real key, no spend.

(Built on the helpers of tests/test_design_evaluation_live.py.)
"""
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from decimal import Decimal
from unittest import mock

import anthropic
import httpx2

from autopost.design import anthropic_client as AC
from autopost.design import budget as BG
from autopost.design.evaluation import budget_store as BS
from autopost.design.evaluation import cli, ledger as L, live, records, runner, simulated as SIM
from autopost.design.evaluation.lock import LOCK_FILE
from tests.test_design_evaluation import SIX, BaselineFixture
from tests.test_design_evaluation_live import (EVAL_KEY, GOOD_ENV, PROD_KEY, ROOT, PKG, Factory, LiveBase, RaisingClient,
                                               RealShapedClient, SpyEnv, all_text, read_text, status_error)


# ----- The store on its own ------------------------------------------------------------------------------------------

class StoreUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evalstore-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "p13", "_state")
        self.store = BS.BudgetStore.create(self.state)
        self.path = os.path.join(self.state, BS.STORE_FILE)

    def raw(self) -> dict:
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_a_new_store_starts_at_zero_with_the_approved_limits_and_no_leftovers(self):
        s = BS.BudgetStore.inspect(self.state)
        self.assertEqual((s.spent, s.ceiling, s.review_at, s.pending, s.halt, s.effort),
                         (Decimal(0), Decimal("1.00"), Decimal("0.60"), {}, "", ""))
        self.assertRegex(s.experiment_id, r"^[0-9a-f]{32}$")
        self.assertEqual(os.listdir(self.state), [BS.STORE_FILE])  # no temp file left behind

    def test_creating_twice_never_resets_the_budget(self):
        with open(self.path, "rb") as fh:
            before = fh.read()
        with self.assertRaises(L.LedgerError) as cm:
            BS.BudgetStore.create(self.state)
        self.assertEqual(cm.exception.code, "budget_exists")
        with open(self.path, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_a_store_is_not_created_beside_live_folders_that_may_have_spent_money(self):
        parent = os.path.dirname(self.state)
        other = os.path.join(parent, "_state2")
        for name, mode in (("live", "live"), ("sim", "simulated")):
            os.makedirs(os.path.join(parent, name))
            with open(os.path.join(parent, name, L.LEDGER_FILE), "w") as fh:
                json.dump({"mode": mode}, fh)
        with self.assertRaises(L.LedgerError) as cm:
            BS.BudgetStore.create(other)
        self.assertEqual(cm.exception.code, "budget_lost")
        self.assertIn("live", str(cm.exception))
        shutil.rmtree(os.path.join(parent, "live"))
        with open(os.path.join(parent, "sim", L.LEDGER_FILE), "w") as fh:
            fh.write("{ not json")  # an unreadable ledger might have been a live one
        with self.assertRaises(L.LedgerError):
            BS.BudgetStore.create(other)
        shutil.rmtree(os.path.join(parent, "sim"))
        BS.BudgetStore.create(other)  # nothing left that could hold spend: allowed

    def test_reserve_settle_and_release_move_the_money_on_disk(self):
        self.store.reserve("T01", Decimal("0.0321"))
        self.assertEqual(self.raw()["pending"], {"T01": "0.0321"})
        self.store.settle("T01", Decimal("0.0100"))
        s = BS.BudgetStore.inspect(self.state)
        self.assertEqual((s.spent, s.pending, s.calls), (Decimal("0.0100"), {}, 1))
        self.store.reserve("T02", Decimal("0.0320"))
        self.store.release("T02")
        self.assertEqual(BS.BudgetStore.inspect(self.state).spent, Decimal("0.0100"))

    def test_only_one_call_can_be_in_flight(self):
        self.store.reserve("T01", Decimal("0.03"))
        with self.assertRaises(L.LedgerError) as cm:
            self.store.reserve("T02", Decimal("0.03"))
        self.assertEqual(cm.exception.code, "call_in_flight")

    def test_the_ceiling_is_checked_against_everything_spent(self):
        self.store.reserve("T01", Decimal("0.60"))
        self.store.settle("T01", Decimal("0.60"))
        self.store.acknowledge_review()
        self.store.reserve("T02", Decimal("0.39"))
        self.store.settle("T02", Decimal("0.39"))
        with self.assertRaises(L.LedgerError) as cm:
            self.store.reserve("T03", Decimal("0.02"))
        self.assertEqual(cm.exception.code, "experiment_ceiling")
        self.assertEqual(BS.BudgetStore.inspect(self.state).pending, {})
        self.store.reserve("T04", Decimal("0.01"))  # exactly the ceiling still fits

    def test_crossing_the_review_line_pauses_until_acknowledged(self):
        self.store.reserve("T01", Decimal("0.05"))
        self.store.settle("T01", Decimal("0.61"))
        self.assertEqual(self.raw()["halt"], L.REVIEW)
        with self.assertRaises(L.LedgerError):
            self.store.reserve("T02", Decimal("0.03"))
        self.store.acknowledge_review()
        self.store.reserve("T02", Decimal("0.03"))
        with self.assertRaises(L.LedgerError):  # nothing to acknowledge any more
            self.store.acknowledge_review()

    def test_an_unusable_cost_is_charged_at_the_full_reservation(self):
        for bad in (Decimal("NaN"), Decimal("-1"), "0.01"):
            self.store.reserve("T01", Decimal("0.0321"))
            self.store.settle("T01", bad)
        self.assertEqual(BS.BudgetStore.inspect(self.state).spent, Decimal("0.0963"))

    def test_only_halts_about_money_or_the_account_are_global(self):
        for local in ("gate_failed_smoke", "truncation_pattern", "configuration_drift", "design_step_error",
                      "request_rejected_on_first_call", "consecutive_failures", "budget_locked_request_in_flight"):
            self.assertFalse(BS.is_global_halt(local), local)
            self.store.stop(local)
            self.assertEqual(self.raw()["halt"], "")
        for glob in ("api_authentication", "api_billing", "api_permission", "api_rate_limited", "interrupted_call",
                     "missing_usage", "unknown_outcome", "call_cost_over_limit", "experiment_ceiling"):
            self.assertTrue(BS.is_global_halt(glob), glob)
        self.store.stop("api_billing")
        self.store.stop("api_authentication")
        self.assertEqual(self.raw()["halt"], "api_billing")  # the first reason stays

    def test_a_call_left_pending_is_charged_in_full_and_halts_when_reopened(self):
        self.store.reserve("T01", Decimal("0.0321"))
        reopened = BS.BudgetStore.open(self.state)
        self.assertEqual((reopened.state.spent, reopened.state.pending, reopened.state.halt, reopened.state.calls),
                         (Decimal("0.0321"), {}, "interrupted_call", 1))
        with self.assertRaises(L.LedgerError):
            reopened.reserve("T02", Decimal("0.03"))
        self.assertEqual(BS.BudgetStore.inspect(self.state).spent, Decimal("0.0321"))

    def test_inspect_reports_a_pending_call_without_charging_it(self):
        self.store.reserve("T01", Decimal("0.0321"))
        with open(self.path, "rb") as fh:
            before = fh.read()
        s = BS.BudgetStore.inspect(self.state)
        self.assertEqual((s.spent, s.pending), (Decimal(0), {"T01": "0.0321"}))
        with open(self.path, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_every_change_rereads_the_file_so_a_stale_handle_cannot_overwrite_newer_spend(self):
        other = BS.BudgetStore.open(self.state)
        self.store.reserve("T01", Decimal("0.03"))
        self.store.settle("T01", Decimal("0.03"))
        other.reserve("T02", Decimal("0.03"))  # `other` still holds the old view (spent 0)
        other.settle("T02", Decimal("0.03"))
        self.assertEqual(BS.BudgetStore.inspect(self.state).spent, Decimal("0.06"))

    def test_a_missing_store_is_an_error_never_an_empty_budget(self):
        os.remove(self.path)
        for call in (lambda: BS.BudgetStore.open(self.state), lambda: BS.BudgetStore.inspect(self.state)):
            with self.assertRaises(L.LedgerError) as cm:
                call()
            self.assertEqual(cm.exception.code, "budget_missing")
            self.assertFalse(os.path.exists(self.path))  # and nothing recreated it

    def test_corrupt_or_inconsistent_stores_are_refused(self):
        good = self.raw()
        cases = {
            "not json": "{ nope", "empty": "", "a list": "[]", "null": "null",
            "schema": dict(good, schema=2), "mode": dict(good, mode="simulated"),
            "no spent": {k: v for k, v in good.items() if k != "spent"},
            "spent text": dict(good, spent="lots"), "spent NaN": dict(good, spent="NaN"),
            "spent inf": dict(good, spent="Infinity"), "spent negative": dict(good, spent="-0.01"),
            "ceiling zero": dict(good, ceiling="0"), "ceiling raised": dict(good, ceiling="5"),
            "review above ceiling": dict(good, review_at="2"), "review zero": dict(good, review_at="0"),
            "two pending": dict(good, pending={"a": "0.01", "b": "0.01"}), "pending zero": dict(good, pending={"a": "0"}),
            "pending list": dict(good, pending=[]), "bad id": dict(good, experiment_id="not-an-id"),
            "short id": dict(good, experiment_id="abc"), "bad effort": dict(good, effort="extreme"),
            "calls negative": dict(good, calls=-1), "calls bool": dict(good, calls=True), "halt number": dict(good, halt=3),
            "ack text": dict(good, review_acknowledged="yes"),
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                with open(self.path, "w", encoding="utf-8") as fh:
                    fh.write(content if isinstance(content, str) else json.dumps(content))
                for call in (lambda: BS.BudgetStore.open(self.state), lambda: BS.BudgetStore.inspect(self.state)):
                    with self.assertRaises(L.LedgerError) as cm:
                        call()
                    self.assertEqual(cm.exception.code, "budget_unreadable")

    def test_error_messages_never_contain_the_stored_values(self):
        changed = dict(self.raw(), spent="SECRETISH-123")
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(changed, fh)
        with self.assertRaises(L.LedgerError) as cm:
            BS.BudgetStore.open(self.state)
        self.assertNotIn("SECRETISH", str(cm.exception))

    def test_the_effort_is_pinned_once(self):
        self.store.pin_effort("high")
        self.store.pin_effort("high")
        for other in ("low", "medium"):
            with self.assertRaises(L.LedgerError) as cm:
                self.store.pin_effort(other)
            self.assertEqual(cm.exception.code, "effort_mismatch")
        with self.assertRaises(L.LedgerError):
            BS.BudgetStore.open(self.state).require_effort("low")
        self.assertEqual(self.raw()["effort"], "high")
        with self.assertRaises(L.LedgerError) as cm:
            self.store.pin_effort("extreme")
        self.assertEqual(cm.exception.code, "bad_effort")


# ----- One budget for the whole experiment ---------------------------------------------------------------------------

class ExperimentWideBudgetTests(LiveBase):
    """The $1.00 ceiling, the $0.60 pause and the halts belong to the experiment, not to an output folder."""

    def test_the_budget_must_be_created_first_and_nothing_runs_without_it(self):
        os.remove(self.store_path())
        for stage in ("smoke", "pilot", "main"):
            self.assertEqual(self.run_live(stage), live.EXIT_REFUSED)
        self.assertEqual(self.factory.calls, [])  # no client was even built
        self.assertFalse(os.path.exists(os.path.join(self.out, "ledger.json")))
        self.assertFalse(os.path.exists(self.store_path()))  # and nothing recreated it
        self.assertIn("budget_missing", self.text())
        self.assertIn("live-init", self.text())

    def test_the_spend_of_every_folder_adds_up_in_one_place(self):
        self.assertEqual(self.run_live("smoke"), live.EXIT_OK, self.text())
        first = self.budget().spent
        self.assertGreater(first, 0)
        other = self.fresh_folder()
        self.lines.clear()
        self.assertEqual(self.run_live("smoke", folder=other), live.EXIT_OK, self.text())
        self.assertGreater(self.budget().spent, first)
        self.assertEqual(self.budget().calls, 2)
        self.assertEqual(self.ledger(other).spent, self.budget().spent)  # the folder mirrors the experiment
        self.assertRegex(self.lines[0], r"experiment spent \$0\.00\d+ of \$1\.000000 across all folders")

    def test_a_new_output_folder_cannot_reset_the_ceiling(self):
        self.seed(spent=Decimal("0.99"))
        other = self.fresh_folder()  # never used: its own ledger would say $0
        factory = Factory()
        self.assertEqual(self.run_live("smoke", folder=other, factory=factory), live.EXIT_NOT_PASSED)
        self.assertEqual(factory.client.sent, 0)
        self.assertEqual(self.ledger(other).halt, "experiment_ceiling")
        self.assertEqual(self.ledger(other).spent, Decimal("0.99"))
        self.assertEqual(self.budget().spent, Decimal("0.99"))
        self.assertEqual(self.budget().halt, "experiment_ceiling")

    def test_deleting_the_output_folder_cannot_reset_the_ceiling(self):
        self.seed(spent=Decimal("0.99"))
        shutil.rmtree(self.out)
        shutil.copytree(BaselineFixture._cache, self.out)  # the same path again, with only the baseline in it
        factory = Factory()
        self.assertEqual(self.run_live("smoke", factory=factory), live.EXIT_NOT_PASSED)
        self.assertEqual(factory.client.sent, 0)
        self.assertEqual(self.budget().spent, Decimal("0.99"))

    def test_spend_survives_deleting_the_folder_it_was_made_in(self):
        self.assertEqual(self.run_live("smoke"), live.EXIT_OK)
        spent = self.budget().spent
        shutil.rmtree(self.out)
        shutil.copytree(BaselineFixture._cache, self.out)
        self.lines.clear()
        self.assertEqual(self.run_live("smoke"), live.EXIT_OK, self.text())  # a fresh folder runs smoke again ...
        self.assertGreater(self.budget().spent, spent)  # ... on top of what was already spent
        self.assertEqual(self.ledger().spent, self.budget().spent)
        self.assertRegex(self.lines[0], r"experiment spent \$0\.00[1-9]\d* of")

    def test_deleting_the_ledger_file_of_a_folder_cannot_reset_the_ceiling(self):
        self.seed(spent=Decimal("0.99"))
        os.remove(os.path.join(self.out, "ledger.json"))
        factory = Factory()
        self.assertEqual(self.run_live("smoke", factory=factory), live.EXIT_NOT_PASSED)
        self.assertEqual(factory.client.sent, 0)
        self.assertEqual(self.budget().spent, Decimal("0.99"))

    def test_runs_in_many_folders_share_one_ceiling_until_it_is_exhausted(self):
        self.edit_store(review_acknowledged=True)  # keep the review pause out of this test: only the ceiling matters
        runs = 0
        while runs < 40:
            before = self.budget().spent
            code = self.run_live("smoke", folder=self.fresh_folder())
            if code != live.EXIT_OK:
                break
            self.assertGreater(self.budget().spent, before)
            runs += 1
            if self.budget().spent < Decimal("0.95"):  # fast-forward towards the ceiling instead of spending real-looking money
                self.edit_store(spent=str(min(self.budget().spent + Decimal("0.4"), Decimal("0.95"))))
        self.assertGreaterEqual(runs, 3)
        self.assertLess(runs, 40)
        self.assertLessEqual(self.budget().spent, Decimal("1.00"))
        self.assertIn("experiment_ceiling", self.text())

    def test_a_halt_about_money_or_the_account_stops_every_folder(self):
        factory = Factory(RaisingClient, error_factory=lambda kw: status_error(anthropic.AuthenticationError, 401))
        self.assertEqual(self.run_live("smoke", factory=factory), live.EXIT_NOT_PASSED)
        self.assertEqual(self.budget().halt, "api_authentication")
        spent = self.budget().spent
        for _ in range(2):
            other = Factory()
            self.assertEqual(self.run_live("smoke", folder=self.fresh_folder(), factory=other), live.EXIT_REFUSED)
            self.assertEqual(other.client.sent, 0)
        self.assertEqual(self.budget().spent, spent)
        self.assertIn("api_authentication", self.text())

    def test_a_local_failure_stays_in_its_folder_but_its_money_still_counts(self):
        self.assertEqual(self.run_live("smoke", factory=Factory(script={1: "truncated"})), live.EXIT_NOT_PASSED)
        self.assertEqual(self.ledger().halt, "gate_failed_smoke")
        self.assertEqual(self.budget().halt, "")  # not about money or the account
        spent = self.budget().spent
        self.assertGreater(spent, 0)
        self.assertEqual(self.run_live("smoke", folder=self.fresh_folder(), factory=Factory()), live.EXIT_OK, self.text())
        self.assertGreater(self.budget().spent, spent)

    def test_the_review_pause_is_experiment_wide_and_is_acknowledged_once(self):
        self.seed(spent=Decimal("0.598"), stages={"smoke": "passed"})
        self.assertEqual(self.run_live("pilot"), live.EXIT_NOT_PASSED)
        self.assertEqual(self.budget().halt, L.REVIEW)
        other = Factory()
        self.assertEqual(self.run_live("smoke", folder=self.fresh_folder(), factory=other), live.EXIT_REFUSED)
        self.assertEqual(other.client.sent, 0)
        self.assertEqual(self.run_live("smoke", folder=self.fresh_folder(), factory=Factory(), acknowledge_review=True),
                         live.EXIT_OK, self.text())
        self.assertEqual((self.budget().halt, self.budget().review_acknowledged), ("", True))
        self.assertEqual(self.run_live("pilot", factory=Factory()), live.EXIT_OK, self.text())  # the first folder resumes

    def test_the_reservation_is_written_to_the_experiment_budget_before_the_folder_and_before_the_request(self):
        seen = {}

        class Peek(RealShapedClient):
            def respond(inner, **kw):
                seen["store"] = json.loads(read_text(self.store_path()))["pending"]
                seen["folder"] = json.loads(read_text(os.path.join(self.out, "ledger.json")))["pending"]
                return super().respond(**kw)

        self.run_live("smoke", factory=Factory(Peek))
        self.assertEqual(seen["store"], seen["folder"])
        (topic_id, amount), = seen["store"].items()
        self.assertEqual(topic_id, SIX[0].id)
        self.assertGreater(Decimal(amount), Decimal("0.031"))
        self.assertEqual(self.budget().pending, {})

    def test_a_crash_in_flight_is_charged_in_full_everywhere_and_halts_every_folder(self):
        with mock.patch.object(runner.DesignStep, "apply", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_live("smoke")
        (reserved,) = self.budget().pending.values()  # still pending on disk: the process died
        self.assertGreater(Decimal(reserved), Decimal("0.031"))
        other = Factory()
        self.assertEqual(self.run_live("smoke", folder=self.fresh_folder(), factory=other), live.EXIT_REFUSED)
        self.assertEqual(other.client.sent, 0)
        self.assertEqual(self.budget().spent, Decimal(reserved))  # opened: the pending call was charged in full
        self.assertEqual((self.budget().halt, self.budget().pending), ("interrupted_call", {}))
        self.assertEqual(self.run_live("smoke", factory=Factory()), live.EXIT_REFUSED)  # and the folder it happened in

    def test_a_crash_between_the_two_settlements_leaves_the_folder_behind_not_ahead(self):
        self.assertEqual(self.run_live("smoke"), live.EXIT_OK)

        def settle_store_only(self_, topic_id, cost, outcome):
            self_.shared.settle(topic_id, cost)  # the store is settled, then the process dies before the folder is
            raise KeyboardInterrupt

        with mock.patch.object(L.ExperimentLedger, "settle", settle_store_only):
            with self.assertRaises(KeyboardInterrupt):
                self.run_live("pilot")
        spent = self.budget().spent
        # the folder still has its call pending; opening it must not charge that call a second time
        led = L.ExperimentLedger.open(self.out, mode=live.LIVE_MODE, shared=BS.BudgetStore.open(self.state))
        self.assertEqual((led.spent, led.pending), (spent, {}))
        self.assertEqual(self.budget().spent, spent)
        self.assertEqual(self.budget().halt, "interrupted_call")

    def test_a_folder_that_has_spent_more_than_the_budget_on_file_is_refused(self):
        self.assertEqual(self.run_live("smoke"), live.EXIT_OK)
        self.edit_store(spent="0")  # the budget file was restored from an older copy
        factory = Factory()
        self.assertEqual(self.run_live("pilot", factory=factory), live.EXIT_REFUSED)
        self.assertEqual(factory.client.sent, 0)
        self.assertIn("budget_inconsistent", self.text())

    def test_a_folder_from_a_different_budget_is_refused(self):
        self.assertEqual(self.run_live("smoke"), live.EXIT_OK)
        self.reset_budget()  # a different experiment id (the file was replaced)
        factory = Factory()
        self.assertEqual(self.run_live("pilot", factory=factory), live.EXIT_REFUSED)
        self.assertEqual(factory.client.sent, 0)
        self.assertIn("budget_inconsistent", self.text())

    def test_a_corrupt_budget_file_stops_everything_before_a_client_is_built(self):
        good = read_text(self.store_path())
        base = json.loads(good)
        for name, content in (("truncated", good[: len(good) // 2]), ("empty", ""), ("garbage", "\x00\x01"),
                              ("negative spent", json.dumps(dict(base, spent="-1"))),
                              ("ceiling raised", json.dumps(dict(base, ceiling="9"))),
                              ("two pending", json.dumps(dict(base, pending={"a": "1", "b": "1"})))):
            with self.subTest(case=name):
                with open(self.store_path(), "w", encoding="utf-8") as fh:
                    fh.write(content)
                factory = Factory()
                self.assertEqual(self.run_live("smoke", factory=factory), live.EXIT_REFUSED)
                self.assertEqual(factory.calls, [])
                self.assertIn("budget_unreadable", self.lines[-1])
        self.assertFalse(os.path.exists(os.path.join(self.out, "ledger.json")))

    def test_the_budget_file_never_holds_the_key_and_a_planted_key_is_found(self):
        self.assertEqual(self.run_live("smoke"), live.EXIT_OK)
        self.assertNotIn(EVAL_KEY, read_text(self.store_path()))
        with open(os.path.join(self.state, "note.txt"), "w") as fh:
            fh.write(EVAL_KEY)
        self.assertEqual(live._scan(self.out, self.state, EVAL_KEY), [os.path.join("(budget)", "note.txt")])
        self.lines.clear()
        self.assertEqual(self.run_live("pilot"), live.EXIT_LEAK)
        self.assertIn("(budget)", self.text())
        self.assertNotIn(EVAL_KEY, self.text())

    def test_the_output_folder_cannot_be_or_contain_the_budget_folder(self):
        for out in (self.state, os.path.join(self.state, "sub"), self.tmp):
            factory = Factory()
            self.assertEqual(self.run_live("smoke", folder=out, factory=factory), live.EXIT_UNSAFE, out)
            self.assertEqual(factory.calls, [])
            self.assertIn("bad_output", self.text())

    def test_the_budget_location_cannot_be_chosen_from_the_command_line(self):
        parser = cli.build_parser()
        for argv in (["live", "--stage", "smoke", "--state", "x"], ["live", "--stage", "smoke", "--budget-file", "x"],
                     ["live-init", "--state", "x"], ["live-init", "--out", "x"]):
            with self.assertRaises(SystemExit, msg=argv):
                with mock.patch("sys.stderr", io.StringIO()):
                    parser.parse_args(argv)
        src = read_text(os.path.join(PKG, "live.py"))
        self.assertIn('STATE_DIR = os.path.join(B.ROOT, "preview", "p13-1b2c-eval", "_state")', src)

    def test_the_ledgers_of_offline_runs_are_what_they_always_were(self):
        exp = self.experiment()
        exp.run_stage("smoke")
        raw = json.loads(read_text(os.path.join(exp.folder, "ledger.json")))
        self.assertEqual(set(raw), {"schema", "mode", "ceiling", "review_at", "spent", "pending", "topics", "stages", "halt",
                                    "review_acknowledged", "calls"})


class LiveInitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evalinit-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "_state")
        self.lines: list[str] = []

    def test_init_creates_the_budget_once_and_never_resets_it(self):
        self.assertEqual(live.init(say=self.lines.append, state_dir=self.state), live.EXIT_OK)
        self.assertIn("ceiling $1.000000 across all output folders", self.lines[0])
        first = read_text(os.path.join(self.state, BS.STORE_FILE))
        self.assertEqual(live.init(say=self.lines.append, state_dir=self.state), live.EXIT_REFUSED)
        self.assertIn("budget_exists", self.lines[-1])
        self.assertEqual(read_text(os.path.join(self.state, BS.STORE_FILE)), first)

    def test_init_refuses_when_live_folders_exist_without_a_budget(self):
        os.makedirs(os.path.join(self.tmp, "live"))
        with open(os.path.join(self.tmp, "live", L.LEDGER_FILE), "w") as fh:
            json.dump({"mode": "live"}, fh)
        self.assertEqual(live.init(say=self.lines.append, state_dir=self.state), live.EXIT_REFUSED)
        self.assertIn("budget_lost", self.lines[-1])
        self.assertFalse(os.path.exists(os.path.join(self.state, BS.STORE_FILE)))

    def test_init_only_writes_under_preview_or_temp(self):
        target = os.path.join(ROOT, "docs", "_state")
        self.assertEqual(live.init(say=self.lines.append, state_dir=target), live.EXIT_UNSAFE)
        self.assertFalse(os.path.exists(target))

    def test_the_cli_command_needs_no_key_and_sends_nothing(self):
        with mock.patch.object(live, "STATE_DIR", self.state), mock.patch("sys.stdout", io.StringIO()) as buf:
            code = cli.main(["live-init"], {"PATH": "x"})
        self.assertEqual(code, 0)
        self.assertIn("experiment budget created", buf.getvalue())
        with mock.patch.object(live, "STATE_DIR", self.state), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["live-init"], {"PATH": "x"}), live.EXIT_REFUSED)
            self.assertEqual(cli.main(["live-init"], {"PATH": "x", "CI": "1"}), 3)


# ----- The pinned effort ---------------------------------------------------------------------------------------------

class PinnedEffortTests(LiveBase):
    def requested_efforts(self, client) -> list[str]:
        return [request["output_config"]["effort"] for _opts, request in client.scoped_requests]

    def test_the_first_live_execution_pins_the_effort_in_the_budget_and_the_folder_ledger(self):
        self.assertEqual(self.run_live("smoke", effort="medium"), live.EXIT_OK, self.text())
        self.assertEqual(self.budget().effort, "medium")
        self.assertEqual(json.loads(read_text(os.path.join(self.out, "ledger.json")))["effort"], "medium")
        self.assertEqual(self.requested_efforts(self.factory.client), ["medium"])
        self.assertIn("effort medium", self.text())

    def test_the_default_is_low_when_nothing_is_pinned_and_nothing_is_said(self):
        self.assertEqual(self.run_live("smoke", effort=None), live.EXIT_OK)
        self.assertEqual(self.budget().effort, "low")
        self.assertEqual(self.requested_efforts(self.factory.client), ["low"])

    def test_low_then_high_is_refused_before_anything_is_built_or_sent(self):
        self.assertEqual(self.run_live("smoke", effort="low"), live.EXIT_OK)
        spent = self.budget().spent
        factory = Factory()
        self.assertEqual(self.run_live("pilot", effort="high", factory=factory), live.EXIT_REFUSED)
        self.assertEqual(factory.calls, [])
        self.assertIn("effort_mismatch", self.text())
        self.assertIn("'low'", self.text())
        self.assertEqual((self.budget().effort, self.budget().spent), ("low", spent))
        self.assertEqual(self.ledger().stages, {"smoke": "passed"})  # the pilot did not even start

    def test_high_then_low_is_refused_too(self):
        self.assertEqual(self.run_live("smoke", effort="high"), live.EXIT_OK, self.text())
        factory = Factory()
        self.assertEqual(self.run_live("pilot", effort="low", factory=factory), live.EXIT_REFUSED)
        self.assertEqual(factory.calls, [])
        self.assertEqual(self.budget().effort, "high")
        self.assertIn("effort_mismatch", self.text())

    def test_medium_cannot_replace_either(self):
        self.assertEqual(self.run_live("smoke", effort="low"), live.EXIT_OK)
        self.assertEqual(self.run_live("pilot", effort="medium", factory=Factory()), live.EXIT_REFUSED)

    def test_leaving_the_effort_out_continues_at_the_pinned_one(self):
        self.assertEqual(self.run_live("smoke", effort="high"), live.EXIT_OK)
        self.assertEqual(self.run_live("pilot", effort=None), live.EXIT_OK, self.text())
        self.assertEqual(self.requested_efforts(self.factory.client), ["high"] * 4)
        self.assertEqual(self.run_live("main", effort="high"), live.EXIT_OK, self.text())

    def test_the_effort_cannot_be_changed_by_using_another_output_folder(self):
        self.assertEqual(self.run_live("smoke", effort="low"), live.EXIT_OK)
        factory = Factory()
        self.assertEqual(self.run_live("smoke", effort="high", folder=self.fresh_folder(), factory=factory), live.EXIT_REFUSED)
        self.assertEqual(factory.calls, [])
        self.assertEqual(self.run_live("smoke", effort="low", folder=self.fresh_folder(), factory=Factory()), live.EXIT_OK)

    def test_the_cli_option_cannot_override_the_pin_either(self):
        self.assertEqual(self.run_live("smoke", effort="low"), live.EXIT_OK)
        buf = io.StringIO()
        with mock.patch.object(live, "build_client", side_effect=AssertionError("a client was built")), \
                mock.patch("sys.stdout", buf):
            code = cli.main(["live", "--stage", "pilot", "--effort", "high", "--confirm-spend", "--out", self.out], GOOD_ENV)
        self.assertEqual(code, live.EXIT_REFUSED)
        self.assertIn("effort_mismatch", buf.getvalue())

    def test_a_folder_run_at_another_effort_than_the_budget_is_refused(self):
        self.assertEqual(self.run_live("smoke", effort="low"), live.EXIT_OK)
        path = os.path.join(self.out, "ledger.json")
        raw = json.loads(read_text(path))
        raw["effort"] = "high"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)
        factory = Factory()
        self.assertEqual(self.run_live("pilot", effort="low", factory=factory), live.EXIT_REFUSED)
        self.assertEqual(factory.client.sent, 0)
        self.assertIn("budget_inconsistent", self.text())

    def test_an_invalid_effort_is_refused_by_the_experiment(self):
        factory = Factory()
        self.assertEqual(self.run_live("smoke", effort="extreme", factory=factory), live.EXIT_REFUSED)
        self.assertEqual(factory.client.sent, 0)
        self.assertEqual(self.budget().effort, "")


# ----- The real Anthropic SDK over a mock HTTP transport -------------------------------------------------------------

def message_body(request, *, input_tokens=1500, output_tokens=260) -> dict:
    """A valid Messages API reply for this request (a design picked from the Director's own catalogue, as the simulator does)."""
    body = json.loads(request.content)
    payload = json.loads(body["messages"][0]["content"])
    text = json.dumps(SIM.choose(payload, payload["post"]["title"] + str(len(payload["recent_designs"]))))
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens}}


def error_response(status: int, kind: str) -> httpx2.Response:
    return httpx2.Response(status, headers={"request-id": "req_test"},
                           json={"type": "error", "error": {"type": kind, "message": "simulated"}})


class Wire:
    """A mock HTTP transport: records every request the real SDK makes and answers with `respond(request)`."""

    def __init__(self, respond=None):
        self.requests: list = []
        self.respond = respond or (lambda request: httpx2.Response(200, json=message_body(request)))

    def handler(self, request):
        self.requests.append(request)
        return self.respond(request)

    def factory(self, **overrides):
        """Stands in for `anthropic.Anthropic`: the REAL class, with a mock transport instead of a network."""
        def make(**kw):
            kw = {**kw, **overrides}
            return anthropic.Anthropic(http_client=httpx2.Client(transport=httpx2.MockTransport(self.handler)), **kw)
        return make


REAL_ANTHROPIC = anthropic.Anthropic  # captured at import, before any test replaces it with a refusal


class RealClientBase(LiveBase):
    def setUp(self):
        super().setUp()  # sockets and DNS stay blocked; only the "no real client" refusal is lifted for these tests
        patcher = mock.patch.object(anthropic, "Anthropic", REAL_ANTHROPIC)
        patcher.start()
        self.addCleanup(patcher.stop)


class RealSDKTransportTests(RealClientBase):
    """The actual Anthropic SDK and httpx, with the network replaced by httpx.MockTransport."""

    def test_a_stage_makes_exactly_one_request_to_the_expected_host_with_the_dedicated_key_only(self):
        wire = Wire()
        poison = {"ANTHROPIC_" + "API_KEY": PROD_KEY, "ANTHROPIC_AUTH_TOKEN": "tok-from-env"}
        with mock.patch.dict(os.environ, poison):
            code = self.run_live("smoke", factory=wire.factory())
        self.assertEqual(code, live.EXIT_OK, self.text())
        (request,) = wire.requests
        self.assertEqual((request.url.scheme, request.url.host, request.url.path),
                         ("https", "api.anthropic.com", "/v1/messages"))
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.headers["authorization"], f"Bearer {EVAL_KEY}")  # this SDK version sends the key as a bearer
        self.assertNotIn("x-api-key", request.headers)
        for name, value in request.headers.items():
            self.assertNotIn(PROD_KEY, value, name)
            self.assertNotIn("tok-from-env", value, name)
        body = json.loads(request.content)
        self.assertEqual((body["model"], body["max_tokens"]), ("claude-sonnet-5-5", 2000))
        self.assertEqual(body["output_config"]["effort"], "low")
        self.assertEqual(self.budget().calls, 1)
        self.assertGreater(self.budget().spent, 0)
        self.assertLess(self.budget().spent, Decimal("0.0321"))  # settled from the reported usage, not the reservation

    def test_every_stage_sends_one_request_per_draft_and_never_two(self):
        wire = Wire()
        for stage in ("smoke", "pilot", "main"):
            self.assertEqual(self.run_live(stage, factory=wire.factory()), live.EXIT_OK, self.text())
        self.assertEqual(len(wire.requests), 6)
        self.assertEqual({r.url.host for r in wire.requests}, {"api.anthropic.com"})
        self.assertEqual({r.headers["authorization"] for r in wire.requests}, {f"Bearer {EVAL_KEY}"})
        titles = [json.loads(json.loads(r.content)["messages"][0]["content"])["post"]["title"] for r in wire.requests]
        self.assertEqual(len(set(titles)), 6)

    def test_the_audited_client_sends_through_a_scoped_copy_with_no_retries(self):
        wire = Wire()
        client = live.build_client(EVAL_KEY, wire.factory())
        self.assertIsInstance(client, anthropic.Anthropic)
        self.assertEqual(client.max_retries, 0)
        audit = SIM.AuditedSDK(client, model=BG.DEFAULT_MODEL, effort="low", max_output_tokens=2000, timeout_seconds=30)
        audit.with_options(max_retries=0, timeout=anthropic.Timeout(30.0, connect=5.0))
        scoped = audit._scoped
        self.assertIsInstance(scoped, anthropic.Anthropic)
        self.assertIsNot(scoped, client)
        self.assertEqual(scoped.max_retries, 0)
        self.assertEqual(scoped.api_key, EVAL_KEY)
        self.assertEqual((scoped.timeout.read, scoped.timeout.connect), (30.0, 5.0))

    def test_a_base_client_that_would_retry_is_still_sent_through_the_no_retry_copy(self):
        """The bug the audit fix closes: the original client keeps the SDK default of 2 retries; only the copy has 0."""
        wire = Wire(lambda request: error_response(529, "overloaded_error"))

        def retrying_factory(**kw):  # ignores max_retries: a client with the SDK default of 2
            return anthropic.Anthropic(api_key=kw["api_key"], base_url=kw["base_url"],
                                       http_client=httpx2.Client(transport=httpx2.MockTransport(wire.handler)))

        with mock.patch("time.sleep"):
            self.assertEqual(self.run_live("smoke", factory=retrying_factory), live.EXIT_NOT_PASSED, self.text())
        self.assertEqual(len(wire.requests), 1)

    def test_the_control_without_the_fix_would_have_retried(self):
        """Proves the one-request tests can fail: the same wire, a default client called directly, retries twice."""
        wire = Wire(lambda request: error_response(529, "overloaded_error"))
        client = anthropic.Anthropic(api_key=EVAL_KEY, http_client=httpx2.Client(transport=httpx2.MockTransport(wire.handler)))
        with mock.patch("time.sleep"):
            with self.assertRaises(anthropic.APIStatusError):
                client.messages.create(model="m", max_tokens=1, messages=[{"role": "user", "content": "x"}])
        self.assertEqual(len(wire.requests), 3)  # one try and the SDK's two retries

    def test_a_server_error_is_sent_exactly_once_and_never_retried(self):
        for status, kind in ((500, "api_error"), (502, "api_error"), (503, "api_error"), (529, "overloaded_error")):
            with self.subTest(status=status):
                self.reset_budget()
                wire = Wire(lambda request, s=status, k=kind: error_response(s, k))
                folder = self.fresh_folder()
                with mock.patch("time.sleep") as slept:
                    code = self.run_live("smoke", folder=folder, factory=wire.factory())
                self.assertEqual(code, live.EXIT_NOT_PASSED, self.text())
                self.assertEqual(len(wire.requests), 1)
                slept.assert_not_called()  # no back-off either
                (rec,) = [r for r in records.load(folder) if r.arm == "B"]
                self.assertTrue(rec.call_made)
                self.assertGreater(Decimal(rec.cost_usd), Decimal("0.031"))  # charged at the full reservation
                self.assertEqual(rec.source, "rules")  # the card fell back to the rule-based design

    def test_rate_limit_authentication_permission_and_billing_halt_after_one_request(self):
        cases = ((429, "rate_limit_error", "api_rate_limited"), (401, "authentication_error", "api_authentication"),
                 (403, "permission_error", "api_permission"), (402, "billing_error", "api_billing"))
        for status, kind, halt in cases:
            with self.subTest(status=status):
                self.reset_budget()
                wire = Wire(lambda request, s=status, k=kind: error_response(s, k))
                with mock.patch("time.sleep"):
                    self.assertEqual(self.run_live("smoke", folder=self.fresh_folder(), factory=wire.factory()),
                                     live.EXIT_NOT_PASSED)
                self.assertEqual(len(wire.requests), 1)
                self.assertEqual(self.budget().halt, halt)
                again = Wire()
                self.assertEqual(self.run_live("smoke", folder=self.fresh_folder(), factory=again.factory()), live.EXIT_REFUSED)
                self.assertEqual(again.requests, [])

    def test_a_truncated_reply_from_the_real_sdk_fails_the_smoke_gate(self):
        def truncated(request):
            body = message_body(request, output_tokens=2000)
            body["stop_reason"] = "max_tokens"
            return httpx2.Response(200, json=body)

        wire = Wire(truncated)
        self.assertEqual(self.run_live("smoke", factory=wire.factory()), live.EXIT_NOT_PASSED)
        self.assertEqual(len(wire.requests), 1)
        self.assertIn("stop_reason is max_tokens", self.text())

    def test_a_reply_without_usage_is_charged_in_full_and_halts(self):
        def no_usage(request):
            body = message_body(request)
            del body["usage"]
            return httpx2.Response(200, json=body)

        wire = Wire(no_usage)
        self.assertEqual(self.run_live("smoke", factory=wire.factory()), live.EXIT_NOT_PASSED)
        self.assertEqual(len(wire.requests), 1)
        self.assertEqual(self.budget().halt, "missing_usage")
        self.assertGreater(self.budget().spent, Decimal("0.031"))

    # -- timeouts
    def test_a_transport_timeout_is_one_request_charged_in_full(self):
        def times_out(request):
            raise httpx2.ReadTimeout("read timed out", request=request)

        wire = Wire(times_out)
        with mock.patch("time.sleep") as slept:
            self.assertEqual(self.run_live("smoke", factory=wire.factory()), live.EXIT_NOT_PASSED, self.text())
        self.assertEqual(len(wire.requests), 1)
        slept.assert_not_called()
        (rec,) = [r for r in records.load(self.out) if r.arm == "B"]
        self.assertEqual(rec.outcome, "timeout")
        self.assertGreater(Decimal(rec.cost_usd), Decimal("0.031"))
        self.assertGreater(self.budget().spent, Decimal("0.031"))

    def test_a_request_that_never_answers_is_abandoned_at_the_deadline_and_charged_in_full(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def hangs(request):
            release.wait(30)  # the hung connection; the test releases it at the end
            return httpx2.Response(200, json=message_body(request))

        wire = Wire(hangs)
        original = AC._run_with_deadline
        asked = []

        def quick_deadline(call, seconds):
            asked.append(seconds)
            return original(call, 0.3)  # the same function, with a deadline short enough to test

        with mock.patch.object(AC, "_run_with_deadline", quick_deadline):
            code = self.run_live("smoke", factory=wire.factory())
        self.assertEqual(asked, [30.0])  # production asks for the 30 s deadline
        self.assertEqual(code, live.EXIT_NOT_PASSED, self.text())
        self.assertEqual(len(wire.requests), 1)  # no second request for the same draft
        (rec,) = [r for r in records.load(self.out) if r.arm == "B"]
        self.assertEqual(rec.outcome, "timeout")
        self.assertGreater(Decimal(rec.cost_usd), Decimal("0.031"))
        self.assertGreater(self.budget().spent, Decimal("0.031"))
        self.assertEqual(self.budget().pending, {})

    def test_the_30_second_timeout_and_5_second_connect_are_on_the_real_scoped_request(self):
        seen = []
        original = anthropic.Anthropic.with_options

        def spy(self_, **kw):
            seen.append(kw)
            return original(self_, **kw)

        wire = Wire()
        with mock.patch.object(anthropic.Anthropic, "with_options", spy):
            self.assertEqual(self.run_live("smoke", factory=wire.factory()), live.EXIT_OK)
        (kw,) = seen
        self.assertEqual((kw["max_retries"], kw["timeout"].read, kw["timeout"].connect, kw["timeout"].write),
                         (0, 30.0, 5.0, 30.0))


# ----- Secrets on the error paths ------------------------------------------------------------------------------------

class ErrorPathSecretTests(RealClientBase):
    def assert_nowhere(self, secret=EVAL_KEY):
        for folder in (self.out, self.state):
            self.assertNotIn(secret, all_text(folder))
        self.assertNotIn(secret, self.text())
        self.assertNotIn(secret[8:], self.text())

    def test_an_unexpected_error_while_building_the_client_prints_only_its_type(self):
        def broken(**kw):
            raise RuntimeError(f"cannot build with {kw['api_key']}")

        self.assertEqual(self.run_live("smoke", factory=broken), live.EXIT_UNEXPECTED)
        self.assertIn("RuntimeError", self.text())
        self.assert_nowhere()

    def test_an_unexpected_error_inside_a_stage_prints_only_its_type_and_leaves_no_key(self):
        with mock.patch.object(runner.Experiment, "run_stage", side_effect=ValueError(f"oops {EVAL_KEY} {PROD_KEY}")):
            self.assertEqual(self.run_live("smoke"), live.EXIT_UNEXPECTED)
        self.assertIn("ValueError", self.text())
        self.assertNotIn("oops", self.text())
        self.assert_nowhere()
        self.assert_nowhere(PROD_KEY)

    def test_a_key_written_by_a_failing_stage_is_found_on_the_error_path_too(self):
        def writes_then_fails(self_, stage):
            with open(os.path.join(self_.folder, "debug.txt"), "w") as fh:
                fh.write("leaked " + EVAL_KEY)
            raise ValueError("boom")

        with mock.patch.object(runner.Experiment, "run_stage", writes_then_fails):
            self.assertEqual(self.run_live("smoke"), live.EXIT_LEAK)
        self.assertIn("SECURITY", self.text())
        self.assertIn("debug.txt", self.text())
        self.assertNotIn(EVAL_KEY, self.text())

    def test_a_transport_error_that_quotes_the_key_reaches_no_record_ledger_budget_or_line(self):
        def quotes_key(request):
            raise RuntimeError(f"connection problem, key was {EVAL_KEY}, header {request.headers['authorization']}")

        wire = Wire(quotes_key)
        with mock.patch("time.sleep"):
            code = self.run_live("smoke", factory=wire.factory())
        self.assertEqual(code, live.EXIT_NOT_PASSED, self.text())
        self.assertEqual(len(wire.requests), 1)
        self.assert_nowhere()

    def test_an_error_body_that_echoes_the_key_reaches_nothing(self):
        wire = Wire(lambda request: httpx2.Response(
            401, headers={"request-id": "req_x"},
            json={"type": "error", "error": {"type": "authentication_error", "message": f"invalid key {EVAL_KEY}"}}))
        self.assertEqual(self.run_live("smoke", factory=wire.factory()), live.EXIT_NOT_PASSED)
        self.assert_nowhere()

    def test_store_errors_never_echo_what_they_read(self):
        with open(self.store_path(), "w", encoding="utf-8") as fh:
            fh.write(f'{{"spent": "{EVAL_KEY}"}}')
        self.assertEqual(self.run_live("smoke"), live.EXIT_REFUSED)
        self.assertNotIn(EVAL_KEY, self.text())
        self.assertEqual(self.factory.calls, [])

    def test_a_key_shaped_string_in_any_printed_line_is_redacted(self):
        with mock.patch.object(live, "_call_lines", lambda *a, **k: [f"x {PROD_KEY} y sk-ant-api03-ZZZZZZZZZZZZZZZZZZZZZZZZ"]):
            self.run_live("smoke")
        self.assertNotIn("PRODKEY", self.text())
        self.assertNotIn("ZZZZZZZZ", self.text())


# ----- live-check ----------------------------------------------------------------------------------------------------

class LiveCheckRefusalTests(LiveBase):
    def check(self, env=None):
        lines: list[str] = []
        code = live.check(GOOD_ENV if env is None else env, say=lines.append)
        return code, "\n".join(lines)

    def snapshot(self) -> dict:
        files = {}
        for root, _d, names in os.walk(self.state):
            for name in names:
                if name == LOCK_FILE:  # the lock file is not data: live-check may create it (empty, never any budget content)
                    continue
                with open(os.path.join(root, name), "rb") as fh:
                    files[os.path.join(root, name)] = fh.read()
        return files

    def test_a_ready_terminal_is_reported_with_the_budget_and_nothing_is_changed(self):
        before = self.snapshot()
        code, out = self.check()
        self.assertEqual(code, live.EXIT_OK)
        self.assertIn("spent $0.000000 of $1.000000", out)
        self.assertIn("effort not pinned yet", out)
        self.assertNotIn(EVAL_KEY, out)
        self.assertEqual(self.snapshot(), before)

    def test_it_reports_what_has_been_spent_and_the_pinned_effort(self):
        self.run_live("smoke", effort="medium")
        code, out = self.check()
        self.assertEqual(code, live.EXIT_OK)
        self.assertIn("effort medium", out)
        self.assertRegex(out, r"spent \$0\.00[1-9]")

    def test_each_refusal_says_not_ready_and_changes_nothing(self):
        refusals = [({}, "missing_key"), ({"ANTHROPIC_EVAL_API_KEY": "  "}, "missing_key"),
                    ({"ANTHROPIC_EVAL_API_KEY": "nope"}, "invalid_key"), ({SpyEnv.FORBIDDEN: PROD_KEY}, "missing_key")]
        refusals += [({**GOOD_ENV, name: "https://elsewhere.example/x"}, name) for name in live.REFUSED_ENV]
        before = self.snapshot()
        for env, word in refusals:
            with self.subTest(word=word):
                code, out = self.check(env)
                self.assertEqual(code, live.EXIT_UNSAFE)
                self.assertIn("NOT ready", out)
                self.assertIn(word, out)
                self.assertNotIn(PROD_KEY, out)
                self.assertNotIn("example/x", out)
        self.assertEqual(self.snapshot(), before)

    def test_a_missing_or_corrupt_budget_makes_it_not_ready(self):
        with open(self.store_path(), "w", encoding="utf-8") as fh:
            fh.write("{ broken")
        code, out = self.check()
        self.assertEqual(code, live.EXIT_REFUSED)
        self.assertIn("budget_unreadable", out)
        self.assertIn("NOT ready", out)
        os.remove(self.store_path())
        code, out = self.check()
        self.assertEqual(code, live.EXIT_REFUSED)
        self.assertIn("budget_missing", out)
        self.assertIn("live-init", out)
        self.assertFalse(os.path.exists(self.store_path()))

    def test_a_call_that_was_left_pending_is_reported_not_charged(self):
        self.store.reserve("T01", Decimal("0.0321"))
        before = self.snapshot()
        code, out = self.check()
        self.assertEqual(code, live.EXIT_OK)
        self.assertIn("a call was in flight", out)
        self.assertEqual(self.snapshot(), before)

    def test_through_the_command_line_the_unsafe_environments_are_refused(self):
        for extra in ({"TELEGRAM_BOT_TOKEN": "1"}, {"CI": "true"}, {"GITHUB_ACTIONS": "true"}, {"HTTP_PROXY": "p"}):
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                code = cli.main(["live-check"], {**GOOD_ENV, **extra})
            self.assertEqual(code, 3, extra)
            self.assertNotIn(EVAL_KEY, buf.getvalue())


# ----- Budget exhaustion across the stages ---------------------------------------------------------------------------

class ExhaustionAcrossStagesTests(LiveBase):
    def test_a_stage_that_cannot_fit_its_first_reservation_sends_nothing_and_blocks_the_rest(self):
        self.seed(spent=Decimal("0.99"), stages={"smoke": "passed"}, review_acknowledged=True)
        factory = Factory()
        self.assertEqual(self.run_live("pilot", factory=factory), live.EXIT_NOT_PASSED)
        self.assertEqual(factory.client.sent, 0)
        self.assertEqual(self.ledger().stages, {"smoke": "passed", "pilot": "failed"})
        self.assertEqual(self.budget().halt, "experiment_ceiling")
        self.assertEqual(self.run_live("main", factory=Factory()), live.EXIT_REFUSED)
        self.assertEqual(self.budget().spent, Decimal("0.99"))
        refused = [r for r in records.load(self.out) if r.arm == "B" and r.outcome == "not_sent"]
        self.assertEqual(len(refused), 1)

    def test_a_stage_runs_until_the_budget_is_gone_and_then_stops_mid_stage(self):
        self.seed(spent=Decimal("0.9675"), stages={"smoke": "passed"}, review_acknowledged=True)
        factory = Factory()
        self.assertEqual(self.run_live("pilot", factory=factory), live.EXIT_NOT_PASSED, self.text())
        self.assertEqual(factory.client.sent, 1)  # one call fitted; the next reservation did not
        self.assertEqual(self.budget().halt, "experiment_ceiling")
        self.assertLessEqual(self.budget().spent, Decimal("1.00"))
        self.assertEqual(self.ledger().stages["pilot"], "failed")
        self.assertEqual(self.run_live("main", factory=Factory()), live.EXIT_REFUSED)

    def test_the_whole_experiment_fits_under_the_ceiling_with_worst_case_reservations(self):
        total = Decimal(0)
        for stage in ("smoke", "pilot", "main"):
            total += live.stage_worst_case(stage, "low", runner.TOPICS)[1]
        self.assertLess(total, Decimal("1.00"))  # all 30 topics, every call at its worst case
        self.assertGreater(total, Decimal("0.90"))

    def test_the_pause_comes_before_the_ceiling_in_a_clean_experiment(self):
        self.seed(spent=Decimal("0.598"), stages={"smoke": "passed"})
        self.assertEqual(self.run_live("pilot"), live.EXIT_NOT_PASSED)
        self.assertEqual(self.budget().halt, L.REVIEW)
        self.assertLess(self.budget().spent, Decimal("0.64"))  # at most one call over the line


if __name__ == "__main__":
    unittest.main()
