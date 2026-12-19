"""The Anthropic-backed Director client (P1.3-1b-2a), tested with a fake SDK object only.

No `anthropic.Anthropic` is ever constructed here, no socket is opened and nothing sleeps: the SDK is a fake with
`with_options(...)` and `messages.create(...)`, and every failure is built from the SDK's own exception classes with a
hand-made response object (no request is sent). If any of that were attempted the guards in setUp would fail the test."""
import ast
import json
import os
import socket
import threading
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import anthropic
import httpx2

from autopost import brand
from autopost.design import anthropic_client as A
from autopost.design import budget as B
from autopost.design import director as D
from autopost.design.samples import SYNTHETIC
from autopost.design.spec import Content
from tests.test_design_director import choice_dict, content_of

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = "claude-sonnet-5-5"
REQ = httpx2.Request("POST", "https://example.invalid/v1/messages")  # never sent


def text_block(text):
    return SimpleNamespace(type="text", text=text)


def reply(text=None, *, stop="end_turn", usage=(2400, 300), request_id="req_abc123", content=None, **extra):
    if text is None and content is None:
        text = json.dumps(choice_dict())
    resp = SimpleNamespace(
        content=content if content is not None else [text_block(text)], stop_reason=stop,
        usage=None if usage is None else SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1]),
        _request_id=request_id)
    for k, v in extra.items():
        setattr(resp, k, v)
    return resp


def status_error(cls, status, message="SECRET-BODY-should-never-be-logged"):
    return cls(message, response=httpx2.Response(status, request=REQ, headers={"request-id": "req_err999"}), body=None)


class FakeSDK:
    """`with_options(...)` returns a scoped object; `messages.create(**kw)` returns or raises the scripted reply."""

    def __init__(self, scripted=None):
        self.scripted, self.created, self.options = scripted, [], []
        self.messages = SimpleNamespace(create=self._create)
        self.max_retries = 2  # what the pipeline's own client would be configured with: must not be used

    def with_options(self, **kw):
        self.options.append(kw)
        return self

    def _create(self, **kw):
        self.created.append(kw)
        out = self.scripted(kw) if callable(self.scripted) else self.scripted
        if isinstance(out, BaseException):
            raise out
        return out


def make_request(content=None, **cfg):
    cfg = D.DirectorConfig(model=cfg.pop("model", MODEL), max_tokens=cfg.pop("max_tokens", 2000), **cfg)
    return D.build_request(D.build_input(content or content_of(0), config=cfg), cfg)


