"""Pricing allowlist and a conservative spend/call budget for Director requests (P1.3-1b-2a).

Nothing here talks to the network. The budget manager is asked for permission BEFORE every request and told what the
request really cost AFTER it. It never lets a call through when the price, the size of the request or the remaining
budget cannot be established, and it never records a call as free:

* the price list is an explicit allowlist (below); an unlisted model is refused, never guessed;
* the whole request is counted: system prompt, user prompt, the structured-output JSON schema and a fixed allowance
  for the request framing and the instructions the API adds for structured outputs;
* input tokens are bounded from above by the UTF-8 byte length of those parts (see `input_token_bound`);
* the full `max_tokens` is reserved as output cost before the call, so the worst case is always paid for up front;
* after the call the reservation is replaced by the cost of the usage the API reported. Missing or malformed usage is
  charged at the full reservation and locks the budget, so no further call is made;
* all arithmetic is `decimal.Decimal`: there is no floating-point comparison anywhere.

Prices: Anthropic pricing page and models overview, fetched 2026-12-18 (platform.claude.com/docs/en/about-claude/pricing).
Claude Sonnet 5.5, `claude-sonnet-5-5`: $2 per million input tokens, $10 per million output tokens.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Mapping

# ----- Pricing -------------------------------------------------------------------------------------------------------

MILLION = Decimal(1_000_000)
PRICES_SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
PRICES_VERIFIED = "2026-12-18"


@dataclass(frozen=True)
class ModelPrice:
    input_per_mtok: Decimal
    output_per_mtok: Decimal

    def cost(self, input_tokens: int, output_tokens: int) -> Decimal:
        return (Decimal(input_tokens) * self.input_per_mtok + Decimal(output_tokens) * self.output_per_mtok) / MILLION


# Only models whose price has been verified against the official page are listed. Add a model here (with its source and
# date above) before it can be used; nothing falls back to a default price.
PRICES: Mapping[str, ModelPrice] = {
    "claude-sonnet-5-5": ModelPrice(Decimal("2"), Decimal("10")),
}
DEFAULT_MODEL = "claude-sonnet-5-5"
EFFORTS = ("low", "medium", "high")  # DESIGN_DIRECTOR_EFFORT; xhigh and max are not offered: they spend more on a small task


def format_usd(amount: Decimal) -> str:
    return str(amount.quantize(Decimal("0.000001")))

# ----- Estimating the input -----------------------------------------------------------------------------------------

# The API adds an instruction explaining the output format when structured outputs are used, and the request has its own
# framing (roles, parameters). Neither size is published, so a fixed allowance covers them. This is an assumption.
REQUEST_OVERHEAD_TOKENS = 1_500


def input_token_bound(system: str, user: str, schema: object) -> int:
    """A deliberately high count of the input tokens of the WHOLE request: the system prompt, the user prompt and the
    JSON schema (each as UTF-8 bytes, one token per byte) plus REQUEST_OVERHEAD_TOKENS.

    Limits of the method: a real tokenizer produces far fewer tokens than bytes for ordinary text (roughly one per three
    to four characters), so this overstates the cost on purpose. The claim "never more tokens than bytes" is an
    assumption about byte-level tokenizers, not something the API guarantees; the real count is only known from the
    response's `usage`, which is what the spend is settled with. A schema that cannot be serialised is not estimated."""
    schema_text = json.dumps(schema, ensure_ascii=True)  # the escaped form is never shorter than what is sent
    size = sum(len(part.encode("utf-8")) for part in (system, user, schema_text))
    return size + REQUEST_OVERHEAD_TOKENS


# ----- Limits and their configuration -------------------------------------------------------------------------------

# The approved limits are hard maximums, equal to the defaults: a configured value may lower one but never raise it. A value
# above a ceiling is a configuration error (the Director stays unavailable for the run), never a larger budget.
HARD_MAX_CALLS_PER_DRAFT = 1
HARD_MAX_CALLS_PER_RUN = 4
HARD_MAX_OUTPUT_TOKENS = 2_000
HARD_MAX_INPUT_TOKENS = 8_000  # the bound the $0.15 run cap was sized against (see input_token_bound)
HARD_MAX_RUN_SPEND = Decimal("0.15")
HARD_MAX_TIMEOUT_SECONDS = 30


