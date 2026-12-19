"""The Director's price allowlist and conservative budget (P1.3-1b-2a). Pure arithmetic and bookkeeping: no network, no
SDK, no client of any kind."""
import ast
import json
import os
import unittest
from decimal import Decimal
from types import SimpleNamespace

from autopost.design import budget as B
from autopost.design import director as D
from autopost.design.samples import SYNTHETIC
from autopost.design.spec import Content
from autopost import brand

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = "claude-sonnet-5-5"


def source() -> str:
    with open(os.path.join(ROOT, "autopost", "design", "budget.py"), encoding="utf-8") as fh:
        return fh.read()


def reserve(m: B.BudgetManager, *, draft="d1", model=MODEL, system="sys", user="user", schema=None, max_tokens=2000):
    return m.reserve(model=model, system=system, user=user, schema={"type": "object"} if schema is None else schema,
                     max_tokens=max_tokens, draft_key=draft)


def refused(case: unittest.TestCase, code: str, **kw):
    m = kw.pop("manager", None) or B.BudgetManager()
    with case.assertRaises(B.BudgetError) as ctx:
        reserve(m, **kw)
    case.assertEqual(ctx.exception.code, code)
    return m


class PriceTests(unittest.TestCase):
    def test_only_verified_models_are_priced_and_the_numbers_are_the_documented_ones(self):
        self.assertEqual(list(B.PRICES), [MODEL])
        price = B.PRICES[MODEL]
        self.assertEqual((price.input_per_mtok, price.output_per_mtok), (Decimal("2"), Decimal("10")))
        self.assertEqual(B.DEFAULT_MODEL, MODEL)
        self.assertTrue(B.PRICES_SOURCE.startswith("https://platform.claude.com/"))
        self.assertEqual(B.PRICES_VERIFIED, "2026-12-18")

    def test_cost_is_exact_decimal_arithmetic(self):
        price = B.PRICES[MODEL]
        self.assertEqual(price.cost(1_000_000, 0), Decimal("2"))
        self.assertEqual(price.cost(0, 1_000_000), Decimal("10"))
        self.assertEqual(price.cost(2000, 300), Decimal("0.007"))
        self.assertIsInstance(price.cost(1, 1), Decimal)

    def test_unknown_models_are_refused_never_guessed(self):
        for model in (None, "", "claude-opus-5-5", "claude-haiku-5-5", "claude-sonnet-5-5-x", "CLAUDE-SONNET-5-5",
                      " claude-sonnet-5-5", "gpt-5", 55):
            refused(self, "unknown_model", model=model)


class InputBoundTests(unittest.TestCase):
    def test_the_whole_request_is_counted_not_just_the_user_payload(self):
        base = B.input_token_bound("", "", {})
        self.assertEqual(base, 2 + B.REQUEST_OVERHEAD_TOKENS)  # "{}" is the schema text
        self.assertEqual(B.input_token_bound("a" * 100, "", {}), base + 100)  # system prompt
        self.assertEqual(B.input_token_bound("", "b" * 250, {}), base + 250)  # user prompt
        schema = {"type": "object", "properties": {"x": {"enum": ["alpha", "beta"]}}}
        self.assertEqual(B.input_token_bound("", "", schema),
                         len(json.dumps(schema).encode()) + B.REQUEST_OVERHEAD_TOKENS)  # the schema

    def test_bytes_not_characters_are_counted(self):
        self.assertEqual(B.input_token_bound("é" * 10, "", {}), B.input_token_bound("e" * 20, "", {}))
        self.assertGreater(B.input_token_bound("日本語", "", {}), B.input_token_bound("abc", "", {}))

    def test_an_unserialisable_schema_is_refused(self):
        refused(self, "input_too_large", schema={"x": object()})

    def test_a_real_director_request_fits_the_default_bound_and_the_documented_worst_case(self):
        worst = 0
        rec = [{"archetype": "steps", "variant": "list", "palette": "graphite", "background": "glow", "scale": "balanced"}] * 6
        for s in SYNTHETIC:
            c = Content.from_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=brand.TELEGRAM_HANDLE,
                                  try_it=s["try_it"])
            cfg = D.DirectorConfig(model=MODEL, max_tokens=2000)
            req = D.build_request(D.build_input(c, recent=rec, rejected=rec, config=cfg), cfg)
            worst = max(worst, B.input_token_bound(req.system, req.user, req.schema))
        self.assertLessEqual(worst, B.BudgetLimits().max_input_tokens)
        self.assertLess(worst, 8_000)
        self.assertLessEqual(B.PRICES[MODEL].cost(8_000, 2_000), Decimal("0.036"))