class ClientCase(unittest.TestCase):
    def setUp(self):
        def refuse(*a, **k):
            raise AssertionError("network, sleep or real client attempted")

        for patcher in (mock.patch.object(socket.socket, "connect", refuse), mock.patch.object(socket, "create_connection", refuse),
                        mock.patch.object(socket, "getaddrinfo", refuse), mock.patch.object(time, "sleep", refuse),
                        mock.patch.object(anthropic, "Anthropic", refuse), mock.patch.object(anthropic, "AsyncAnthropic", refuse)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def client(self, scripted=None, *, limits=None, effort="low", draft="draft-1", budget=None, **kw):
        self.sdk = FakeSDK(scripted if scripted is not None else reply())
        self.budget = budget or B.BudgetManager(limits or B.BudgetLimits())
        return A.AnthropicDirectorClient(self.sdk, self.budget, effort=effort, draft_key=draft, **kw)


class RequestShapeTests(ClientCase):
    def test_a_valid_reply_is_returned_for_the_director_to_check(self):
        c = self.client()
        got = c.decide(make_request())
        self.assertEqual(got, choice_dict())
        self.assertEqual(len(self.sdk.created), 1)

    def test_the_request_uses_the_directors_model_schema_prompts_and_token_limit(self):
        req = make_request()
        self.client().decide(req)
        sent = self.sdk.created[0]
        self.assertEqual(sent["model"], MODEL)
        self.assertEqual(sent["max_tokens"], 2000)
        self.assertEqual(sent["system"], req.system)
        self.assertEqual(sent["messages"], [{"role": "user", "content": req.user}])
        self.assertEqual(sent["output_config"], {"effort": "low", "format": {"type": "json_schema", "schema": req.schema}})
        self.assertEqual(set(sent), {"model", "max_tokens", "system", "messages", "output_config"})  # no tools, thinking, prefill

    def test_each_request_gets_its_own_no_retry_short_timeout_configuration(self):
        self.client().decide(make_request())
        self.assertEqual(len(self.sdk.options), 1)
        opts = self.sdk.options[0]
        self.assertEqual(set(opts), {"max_retries", "timeout"})
        self.assertEqual(opts["max_retries"], 0)
        self.assertIsInstance(opts["timeout"], anthropic.Timeout)
        self.assertEqual((opts["timeout"].connect, opts["timeout"].read, opts["timeout"].write), (5.0, 30.0, 30.0))
        self.assertEqual(self.sdk.max_retries, 2)  # the shared client itself was not reconfigured

    def test_the_timeout_follows_the_configured_limit(self):
        self.client(limits=B.BudgetLimits(timeout_seconds=12)).decide(make_request())
        self.assertEqual(self.sdk.options[0]["timeout"].read, 12.0)

    def test_effort_is_passed_and_validated(self):
        for effort in B.EFFORTS:
            self.client(effort=effort).decide(make_request())
            self.assertEqual(self.sdk.created[0]["output_config"]["effort"], effort)
        for bad in ("xhigh", "max", "", "LOW", None):
            with self.assertRaises(A.AnthropicDirectorError) as ctx:
                A.AnthropicDirectorClient(FakeSDK(), B.BudgetManager(), effort=bad)
            self.assertEqual(ctx.exception.code, "bad_config")

    def test_the_director_accepts_the_clients_reply_end_to_end(self):
        c = self.client()
        result = D.direct(content_of(0), c, config=D.DirectorConfig(model=MODEL, max_tokens=2000))
        self.assertEqual((result.source, result.reason_code), ("director", ""))
        self.assertEqual(len(self.sdk.created), 1)


class ReplyHandlingTests(ClientCase):
    def fails(self, response, code, **kw):
        c = self.client(response, **kw)
        with self.assertRaises(A.AnthropicDirectorError) as ctx:
            c.decide(make_request())
        self.assertEqual(ctx.exception.code, code, ctx.exception)
        self.assertEqual(len(self.sdk.created), 1, "exactly one request, no retry")
        return c, ctx.exception

    def test_a_refusal(self):
        c, exc = self.fails(reply("I cannot help with that.", stop="refusal"), "refusal")
        self.assertFalse(exc.retryable)
        self.assertEqual(c.last.outcome, "refusal")
        self.assertEqual(c.last.input_tokens, 2400)  # usage is still settled

    def test_a_truncated_reply(self):
        _, exc = self.fails(reply('{"archetype": "ste', stop="max_tokens"), "truncated")
        self.assertFalse(exc.retryable)

    def test_replies_that_are_not_a_json_object(self):
        for text in ("not json", "{", "[1, 2]", "42", "null", '"steps"', "", "   "):
            self.fails(reply(text), "malformed_response")

    def test_missing_or_unusable_text_blocks(self):
        thinking = SimpleNamespace(type="thinking", thinking="hmm", signature="s")
        tool = SimpleNamespace(type="tool_use", id="t", name="x", input={})
        for content in ([], None, "text", [thinking], [tool], [text_block("{}"), text_block("{}")],
                        [thinking, tool, text_block("{}")], [SimpleNamespace(type="text")], [object()]):
            response = reply(content=content) if content is not None else \
                SimpleNamespace(content=None, stop_reason="end_turn", usage=SimpleNamespace(input_tokens=1, output_tokens=1))
            self.fails(response, "malformed_response")

    def test_thinking_blocks_are_ignored_next_to_one_text_block(self):
        thinking = SimpleNamespace(type="thinking", thinking="hmm", signature="s")
        redacted = SimpleNamespace(type="redacted_thinking", data="x")
        c = self.client(reply(content=[thinking, redacted, text_block(json.dumps(choice_dict()))]))
        self.assertEqual(c.decide(make_request()), choice_dict())

    def test_unexpected_stop_reasons_and_response_shapes(self):
        for stop in (None, "", "tool_use", "pause_turn", "stop_sequence", 5):
            self.fails(reply(stop=stop), "malformed_response")
        self.fails(object(), "malformed_response")
        self.fails(lambda kw: None, "malformed_response")
        self.fails(SimpleNamespace(), "malformed_response")

    def test_an_oversized_reply_is_left_whole_for_the_directors_own_size_check(self):
        big = json.dumps(choice_dict(concept="x" * 20_000))
        got = self.client(reply(big)).decide(make_request())
        self.assertIsInstance(got, str)
        result = D.direct(content_of(0), self.client(reply(big)), config=D.DirectorConfig(model=MODEL, max_tokens=2000))
        self.assertEqual(result.reason_code, "oversized_response")

    def test_usage_and_request_id_are_captured(self):
        ticks = iter([100.0, 100.4])
        c = self.client(reply(usage=(2000, 300), request_id="req_01ABCdef-9"), clock=lambda: next(ticks))
        c.decide(make_request())
        r = c.last
        self.assertEqual((r.model, r.draft_key, r.outcome, r.input_tokens, r.output_tokens, r.request_id, r.stop_reason),
                         (MODEL, "draft-1", "ok", 2000, 300, "req_01ABCdef-9", "end_turn"))
        self.assertEqual(r.cost, Decimal("0.007"))
        self.assertEqual(r.latency_ms, 400)
        self.assertEqual((self.budget.spent, self.budget.reserved, self.budget.calls), (Decimal("0.007"), Decimal(0), 1))

    def test_an_unsafe_request_id_is_dropped_not_logged(self):
        for rid in ("req 1 secret", "x" * 80, "a\nb", None, 5, "sk-ant-api03-" + "z" * 80):
            c = self.client(reply(request_id=rid))
            c.decide(make_request())
            self.assertEqual(c.last.request_id, "")

    def test_missing_usage_is_charged_at_the_worst_case_and_locks_further_calls(self):
        req = make_request()
        c = self.client(reply(usage=None))
        self.assertEqual(c.decide(req), choice_dict())  # this reply is still usable
        reserved = B.PRICES[MODEL].cost(B.input_token_bound(req.system, req.user, req.schema), 2000)
        self.assertEqual(self.budget.spent, reserved)
        self.assertEqual(self.budget.locked, "missing_usage")
        self.assertIsNone(c.last.input_tokens)
        other = A.AnthropicDirectorClient(self.sdk, self.budget, draft_key="draft-2")
        self.sdk.created.clear()
        with self.assertRaises(A.AnthropicDirectorError) as ctx:
            other.decide(req)
        self.assertEqual(ctx.exception.code, "missing_usage")
        self.assertEqual(self.sdk.created, [])

    def test_malformed_usage_is_treated_like_missing_usage(self):
        bad = SimpleNamespace(input_tokens=-5, output_tokens="x")
        c = self.client(lambda kw: SimpleNamespace(content=[text_block(json.dumps(choice_dict()))], stop_reason="end_turn",
                                                   usage=bad, _request_id="req_1"))
        c.decide(make_request())
        self.assertEqual(self.budget.locked, "missing_usage")
        self.assertGreater(self.budget.spent, Decimal(0))


class EnumCaseTests(ClientCase):
    def test_only_case_and_edge_spaces_are_normalised_to_the_catalogue_spelling(self):
        loud = choice_dict(archetype="Steps", variant=" LIST ", palette="Graphite", mood="EDITORIAL", background="Glow",
                           emphasis="Marker")
        got = self.client(reply(json.dumps(loud))).decide(make_request())
        self.assertEqual({k: got[k] for k in ("archetype", "variant", "palette", "mood", "background", "emphasis")},
                         {k: choice_dict()[k] for k in ("archetype", "variant", "palette", "mood", "background", "emphasis")})
        self.assertEqual((got["concept"], got["rationale"]), ("A calm explainer", "Steps suit a list."))  # free text untouched
        self.assertEqual(got["title_weight"], 700)

    def test_a_value_that_is_not_in_the_catalogue_is_left_for_the_validator_to_reject(self):
        for field, value in (("archetype", "stepz"), ("palette", "graphite2"), ("variant", "li st"), ("mood", ""),
                             ("archetype", "steps; DROP")):
            got = self.client(reply(json.dumps(choice_dict(**{field: value})))).decide(make_request())
            self.assertEqual(got[field], value)
            result = D.direct(content_of(0), self.client(reply(json.dumps(choice_dict(**{field: value})))),
                              config=D.DirectorConfig(model=MODEL, max_tokens=2000))
            self.assertEqual(result.source, "rules", (field, value))

    def test_free_text_and_numbers_are_never_changed(self):
        got = self.client(reply(json.dumps(choice_dict(concept="STEPS", rationale="Glow"))), ).decide(make_request())
        self.assertEqual((got["concept"], got["rationale"]), ("STEPS", "Glow"))
        got = self.client(reply(json.dumps(choice_dict(title_weight=600)))).decide(make_request())
        self.assertEqual(got["title_weight"], 600)

    def test_a_normalised_casing_still_has_to_pass_the_real_validator(self):
        result = D.direct(content_of(0), self.client(reply(json.dumps(choice_dict(archetype="STEPS", palette="GRAPHITE")))),
                          config=D.DirectorConfig(model=MODEL, max_tokens=2000))
        self.assertEqual((result.source, result.choice.archetype, result.choice.palette), ("director", "steps", "graphite"))


class ErrorMappingTests(ClientCase):
    CASES = [
        (lambda: anthropic.APITimeoutError(request=REQ), "timeout", None, True),
        (lambda: anthropic.APIConnectionError(request=REQ), "network", None, True),
        (lambda: status_error(anthropic.RateLimitError, 429), "rate_limited", 429, True),
        (lambda: status_error(anthropic.EnforcedSpendLimitReachedError, 429), "rate_limited", 429, True),
        (lambda: status_error(anthropic.AuthenticationError, 401), "authentication", 401, False),
        (lambda: status_error(anthropic.PermissionDeniedError, 403), "permission", 403, False),
        (lambda: status_error(anthropic.BadRequestError, 400), "invalid_request", 400, False),
        (lambda: status_error(anthropic.NotFoundError, 404), "invalid_request", 404, False),
        (lambda: status_error(anthropic.UnprocessableEntityError, 422), "invalid_request", 422, False),
        (lambda: status_error(anthropic.RequestTooLargeError, 413), "invalid_request", 413, False),
        (lambda: status_error(anthropic.PaymentRequiredError, 402), "billing", 402, False),
        (lambda: status_error(anthropic.RequestTimeoutError, 408), "timeout", 408, True),
        (lambda: status_error(anthropic.GatewayTimeoutError, 504), "timeout", 504, True),
        (lambda: status_error(anthropic.InternalServerError, 500), "api_error", 500, True),
        (lambda: status_error(anthropic.ServiceUnavailableError, 503), "api_error", 503, True),
        (lambda: status_error(anthropic.OverloadedError, 529), "overloaded", 529, True),
        (lambda: RuntimeError("SECRET-BODY-should-never-be-logged"), "unknown", None, False),
        (lambda: ValueError("x"), "unknown", None, False),
    ]

    def test_every_sdk_failure_maps_to_a_typed_code_and_makes_exactly_one_request(self):
        for make, code, status, retryable in self.CASES:
            c = self.client(make())
            with self.assertRaises(A.AnthropicDirectorError, msg=code) as ctx:
                c.decide(make_request())
            exc = ctx.exception
            self.assertEqual((exc.code, exc.status, exc.retryable), (code, status, retryable), type(make()).__name__)
            self.assertIsInstance(exc, D.DirectorClientError)
            self.assertEqual(len(self.sdk.created), 1, "an error is never retried")
            self.assertNotIn("SECRET-BODY", str(exc))
            self.assertEqual(c.last.outcome, code)

    def test_a_failed_call_is_charged_its_whole_reservation(self):
        c = self.client(status_error(anthropic.InternalServerError, 500))
        req = make_request()
        with self.assertRaises(A.AnthropicDirectorError):
            c.decide(req)
        expected = B.PRICES[MODEL].cost(B.input_token_bound(req.system, req.user, req.schema), 2000)
        self.assertEqual((self.budget.spent, self.budget.reserved, c.last.cost), (expected, Decimal(0), expected))

    def test_errors_that_would_repeat_lock_the_run_and_transient_ones_do_not(self):
        locking = {"authentication", "permission", "billing", "invalid_request", "rate_limited"}
        for make, code, status, retryable in self.CASES:
            c = self.client(make())
            with self.assertRaises(A.AnthropicDirectorError):
                c.decide(make_request())
            self.assertEqual(bool(self.budget.locked), code in locking, code)

    def test_no_second_request_in_the_same_draft_and_none_after_a_locking_error(self):
        c = self.client(status_error(anthropic.RateLimitError, 429))
        with self.assertRaises(A.AnthropicDirectorError):
            c.decide(make_request())
        with self.assertRaises(A.AnthropicDirectorError) as ctx:
            c.decide(make_request())
        self.assertEqual(ctx.exception.code, "rate_limited")  # refused locally with the original reason
        self.assertEqual(len(self.sdk.created), 1)

    def test_with_options_failing_sends_nothing_and_costs_nothing(self):
        c = self.client()

        def boom(**kw):
            raise RuntimeError("cannot configure")

        self.sdk.with_options = boom
        with self.assertRaises(A.AnthropicDirectorError) as ctx:
            c.decide(make_request())
        self.assertEqual(ctx.exception.code, "unknown")
        self.assertEqual((self.budget.spent, self.budget.calls), (Decimal(0), 1))
        self.assertEqual(self.sdk.created, [])

    def test_the_directors_reason_codes_carry_the_typed_code(self):
        for make, code, _, _ in self.CASES:
            c = self.client(make())
            result = D.direct(content_of(0), c, config=D.DirectorConfig(model=MODEL, max_tokens=2000))
            self.assertEqual((result.source, result.reason_code), ("rules", f"client_{code}"))
        result = D.direct(content_of(0), Raiser(RuntimeError("x")))
        self.assertEqual(result.reason_code, "client_error")  # an untyped exception keeps the old code


class Raiser:
    def __init__(self, exc):
        self.exc = exc

    def decide(self, request):
        raise self.exc


def workers():
    return [t for t in threading.enumerate() if t.name == "design-director-request"]


def join_workers(seconds=5):
    for t in workers():
        t.join(seconds)


class DeadlineTests(ClientCase):
    """The overall operation deadline: the SDK's own timeouts are per phase, so decide() enforces a total one."""

    def stalled(self, deadline=0.1, **kw):
        gate, started = threading.Event(), threading.Event()

        def scripted(kwargs):
            started.set()
            gate.wait(10)
            return reply()

        self.addCleanup(gate.set)
        self.addCleanup(join_workers)
        return self.client(scripted, deadline=deadline, **kw), gate, started

    def test_a_stalled_request_is_abandoned_at_the_deadline(self):
        c, gate, started = self.stalled(deadline=0.1)
        req = make_request()
        t0 = time.monotonic()
        with self.assertRaises(A.AnthropicDirectorError) as ctx:
            c.decide(req)
        self.assertLess(time.monotonic() - t0, 3.0)  # returned long before the stalled call would have
        self.assertTrue(started.is_set())
        self.assertEqual((ctx.exception.code, ctx.exception.retryable), ("timeout", True))
        self.assertIn("overall deadline", str(ctx.exception))
        expected = B.PRICES[MODEL].cost(B.input_token_bound(req.system, req.user, req.schema), 2000)
        self.assertEqual((self.budget.spent, self.budget.reserved), (expected, Decimal(0)))  # charged in full
        self.assertEqual(self.budget.locked, "request_in_flight")
        self.assertEqual(c.last.outcome, "timeout")
        self.assertEqual(len(self.sdk.created), 1)

    def test_a_timed_out_operation_is_never_retried_or_duplicated(self):
        c, gate, started = self.stalled(deadline=0.05, limits=B.BudgetLimits())
        with self.assertRaises(A.AnthropicDirectorError):
            c.decide(make_request())
        for client in (c, A.AnthropicDirectorClient(self.sdk, self.budget, draft_key="another-draft")):
            with self.assertRaises(A.AnthropicDirectorError) as ctx:
                client.decide(make_request())
            self.assertEqual(ctx.exception.code, "request_in_flight")  # refused locally
        gate.set()  # the abandoned request now "finishes"
        join_workers()
        self.assertEqual(len(self.sdk.created), 1, "no second request, before or after the late reply")
        self.assertEqual(len(self.sdk.options), 1)
        self.assertEqual((self.budget.calls, self.budget.reserved), (1, Decimal(0)))
        self.assertEqual([r.outcome for r in c.records], ["timeout", "request_in_flight"])

    def test_a_late_reply_is_discarded_and_not_charged_again(self):
        c, gate, started = self.stalled(deadline=0.05)
        with self.assertRaises(A.AnthropicDirectorError):
            c.decide(make_request())
        spent = self.budget.spent
        gate.set()
        join_workers()
        self.assertEqual(self.budget.spent, spent)
        self.assertEqual([r.outcome for r in c.records], ["timeout"])  # the late result was never turned into a call record

    def test_the_request_runs_on_a_named_daemon_thread_that_cannot_hold_the_process_open(self):
        c, gate, started = self.stalled(deadline=0.2)
        errors = []
        t = threading.Thread(target=lambda: errors.append(self._call(c)))
        t.start()
        self.assertTrue(started.wait(5))
        live = workers()
        self.assertEqual(len(live), 1)
        self.assertTrue(live[0].daemon)
        t.join(5)
        self.assertEqual(errors, ["timeout"])

    def _call(self, c):
        try:
            c.decide(make_request())
        except A.AnthropicDirectorError as exc:
            return exc.code
        return "no error"

    def test_a_prompt_reply_is_unaffected_and_leaves_no_thread_behind(self):
        c = self.client(reply(), deadline=5)
        self.assertEqual(c.decide(make_request()), choice_dict())
        join_workers()
        self.assertEqual(workers(), [])
        self.assertEqual(self.budget.locked, "")

    def test_errors_raised_by_the_request_cross_the_thread_unchanged(self):
        c = self.client(status_error(anthropic.RateLimitError, 429), deadline=5)
        with self.assertRaises(A.AnthropicDirectorError) as ctx:
            c.decide(make_request())
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("rate_limited", 429))

    def test_the_deadline_defaults_to_the_configured_timeout_and_can_only_be_lowered(self):
        self.assertEqual(self.client().deadline, 30.0)
        self.assertEqual(self.client(limits=B.BudgetLimits(timeout_seconds=12)).deadline, 12.0)
        self.assertEqual(self.client(deadline=30).deadline, 30.0)
        self.assertEqual(self.client(deadline=0.5).deadline, 0.5)
        for bad in (31, 30.001, 60, 0, -1, True, "5", None.__class__):
            with self.assertRaises(A.AnthropicDirectorError, msg=repr(bad)) as ctx:
                self.client(deadline=bad)
            self.assertEqual(ctx.exception.code, "bad_config")
        with self.assertRaises(A.AnthropicDirectorError):
            self.client(limits=B.BudgetLimits(timeout_seconds=12), deadline=13)

    def test_the_per_phase_sdk_timeout_is_still_set_alongside_the_deadline(self):
        self.client().decide(make_request())
        opts = self.sdk.options[0]
        self.assertEqual((opts["max_retries"], opts["timeout"].connect, opts["timeout"].read), (0, 5.0, 30.0))

    def test_the_director_falls_back_quickly_when_the_request_stalls(self):
        c, gate, started = self.stalled(deadline=0.1)
        t0 = time.monotonic()
        result = D.direct(content_of(0), c, config=D.DirectorConfig(model=MODEL, max_tokens=2000))
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual((result.source, result.reason_code), ("rules", "client_timeout"))


