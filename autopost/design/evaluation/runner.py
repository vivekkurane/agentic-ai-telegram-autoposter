"""Runs both arms on the dataset: the deterministic baseline (A) and the Creative Director (B, simulated SDK only).

Arm A: `design_card(..., spec=None)`, the rule-based picker, with its own chain of "recent designs".
Arm B: the production `DesignStep` (the same code path main.py would use) with an injected SDK object wrapped in
`AuditedSDK`, so each request is checked against the approved parameters before it is passed on. Its own chain of
"recent designs" is built from B's earlier results, exactly as history would be.

Both arms see the same cards in the same order and are recorded in the same way (`records.EvalRecord`), so they are
comparable. The experiment-level budget is `ledger.ExperimentLedger`; the stop rules and stage gates are below.

Never here: a real client, a key, a retry, a thread pool, a Telegram call, a read of history.json or any state file.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Sequence

from ... import brand as B
from ...card import CardSpec, label_text
from ...pillars import PILLARS
from ..budget import (DEFAULT_MODEL, HARD_MAX_OUTPUT_TOKENS, HARD_MAX_TIMEOUT_SECONDS, EFFORTS, BudgetLimits,
                      format_usd)
from ..design_step import DesignStep, sanitize_meta
from ..director import (DirectorConfig, VarietyRules, build_input, build_request, input_issues, records,
                        variety_violations)
from ..fallback import pick_spec
from ..spec import Content
from ..telegram import design_card
from . import MAX_CALL_COST, PILOT_CALL_COST, PILOT_TOPICS, SMOKE_TOPICS
from .dataset import TOPICS, Topic
from .ledger import REVIEW, ExperimentLedger, LedgerError, plan_runs, reservation_for, count_fitting
from .records import EvalRecord, append, load
from .simulated import AuditedSDK

STAGES = ("smoke", "pilot", "main")
PREREQUISITE = {"smoke": None, "pilot": "smoke", "main": "pilot"}
LOCKING_API_CODES = ("authentication", "permission", "billing", "rate_limited")
ARM_DIRS = {"A": "arm_a", "B": "arm_b"}


class StageRefused(Exception):
    """A stage cannot start (halted, already run, earlier stage not passed). `code` is machine-readable."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


@dataclass(frozen=True)
class EvalDraft:
    """The few Draft fields the design step reads and replaces (a stand-in: autopost.drafter is never imported)."""
    card: CardSpec
    try_it: str = ""
    image: bytes | None = None
    image_source: str = ""
    image_note: str = ""
    design_meta: dict | None = None


def stage_topics(stage: str, topics: Sequence[Topic] = TOPICS) -> list[Topic]:
    if stage == "smoke":
        return list(topics[:SMOKE_TOPICS])
    if stage == "pilot":
        return list(topics[SMOKE_TOPICS:SMOKE_TOPICS + PILOT_TOPICS])
    if stage == "main":
        return list(topics[SMOKE_TOPICS + PILOT_TOPICS:])
    raise ValueError(f"unknown stage {stage!r}; choose from {STAGES}")


def _tag(topic: Topic) -> str:
    return label_text(PILLARS[topic.pillar].label)


def _content(topic: Topic, handle: str) -> Content:
    return Content.from_card(topic.card, tag=_tag(topic), pillar_key=topic.pillar, handle=handle, try_it=topic.try_it)


def _store_png(folder: str, arm: str, topic: Topic, png: bytes | None) -> str:
    if png is None:
        return ""
    target = os.path.join(folder, ARM_DIRS[arm])
    os.makedirs(target, exist_ok=True)
    with open(os.path.join(target, f"{topic.id}.png"), "wb") as fh:
        fh.write(png)
    return hashlib.sha256(png).hexdigest()


def _violations(meta: Mapping, chain: Sequence[dict]) -> list[str]:
    rec = records([meta])
    if not rec:
        return ["no_design_recorded"]
    d = rec[0]
    return variety_violations(d.archetype, d.variant, d.palette, records(chain), [], VarietyRules())


