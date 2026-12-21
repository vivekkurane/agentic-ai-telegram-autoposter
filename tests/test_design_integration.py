"""P1.3-1b-2b: the whole Director integration, validated with simulated responses only.

Nothing here reaches the network. The Anthropic SDK is always a fake object (`FakeSDK`: `with_options(...)` and
`messages.create(...)`); the real AnthropicDirectorClient, BudgetManager, Director validation and DesignStep run on top of
it, and the pipeline tests run `main._execute` itself. Sockets, DNS and `anthropic.Anthropic` are made to fail loudly, and
no test needs an API key or a Telegram token (the pipeline tests set obviously fake ones, as the existing dry-run test does).

Test-only: no production code is changed by this file."""
import contextlib
import dataclasses
import io
import json
import logging
import os
import socket
import threading
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import anthropic
from PIL import Image

import main
from autopost.design import anthropic_client as A
from autopost.design import budget as B
from autopost.design import design_step as S
from autopost.design import director as D
from autopost.design.palettes import DARK_IDS
from autopost.design.samples import SYNTHETIC
from autopost.drafter import Draft
from autopost.pillars import PILLARS
from tests import test_build_dryrun as T
from tests import test_design_step as TS
from tests.test_design_anthropic_client import REQ, FakeSDK, reply, status_error, text_block
from tests.test_design_director import choice_dict

HANDLE = TS.HANDLE
PNG = TS.PNG
MODEL = "claude-sonnet-5-5"
SENTINEL = "sk-ant-api03-SENTINEL-NEVER-PRINT-0123456789abcdef"
DESIGN_FIELDS = {"image", "image_source", "image_note", "design_meta"}


def seq(*items):
    """A fake SDK script: each request gets the next item (a response, or an exception to raise)."""
    queue = list(items)
    return lambda kw: queue.pop(0)


def topic(i):
    """A draft and pillar built from one of the four synthetic posts (different topics, different card shapes)."""
    s = SYNTHETIC[i]
    card = s["card"]
    draft = Draft(text=f"<b>Caption {i} stays exactly as written</b>", headline=card.title, urls=[f"https://example.com/{i}"],
                  try_it=s["try_it"], card=card)
    return draft, PILLARS.get(s["pillar"], TS.PILLAR)


# one valid Director decision per topic: each suits that topic's content, and all four differ
DECISIONS = [
    dict(archetype="comparison", variant="columns", palette="carbon", mood="technical", background="grid"),
    dict(archetype="typographic", variant="statement", palette="aurora", mood="cinematic", background="glow"),
    dict(archetype="code_spotlight", variant="top", palette="blueprint", mood="technical", background="grid"),
    dict(archetype="typographic", variant="editorial", palette="midnight", mood="editorial", background="glow"),
]


def failure_cases():
    """Every failure the client can see, freshly built (an exception instance is single-use): name, script item, code."""
    return [
        ("timeout", anthropic.APITimeoutError(request=REQ), "client_timeout"),
        ("network", anthropic.APIConnectionError(request=REQ), "client_network"),
        ("rate_limited", status_error(anthropic.RateLimitError, 429), "client_rate_limited"),
        ("overloaded", status_error(anthropic.OverloadedError, 529), "client_overloaded"),
        ("api_error", status_error(anthropic.InternalServerError, 500), "client_api_error"),
        ("authentication", status_error(anthropic.AuthenticationError, 401), "client_authentication"),
        ("permission", status_error(anthropic.PermissionDeniedError, 403), "client_permission"),
        ("billing", status_error(anthropic.PaymentRequiredError, 402), "client_billing"),
        ("invalid_request", status_error(anthropic.BadRequestError, 400), "client_invalid_request"),
        ("refusal", reply("I cannot help with that.", stop="refusal"), "client_refusal"),
        ("truncated", reply('{"archetype": "ste', stop="max_tokens"), "client_truncated"),
        ("malformed_json", reply("not json at all"), "client_malformed_response"),
        ("no_text_block", reply(content=[]), "client_malformed_response"),
        ("two_text_blocks", reply(content=[text_block("{}"), text_block("{}")]), "client_malformed_response"),
        ("unknown", RuntimeError(f"upstream said {SENTINEL}"), "client_unknown"),
    ]