class BudgetRefusalTests(ClientCase):
    def refused(self, code, req=None, **kw):
        c = self.client(**kw)
        with self.assertRaises(A.AnthropicDirectorError) as ctx:
            c.decide(req or make_request())
        self.assertEqual(ctx.exception.code, code)
        self.assertEqual(self.sdk.created, [], "a refused call is never sent")
        self.assertEqual(self.sdk.options, [])
        return c

    def test_unknown_or_missing_model(self):
        self.refused("unknown_model", make_request(model="claude-opus-5-5"))
        self.refused("unknown_model", make_request(model=None))

    def test_output_limit_input_limit_and_call_limits(self):
        self.refused("output_limit", make_request(max_tokens=4000))
        big = make_request(model=MODEL)
        big = D.DirectorRequest(big.system, "u" * 9000, big.payload, big.schema, big.model, big.max_tokens)
        self.refused("input_too_large", big)

    def test_the_run_and_draft_limits(self):
        c = self.client(reply())
        c.decide(make_request())
        with self.assertRaises(A.AnthropicDirectorError) as ctx:
            c.decide(make_request())
        self.assertEqual(ctx.exception.code, "call_limit_draft")
        for i in range(3):
            A.AnthropicDirectorClient(self.sdk, self.budget, draft_key=f"x{i}").decide(make_request())
        with self.assertRaises(A.AnthropicDirectorError) as ctx:
            A.AnthropicDirectorClient(self.sdk, self.budget, draft_key="x9").decide(make_request())
        self.assertEqual(ctx.exception.code, "call_limit_run")
        self.assertEqual(len(self.sdk.created), 4)

    def test_the_spend_limit(self):
        self.refused("spend_limit", limits=B.BudgetLimits(max_run_spend=Decimal("0.001")))

    def test_the_director_falls_back_with_the_budget_code(self):
        c = self.client(limits=B.BudgetLimits(max_run_spend=Decimal("0.001")))
        result = D.direct(content_of(0), c, config=D.DirectorConfig(model=MODEL, max_tokens=2000))
        self.assertEqual((result.source, result.reason_code), ("rules", "client_spend_limit"))