def _design_fields(meta: Mapping) -> dict:
    return {"archetype": str(meta.get("archetype", "")), "variant": str(meta.get("variant", "")),
            "palette": str(meta.get("palette", ""))}


# ----- Arm A ----------------------------------------------------------------------------------------------------------

def run_baseline(folder: str, topics: Sequence[Topic] = TOPICS, handle: str = B.TELEGRAM_HANDLE) -> list[EvalRecord]:
    """The rule-based design for every topic, in order. Refuses to run twice in the same folder."""
    if any(r.arm == "A" for r in load(folder)):
        raise StageRefused("baseline_done", "the baseline was already run in this folder")
    chain: list[dict] = []
    out: list[EvalRecord] = []
    for order, topic in enumerate(topics, 1):
        png, note, meta = design_card(topic.card, tag=_tag(topic), pillar_key=topic.pillar, handle=handle,
                                      try_it=topic.try_it, recent=chain, spec=None, allow_light=False)
        stored = sanitize_meta(meta)
        rec = EvalRecord(topic.id, "A", order, source="rules", rendered=png is not None, meta=stored,
                         qa_warnings=len(meta.get("qa_warnings", []) or []),
                         rule_violations=_violations(stored, chain) if png is not None else ["not_rendered"],
                         png_sha256=_store_png(folder, "A", topic, png), outcome="n/a", **_design_fields(stored))
        if png is None:
            rec.error_category = "render_failed"
            rec.fallback_reason = note[:200]
        append(folder, rec)
        out.append(rec)
        if png is not None:
            chain.append(stored)
    return out


# ----- Plan (no sending, nothing written) ------------------------------------------------------------------------------

def build_plan(effort: str = "low", topics: Sequence[Topic] = TOPICS, handle: str = B.TELEGRAM_HANDLE,
               ceiling: Decimal | None = None) -> dict:
    """Worst-case reservations for every topic, computed from the request that would be built for it, and how they group
    into runs. The "recent designs" in these requests come from the rule-based chain (the real run's recent designs are
    the Director's own, so each reservation is re-computed from the actual request just before it is sent)."""
    if effort not in EFFORTS:
        raise ValueError(f"effort must be one of {EFFORTS}")
    from . import EXPERIMENT_CEILING
    ceiling = ceiling or EXPERIMENT_CEILING
    limits = BudgetLimits()
    cfg = DirectorConfig(model=DEFAULT_MODEL, max_tokens=limits.max_output_tokens, allow_light=False)
    chain: list[dict] = []
    rows, amounts = [], []
    for topic in topics:
        content = _content(topic, handle)
        issues = input_issues(content)
        if issues:
            amount = Decimal(0)
        else:
            req = build_request(build_input(content, recent=chain, config=cfg), cfg)
            amount = reservation_for(req.model, req.system, req.user, req.schema, req.max_tokens)
        rows.append({"topic_id": topic.id, "reservation_usd": str(amount), "input_issues": issues})
        amounts.append(amount)
        spec = pick_spec(content, chain, allow_light=False)
        chain.append({k: spec.get(k, "") for k in ("archetype", "variant", "palette", "background", "scale")})
    total = sum(amounts, Decimal(0))
    fit = count_fitting(amounts, ceiling)
    return {
        "effort": effort, "model": DEFAULT_MODEL, "max_output_tokens": limits.max_output_tokens,
        "per_run": {"max_calls": limits.max_calls_per_run, "max_spend_usd": str(limits.max_run_spend)},
        "ceiling_usd": str(ceiling), "topics": rows, "sum_of_worst_cases_usd": str(total),
        "calls_that_fit_under_ceiling": fit, "all_topics_fit": fit == len(amounts),
        "runs": [[rows[i]["topic_id"] for i in run] for run in plan_runs(amounts)],
        "note": "Worst-case reservations, not expected spend. Actual spend is settled from reported usage.",
    }