class BudgetError(Exception):
    """The budget refused a call, or its configuration is unusable. `code` is machine-readable."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


@dataclass(frozen=True)
class BudgetLimits:
    max_calls_per_draft: int = 1
    max_calls_per_run: int = 4
    max_output_tokens: int = 2_000
    max_input_tokens: int = 8_000  # the upper bound from input_token_bound(), not a measured count
    max_run_spend: Decimal = Decimal("0.15")
    timeout_seconds: int = 30

    def __post_init__(self):
        for name, ceiling in (("max_calls_per_draft", HARD_MAX_CALLS_PER_DRAFT),
                              ("max_calls_per_run", HARD_MAX_CALLS_PER_RUN),
                              ("max_output_tokens", HARD_MAX_OUTPUT_TOKENS),
                              ("max_input_tokens", HARD_MAX_INPUT_TOKENS),
                              ("timeout_seconds", HARD_MAX_TIMEOUT_SECONDS)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= ceiling:
                raise BudgetError("bad_config", f"{name} must be a whole number from 1 to {ceiling}")
        spend = self.max_run_spend
        if isinstance(spend, bool) or not isinstance(spend, Decimal) or not spend.is_finite() \
                or not Decimal(0) < spend <= HARD_MAX_RUN_SPEND:
            raise BudgetError("bad_config", f"max_run_spend must be above 0 and at most {HARD_MAX_RUN_SPEND} dollars")


_INT = re.compile(r"[0-9]{1,6}")
_MONEY = re.compile(r"[0-9]{1,3}(\.[0-9]{1,6})?")


def limits_from_env(env: Mapping[str, str]) -> BudgetLimits:
    """The limits from DESIGN_DIRECTOR_* variables. Unset or blank means the default; anything else must be a plain
    positive number inside the ceilings, or BudgetError("bad_config") is raised (the Director then stays off)."""

    def whole(name: str, default: int) -> int:
        raw = (env.get(name) or "").strip()
        if not raw:
            return default
        if not _INT.fullmatch(raw):
            raise BudgetError("bad_config", f"{name} must be a whole number")
        return int(raw)

    def money(name: str, default: Decimal) -> Decimal:
        raw = (env.get(name) or "").strip()
        if not raw:
            return default
        if not _MONEY.fullmatch(raw):
            raise BudgetError("bad_config", f"{name} must be a plain positive amount in dollars")
        try:
            return Decimal(raw)
        except InvalidOperation:  # pragma: no cover - the pattern already rules this out
            raise BudgetError("bad_config", f"{name} must be a plain positive amount in dollars") from None

    d = BudgetLimits()
    return BudgetLimits(
        max_calls_per_draft=whole("DESIGN_DIRECTOR_MAX_CALLS_PER_DRAFT", d.max_calls_per_draft),
        max_calls_per_run=whole("DESIGN_DIRECTOR_MAX_CALLS_PER_RUN", d.max_calls_per_run),
        max_output_tokens=whole("DESIGN_DIRECTOR_MAX_OUTPUT_TOKENS", d.max_output_tokens),
        max_input_tokens=whole("DESIGN_DIRECTOR_MAX_INPUT_TOKENS", d.max_input_tokens),
        max_run_spend=money("DESIGN_DIRECTOR_MAX_RUN_SPEND_USD", d.max_run_spend),
        timeout_seconds=whole("DESIGN_DIRECTOR_TIMEOUT_SECONDS", d.timeout_seconds),
    )


# ----- Usage ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Usage:
    """Tokens the API reported for one request. Cache tokens, if reported, are billed as input (at the full input price:
    the cheaper cache-read price is deliberately not assumed)."""
    input_tokens: int
    output_tokens: int

    @classmethod
    def from_response(cls, usage: object) -> "Usage | None":
        """Usage from a response's `usage` object, or None when it is absent or malformed. Never raises."""
        if usage is None:
            return None

        def count(name: str, required: bool) -> int | None:
            value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
            if value is None:
                return None if required else 0
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return None
            return value

        try:
            inp, out = count("input_tokens", True), count("output_tokens", True)
            cache_write, cache_read = count("cache_creation_input_tokens", False), count("cache_read_input_tokens", False)
        except Exception:  # an exotic object whose attributes raise: treat as unusable
            return None
        if None in (inp, out, cache_write, cache_read):
            return None
        return cls(inp + cache_write + cache_read, out)