def untouched_but_the_picture(test, before, after):
    changed = {f.name for f in dataclasses.fields(type(before)) if getattr(before, f.name) != getattr(after, f.name)}
    test.assertLessEqual(changed, DESIGN_FIELDS, "the Director may change the picture and its metadata, nothing else")


def snapshot(budget):
    return (budget.calls, budget.spent, budget.reserved, budget.locked)


class Integration(TS.Offline):
    """TS.Offline's guards (no socket, no DNS, no sleep, no real Anthropic client) plus helpers for the real stack."""

    def run_step(self, script, env=None, drafts=None):
        sdk = FakeSDK(script)
        step = self.step(env, sdk=sdk)
        drafts = drafts or [topic(0)]
        outs = [step.apply(d, p, HANDLE) for d, p in drafts]
        return sdk, step, outs

    def rules_only(self, draft, pillar):
        """What the deterministic design draws for this draft with no Director at all."""
        out = self.step(factory=TS.factory_of(TS.Scripted(None))).apply(draft, pillar, HANDLE)
        self.assertEqual(out.design_meta["director"], "rules")
        return out


# ----- A. successful decisions ------------------------------------------------------------------------------------------


class SuccessfulDecisionTests(Integration):
    def test_different_topics_get_different_valid_decisions_through_the_whole_stack(self):
        drafts = [topic(i) for i in range(4)]
        sdk, step, outs = self.run_step(seq(*[reply(json.dumps(choice_dict(**d))) for d in DECISIONS]), drafts=drafts)
        self.assertEqual(len(sdk.created), 4)
        chosen = [(o.design_meta["archetype"], o.design_meta["variant"], o.design_meta["palette"]) for o in outs]
        self.assertEqual(chosen, [(d["archetype"], d["variant"], d["palette"]) for d in DECISIONS])
        self.assertEqual(len(set(chosen)), 4, "four topics, four different looks")
        for (draft, _), out in zip(drafts, outs):
            self.assertEqual(out.image_source, "design")
            self.assertEqual(out.design_meta["director"], "director")
            self.assertNotIn("director_fallback", out.design_meta)
            self.assertIn("Design engine (director)", out.image_note)
            untouched_but_the_picture(self, draft, out)
        self.assertEqual(len({o.image for o in outs}), 4)

    def test_brand_identity_is_enforced_on_every_decision(self):
        sdk, step, outs = self.run_step(seq(*[reply(json.dumps(choice_dict(**d))) for d in DECISIONS]),
                                        drafts=[topic(i) for i in range(4)])
        for out in outs:
            self.assertTrue(out.image.startswith(PNG))
            with Image.open(io.BytesIO(out.image)) as img:
                self.assertEqual(img.size, (1080, 1350), "the Telegram card profile")
            self.assertIn(out.design_meta["palette"], DARK_IDS, "light palettes stay off")
        # a light palette or an invented one is refused by the validator; the card is still drawn, from the rules
        for bad in (choice_dict(palette="paper"), choice_dict(palette="neon-pink"), choice_dict(archetype="sunburst")):
            sdk, step, (out,) = self.run_step(seq(reply(json.dumps(bad))))
            self.assertEqual(out.design_meta["director"], "rules")
            self.assertIn(out.design_meta["palette"], DARK_IDS)
            self.assertTrue(out.image.startswith(PNG))

    def test_metadata_is_attached_complete_plain_and_free_of_the_posts_words(self):
        sdk, step, (out,) = self.run_step(seq(reply(json.dumps(choice_dict(concept="A calm explainer")))))
        meta = out.design_meta
        self.assertEqual(S.sanitize_meta(meta), meta, "what is attached is exactly what would be stored")
        for key in ("archetype", "variant", "palette", "director"):
            self.assertTrue(meta[key], key)
        self.assertTrue(all(isinstance(v, (str, int, float, bool, list)) for v in meta.values()))
        self.assertNotIn("director_concept", meta)  # the Director's own words are never stored
        self.assertNotIn("A calm explainer", json.dumps(meta))
        for words in (out.card.title, out.card.subtitle, out.card.points[0].body, out.text):
            self.assertNotIn(words, json.dumps(meta))

    def test_a_repeat_of_a_rejected_or_recent_look_is_varied_in_python_not_trusted_to_the_model(self):
        first, same = choice_dict(), choice_dict()
        sdk, step, (out1,) = self.run_step(seq(reply(json.dumps(first))))
        sdk2 = FakeSDK(seq(reply(json.dumps(same))))
        out2 = self.step(sdk=sdk2).apply(TS.make_draft(), TS.PILLAR, HANDLE, rejected=S.rejected_designs([out1]))
        key = lambda o: tuple(o.design_meta[k] for k in ("archetype", "variant", "palette"))  # noqa: E731
        self.assertNotEqual(key(out1), key(out2))
        self.assertIn("rejected_designs", sdk2.created[0]["messages"][0]["content"])


