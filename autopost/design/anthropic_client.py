"""The Anthropic-backed Director client (P1.3-1b-2a).

`AnthropicDirectorClient.decide(request)` has the interface the offline Director already uses (`DirectorClient`): it
sends ONE structured-output request and returns the reply for `director.direct()` to check, or raises a
`DirectorClientError` whose `code` says what went wrong. It never retries, never logs a prompt or a reply, and never
reads a key: the Anthropic client object is handed in by the caller (the pipeline's existing one, or a fake in tests).

Per request it uses its own client configuration, whatever the caller's client was built with:
`with_options(max_retries=0, timeout=anthropic.Timeout(<limit>, connect=5))`. That SDK timeout applies to each phase of the
HTTP exchange (connect 5 s; send, receive and pool the configured limit each): httpx has no total-duration timeout, so a
server that keeps sending small chunks could outlast it. A separate OVERALL DEADLINE closes that gap: the request runs on a
daemon thread and `decide()` stops waiting after the configured limit (never more than 30 s), raises `timeout`, charges
the whole reservation and locks the run ("request_in_flight"). What that does and does not guarantee:
* `decide()` returns within the deadline (plus thread scheduling), however the transport behaves.
* The abandoned request cannot be cancelled from here; it ends by itself at the latest when its own per-phase timeouts
  expire, and its result is discarded (never parsed, never used, never charged twice).
* It is never retried (max_retries=0, no loop here) and no second request is sent this run: the lock refuses every later
  Director call, so there is no duplicate request. The daemon thread cannot hold the process open at exit.

Every request is reserved with the BudgetManager first and settled with the reported usage afterwards (budget.py). Any
failure after the request was sent is charged at the full reservation, because whether it was billed cannot be known.

This module is imported only when the Director is switched on (design_step.py loads it lazily). Nothing here runs, and
nothing is sent, unless a caller constructs the client and calls `decide`.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable

import anthropic

from .budget import EFFORTS, BudgetError, BudgetManager, Usage, format_usd
from .director import MAX_RESPONSE_CHARS, DirectorClientError, DirectorRequest

log = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 5.0

# Machine-readable failure codes (DirectorClientError.code; the Director records them as "client_<code>").
TIMEOUT, NETWORK, RATE_LIMITED, API_ERROR, OVERLOADED = "timeout", "network", "rate_limited", "api_error", "overloaded"
AUTHENTICATION, PERMISSION, BILLING, INVALID_REQUEST = "authentication", "permission", "billing", "invalid_request"
REFUSAL, TRUNCATED, MALFORMED_RESPONSE, MISSING_USAGE, UNKNOWN = ("refusal", "truncated", "malformed_response",
                                                                  "missing_usage", "unknown")
# Budget refusals keep the budget's own codes: unknown_model, output_limit, call_limit_draft, call_limit_run,
# input_too_large, spend_limit, bad_config, bad_settle, missing_usage.

# After these the same request would fail the same way, so the run makes no further Director calls.
LOCKING = frozenset({AUTHENTICATION, PERMISSION, BILLING, INVALID_REQUEST, RATE_LIMITED})
IN_FLIGHT = "request_in_flight"  # the budget lock set when the overall deadline passed with the request still running
# Whether waiting could help. Informational only: nothing here ever retries.
RETRYABLE = frozenset({TIMEOUT, NETWORK, RATE_LIMITED, API_ERROR, OVERLOADED})

_STATUS_CODES = {400: INVALID_REQUEST, 401: AUTHENTICATION, 402: BILLING, 403: PERMISSION, 404: INVALID_REQUEST,
                 408: TIMEOUT, 409: INVALID_REQUEST, 413: INVALID_REQUEST, 422: INVALID_REQUEST, 429: RATE_LIMITED,
                 504: TIMEOUT, 529: OVERLOADED}
_REQUEST_ID = re.compile(r"[A-Za-z0-9_\-]{1,64}")


class AnthropicDirectorError(DirectorClientError):
    """A typed Director client failure. `retryable` says whether waiting could help (nothing retries automatically)."""

    def __init__(self, code: str, message: str = "", *, request_id: str = "", status: int | None = None):
        super().__init__(code, message)
        self.request_id = request_id
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE


class _DeadlineExceeded(Exception):
    pass


def _run_with_deadline(call: Callable[[], object], seconds: float) -> object:
    """`call()` on a daemon thread, waited for at most `seconds`. Returns its result or re-raises its exception; raises
    _DeadlineExceeded when it is still running at the deadline (the thread is then abandoned: see the module notes)."""
    box: dict = {}
    finished = threading.Event()

    def work() -> None:
        try:
            box["value"] = call()
        except BaseException as exc:  # handed to the waiting thread; an abandoned run's outcome is never read
            box["error"] = exc
        finally:
            finished.set()

    threading.Thread(target=work, name="design-director-request", daemon=True).start()
    if not finished.wait(seconds):
        raise _DeadlineExceeded
    if "error" in box:
        raise box["error"]
    return box["value"]


def classify_exception(exc: BaseException) -> tuple[str, int | None]:
    """(code, HTTP status or None) for an exception raised by the SDK. Conservative: unknown things are "unknown"."""
    if isinstance(exc, anthropic.APITimeoutError):
        return TIMEOUT, None
    if isinstance(exc, anthropic.APIConnectionError):
        return NETWORK, None
    if isinstance(exc, anthropic.APIStatusError):
        status = getattr(exc, "status_code", None)
        if isinstance(status, int) and not isinstance(status, bool):
            if status in _STATUS_CODES:
                return _STATUS_CODES[status], status
            return (API_ERROR if status >= 500 else UNKNOWN), status
        return UNKNOWN, None
    return UNKNOWN, None


def _safe_request_id(value: object) -> str:
    return value if isinstance(value, str) and _REQUEST_ID.fullmatch(value) else ""


# ----- What a call leaves behind (no prompt, no reply) ---------------------------------------------------------------

@dataclass(frozen=True)
class CallRecord:
    model: str
    draft_key: str
    outcome: str  # "ok" or the error code
    input_tokens: int | None  # as reported by the API; None when not reported
    output_tokens: int | None
    cost: Decimal  # what the budget charged for this call
    latency_ms: int
    request_id: str
    stop_reason: str


class AnthropicDirectorClient:
    """`decide(request)` for one draft: one budgeted, non-retrying structured-output request."""

    def __init__(self, client: object, budget: BudgetManager, *, effort: str = "low", draft_key: str = "draft-1",
                 clock: Callable[[], float] = time.monotonic, timeout: object | None = None,
                 deadline: float | None = None):
        if effort not in EFFORTS:
            raise AnthropicDirectorError("bad_config", f"effort must be one of {EFFORTS}")
        limit = float(budget.limits.timeout_seconds)
        if deadline is not None and (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                                     or not 0 < deadline <= limit):
            raise AnthropicDirectorError("bad_config", f"deadline must be above 0 and at most {limit} seconds")
        self._client, self.budget, self.effort, self.draft_key, self._clock = client, budget, effort, draft_key, clock
        self._timeout = timeout
        self.deadline = float(deadline) if deadline is not None else limit  # overall seconds, never above the limit
        self.records: list[CallRecord] = []

    @property
    def last(self) -> CallRecord | None:
        return self.records[-1] if self.records else None

    def decide(self, request: DirectorRequest) -> object:
        try:
            reservation = self.budget.reserve(model=request.model, system=request.system, user=request.user,
                                              schema=request.schema, max_tokens=request.max_tokens,
                                              draft_key=self.draft_key)
        except BudgetError as exc:
            self._remember(request.model or "", exc.code, None, Decimal(0), 0, "", "")
            raise AnthropicDirectorError(exc.code, f"not sent: {exc.code}") from None

        started = self._clock()
        try:
            timeout = self._timeout if self._timeout is not None else anthropic.Timeout(
                float(self.budget.limits.timeout_seconds), connect=CONNECT_TIMEOUT_SECONDS)
            scoped = self._client.with_options(max_retries=0, timeout=timeout)
        except Exception as exc:  # nothing was sent
            self.budget.release_unsent(reservation)
            self._remember(request.model, UNKNOWN, None, Decimal(0), self._ms(started), "", "")
            raise AnthropicDirectorError(UNKNOWN, f"not sent: {type(exc).__name__}") from None
        try:
            response = _run_with_deadline(lambda: scoped.messages.create(
                model=request.model, max_tokens=request.max_tokens, system=request.system,
                messages=[{"role": "user", "content": request.user}],
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": request.schema}}),
                self.deadline)
        except _DeadlineExceeded:  # the request may still be running: charge it, stop calling, never retry
            charged = self.budget.settle_failure(reservation)
            self.budget.lock(IN_FLIGHT)
            self._remember(request.model, TIMEOUT, None, charged, self._ms(started), "", "")
            raise AnthropicDirectorError(TIMEOUT, f"no reply within the {self.deadline:g} s overall deadline") from None
        except Exception as exc:  # the request may have been sent: charge the worst case
            code, status = classify_exception(exc)
            charged = self.budget.settle_failure(reservation)
            if code in LOCKING:
                self.budget.lock(code)
            request_id = _safe_request_id(getattr(exc, "request_id", None))
            self._remember(request.model, code, None, charged, self._ms(started), request_id, "", status=status)
            raise AnthropicDirectorError(code, f"{type(exc).__name__}" + (f" (HTTP {status})" if status else ""),
                                         request_id=request_id, status=status) from None

        request_id = _safe_request_id(getattr(response, "_request_id", None))
        usage = Usage.from_response(getattr(response, "usage", None))
        charged = self.budget.settle(reservation, usage)  # no usage: the whole reservation is charged and the run locks
        if usage is None:
            log.warning("DESIGN_DIRECTOR the response had no usable usage; charged the worst case and stopped further calls")
        stop = getattr(response, "stop_reason", None)
        stop = stop if isinstance(stop, str) else ""
        latency = self._ms(started)

        def fail(code: str, message: str):
            self._remember(request.model, code, usage, charged, latency, request_id, stop)
            if code in LOCKING:
                self.budget.lock(code)
            raise AnthropicDirectorError(code, message, request_id=request_id)

        if stop == "refusal":
            fail(REFUSAL, "the model declined the request")
        if stop == "max_tokens":
            fail(TRUNCATED, "the reply was cut off at max_tokens")
        if stop != "end_turn":
            fail(MALFORMED_RESPONSE, f"unexpected stop_reason {stop[:20]!r}" if stop else "no stop_reason")
        text = self._single_text(getattr(response, "content", None))
        if text is None:
            fail(MALFORMED_RESPONSE, "the reply has no single text block")
        try:
            result = normalise_choice(text, request.schema)
        except ValueError:
            fail(MALFORMED_RESPONSE, "the reply is not a JSON object")
        self._remember(request.model, "ok", usage, charged, latency, request_id, stop)
        return result

    # -- helpers
    @staticmethod
    def _single_text(content: object) -> str | None:
        """The one text block's text. Thinking blocks are ignored; any other block type, no text block, several text
        blocks, or an empty text is a malformed reply (None)."""
        if not isinstance(content, (list, tuple)):
            return None
        texts = []
        for block in content:
            kind = getattr(block, "type", None)
            if kind in ("thinking", "redacted_thinking"):
                continue
            text = getattr(block, "text", None)
            if kind != "text" or not isinstance(text, str):
                return None
            texts.append(text)
        return texts[0] if len(texts) == 1 and texts[0].strip() else None

    def _ms(self, started: float) -> int:
        return max(0, int(round((self._clock() - started) * 1000)))

    def _remember(self, model: str, outcome: str, usage: Usage | None, cost: Decimal, latency_ms: int,
                  request_id: str, stop: str, *, status: int | None = None) -> None:
        record = CallRecord(model, self.draft_key, outcome, usage.input_tokens if usage else None,
                            usage.output_tokens if usage else None, cost, latency_ms, request_id, stop)
        self.records.append(record)
        log.info("DESIGN_DIRECTOR model=%s outcome=%s in=%s out=%s cost_usd=%s latency_ms=%d request_id=%s "
                 "calls=%d/%d spend_usd=%s/%s%s",
                 model or "-", outcome, "-" if usage is None else usage.input_tokens,
                 "-" if usage is None else usage.output_tokens, format_usd(cost), latency_ms, request_id or "-",
                 self.budget.calls, self.budget.limits.max_calls_per_run, format_usd(self.budget.spent),
                 format_usd(self.budget.limits.max_run_spend), f" http={status}" if status else "")


def normalise_choice(text: str, schema: dict) -> object:
    """The reply as a dict, with enum-valued fields brought to the exact catalogue spelling when (and only when) the
    reply differs from it by letter case or surrounding spaces and exactly one catalogue value matches. The Director's own
    validator then checks the result as usual: a value that is not in the catalogue is left as it is and rejected there.

    Raises ValueError for text that is not a JSON object. A reply larger than the Director's response limit is returned
    unchanged (as text) so the Director rejects it by its own size rule."""
    if len(text) > MAX_RESPONSE_CHARS:
        return text
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("not JSON") from None
    if not isinstance(data, dict):
        raise ValueError("not an object")
    props = schema.get("properties", {}) if isinstance(schema, dict) else {}
    for key, rule in props.items():
        options, value = rule.get("enum") if isinstance(rule, dict) else None, data.get(key)
        if not options or not isinstance(value, str) or value in options:
            continue
        found = [o for o in options if isinstance(o, str) and o.casefold() == value.strip().casefold()]
        if len(found) == 1:
            data[key] = found[0]
    return data
