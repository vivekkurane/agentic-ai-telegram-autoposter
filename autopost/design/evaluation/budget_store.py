"""The experiment-wide budget: ONE file that outlives every output folder.

`ledger.ExperimentLedger` is per output folder, so on its own it cannot stop a second `--out` folder (or a deleted one)
from starting again at $0. For the LIVE evaluation every folder's ledger is attached to this store, and the store is the
authority for what the whole experiment has spent:

* it holds the experiment ceiling ($1.00), the review pause ($0.60), the money spent, the worst case of the call in flight,
  the sticky halts that concern money or the account, and the pinned effort;
* every mutation re-reads the file, checks it, changes it and writes it back atomically (a stale in-memory copy is never
  trusted), and a reservation is written here BEFORE it is written to the folder and before the request is made;
* a store that is missing, unreadable, of an unknown shape, or that disagrees with a folder ledger is an error that stops
  the command (never an empty store). It is created only by the explicit `live-init` command, which refuses when a live
  folder ledger already exists, so a lost store cannot silently become "$0 spent";
* a call found pending at open is charged in full and halts the experiment (`interrupted_call`), as in the folder ledger.

Its location is a fixed constant in live.py (under the git-ignored preview/ folder): no option or variable moves it, because
moving it would reset the budget. Starting a genuinely new experiment means deleting this file and the live folders by hand.
All arithmetic is decimal.Decimal. The file never holds a key.
"""
from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from ..budget import EFFORTS
from . import EXPERIMENT_CEILING, SOFT_REVIEW_AT
from .ledger import LEDGER_FILE, REVIEW, LedgerError

STORE_FILE = "live_budget.json"
SCHEMA = 1
LIVE_MODE = "live"
_ID = re.compile(r"[0-9a-f]{32}")
# Halts that concern money or the account follow the experiment into every folder. The others (a failed stage gate, a
# truncation pattern, a drift in one folder's requests) stay in the folder where they happened, but the money spent there
# still counts here.
GLOBAL_HALT_PREFIXES = ("api_", "interrupted_call", "missing_usage", "unknown_outcome", "call_cost_over_limit",
                        "experiment_ceiling", REVIEW)


def is_global_halt(code: str) -> bool:
    return any(code == p or (p.endswith("_") and code.startswith(p)) for p in GLOBAL_HALT_PREFIXES)


@dataclass
class StoreState:
    experiment_id: str
    ceiling: Decimal = EXPERIMENT_CEILING
    review_at: Decimal = SOFT_REVIEW_AT
    spent: Decimal = Decimal(0)
    pending: dict = field(default_factory=dict)  # topic id -> reserved amount (str); at most one entry
    calls: int = 0
    halt: str = ""
    review_acknowledged: bool = False
    effort: str = ""  # pinned by the first live execution

    @property
    def outstanding(self) -> Decimal:
        return sum((Decimal(a) for a in self.pending.values()), Decimal(0))

    @property
    def remaining(self) -> Decimal:
        return self.ceiling - self.spent - self.outstanding


def _bad(why: str) -> LedgerError:
    return LedgerError("budget_unreadable", f"{STORE_FILE} is {why}; no live call is made until a person fixes it "
                                            "(it is never recreated automatically)")


def _decimal(raw: object, what: str) -> Decimal:
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        raise _bad(f"inconsistent ({what})") from None
    if not value.is_finite():
        raise _bad(f"inconsistent ({what})")
    return value


def _parse(raw: object) -> StoreState:
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA or raw.get("mode") != LIVE_MODE:
        raise _bad("of an unknown shape")
    try:
        exp_id = raw["experiment_id"]
        if not isinstance(exp_id, str) or not _ID.fullmatch(exp_id):
            raise _bad("inconsistent (experiment id)")
        pending, halt, effort = raw["pending"], raw["halt"], raw["effort"]
        calls, ack = raw["calls"], raw["review_acknowledged"]
        if not isinstance(pending, dict) or len(pending) > 1 or not isinstance(halt, str) or not isinstance(effort, str) \
                or not isinstance(ack, bool) or isinstance(calls, bool) or not isinstance(calls, int) or calls < 0:
            raise _bad("inconsistent")
        if effort and effort not in EFFORTS:
            raise _bad("inconsistent (effort)")
        state = StoreState(exp_id, _decimal(raw["ceiling"], "ceiling"), _decimal(raw["review_at"], "review line"),
                           _decimal(raw["spent"], "spent"), {str(k): str(_decimal(v, "pending")) for k, v in pending.items()},
                           calls, halt, ack, effort)
    except KeyError:
        raise _bad("incomplete") from None
    if not Decimal(0) < state.ceiling <= EXPERIMENT_CEILING:
        raise _bad(f"inconsistent (the ceiling must be above 0 and at most ${EXPERIMENT_CEILING})")
    if not Decimal(0) < state.review_at <= state.ceiling:
        raise _bad("inconsistent (the review line)")
    if state.spent < 0 or any(Decimal(a) <= 0 for a in state.pending.values()):
        raise _bad("inconsistent (an amount is negative)")
    return state


def _serialise(state: StoreState) -> dict:
    return {"schema": SCHEMA, "mode": LIVE_MODE, "experiment_id": state.experiment_id, "ceiling": str(state.ceiling),
            "review_at": str(state.review_at), "spent": str(state.spent), "pending": state.pending, "calls": state.calls,
            "halt": state.halt, "review_acknowledged": state.review_acknowledged, "effort": state.effort}


def _read(path: str) -> StoreState:
    if not os.path.exists(path):
        raise LedgerError("budget_missing", f"{STORE_FILE} does not exist: the experiment budget is unknown, so no live "
                                            "call is made. Run `live-init` once to create it (and only if no live "
                                            "evaluation has ever been started on this machine).")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        raise _bad("unreadable or not valid JSON") from None
    return _parse(raw)