# ----- Gates and stop rules -------------------------------------------------------------------------------------------

def gate_issues(stage: str, recs: Sequence[EvalRecord]) -> list[str]:
    """Why the stage's gate fails (empty = passed)."""
    bad: list[str] = []
    if stage == "smoke":
        if len(recs) != SMOKE_TOPICS:
            return ["the smoke call was not completed"]
        r = recs[0]
        if not r.call_made or r.outcome != "ok":
            bad.append(f"smoke call outcome is {r.outcome or 'none'}")
        if r.stop_reason != "end_turn":
            bad.append(f"stop_reason is {r.stop_reason or 'none'}, not end_turn")
        if r.input_tokens is None or r.output_tokens is None:
            bad.append("usage was not reported")
        if r.latency_ms is None or r.latency_ms >= HARD_MAX_TIMEOUT_SECONDS * 1000:
            bad.append("latency is missing or over the timeout")
        if r.source != "director":
            bad.append(f"the Director's reply was not used (fallback: {r.fallback_reason or 'unknown'})")
        if not r.rendered:
            bad.append("the card did not render")
    elif stage == "pilot":
        if len(recs) != PILOT_TOPICS:
            return ["the pilot was not completed"]
        usable = [r for r in recs if r.call_made and r.outcome == "ok" and r.source == "director" and r.rendered]
        if len(usable) < 3:
            bad.append(f"only {len(usable)} of {len(recs)} calls were usable (need 3)")
        if any(r.stop_reason == "max_tokens" or r.outcome == "truncated" for r in recs):
            bad.append("a reply was cut off at max_tokens")
        if any(r.input_tokens is not None and r.cost >= PILOT_CALL_COST for r in recs):  # usage-based costs only
            bad.append(f"a call cost ${format_usd(PILOT_CALL_COST)} or more")
    return bad


def stop_reason_for(recs: Sequence[EvalRecord], *, drift: bool, budget_locked: str) -> str:
    """The stop rule (if any) that the latest record, in the context of all of B's records, triggers."""
    if drift:
        return "configuration_drift"
    calls = [r for r in recs if r.call_made]
    last = recs[-1]
    if last.error_category == "design_step":
        return "design_step_error"
    if not last.call_made:
        return f"budget_locked_{budget_locked}"[:40] if budget_locked else ""
    if len(calls) == 1 and last.outcome == "invalid_request":
        return "request_rejected_on_first_call"
    if last.outcome in LOCKING_API_CODES:
        return f"api_{last.outcome}"
    if last.outcome == "unknown":
        return "unknown_outcome"
    if last.outcome == "ok_no_usage":
        return "missing_usage"
    if last.input_tokens is not None and last.cost > MAX_CALL_COST:  # a failure charged at its reservation has no usage
        return "call_cost_over_limit"
    if sum(1 for r in calls[:4] if r.outcome == "truncated") >= 2:
        return "truncation_pattern"
    if len(calls) >= 2 and calls[-1].outcome != "ok" and calls[-2].outcome != "ok":
        return "consecutive_failures"
    if budget_locked:  # the run's budget refuses further calls (no usage, spend over reservation, request in flight ...)
        return f"budget_locked_{budget_locked}"[:40]
    return ""


# ----- Arm B ----------------------------------------------------------------------------------------------------------