class SafetyTests(ClientCase):
    def test_nothing_sensitive_is_logged(self):
        content = content_of(0)
        req = make_request(content)
        key = "sk-ant-api03-FAKEKEYVALUE0123456789"
        with self.assertLogs("autopost.design.anthropic_client", level="DEBUG") as logs:
            self.client(reply(request_id="req_abc123")).decide(req)
            for make, *_ in ErrorMappingTests.CASES[:4]:
                c = self.client(make())
                with self.assertRaises(A.AnthropicDirectorError):
                    c.decide(req)
        text = "\n".join(logs.output)
        self.assertIn("DESIGN_DIRECTOR", text)
        self.assertIn("req_abc123", text)
        self.assertIn("model=claude-sonnet-5-5", text)
        for secret in (content.title, content.subtitle, req.system[:60], req.user[:60], "A calm explainer", "Steps suit",
                       "SECRET-BODY", key, "api_key", "sk-ant"):
            self.assertNotIn(secret, text)

    def test_the_log_line_has_the_cost_latency_and_budget_fields(self):
        with self.assertLogs("autopost.design.anthropic_client", level="INFO") as logs:
            self.client(reply(usage=(2000, 300))).decide(make_request())
        line = logs.output[0]
        for part in ("outcome=ok", "in=2000", "out=300", "cost_usd=0.007000", "latency_ms=", "calls=1/4",
                     "spend_usd=0.007000/0.150000"):
            self.assertIn(part, line)

    def test_the_client_never_reads_keys_or_the_environment_or_builds_a_client(self):
        with open(os.path.join(ROOT, "autopost", "design", "anthropic_client.py"), encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                imported.add((node.module or "").split(".")[0])
        self.assertEqual(imported & {"os", "requests", "httpx", "httpx2", "socket", "subprocess"}, set())
        for text in ("getenv", "environ", "api_key", "ANTHROPIC_API_KEY", "Anthropic(", "AsyncAnthropic", "sleep(", "retry("):
            self.assertNotIn(text, src.replace("max_retries=0", ""), text)

    def test_the_directors_own_module_still_imports_no_api_library(self):
        with open(os.path.join(ROOT, "autopost", "design", "director.py"), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                imported.add((node.module or "").split(".")[0])
            elif isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
        self.assertEqual(imported & {"anthropic", "requests", "httpx", "httpx2", "os", "socket"}, set())

    def test_the_post_copy_is_not_touched_by_the_client(self):
        for s in SYNTHETIC[:5]:
            c = Content.from_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=brand.TELEGRAM_HANDLE,
                                  try_it=s["try_it"])
            before = (c, c.required(), c.optional())
            req = make_request(c)
            self.client(reply()).decide(req)
            self.assertEqual((c, c.required(), c.optional()), before)
            self.assertNotIn(c.title, json.dumps(req.schema))


if __name__ == "__main__":
    unittest.main()