def _write(path: str, state: StoreState) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(_serialise(state), fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def live_folder_ledgers(parent: str) -> list[str]:
    """Names of folders directly under `parent` that hold a ledger of a live experiment (used by `create`)."""
    found = []
    try:
        names = sorted(os.listdir(parent))
    except OSError:
        return found
    for name in names:
        path = os.path.join(parent, name, LEDGER_FILE)
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    raw = json.load(fh)
            except (OSError, ValueError):
                found.append(name)  # a ledger that cannot be read counts: it may have been a live one
                continue
            if isinstance(raw, dict) and raw.get("mode") == LIVE_MODE:
                found.append(name)
    return found


class BudgetStore:
    """Handle on the experiment-wide budget file. Reads the file before every change; keeps `state` as the last view."""

    def __init__(self, path: str, state: StoreState):
        self.path, self.state = path, state

    # -- creating, opening, inspecting
    @classmethod
    def create(cls, state_dir: str) -> "BudgetStore":
        path = os.path.join(state_dir, STORE_FILE)
        if os.path.exists(path):
            raise LedgerError("budget_exists", f"{STORE_FILE} already exists: the budget is not reset by running init "
                                               "again (delete the file by hand only to start a NEW experiment)")
        live = live_folder_ledgers(os.path.dirname(state_dir))
        if live:
            raise LedgerError("budget_lost", "refusing to create a fresh budget: live evaluation folder(s) already exist ("
                                             + ", ".join(live) + ") so money may already have been spent; a new store "
                                             "would forget it. Restore the original file, or delete those folders by hand "
                                             "if you are certain nothing was spent.")
        store = cls(path, StoreState(secrets.token_hex(16)))
        _write(path, store.state)
        return store

    @classmethod
    def inspect(cls, state_dir: str) -> StoreState:
        """Read-only view: validates the file and changes nothing (a pending call is reported, not charged)."""
        return _read(os.path.join(state_dir, STORE_FILE))

    @classmethod
    def open(cls, state_dir: str) -> "BudgetStore":
        path = os.path.join(state_dir, STORE_FILE)
        state = _read(path)
        store = cls(path, state)
        if state.pending:  # the process died with a call in flight: it may have been billed, so charge the worst case
            state.spent += state.outstanding
            state.calls += len(state.pending)
            state.pending = {}
            state.halt = state.halt or "interrupted_call"
            _write(path, state)
        return store

    def refresh(self) -> StoreState:
        self.state = _read(self.path)
        return self.state

    def _mutate(self) -> StoreState:
        state = self.refresh()
        if state.pending:  # never expected while a command runs: another process, or a crash since open
            raise LedgerError("call_in_flight", "the experiment budget has a call in flight")
        return state

    # -- before a call
    def reserve(self, topic_id: str, amount: Decimal) -> None:
        """Hold `amount` (the call's worst case) in the file, or raise LedgerError. Written before anything else."""
        s = self._mutate()
        if s.halt and not (s.halt == REVIEW and s.review_acknowledged):
            raise LedgerError(s.halt, f"the experiment is halted ({s.halt})")
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
            raise LedgerError("bad_amount", "a reservation must be a positive decimal amount")
        if s.spent + amount > s.ceiling:
            raise LedgerError("experiment_ceiling", f"worst case ${amount} does not fit under the experiment-wide "
                                                    f"${s.ceiling} (spent ${s.spent} across all folders)")
        s.pending = {topic_id: str(amount)}
        _write(self.path, s)

    def release(self, topic_id: str) -> None:
        """The request was refused before it was sent: nothing spent."""
        s = self.refresh()
        if topic_id not in s.pending:
            raise LedgerError("not_pending", f"{topic_id} has no call in flight in the experiment budget")
        s.pending = {}
        _write(self.path, s)

    # -- after a call
    def settle(self, topic_id: str, cost: Decimal) -> None:
        s = self.refresh()
        if topic_id not in s.pending:
            raise LedgerError("not_pending", f"{topic_id} has no call in flight in the experiment budget")
        if not isinstance(cost, Decimal) or not cost.is_finite() or cost < 0:
            cost = Decimal(s.pending[topic_id])  # an unusable figure is charged at the full reservation
        s.pending = {}
        s.spent += cost
        s.calls += 1
        if s.spent >= s.review_at and not s.review_acknowledged and not s.halt:
            s.halt = REVIEW
        _write(self.path, s)

    # -- stops, review, effort
    def stop(self, code: str) -> None:
        """Halt the experiment everywhere if the reason concerns money or the account (sticky; the first reason stays)."""
        if not is_global_halt(code):
            return
        s = self.refresh()
        if not s.halt:
            s.halt = code
            _write(self.path, s)

    def acknowledge_review(self) -> None:
        s = self.refresh()
        if s.halt != REVIEW:
            raise LedgerError("nothing_to_acknowledge", "the experiment is not paused for review")
        s.review_acknowledged, s.halt = True, ""
        _write(self.path, s)

    def require_effort(self, effort: str) -> None:
        """Raise if an effort was pinned and `effort` is a different one."""
        pinned = self.refresh().effort
        if pinned and pinned != effort:
            raise LedgerError("effort_mismatch", f"this experiment is pinned to effort {pinned!r}; {effort!r} was requested. "
                                                 "Every stage uses the same effort.")

    def pin_effort(self, effort: str) -> None:
        """Record the effort on the first live execution; later calls must repeat it."""
        if effort not in EFFORTS:
            raise LedgerError("bad_effort", f"effort must be one of {EFFORTS}")
        self.require_effort(effort)
        s = self.state
        if not s.effort:
            s.effort = effort
            _write(self.path, s)