# ----- The budget manager -------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Reservation:
    """Permission for one call: its worst-case cost is held until `settle` or `settle_failure`."""
    key: int
    model: str
    draft_key: str
    input_bound: int
    max_output_tokens: int
    amount: Decimal


@dataclass
class BudgetManager:
    """Counts calls and money for one run. Not thread-safe (the pipeline is sequential)."""
    limits: BudgetLimits = field(default_factory=BudgetLimits)
    prices: Mapping[str, ModelPrice] = field(default_factory=lambda: dict(PRICES))
    spent: Decimal = Decimal(0)  # settled cost
    reserved: Decimal = Decimal(0)  # worst-case cost of calls not yet settled
    calls: int = 0
    locked: str = ""  # a code once no further call may be made
    exceeded: bool = False  # a call cost more than its reservation
    _per_draft: dict = field(default_factory=dict)
    _open: dict = field(default_factory=dict)
    _next: int = 0

    # -- before the call
    def reserve(self, *, model: str | None, system: str, user: str, schema: object, max_tokens: int,
                draft_key: str) -> Reservation:
        """Permission for one call, or BudgetError. The checks run in this order and the first failure wins."""
        if self.locked:
            raise BudgetError(self.locked, f"the budget is locked ({self.locked})")
        price = self.prices.get(model) if isinstance(model, str) else None
        if price is None:
            raise BudgetError("unknown_model", "no verified price for this model")
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1 \
                or max_tokens > self.limits.max_output_tokens:
            raise BudgetError("output_limit", f"max_tokens must be 1..{self.limits.max_output_tokens}")
        if self._per_draft.get(draft_key, 0) >= self.limits.max_calls_per_draft:
            raise BudgetError("call_limit_draft", f"already {self.limits.max_calls_per_draft} call(s) for this draft")
        if self.calls >= self.limits.max_calls_per_run:
            raise BudgetError("call_limit_run", f"already {self.limits.max_calls_per_run} call(s) in this run")
        try:
            bound = input_token_bound(system, user, schema)
        except (TypeError, ValueError):
            raise BudgetError("input_too_large", "the request size cannot be established") from None
        if bound > self.limits.max_input_tokens:
            raise BudgetError("input_too_large", f"input bound {bound} tokens is over {self.limits.max_input_tokens}")
        amount = price.cost(bound, max_tokens)
        if self.spent + self.reserved + amount > self.limits.max_run_spend:
            raise BudgetError("spend_limit", f"worst case ${amount} does not fit in the run budget")
        self._next += 1
        reservation = Reservation(self._next, model, draft_key, bound, max_tokens, amount)
        self.reserved += amount
        self.calls += 1
        self._per_draft[draft_key] = self._per_draft.get(draft_key, 0) + 1
        self._open[reservation.key] = reservation
        return reservation

    # -- after the call
    def settle(self, reservation: Reservation, usage: "Usage | None") -> Decimal:
        """Replace the reservation with the cost of the reported usage. With no usable usage the whole reservation is
        charged and the budget is locked ("missing_usage"). Returns the amount charged."""
        self._close(reservation)
        if usage is None:
            self.spent += reservation.amount
            self.locked = self.locked or "missing_usage"
            return reservation.amount
        actual = self.prices[reservation.model].cost(usage.input_tokens, usage.output_tokens)
        self.spent += actual
        if actual > reservation.amount:  # the estimate was too low: charge what happened and stop
            self.exceeded = True
            self.locked = self.locked or "spend_limit"
        return actual

    def settle_failure(self, reservation: Reservation) -> Decimal:
        """A call that failed after being sent: whether it was billed cannot be known, so the whole reservation is
        charged. (A call refused before it was sent is not settled at all: see `release_unsent`.)"""
        self._close(reservation)
        self.spent += reservation.amount
        return reservation.amount

    def release_unsent(self, reservation: Reservation) -> None:
        """The request was never sent (a local error before the network call): nothing was spent. The call still counts
        against the call limits."""
        self._close(reservation)

    def lock(self, code: str) -> None:
        """No further call this run (for example after an authentication failure)."""
        self.locked = self.locked or code

    def _close(self, reservation: Reservation) -> None:
        if self._open.pop(reservation.key, None) is None:
            raise BudgetError("bad_settle", "this reservation was already settled or is unknown")
        self.reserved -= reservation.amount

    @property
    def remaining(self) -> Decimal:
        return self.limits.max_run_spend - self.spent - self.reserved