# ----- B. budget -------------------------------------------------------------------------------------------------------


class BudgetThroughTheStepTests(Integration):
    def test_the_request_sent_respects_every_hard_ceiling(self):
        sdk, step, (out,) = self.run_step(seq(reply()))
        sent, opts = sdk.created[0], sdk.options[0]
        self.assertEqual(sent["max_tokens"], 2000)
        self.assertEqual((opts["max_retries"], opts["timeout"].read, opts["timeout"].connect), (0, 30.0, 5.0))
        bound = B.input_token_bound(sent["system"], sent["messages"][0]["content"], sent["output_config"]["format"]["schema"])
        self.assertLessEqual(bound, 8000)
        self.assertLessEqual(B.PRICES[MODEL].cost(bound, 2000), Decimal("0.15"))
        self.assertEqual((step.budget.calls, step.budget.reserved), (1, Decimal(0)))

    def test_the_environment_can_lower_each_limit(self):
        sdk, step, _ = self.run_step(seq(reply()), {"DESIGN_DIRECTOR_MAX_OUTPUT_TOKENS": "500", "DESIGN_DIRECTOR_TIMEOUT_SECONDS": "7"})
        self.assertEqual(sdk.created[0]["max_tokens"], 500)
        self.assertEqual(sdk.options[0]["timeout"].read, 7.0)
        sdk, step, outs = self.run_step(seq(reply(), reply(), reply()), {"DESIGN_DIRECTOR_MAX_CALLS_PER_RUN": "2"},
                                        drafts=[topic(0), topic(1), topic(2)])
        self.assertEqual(len(sdk.created), 2)
        self.assertEqual(outs[2].design_meta["director_fallback"], "client_call_limit_run")
        for env, code in (({"DESIGN_DIRECTOR_MAX_INPUT_TOKENS": "1000"}, "client_input_too_large"),
                          ({"DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "0.015"}, "client_spend_limit")):
            sdk, step, (out,) = self.run_step(seq(reply()), env)
            self.assertEqual((sdk.created, out.design_meta["director_fallback"]), ([], code), env)
            self.assertEqual(step.budget.spent, Decimal(0))

    def test_the_environment_can_never_raise_a_limit_and_the_post_still_gets_its_card(self):
        for name, value in (("MAX_CALLS_PER_DRAFT", "2"), ("MAX_CALLS_PER_RUN", "5"), ("MAX_OUTPUT_TOKENS", "2001"),
                            ("MAX_INPUT_TOKENS", "8001"), ("MAX_RUN_SPEND_USD", "0.16"), ("TIMEOUT_SECONDS", "31")):
            sdk = FakeSDK(reply())
            with self.assertLogs("autopost.design.design_step", level="WARNING"):
                step = self.step({f"DESIGN_DIRECTOR_{name}": value}, sdk=sdk)
            out = step.apply(TS.make_draft(), TS.PILLAR, HANDLE)
            self.assertEqual((step.unavailable, sdk.created, sdk.options), ("bad_config", [], []), name)
            self.assertEqual((out.image_source, out.design_meta["director_fallback"]), ("design", "client_bad_config"), name)
            self.assertTrue(out.image.startswith(PNG), name)

    def test_every_draft_gets_its_own_key_and_exactly_one_call(self):
        sdk = FakeSDK(seq(reply(), reply(), reply()))
        step = self.step(sdk=sdk)
        for i in range(3):
            step.apply(*topic(i), HANDLE)
        self.assertEqual(len(sdk.created), 3)
        self.assertEqual(len({c.last.draft_key for c in step.clients}), 3)
        self.assertEqual([c.last.outcome for c in step.clients], ["ok"] * 3)

    def test_reservation_settlement_and_failed_call_accounting_across_a_run(self):
        sdk = FakeSDK(seq(reply(usage=(2400, 300)), status_error(anthropic.InternalServerError, 500), reply(usage=(1000, 200))))
        step = self.step(sdk=sdk)
        seen = []
        for i in range(3):
            d, p = topic(i)
            step.apply(d, p, HANDLE)
            seen.append(snapshot(step.budget))
            self.assertEqual(step.budget.reserved, Decimal(0), "nothing stays reserved between drafts")
        ok1, ok2 = Decimal("0.0078"), Decimal("0.0040")
        self.assertEqual(seen[0][:2], (1, ok1))
        request = sdk.created[1]
        bound = B.input_token_bound(request["system"], request["messages"][0]["content"], request["output_config"]["format"]["schema"])
        reserve_cost = B.PRICES[MODEL].cost(bound, 2000)
        self.assertEqual(seen[1][1], ok1 + reserve_cost, "a failed call is charged its whole reservation")
        self.assertEqual(seen[2][1], ok1 + reserve_cost + ok2, "a later success is settled at its reported usage")
        self.assertLessEqual(seen[2][1], Decimal("0.15"))
        self.assertFalse(seen[2][3], "a 500 does not lock the run")

    def test_missing_usage_keeps_the_valid_design_but_stops_all_further_calls(self):
        sdk, step, outs = self.run_step(seq(reply(usage=None), reply()), drafts=[topic(0), topic(1)])
        self.assertEqual(outs[0].design_meta["director"], "director", "a usable reply is still used")
        self.assertEqual(step.budget.locked, "missing_usage")
        self.assertEqual(outs[1].design_meta["director_fallback"], "client_missing_usage")
        self.assertEqual(len(sdk.created), 1)
        self.assertGreater(step.budget.spent, Decimal(0), "charged at the worst case, never zero")
        bad = SimpleNamespace(input_tokens=-1, output_tokens="x")
        sdk, step, outs = self.run_step(seq(SimpleNamespace(content=[text_block(json.dumps(choice_dict()))], stop_reason="end_turn",
                                                              usage=bad, _request_id="r"), reply()), drafts=[topic(0), topic(1)])
        self.assertEqual((step.budget.locked, len(sdk.created)), ("missing_usage", 1))


# ----- C. failures -----------------------------------------------------------------------------------------------------


class FailureMatrixTests(Integration):
    def test_every_failure_falls_back_to_the_identical_deterministic_design(self):
        draft, pillar = topic(0)
        baseline = self.rules_only(draft, pillar)
        for name, item, code in failure_cases():
            with self.subTest(failure=name):
                sdk, step, (out,) = self.run_step(seq(item), drafts=[(draft, pillar)])
                self.assertEqual(len(sdk.created), 1, "exactly one request, never a retry")
                self.assertEqual(out.design_meta["director"], "rules")
                self.assertEqual(out.design_meta["director_fallback"], code)
                self.assertEqual(out.image, baseline.image, "the same card the rules alone draw")
                key = ("archetype", "variant", "palette")
                self.assertEqual([out.design_meta[k] for k in key], [baseline.design_meta[k] for k in key])
                untouched_but_the_picture(self, draft, out)
                self.assertEqual(step.budget.reserved, Decimal(0))
                self.assertGreater(step.budget.spent, Decimal(0), "a request that went out is charged, conservatively")
                self.assertNotIn(SENTINEL, json.dumps(out.design_meta) + out.image_note + "\n".join(step.report_lines()))

    def test_errors_that_would_repeat_stop_the_run_and_the_others_do_not(self):
        locking = {"authentication", "permission", "billing", "invalid_request", "rate_limited"}
        for name, item, code in failure_cases():
            if name not in locking | {"timeout", "overloaded", "api_error", "network"}:
                continue
            with self.subTest(failure=name):
                sdk, step, outs = self.run_step(seq(item, reply()), drafts=[topic(0), topic(1)])
                self.assertEqual(bool(step.budget.locked), name in locking)
                if name in locking:
                    self.assertEqual(len(sdk.created), 1, "no second request after an error that would repeat")
                    self.assertEqual(outs[1].design_meta["director_fallback"], code)
                else:
                    self.assertEqual(outs[1].design_meta["director"], "director", "a transient error does not poison the run")
                    self.assertEqual(len(sdk.created), 2)

    def test_an_engine_failure_after_a_good_decision_still_reaches_the_old_image_chain(self):
        from autopost import drafter
        draft, pillar = topic(0)
        step = self.step(sdk=FakeSDK(seq(reply())))
        with mock.patch("autopost.design.telegram.design_card", return_value=(None, "design engine skipped (X)", {})):
            out = step.apply(draft, pillar, HANDLE)
        self.assertEqual((out.image, out.image_source), (None, "card"))
        untouched_but_the_picture(self, draft, out)
        done = drafter.with_image(out, pillar, HANDLE)
        self.assertTrue(done.image.startswith(PNG))
        self.assertEqual(done.image_source, "card")


# ----- D. timeout and concurrency --------------------------------------------------------------------------------------


class DeadlineAndConcurrencyTests(Integration):
    def stalled(self, finish):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def script(kw):
            gate.wait(10)
            return finish()

        return gate, script

    def join_workers(self):
        for w in threading.enumerate():
            if w.name == "design-director-request":
                w.join(5)

    def test_the_caller_returns_in_time_charged_once_and_a_late_reply_changes_nothing(self):
        gate, script = self.stalled(reply)
        sdk = FakeSDK(script)
        step = self.step({"DESIGN_DIRECTOR_TIMEOUT_SECONDS": "1"}, sdk=sdk)
        t0 = time.monotonic()
        first = step.apply(*topic(0), HANDLE)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 4.0)
        self.assertGreaterEqual(elapsed, 0.9, "it waited for the deadline, not less")
        request = sdk.created[0]
        bound = B.input_token_bound(request["system"], request["messages"][0]["content"], request["output_config"]["format"]["schema"])
        full = B.PRICES[MODEL].cost(bound, 2000)
        self.assertEqual((step.budget.spent, step.budget.reserved, step.budget.locked), (full, Decimal(0), "request_in_flight"))
        before = snapshot(step.budget)
        later = [step.apply(*topic(i), HANDLE) for i in (1, 2, 3)]  # more drafts while the first request is still out there
        gate.set()
        self.join_workers()  # the late reply arrives now
        self.assertEqual(snapshot(step.budget), before, "the late reply was neither charged nor used")
        self.assertEqual(len(sdk.created), 1, "no second request, no retry")
        self.assertEqual([o.design_meta["director_fallback"] for o in later], ["client_request_in_flight"] * 3)
        self.assertEqual(first.design_meta["director_fallback"], "client_timeout")
        self.assertTrue(all(o.image.startswith(PNG) for o in [first] + later))
        self.assertEqual(sum(1 for w in threading.enumerate() if w.name == "design-director-request"), 0, "no thread left behind")

    def test_a_late_failure_never_escapes_the_abandoned_thread(self):
        def boom():
            raise RuntimeError(f"late failure {SENTINEL}")

        gate, script = self.stalled(boom)
        unhandled = []
        with mock.patch.object(threading, "excepthook", lambda args: unhandled.append(args)):
            sdk = FakeSDK(script)
            step = self.step({"DESIGN_DIRECTOR_TIMEOUT_SECONDS": "1"}, sdk=sdk)
            out = step.apply(*topic(0), HANDLE)
            gate.set()
            self.join_workers()
        self.assertEqual(unhandled, [], "the worker swallowed it: nothing is printed and nothing propagates")
        self.assertEqual(out.design_meta["director_fallback"], "client_timeout")
        self.assertNotIn(SENTINEL, json.dumps(out.design_meta) + out.image_note)

    def test_budget_state_is_only_ever_touched_on_the_calling_thread(self):
        touched = []

        def recording(name):
            real = getattr(B.BudgetManager, name)

            def wrapper(self_, *a, **k):
                touched.append((name, threading.get_ident()))
                return real(self_, *a, **k)

            return wrapper

        names = ("reserve", "settle", "settle_failure", "release_unsent", "lock")
        with contextlib.ExitStack() as stack:
            for n in names:
                stack.enter_context(mock.patch.object(B.BudgetManager, n, recording(n)))
            gate, script = self.stalled(reply)
            ok = self.step(sdk=FakeSDK(seq(reply())))
            ok.apply(*topic(0), HANDLE)
            slow = self.step({"DESIGN_DIRECTOR_TIMEOUT_SECONDS": "1"}, sdk=FakeSDK(script))
            slow.apply(*topic(1), HANDLE)
            gate.set()
            self.join_workers()
        me = threading.get_ident()
        self.assertEqual({n for n, _ in touched}, {"reserve", "settle", "settle_failure", "lock"})
        self.assertEqual({t for _, t in touched}, {me}, "the worker thread never reads or writes the budget")

    def test_two_runs_never_share_budget_state(self):
        a, b = self.step(sdk=FakeSDK(seq(reply()))), self.step(sdk=FakeSDK(seq(reply())))
        a.apply(*topic(0), HANDLE)
        self.assertEqual((a.budget.calls, b.budget.calls), (1, 0))
        self.assertIsNot(a.budget, b.budget)


# ----- E. history and regeneration -------------------------------------------------------------------------------------


class HistoryAndRegenerationTests(Integration):
    def test_a_design_goes_through_history_and_steers_the_next_request(self):
        from datetime import datetime, timezone
        sdk = FakeSDK(seq(reply(json.dumps(choice_dict(concept="Concept in history"))), reply()))
        step = self.step(sdk=sdk)
        first = step.apply(*topic(0), HANDLE)
        history: list = []
        main._record(history, datetime(2027, 1, 12, 8, 35, tzinfo=timezone.utc), TS.PILLAR, "mid", first, "published", 7)
        entry = history[0]
        self.assertEqual(entry["image_source"], "design")
        self.assertEqual(entry["design"], S.sanitize_meta(first.design_meta))
        self.assertEqual(set(entry) & {"concept", "rationale", "design_meta", "director"}, set(), "only under `design`")
        json.dumps(history)  # it is storable as is
        step.apply(*topic(1), HANDLE, recent=S.recent_designs(history))
        payload = json.loads(sdk.created[1]["messages"][0]["content"])
        self.assertEqual(payload["recent_designs"][0]["archetype"], first.design_meta["archetype"])
        self.assertEqual(payload["recent_designs"][0]["palette"], first.design_meta["palette"])

    def test_old_history_without_design_entries_is_harmless(self):
        history = [{"headline": "old", "image_source": "card"}, {"headline": "older"}]
        self.assertEqual(S.recent_designs(history), [])
        sdk, step, (out,) = self.run_step(seq(reply(), reply()))
        out2 = step.apply(*topic(1), HANDLE, recent=S.recent_designs(history))
        self.assertEqual((out2.image_source, out2.design_meta["director"]), ("design", "director"))

    def test_a_rejected_design_reaches_the_request_and_is_not_repeated(self):
        sdk = FakeSDK(seq(reply(json.dumps(choice_dict())), reply(json.dumps(choice_dict()))))  # the model repeats itself
        step = self.step(sdk=sdk)
        first = step.apply(*topic(0), HANDLE)
        rejected = S.rejected_designs([first])  # what main.regenerate() would collect
        self.assertEqual(len(rejected), 1)
        second = step.apply(*topic(0), HANDLE, rejected=rejected)
        payload = json.loads(sdk.created[1]["messages"][0]["content"])
        self.assertEqual(payload["rejected_designs"][0]["palette"], first.design_meta["palette"])
        look = lambda o: tuple(o.design_meta[k] for k in ("archetype", "variant", "palette"))  # noqa: E731
        self.assertNotEqual(look(first), look(second))
        untouched_but_the_picture(self, first, second)  # the same post, only the picture differs

    def test_a_draft_without_design_metadata_contributes_nothing_to_rejections(self):
        plain = TS.make_draft(image=b"png")
        self.assertEqual(S.rejected_designs([plain, plain]), [])


# ----- G. security and isolation ---------------------------------------------------------------------------------------


class IsolationTests(Integration):
    def test_no_api_key_is_needed_and_none_is_ever_printed_even_when_one_is_set(self):
        env = {"ANTHROPIC_API_KEY": SENTINEL, "TELEGRAM_BOT_TOKEN": SENTINEL, "TAVILY_API_KEY": SENTINEL}
        records, out, err = [], io.StringIO(), io.StringIO()
        handler = logging.Handler()
        handler.emit = lambda r: records.append(r.getMessage())
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, handler)
        self.addCleanup(root.setLevel, old_level)
        shown = []
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for name, item, code in failure_cases() + [("ok", reply(), "")]:
                sdk, step, (draft_out,) = self.run_step(seq(item))
                shown += [json.dumps(draft_out.design_meta), draft_out.image_note, *step.report_lines(),
                          repr(step.results), *(repr(c.last) for c in step.clients)]
        everything = "\n".join(records + shown + [out.getvalue(), err.getvalue()])
        self.assertNotIn(SENTINEL, everything)
        self.assertNotIn("SECRET-BODY", everything)
        self.assertIn("DESIGN_DIRECTOR model=", everything, "the safe one-line log does exist")

    def test_it_works_with_no_secrets_in_the_environment_at_all(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            sdk, step, (out,) = self.run_step(seq(reply()))
        self.assertEqual(out.design_meta["director"], "director")

    def test_the_guards_in_this_module_really_do_block_the_network(self):
        for attempt in (lambda: socket.create_connection(("example.com", 443)), lambda: socket.getaddrinfo("example.com", 443),
                        lambda: anthropic.Anthropic(api_key="x")):
            with self.assertRaises(AssertionError):
                attempt()


# ----- the pipeline itself: main._execute with the real client, budget and Director validation over a fake SDK ----------


class HybridClient(T.FakeClient):
    """The pipeline's shared client: `messages.create` drafts the post (as in the existing dry-run test) and
    `with_options(...)`, the Director's only route, is served by a FakeSDK."""

    def __init__(self, director_script, *replies):
        super().__init__(*replies)
        self.sdk = FakeSDK(director_script)

    def with_options(self, **kw):
        return self.sdk.with_options(**kw)


class PipelineBase(T.BuildDryRun):
    flag = "1"
    director_script = None

    # the inherited BUILD test is the flag-off proof, run only where a subclass opts in
    test_build_dry_run_drafts_p_research_01_offline = None

    def setUp(self):
        super().setUp()
        self.client = HybridClient(self.director_script if self.director_script is not None else seq(reply()),
                                   T.build_reply(self.marker))
        self.sdk = self.client.sdk

        def refuse(*a, **k):
            raise AssertionError("network attempted")

        for patcher in (mock.patch.object(socket.socket, "connect", refuse), mock.patch.object(socket, "create_connection", refuse),
                        mock.patch.object(socket, "getaddrinfo", refuse)):
            patcher.start()
            self.addCleanup(patcher.stop)
        if self.flag is not None:
            env = mock.patch.dict(os.environ, {"DESIGN_ENGINE": self.flag})
            env.start()
            self.addCleanup(env.stop)

    def check_dry_run_was_inert(self, printed):
        self.assertEqual(self.forbidden, [], "nothing was sent, saved, approved or published")
        self.assertEqual({p: T._sha(p) for p in self.state_before}, self.state_before, "history and ledger untouched")
        self.assertNotIn("fake-anthropic", printed)
        self.assertNotIn("fake-bot-token", printed)


class LessonPipelineTests(PipelineBase):
    def test_the_lesson_path_uses_the_director_and_changes_only_the_picture(self):
        printed = self.run_build()
        final, drafted = self.finished[-1], self.drafts[0][3]
        self.assertEqual((final.image_source, final.design_meta["director"]), ("design", "director"))
        for name in ("text", "headline", "urls", "card", "try_it", "notes", "page", "lesson_id", "project_notes"):
            self.assertEqual(getattr(final, name), getattr(drafted, name), name)
        self.assertEqual(len(self.sdk.created), 1, "one Director request")
        self.assertEqual((self.sdk.options[0]["max_retries"], self.sdk.options[0]["timeout"].read), (0, 30.0))
        self.assertEqual(len(self.client.calls), 1, "the shared client's own calls: the lesson draft only")
        self.assertEqual(self.rendered, [], "the Pillow card was not needed")
        self.assertIn("1/4 call(s)", printed)
        self.assertIn("spend $0.007800 of $0.150000", printed)
        self.check_dry_run_was_inert(printed)

    def test_the_lesson_draft_prompt_is_not_changed_by_the_director(self):
        self.run_build()
        self.assertEqual(len(self.client.calls), 1)
        prompt = self.client.calls[0]["messages"][0]["content"]
        for word in ("recent_designs", "rejected_designs", "archetype", "palette"):
            self.assertNotIn(word, prompt)


class FailureMatrixPipelineTests(PipelineBase):
    def test_each_failure_still_produces_the_same_finished_lesson_card(self):
        wanted = ("timeout", "rate_limited", "overloaded", "authentication", "refusal", "malformed_json")
        cases = [c for c in failure_cases() if c[0] in wanted]
        self.assertEqual(len(cases), len(wanted))
        images = []
        for name, item, code in cases:
            with self.subTest(failure=name):
                self.sdk.scripted = seq(item)
                self.sdk.created.clear()
                self.sdk.options.clear()
                printed = self.run_build()
                final, drafted = self.finished[-1], self.drafts[-1][3]
                self.assertEqual(len(self.sdk.created), 1)
                self.assertEqual((final.image_source, final.design_meta["director"]), ("design", "rules"))
                self.assertEqual(final.design_meta["director_fallback"], code)
                self.assertEqual((final.text, final.card, final.page), (drafted.text, drafted.card, drafted.page))
                self.assertTrue(final.image.startswith(PNG))
                images.append(final.image)
                self.assertIn("Design Director:", printed)
                self.check_dry_run_was_inert(printed)
        self.assertEqual(len(set(images)), 1, "every failure falls back to the identical deterministic card")


class RegularPillarPipelineTests(PipelineBase):
    def setUp(self):
        super().setUp()
        self.drafted_posts, self.after_affiliate = [], []
        post = TS.make_draft(text="<b>A regular post, exactly as drafted</b>")

        def fake_draft_post(*a, **k):
            self.drafted_posts.append(post)
            return post

        real_affiliate = main.with_affiliate

        def spy_affiliate(*a, **k):
            result = real_affiliate(*a, **k)
            self.after_affiliate.append(result)
            return result

        extra = {"DEEP_SOURCES": "off"}
        for patcher in (mock.patch.object(main, "gather_sources", lambda *a, **k: ["a source"]),
                        mock.patch.object(main, "draft_post", fake_draft_post), mock.patch.object(main, "with_affiliate", spy_affiliate),
                        mock.patch.dict(os.environ, extra)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_regular(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main._execute(self.config, True, T.NOW, "mid", PILLARS["workflows"], None)
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_the_regular_post_path_uses_the_director_and_changes_only_the_picture(self):
        printed = self.run_regular()
        final, drafted = self.finished[-1], self.after_affiliate[-1]
        self.assertEqual((final.image_source, final.design_meta["director"]), ("design", "director"))
        untouched_but_the_picture(self, drafted, final)
        self.assertEqual(final.text, "<b>A regular post, exactly as drafted</b>")
        self.assertEqual(len(self.sdk.created), 1)
        self.assertEqual(self.client.calls, [], "the stubbed drafting made no shared-client call; the Director used its own route")
        self.assertEqual(self.rendered, [])
        self.assertIn("Design Director:", printed)
        self.check_dry_run_was_inert(printed)


class FlagOffPipelineTests(PipelineBase):
    flag = None  # DESIGN_ENGINE unset

    def test_build_dry_run_drafts_p_research_01_offline(self):
        self.client.replies = [T.build_reply(self.marker), "no svg in this reply"]
        T.BuildDryRun.test_build_dry_run_drafts_p_research_01_offline(self)  # the existing pre-P1.3 assertions, unchanged
        self.assertEqual((self.sdk.created, self.sdk.options), ([], []), "no Director request, no Director client")


class InvalidFlagPipelineTests(FlagOffPipelineTests):
    flag = "enabled"  # not a recognised value: OFF


class LiveRunWithTheFlagOnTests(PipelineBase):
    def test_a_live_run_never_builds_the_director_even_with_the_flag_on(self):
        built = []
        real = S.DesignStep.from_env.__func__

        def spy(cls, anthropic_client, **kw):
            result = real(cls, anthropic_client, **kw)
            built.append((kw.get("dry_run"), result))
            return result

        boom = AssertionError("the Director was constructed in a live run")
        with mock.patch.object(S.DesignStep, "from_env", classmethod(spy)), \
                mock.patch.object(S.DesignStep, "__init__", side_effect=boom), \
                mock.patch.object(A.AnthropicDirectorClient, "__init__", side_effect=boom), \
                mock.patch.object(B.BudgetManager, "__init__", side_effect=boom), \
                self.assertLogs("autopost.design.design_step", level="WARNING") as logs:
            with self.assertRaises(AssertionError) as ctx:
                main._execute(self.config, False, T.NOW, "mid", PILLARS["workflows"], None)
        self.assertIn("Telegram must not be called", str(ctx.exception), "stopped at the live path's first side effect (a Telegram client)")
        self.assertEqual(built, [(False, None)])
        self.assertIn(S.DESIGN_IGNORED, "\n".join(logs.output))
        self.assertEqual((self.sdk.created, self.sdk.options), ([], []))


if __name__ == "__main__":
    unittest.main()
