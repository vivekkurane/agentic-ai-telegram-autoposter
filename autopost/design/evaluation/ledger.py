"""The experiment ledger: one budget for the whole evaluation, kept on disk, above the per-run BudgetManager.

The Director's own BudgetManager caps ONE run (at most 4 calls and $0.15, hard-coded ceilings that are never raised).
This ledger sits above it and answers "may the experiment send one more request?": it holds the experiment ceiling
($1.00), the money spent so far and the worst case of the call in flight, and it refuses a call whose worst-case
reservation does not fit. Nothing assumes a number of calls fits: the reservation of each call is computed from the
request that would actually be sent (`reservation_for`, which uses the same price list and input bound as the
BudgetManager), and `plan_runs` / `count_fitting` work out dynamically how many calls fit.

Fail closed:
* a call is written to disk as `pending` BEFORE it is made; a ledger that is loaded with a pending call (the process
  died in between) settles it at its full reservation and halts the experiment (`interrupted_call`);
* a topic that was attempted is never attempted again by the harness (no retries, not even after a failure);
* a halt (any stop rule) is stored and sticks until a person deletes the output folder; only the soft `review_required`
  pause can be lifted, with an explicit acknowledgement;
* a ledger file that cannot be read or that is inconsistent is an error, never an empty ledger.

For the LIVE evaluation a folder ledger is attached to the experiment-wide budget (`budget_store.BudgetStore`), which is the
authority for the money spent, the in-flight reservation, the review pause, the halts that concern money or the account, and
the pinned effort: a second output folder, or a deleted one, cannot reset them. The folder keeps its own stages, attempted
topics and local halts, and mirrors the store's figures. Offline (simulated) ledgers are not attached and work as before.
All arithmetic is decimal.Decimal.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Iterable, Sequence

from ..budget import (HARD_MAX_CALLS_PER_RUN, HARD_MAX_RUN_SPEND, PRICES, BudgetError, format_usd, input_token_bound)
from . import EXPERIMENT_CEILING, SOFT_REVIEW_AT

LEDGER_FILE = "ledger.json"
SCHEMA = 1
REVIEW = "review_required"


class LedgerError(Exception):
    """The ledger refused a call or its file is unusable. `code` is machine-readable."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def reservation_for(model: str, system: str, user: str, schema: object, max_tokens: int) -> Decimal:
    """The worst-case cost of one request: exactly what BudgetManager.reserve would hold for it."""
    price = PRICES.get(model)
    if price is None:
        raise BudgetError("unknown_model", "no verified price for this model")
    return price.cost(input_token_bound(system, user, schema), max_tokens)


def count_fitting(amounts: Sequence[Decimal], ceiling: Decimal = EXPERIMENT_CEILING) -> int:
    """How many of these calls, in order, fit under the ceiling when each is charged its worst case."""
    total, n = Decimal(0), 0
    for amount in amounts:
        if total + amount > ceiling:
            break
        total += amount
        n += 1
    return n


def plan_runs(amounts: Sequence[Decimal], *, max_calls: int = HARD_MAX_CALLS_PER_RUN,
              run_cap: Decimal = HARD_MAX_RUN_SPEND) -> list[list[int]]:
    """Group call indexes into runs: at most `max_calls` per run and a worst-case total of at most `run_cap`. A call that
    alone exceeds the run cap cannot be sent at all (it gets a run of its own that the budget will refuse)."""
    runs: list[list[int]] = []
    current: list[int] = []
    total = Decimal(0)
    for i, amount in enumerate(amounts):
        if current and (len(current) >= max_calls or total + amount > run_cap):
            runs.append(current)
            current, total = [], Decimal(0)
        current.append(i)
        total += amount
    if current:
        runs.append(current)
    return runs