class Experiment:
    """Arm B against an injected SDK object. One instance per command; state lives in the folder (ledger + results)."""

    def __init__(self, folder: str, sdk: object, *, effort: str = "low", mode: str = "simulated",
                 topics: Sequence[Topic] = TOPICS, handle: str = B.TELEGRAM_HANDLE, env_overrides: Mapping | None = None,
                 shared: object | None = None):
        if effort not in EFFORTS:
            raise StageRefused("bad_effort", f"effort must be one of {EFFORTS}")
        self.folder, self.topics, self.handle, self.effort, self.mode = folder, list(topics), handle, effort, mode
        self.ledger = ExperimentLedger.open(folder, mode=mode, shared=shared)  # shared: the live experiment-wide budget
        self.audit = AuditedSDK(sdk, model=DEFAULT_MODEL, effort=effort, max_output_tokens=HARD_MAX_OUTPUT_TOKENS,
                                timeout_seconds=HARD_MAX_TIMEOUT_SECONDS)
        # An explicit environment for the design step: the process environment is never read.
        self.env = {"DESIGN_ENGINE": "1", "DESIGN_DIRECTOR_EFFORT": effort, **dict(env_overrides or {})}
        self._step: DesignStep | None = None
        existing = [r for r in load(folder) if r.arm == "B"]
        self._run_id = max((r.run_id for r in existing), default=0)

    # -- helpers
    def _b_records(self) -> list[EvalRecord]:
        return sorted((r for r in load(self.folder) if r.arm == "B"), key=lambda r: r.order)

    def _new_step(self) -> DesignStep:
        step = DesignStep.from_env(self.audit, dry_run=True, env=self.env)
        if step is None or step.unavailable:
            raise StageRefused("design_step_unavailable", "the design step could not be configured")
        self._run_id += 1
        return step

    def _config(self, step: DesignStep) -> DirectorConfig:
        return DirectorConfig(model=step.settings.model, max_tokens=step.settings.limits.max_output_tokens,
                              allow_light=False)

    # -- stages
    def run_stage(self, stage: str) -> dict:
        """Run one stage. Returns {"stage", "verdict", "halt", "topics_run"}. Raises StageRefused before sending anything."""
        if stage not in STAGES:
            raise StageRefused("unknown_stage", f"stage must be one of {STAGES}")
        led = self.ledger
        if led.halt and not (led.halt == REVIEW and led.review_acknowledged):
            raise StageRefused(led.halt, f"the experiment is halted ({led.halt}); nothing runs")
        if stage in led.stages:
            raise StageRefused("stage_done", f"stage {stage} was already run ({led.stages[stage]})")
        need = PREREQUISITE[stage]
        if need and led.stages.get(need) != "passed":
            raise StageRefused("gate_not_passed", f"stage {stage} needs stage {need} to have passed")
        if not any(r.arm == "A" for r in load(self.folder)):
            raise StageRefused("no_baseline", "run the baseline first so both arms cover the same topics")
        todo = stage_topics(stage, self.topics)
        ran = 0
        halted = ""
        for topic in todo:
            if topic.id in led.topics:  # attempted in an earlier (paused) pass: never sent again
                continue
            halted = self._one(topic)
            ran += 1
            if halted or (led.halt and not (led.halt == REVIEW and led.review_acknowledged)):
                halted = halted or led.halt
                break
        if halted == REVIEW:  # a pause for human review, not a failure: acknowledge it and run the stage again
            return {"stage": stage, "verdict": "paused", "halt": REVIEW, "topics_run": ran}
        if halted:
            led.mark_stage(stage, "failed")
            return {"stage": stage, "verdict": "failed", "halt": halted, "topics_run": ran}
        recs = [r for r in self._b_records() if r.topic_id in {t.id for t in todo}]
        issues = gate_issues(stage, recs)
        verdict = "passed" if not issues else "failed"
        if issues:
            led.stop("gate_failed_" + stage)
        led.mark_stage(stage, verdict)
        return {"stage": stage, "verdict": verdict, "halt": led.halt if issues else "", "topics_run": ran,
                "gate_issues": issues}

    # -- one topic
    def _one(self, topic: Topic) -> str:
        order = [t.id for t in self.topics].index(topic.id) + 1
        prior = self._b_records()
        chain = [r.meta for r in prior]
        content = _content(topic, self.handle)
        if self._step is None:
            self._step = self._new_step()
        step = self._step
        cfg = self._config(step)
        amount = Decimal(0)
        authorised = False
        if not input_issues(content):
            req = build_request(build_input(content, recent=chain, config=cfg), cfg)
            amount = reservation_for(req.model, req.system, req.user, req.schema, req.max_tokens)
            if step.budget.calls >= step.budget.limits.max_calls_per_run or step.budget.remaining < amount:
                self._step = step = self._new_step()  # the run is full: the next call is the first of a new run
            try:
                self.ledger.authorize(topic.id, amount)
            except LedgerError as exc:
                self._record_refusal(topic, order, exc.code, amount)
                self.ledger.stop(exc.code)
                return exc.code
            authorised = True

        clients_before, results_before = len(step.clients), len(step.results)
        draft = EvalDraft(topic.card, topic.try_it)
        try:
            out = step.apply(draft, PILLARS[topic.pillar], self.handle, recent=chain, rejected=())
        except BaseException:
            if authorised:
                # Whether a request left the machine is unknown: the pending reservation stays in the ledger and is
                # charged at the next open; the experiment halts.
                self.ledger.stop("interrupted_call")
            raise
        call = step.clients[-1].last if len(step.clients) > clients_before and step.clients[-1].records else None
        result = step.results[-1] if len(step.results) > results_before else None
        rec = self._record(topic, order, step, out, call, result, amount, chain)
        # settle the experiment ledger with what the call was charged
        if authorised:
            if call is None:
                self.ledger.release_unsent(topic.id, "not_sent")
            elif call.cost == 0 and call.outcome != "ok":
                self.ledger.release_unsent(topic.id, call.outcome)
            else:
                self.ledger.settle(topic.id, call.cost, rec.outcome)
        rec.cumulative_spend_usd = str(self.ledger.spent)
        append(self.folder, rec)
        code = stop_reason_for([*prior, rec], drift=bool(self.audit.violations),
                               budget_locked=step.budget.locked if step.budget else "")
        if code:
            self.ledger.stop(code)
        return code

    def _record_refusal(self, topic: Topic, order: int, code: str, amount: Decimal) -> None:
        rec = EvalRecord(topic.id, "B", order, outcome="not_sent", error_category=code, reservation_usd=str(amount),
                         run_id=self._run_id, cumulative_spend_usd=str(self.ledger.spent))
        append(self.folder, rec)

    def _record(self, topic, order, step, out, call, result, amount, chain) -> EvalRecord:
        meta = out.design_meta or {}
        png = out.image
        rec = EvalRecord(topic.id, "B", order, run_id=self._run_id, rendered=png is not None, meta=meta,
                         reservation_usd=str(amount), png_sha256=_store_png(self.folder, "B", topic, png),
                         qa_warnings=len(meta.get("qa_warnings", []) or []) if isinstance(meta, dict) else 0,
                         **_design_fields(meta))
        rec.source = result.source if result else ""
        rec.fallback_reason = result.reason_code if result else ""
        rec.rule_violations = _violations(meta, chain) if png is not None else ["not_rendered"]
        if result is None or png is None:
            rec.error_category = "design_step"
            rec.fallback_reason = rec.fallback_reason or (out.image_note or "")[:120]
        if call is None:
            rec.outcome = "not_sent"
            return rec
        rec.call_made = True
        rec.outcome = call.outcome
        if call.outcome == "ok" and call.input_tokens is None:
            rec.outcome = "ok_no_usage"  # a reply without usage was charged at the full reservation
        rec.stop_reason, rec.request_id = call.stop_reason, call.request_id
        rec.input_tokens, rec.output_tokens = call.input_tokens, call.output_tokens
        rec.cost_usd, rec.latency_ms = str(call.cost), call.latency_ms
        if rec.outcome != "ok":
            rec.error_category = rec.error_category or rec.outcome
        return rec