class ReservationTests(unittest.TestCase):
    def test_the_full_output_allowance_is_reserved_before_the_call(self):
        m = B.BudgetManager()
        r = reserve(m, max_tokens=2000)
        floor = B.PRICES[MODEL].cost(0, 2000)
        self.assertEqual(floor, Decimal("0.02"))
        self.assertGreater(r.amount, floor)  # the input bound is on top
        self.assertEqual(r.amount, B.PRICES[MODEL].cost(r.input_bound, 2000))
        self.assertEqual(m.reserved, r.amount)
        self.assertEqual(m.spent, Decimal(0))
        self.assertEqual(m.calls, 1)

    def test_output_above_the_limit_or_nonsense_is_refused(self):
        for tokens in (2001, 0, -1, 10**9, 1.5, True, "2000", None):
            refused(self, "output_limit", max_tokens=tokens)

    def test_oversized_input_is_refused_before_any_spend(self):
        m = refused(self, "input_too_large", user="x" * 9000)
        self.assertEqual((m.reserved, m.spent, m.calls), (Decimal(0), Decimal(0), 0))

    def test_the_defaults_are_the_documented_ones(self):
        d = B.BudgetLimits()
        self.assertEqual((d.max_calls_per_draft, d.max_calls_per_run, d.max_output_tokens, d.max_run_spend,
                          d.timeout_seconds, d.max_input_tokens), (1, 4, 2000, Decimal("0.15"), 30, 8000))

    def test_one_call_per_draft_and_four_per_run(self):
        m = B.BudgetManager()
        r = reserve(m, draft="a")
        refused(self, "call_limit_draft", manager=m, draft="a")
        m.settle(r, B.Usage(2000, 300))
        refused(self, "call_limit_draft", manager=m, draft="a")  # settling does not give the draft another call
        for i in range(3):
            m.settle(reserve(m, draft=f"b{i}"), B.Usage(2000, 300))
        self.assertEqual(m.calls, 4)
        refused(self, "call_limit_run", manager=m, draft="new")

    def test_four_worst_case_calls_fit_in_the_default_run_budget_but_not_a_fifth(self):
        m = B.BudgetManager()
        worst = B.PRICES[MODEL].cost(8_000, 2_000)  # $0.036
        for i in range(4):
            r = reserve(m, draft=f"d{i}", user="u" * 6000)
            self.assertLessEqual(r.amount, worst + Decimal("0.001"))
        self.assertLessEqual(m.reserved, Decimal("0.15"))
        refused(self, "call_limit_run", manager=m, draft="d4", user="u" * 6000)  # the call cap is now 4 as well
        self.assertGreater(m.reserved + B.PRICES[MODEL].cost(8_000, 2_000), Decimal("0.15"))  # and it would not fit in money either

    def test_a_reservation_blocks_a_second_call_until_it_is_settled(self):
        m = B.BudgetManager(B.BudgetLimits(max_run_spend=Decimal("0.05"), max_calls_per_run=4))
        first = reserve(m, draft="a", user="u" * 6000)
        refused(self, "spend_limit", manager=m, draft="b", user="u" * 6000)
        m.settle(first, B.Usage(2400, 300))  # really about half a cent
        self.assertEqual(m.reserved, Decimal(0))
        self.assertEqual(m.spent, Decimal("0.0078"))
        reserve(m, draft="b", user="u" * 6000)  # now there is room

    def test_settlement_replaces_the_reservation_with_the_reported_cost(self):
        m = B.BudgetManager()
        r = reserve(m)
        charged = m.settle(r, B.Usage(2000, 300))
        self.assertEqual(charged, Decimal("0.007"))
        self.assertEqual((m.spent, m.reserved), (Decimal("0.007"), Decimal(0)))
        self.assertEqual(m.remaining, Decimal("0.143"))
        self.assertEqual(m.locked, "")

    def test_a_reservation_cannot_be_settled_twice(self):
        m = B.BudgetManager()
        r = reserve(m)
        m.settle(r, B.Usage(1, 1))
        for fn in (lambda: m.settle(r, B.Usage(1, 1)), lambda: m.settle_failure(r), lambda: m.release_unsent(r)):
            with self.assertRaises(B.BudgetError) as ctx:
                fn()
            self.assertEqual(ctx.exception.code, "bad_settle")
        self.assertEqual(m.spent, B.PRICES[MODEL].cost(1, 1))

    def test_missing_usage_charges_the_worst_case_and_locks_the_budget(self):
        m = B.BudgetManager()
        r = reserve(m)
        self.assertEqual(m.settle(r, None), r.amount)
        self.assertGreater(m.spent, Decimal(0))
        self.assertEqual((m.spent, m.reserved, m.locked), (r.amount, Decimal(0), "missing_usage"))
        refused(self, "missing_usage", manager=m, draft="other")

    def test_malformed_usage_is_never_a_zero_cost_call(self):
        bad = [None, object(), SimpleNamespace(), SimpleNamespace(input_tokens=10), SimpleNamespace(output_tokens=10),
               SimpleNamespace(input_tokens=-1, output_tokens=1), SimpleNamespace(input_tokens="9", output_tokens=1),
               SimpleNamespace(input_tokens=1.5, output_tokens=1), SimpleNamespace(input_tokens=True, output_tokens=1),
               SimpleNamespace(input_tokens=None, output_tokens=None), {"input_tokens": 5},
               SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=-3),
               SimpleNamespace(input_tokens=1, output_tokens=1, cache_creation_input_tokens="x")]
        for usage in bad:
            parsed = B.Usage.from_response(usage)
            self.assertIsNone(parsed, repr(usage))
            m = B.BudgetManager()
            r = reserve(m)
            self.assertEqual(m.settle(r, parsed), r.amount)

    def test_usage_parsing_accepts_objects_and_dicts_and_bills_cache_tokens_as_input(self):
        self.assertEqual(B.Usage.from_response(SimpleNamespace(input_tokens=100, output_tokens=7)), B.Usage(100, 7))
        self.assertEqual(B.Usage.from_response({"input_tokens": 100, "output_tokens": 7}), B.Usage(100, 7))
        self.assertEqual(B.Usage.from_response(SimpleNamespace(input_tokens=100, output_tokens=7,
                                                               cache_creation_input_tokens=20,
                                                               cache_read_input_tokens=30)), B.Usage(150, 7))

        class Hostile:
            @property
            def input_tokens(self):
                raise RuntimeError("boom")

        self.assertIsNone(B.Usage.from_response(Hostile()))

    def test_a_call_that_cost_more_than_its_reservation_is_charged_and_stops_the_run(self):
        m = B.BudgetManager()
        r = reserve(m, user="u" * 100)
        charged = m.settle(r, B.Usage(500_000, 1))  # far more than the estimate allowed for
        self.assertGreater(charged, r.amount)
        self.assertEqual(charged, B.PRICES[MODEL].cost(500_000, 1))
        self.assertTrue(m.exceeded)
        refused(self, "spend_limit", manager=m, draft="next")

    def test_a_failed_call_is_charged_in_full_and_an_unsent_one_is_free(self):
        m = B.BudgetManager()
        r = reserve(m, draft="a")
        self.assertEqual(m.settle_failure(r), r.amount)
        self.assertEqual(m.spent, r.amount)
        r2 = reserve(m, draft="b")
        m.release_unsent(r2)
        self.assertEqual(m.spent, r.amount)  # unchanged
        self.assertEqual(m.calls, 2)  # but it still counted against the call limits
        self.assertEqual(m.reserved, Decimal(0))

    def test_lock_stops_further_calls(self):
        m = B.BudgetManager()
        m.lock("authentication")
        m.lock("permission")  # the first reason is kept
        refused(self, "authentication", manager=m)

    def test_the_spend_boundary_has_no_floating_point_error(self):
        # Three reservations of exactly $0.003 fit exactly in $0.009; with floats 0.003 * 3 > 0.009 would refuse the third.
        prices = {"m": B.ModelPrice(Decimal("1"), Decimal("1"))}
        m = B.BudgetManager(B.BudgetLimits(max_calls_per_run=4, max_run_spend=Decimal("0.009")), prices)
        tokens = 3000 - B.input_token_bound("", "", {})
        for i in range(3):
            r = m.reserve(model="m", system="", user="", schema={}, max_tokens=tokens, draft_key=f"d{i}")
            self.assertEqual(r.amount, Decimal("0.003"))
        with self.assertRaises(B.BudgetError) as ctx:
            m.reserve(model="m", system="", user="", schema={}, max_tokens=1, draft_key="d3")
        self.assertEqual(ctx.exception.code, "spend_limit")
        self.assertEqual(m.reserved, Decimal("0.009"))
        self.assertEqual(m.remaining, Decimal(0))

    def test_all_money_is_decimal(self):
        m = B.BudgetManager()
        r = reserve(m)
        for value in (m.spent, m.reserved, m.remaining, r.amount, m.limits.max_run_spend):
            self.assertIsInstance(value, Decimal)
        tree = ast.parse(source())
        floats = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)]
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "float"]
        self.assertEqual((floats, calls), ([], []))