@dataclass
class ExperimentLedger:
    path: str
    mode: str = "simulated"  # a ledger made by one kind of run is never continued by another
    ceiling: Decimal = EXPERIMENT_CEILING
    review_at: Decimal = SOFT_REVIEW_AT
    spent: Decimal = Decimal(0)
    pending: dict = field(default_factory=dict)  # topic id -> reserved amount (as str) of the call in flight
    topics: dict = field(default_factory=dict)  # topic id -> {"outcome", "cost", "reservation"}
    stages: dict = field(default_factory=dict)  # stage name -> "passed" | "failed"
    halt: str = ""
    review_acknowledged: bool = False
    calls: int = 0
    experiment_id: str = ""  # set only for a ledger attached to the experiment-wide budget
    effort: str = ""  # the pinned effort (mirrors the store); empty for an offline ledger
    shared: object | None = field(default=None, repr=False, compare=False)  # the BudgetStore, never saved

    def __post_init__(self):
        if not (isinstance(self.ceiling, Decimal) and Decimal(0) < self.ceiling <= EXPERIMENT_CEILING):
            raise LedgerError("bad_config", f"the experiment ceiling must be above 0 and at most ${EXPERIMENT_CEILING}")

    # -- persistence
    @classmethod
    def open(cls, folder: str, *, mode: str = "simulated", shared: object | None = None) -> "ExperimentLedger":
        path = os.path.join(folder, LEDGER_FILE)
        if not os.path.exists(path):
            ledger = cls(path, mode)
            if shared is not None:
                ledger._attach(shared, persisted_spent=Decimal(0))
            return ledger
        try:
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
            if raw.get("schema") != SCHEMA:
                raise ValueError("schema")
            ledger = cls(path, str(raw["mode"]), Decimal(raw["ceiling"]), Decimal(raw["review_at"]),
                         Decimal(raw["spent"]), dict(raw["pending"]), dict(raw["topics"]), dict(raw["stages"]),
                         str(raw["halt"]), bool(raw["review_acknowledged"]), int(raw["calls"]),
                         str(raw.get("experiment_id", "")), str(raw.get("effort", "")))
            if not ledger.spent.is_finite() or ledger.spent < 0:
                raise ValueError("spent")
        except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
            raise LedgerError("unreadable_ledger", f"{LEDGER_FILE} cannot be read ({type(exc).__name__}); "
                                                   "nothing runs until it is fixed or the folder is removed") from None
        if ledger.mode != mode:
            raise LedgerError("mode_mismatch", f"this folder holds a {ledger.mode!r} ledger, not {mode!r}")
        persisted_spent = ledger.spent
        if ledger.pending:  # the process died with a call in flight: it may have been billed, so charge the worst case
            for topic_id, amount in list(ledger.pending.items()):
                if shared is None:  # an attached ledger does not charge: the store's own pending entry was charged at its open
                    ledger.spent += Decimal(amount)
                ledger.topics[topic_id] = {"outcome": "interrupted", "cost": amount, "reservation": amount}
            ledger.pending.clear()
            ledger.halt = ledger.halt or "interrupted_call"
            ledger.save()
        if shared is not None:
            ledger._attach(shared, persisted_spent=persisted_spent)
        return ledger

    # -- the experiment-wide budget
    def _attach(self, shared: object, *, persisted_spent: Decimal) -> None:
        """Tie this folder to the experiment-wide budget: refuse a folder that disagrees with it, then mirror it."""
        state = shared.refresh()
        if self.experiment_id and self.experiment_id != state.experiment_id:
            raise LedgerError("budget_inconsistent", "this folder belongs to a different experiment budget than the one "
                                                     "on file (was the budget file replaced?); nothing runs")
        if persisted_spent > state.spent:
            raise LedgerError("budget_inconsistent", "this folder has spent more than the experiment budget on file "
                                                     "records (was the budget file restored from an older copy?); "
                                                     "nothing runs")
        if self.effort and state.effort and self.effort != state.effort:
            raise LedgerError("budget_inconsistent", "this folder was run at a different effort than the one pinned for "
                                                     "the experiment; nothing runs")
        self.shared = shared
        self.experiment_id = state.experiment_id
        if self.halt and self.halt != REVIEW:  # a halt that concerns money follows the experiment (the store filters)
            shared.stop(self.halt)
        self._pull()
        self.save()

    def _pull(self) -> None:
        """Mirror the experiment-wide figures (spent, review state, global halts, effort, limits) into this ledger."""
        s = self.shared.refresh()
        self.ceiling, self.review_at, self.spent = s.ceiling, s.review_at, s.spent
        self.review_acknowledged = s.review_acknowledged
        self.effort = s.effort or self.effort
        if s.halt:
            self.halt = self.halt or s.halt
        elif self.halt == REVIEW:  # the pause was acknowledged from another folder
            self.halt = ""

    def pin_effort(self, effort: str) -> None:
        """First live execution: record the effort for the whole experiment; any other effort later is refused."""
        self.shared.pin_effort(effort)
        self.effort = effort
        self.save()

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        data = {"schema": SCHEMA, "mode": self.mode, "ceiling": str(self.ceiling), "review_at": str(self.review_at),
                "spent": str(self.spent), "pending": self.pending, "topics": self.topics, "stages": self.stages,
                "halt": self.halt, "review_acknowledged": self.review_acknowledged, "calls": self.calls}
        if self.experiment_id:  # offline ledgers keep exactly the file they always had
            data["experiment_id"], data["effort"] = self.experiment_id, self.effort
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, self.path)

    # -- before a call
    @property
    def outstanding(self) -> Decimal:
        return sum((Decimal(a) for a in self.pending.values()), Decimal(0))

    @property
    def remaining(self) -> Decimal:
        return self.ceiling - self.spent - self.outstanding

    def authorize(self, topic_id: str, amount: Decimal) -> None:
        """Hold `amount` (the call's worst case) for `topic_id`, or raise LedgerError. Written to disk first."""
        if self.shared is not None:
            self._pull()
        if self.halt and not (self.halt == REVIEW and self.review_acknowledged):
            raise LedgerError(self.halt, f"the experiment is halted ({self.halt})")
        if topic_id in self.topics or topic_id in self.pending:
            raise LedgerError("already_attempted", f"{topic_id} was already attempted; the harness never retries")
        if self.pending:
            raise LedgerError("call_in_flight", "another call is still pending")
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
            raise LedgerError("bad_amount", "a reservation must be a positive decimal amount")
        if self.spent + self.outstanding + amount > self.ceiling:
            raise LedgerError("experiment_ceiling", f"worst case ${format_usd(amount)} does not fit under "
                                                    f"${format_usd(self.ceiling)} (spent ${format_usd(self.spent)})")
        if self.shared is not None:
            self.shared.reserve(topic_id, amount)  # the experiment-wide reservation is on disk before this folder's
        self.pending[topic_id] = str(amount)
        self.save()

    def release_unsent(self, topic_id: str, outcome: str) -> None:
        """The request was refused before it was sent (nothing spent). The topic still counts as attempted."""
        if self.shared is not None:
            self.shared.release(topic_id)
        amount = self.pending.pop(topic_id)
        self.topics[topic_id] = {"outcome": outcome, "cost": "0", "reservation": amount}
        self.save()

    # -- after a call
    def settle(self, topic_id: str, cost: Decimal, outcome: str) -> None:
        """Record what the call was charged (never less than 0). Crossing the soft review line halts for review."""
        if topic_id not in self.pending:
            raise LedgerError("not_pending", f"{topic_id} has no call in flight")
        if not isinstance(cost, Decimal) or not cost.is_finite() or cost < 0:
            cost = Decimal(self.pending[topic_id])  # an unusable figure is charged at the full reservation
        amount = self.pending.pop(topic_id)
        self.calls += 1
        self.topics[topic_id] = {"outcome": outcome, "cost": str(cost), "reservation": amount}
        if self.shared is not None:
            self.shared.settle(topic_id, cost)  # the store is settled first: a crash between the two leaves this folder behind
            self._pull()  # spent, and the review pause if this call crossed the line
        else:
            self.spent += cost
            if self.spent >= self.review_at and not self.review_acknowledged and not self.halt:
                self.halt = REVIEW
        self.save()

    # -- stops
    def stop(self, code: str) -> None:
        """Halt the experiment (sticky). The first reason stays."""
        self.halt = self.halt or code
        if self.shared is not None:
            self.shared.stop(code)
        self.save()

    def acknowledge_review(self) -> None:
        if self.shared is not None:
            self._pull()
        if self.halt != REVIEW:
            raise LedgerError("nothing_to_acknowledge", "the experiment is not paused for review")
        if self.shared is not None:
            self.shared.acknowledge_review()
        self.review_acknowledged = True
        self.halt = ""
        self.save()

    def mark_stage(self, stage: str, verdict: str) -> None:
        self.stages[stage] = verdict
        self.save()