class ConfigurationTests(unittest.TestCase):
    def test_invalid_limits_fail_closed(self):
        for kw in ({"max_calls_per_draft": 0}, {"max_calls_per_draft": 4}, {"max_calls_per_run": 0},
                   {"max_calls_per_run": -1}, {"max_calls_per_run": 11}, {"max_calls_per_run": True},
                   {"max_calls_per_run": "4"}, {"max_calls_per_run": 4.0}, {"max_output_tokens": 0},
                   {"max_output_tokens": 4001}, {"max_input_tokens": 16001}, {"max_input_tokens": -5},
                   {"timeout_seconds": 0}, {"timeout_seconds": 61}, {"max_run_spend": Decimal(0)},
                   {"max_run_spend": Decimal("-0.01")}, {"max_run_spend": Decimal("1.01")},
                   {"max_run_spend": 0.15}, {"max_run_spend": Decimal("NaN")}, {"max_run_spend": Decimal("Infinity")},
                   {"max_run_spend": "0.15"}):
            with self.assertRaises(B.BudgetError, msg=kw) as ctx:
                B.BudgetLimits(**kw)
            self.assertEqual(ctx.exception.code, "bad_config")

    CEILINGS = (("max_calls_per_draft", "DESIGN_DIRECTOR_MAX_CALLS_PER_DRAFT", 1),
                ("max_calls_per_run", "DESIGN_DIRECTOR_MAX_CALLS_PER_RUN", 4),
                ("max_output_tokens", "DESIGN_DIRECTOR_MAX_OUTPUT_TOKENS", 2000),
                ("max_input_tokens", "DESIGN_DIRECTOR_MAX_INPUT_TOKENS", 8000),
                ("timeout_seconds", "DESIGN_DIRECTOR_TIMEOUT_SECONDS", 30))

    def test_the_approved_limits_are_the_hard_ceilings_and_the_defaults(self):
        self.assertEqual((B.HARD_MAX_CALLS_PER_DRAFT, B.HARD_MAX_CALLS_PER_RUN, B.HARD_MAX_OUTPUT_TOKENS,
                          B.HARD_MAX_INPUT_TOKENS, B.HARD_MAX_RUN_SPEND, B.HARD_MAX_TIMEOUT_SECONDS),
                         (1, 4, 2000, 8000, Decimal("0.15"), 30))
        d = B.BudgetLimits()
        self.assertEqual((d.max_calls_per_draft, d.max_calls_per_run, d.max_output_tokens, d.max_input_tokens,
                          d.max_run_spend, d.timeout_seconds), (1, 4, 2000, 8000, Decimal("0.15"), 30))

    def test_every_ceiling_is_accepted_at_the_boundary_and_rejected_one_above_it(self):
        for field, name, ceiling in self.CEILINGS:
            self.assertEqual(getattr(B.BudgetLimits(**{field: ceiling}), field), ceiling)
            self.assertEqual(getattr(B.limits_from_env({name: str(ceiling)}), field), ceiling)
            for bad in (ceiling + 1, ceiling * 2, 0, -1):
                with self.assertRaises(B.BudgetError, msg=f"{field}={bad}") as ctx:
                    B.BudgetLimits(**{field: bad})
                self.assertEqual(ctx.exception.code, "bad_config")
                with self.assertRaises(B.BudgetError, msg=f"{name}={bad}") as ctx:
                    B.limits_from_env({name: str(bad)})
                self.assertEqual(ctx.exception.code, "bad_config")
        if True:  # one below the ceiling is allowed where there is room to lower it
            for field, name, ceiling in self.CEILINGS[1:]:
                self.assertEqual(getattr(B.BudgetLimits(**{field: ceiling - 1}), field), ceiling - 1)
        self.assertEqual(B.BudgetLimits(max_run_spend=Decimal("0.15")).max_run_spend, Decimal("0.15"))
        self.assertEqual(B.limits_from_env({"DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "0.15"}).max_run_spend, Decimal("0.15"))
        self.assertEqual(B.limits_from_env({"DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "0.149999"}).max_run_spend,
                         Decimal("0.149999"))
        self.assertEqual(B.limits_from_env({"DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "0.000001"}).max_run_spend,
                         Decimal("0.000001"))
        for bad in ("0.150001", "0.16", "0.2", "1", "1.00", "0", "0.0", "-0.01"):
            with self.assertRaises(B.BudgetError, msg=bad) as ctx:
                B.limits_from_env({"DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": bad})
            self.assertEqual(ctx.exception.code, "bad_config")
        for bad in (Decimal("0.150001"), Decimal("0.16"), Decimal(1), Decimal(0), Decimal("-0.15")):
            with self.assertRaises(B.BudgetError):
                B.BudgetLimits(max_run_spend=bad)

    def test_a_bad_value_never_falls_back_to_a_more_permissive_one(self):
        # a rejected configuration raises: it does not return limits at all, so nothing larger can be used by mistake
        for field, name, ceiling in self.CEILINGS:
            with self.assertRaises(B.BudgetError):
                B.limits_from_env({name: str(ceiling + 1)})
        with self.assertRaises(B.BudgetError):
            B.limits_from_env({"DESIGN_DIRECTOR_MAX_CALLS_PER_RUN": "3", "DESIGN_DIRECTOR_TIMEOUT_SECONDS": "31"})

    def test_a_manager_cannot_be_built_with_limits_above_the_ceilings(self):
        with self.assertRaises(B.BudgetError):
            B.BudgetLimits(max_calls_per_run=5)
        m = B.BudgetManager(B.BudgetLimits(max_calls_per_run=4))
        self.assertEqual(m.limits.max_calls_per_run, 4)

    def test_limits_from_env(self):
        self.assertEqual(B.limits_from_env({}), B.BudgetLimits())
        self.assertEqual(B.limits_from_env({"DESIGN_DIRECTOR_MAX_CALLS_PER_RUN": "  ", "DESIGN_DIRECTOR_TIMEOUT_SECONDS": ""}),
                         B.BudgetLimits())  # blank means unset
        got = B.limits_from_env({  # values may be lowered
            "DESIGN_DIRECTOR_MAX_CALLS_PER_DRAFT": "1", "DESIGN_DIRECTOR_MAX_CALLS_PER_RUN": " 3 ",
            "DESIGN_DIRECTOR_MAX_OUTPUT_TOKENS": "1500", "DESIGN_DIRECTOR_MAX_INPUT_TOKENS": "7000",
            "DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "0.10", "DESIGN_DIRECTOR_TIMEOUT_SECONDS": "20"})
        self.assertEqual((got.max_calls_per_draft, got.max_calls_per_run, got.max_output_tokens, got.max_input_tokens,
                          got.max_run_spend, got.timeout_seconds), (1, 3, 1500, 7000, Decimal("0.10"), 20))

    def test_bad_environment_values_fail_closed(self):
        cases = {"DESIGN_DIRECTOR_MAX_CALLS_PER_RUN": ["abc", "-1", "1.5", "1e3", "0x10", "+4", "4 5", "0", "5", "11",
                                                       "9999999", "٤"],
                 "DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": ["abc", "-0.1", "NaN", "inf", "1e-1", "0.15.0", "$0.15", "0",
                                                       "0.0", "0.16", "1.01", "1,5", ".5", "1234", "0.1234567"],
                 "DESIGN_DIRECTOR_TIMEOUT_SECONDS": ["0", "31", "61", "-3", "2.5", "thirty"],
                 "DESIGN_DIRECTOR_MAX_OUTPUT_TOKENS": ["0", "2001", "4001", "-1", "many"],
                 "DESIGN_DIRECTOR_MAX_INPUT_TOKENS": ["0", "8001", "16001", "x"],
                 "DESIGN_DIRECTOR_MAX_CALLS_PER_DRAFT": ["0", "2", "4", "one"]}
        for name, values in cases.items():
            for value in values:
                with self.assertRaises(B.BudgetError, msg=f"{name}={value!r}") as ctx:
                    B.limits_from_env({name: value})
                self.assertEqual(ctx.exception.code, "bad_config")

    def test_the_budget_module_makes_no_network_or_environment_access(self):
        tree = ast.parse(source())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                imported.add((node.module or "").split(".")[0])
        self.assertEqual(imported & {"anthropic", "requests", "httpx", "httpx2", "socket", "os", "urllib", "ssl"}, set())


if __name__ == "__main__":
    unittest.main()
