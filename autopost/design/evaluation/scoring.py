"""The scoring rubric, the human score sheet and the analysis (automatic metrics + blind scores, with pre-declared rules).

Human criteria are scored 1 to 5 for each side of each pair; the reviewer does not know which side is which system.
The analysis un-blinds with the key file only after the sheet is complete. The decision rules are constants declared
here, before any result exists, so a result cannot move them. With 30 topics, one sample per topic and (usually) one
reviewer the evidence is DIRECTIONAL; the report says so and never claims significance beyond a paired sign test.
"""
from __future__ import annotations

import csv
import json
import math
import os
from decimal import Decimal
from statistics import mean, median
from typing import Mapping, Sequence

from .dataset import TOPICS, Topic
from .records import EvalRecord, load

CRITERIA = (
    ("relevance", "Topic relevance"),
    ("layout", "Layout suitability"),
    ("diagram", "Diagram suitability"),
    ("typography", "Typography and readability"),
    ("brand", "Brand identity"),
    ("hierarchy", "Hierarchy"),
    ("appeal", "Overall appeal"),
)
OPTIONAL = {"diagram"}  # may be NA when the card has no diagram or flow
ANCHORS = {
    1: "unusable or wrong",
    2: "weak: noticeable problems",
    3: "acceptable",
    4: "good",
    5: "clearly strong",
}
QUESTIONS = {
    "relevance": "Does the visual support this topic and its objective?",
    "layout": "Does the layout fit the shape of the content (list, comparison, flow, code)?",
    "diagram": "If there is a flow or diagram, does it help? Write NA when there is none.",
    "typography": "Is everything readable at phone size, with comfortable spacing and no clipping?",
    "brand": "Does it look like this channel (dark palette, consistent identity)?",
    "hierarchy": "Does the eye find the title, then the key point, then the detail, in order?",
    "appeal": "Overall, would you be happy to see this in the feed?",
}
SIDES = ("left", "right")
PREFERENCES = ("left", "right", "tie", "")

# Decision rules, declared before any result exists.
MIN_MEAN_GAIN = 0.5  # B's mean subjective score must beat A's by at least this much (1-5 scale)
MIN_WIN_TIE_SHARE = 0.60  # and B must win or tie at least this share of topics
MAX_FALLBACK_RATE = 0.10  # B's share of topics designed by the fallback rules (above 0.25: stop and rethink)
STOP_AND_RETHINK_RATE = 0.25
TIE_BAND = 0.25  # per-topic mean scores closer than this count as a tie


def column(side: str, key: str) -> str:
    return f"{side}_{key}"


def sheet_header() -> list[str]:
    return (["topic_id", "topic", "audience", "objective"] + [column(s, k) for s in SIDES for k, _ in CRITERIA]
            + ["preferred", "notes"])


def write_score_sheet(path: str, topics: Sequence[Topic]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=sheet_header())
        writer.writeheader()
        for t in topics:
            row = t.reviewer_row()
            writer.writerow({**row, **{h: "" for h in sheet_header() if h not in row}})


class SheetError(ValueError):
    """The score sheet is incomplete or has an invalid value."""


def read_scores(path: str, topic_ids: Sequence[str]) -> dict:
    """{topic_id: {"left": {criterion: int|None}, "right": {...}, "preferred": str}}. Every value must be 1-5 (the
    optional diagram column may be NA); anything else, or a missing topic, raises SheetError with the cell named."""
    with open(path, encoding="utf-8", newline="") as fh:
        rows = {r["topic_id"]: r for r in csv.DictReader(fh)}
    out: dict = {}
    for tid in topic_ids:
        row = rows.get(tid)
        if row is None:
            raise SheetError(f"{tid}: the topic is missing from the sheet")
        entry: dict = {}
        for side in SIDES:
            scores = {}
            for key, _ in CRITERIA:
                cell = (row.get(column(side, key)) or "").strip()
                if key in OPTIONAL and cell.upper() in ("NA", "N/A"):
                    scores[key] = None
                    continue
                if not cell.isdigit() or not 1 <= int(cell) <= 5:
                    raise SheetError(f"{tid} {column(side, key)}: {cell!r} is not a whole number from 1 to 5")
                scores[key] = int(cell)
            entry[side] = scores
        pref = (row.get("preferred") or "").strip().lower()
        if pref not in PREFERENCES:
            raise SheetError(f"{tid} preferred: {pref!r} is not left, right or tie")
        entry["preferred"] = pref
        out[tid] = entry
    return out


# ----- Statistics ---------------------------------------------------------------------------------------------------

def sign_test_p(wins: int, losses: int) -> float:
    """Exact two-sided sign test p-value (ties excluded). 1.0 when there are no decisive pairs."""
    n = wins + losses
    if n == 0:
        return 1.0
    k = min(wins, losses)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def _arm_mean(scores: Mapping[str, int | None]) -> float:
    vals = [v for v in scores.values() if v is not None]
    return mean(vals)


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return float(ordered[idx])


# ----- Automatic metrics ---------------------------------------------------------------------------------------------

def arm_metrics(recs: Sequence[EvalRecord], arm: str) -> dict:
    rs = [r for r in recs if r.arm == arm]
    n = len(rs)
    designs = [(r.archetype, r.palette) for r in rs if r.archetype]
    streak = best = 0
    prev = None
    for r in rs:
        streak = streak + 1 if r.archetype and r.archetype == prev else 1
        best = max(best, streak)
        prev = r.archetype
    out = {
        "topics": n, "render_failures": sum(1 for r in rs if not r.rendered),
        "topics_with_rule_violations": sum(1 for r in rs if r.rule_violations),
        "qa_warnings": sum(r.qa_warnings for r in rs),
        "distinct_archetypes": len({a for a, _ in designs}), "distinct_palettes": len({p for _, p in designs}),
        "longest_same_archetype_run": best,
    }
    if arm == "B":
        calls = [r for r in rs if r.call_made]
        lat = [r.latency_ms for r in calls if r.latency_ms is not None]
        out.update({
            "calls": len(calls), "outcomes": _count(r.outcome for r in calls),
            "fallback_topics": sum(1 for r in rs if r.source != "director"),
            "fallback_rate": (sum(1 for r in rs if r.source != "director") / n) if n else 0.0,
            "fallback_reasons": _count(r.fallback_reason for r in rs if r.source != "director" and r.fallback_reason),
            "latency_ms": {"p50": percentile(lat, 0.5), "p95": percentile(lat, 0.95), "max": max(lat, default=0)},
            "total_cost_usd": str(sum((r.cost for r in calls), Decimal(0))),
            "mean_cost_per_call_usd": str((sum((r.cost for r in calls), Decimal(0)) / len(calls)) if calls else Decimal(0)),
        })
    return out


def _count(items) -> dict:
    out: dict = {}
    for item in items:
        out[item] = out.get(item, 0) + 1
    return dict(sorted(out.items()))


# ----- The analysis -------------------------------------------------------------------------------------------------

def analyze(folder: str, sheet_path: str, key_path: str, topics: Sequence[Topic] = TOPICS) -> dict:
    """Un-blind a complete sheet and compare the arms. Raises SheetError for an incomplete sheet or a bad key."""
    with open(key_path, encoding="utf-8") as fh:
        key = json.load(fh)
    assignment = key["assignment"]
    ids = [t.id for t in topics if t.id in assignment]
    if not ids:
        raise SheetError("the key holds no topics")
    scores = read_scores(sheet_path, ids)
    per_topic, wins, ties, losses, pref = {}, 0, 0, 0, {"A": 0, "B": 0, "tie": 0}
    crit = {k: {"A": [], "B": []} for k, _ in CRITERIA}
    for tid in ids:
        sides = assignment[tid]  # {"left": "A", "right": "B"}
        by_arm = {sides[s]: scores[tid][s] for s in SIDES}
        a, b = _arm_mean(by_arm["A"]), _arm_mean(by_arm["B"])
        for arm in ("A", "B"):
            for k, _ in CRITERIA:
                if by_arm[arm][k] is not None:
                    crit[k][arm].append(by_arm[arm][k])
        diff = b - a
        outcome = "tie" if abs(diff) < TIE_BAND else ("B" if diff > 0 else "A")
        wins += outcome == "B"
        losses += outcome == "A"
        ties += outcome == "tie"
        p = scores[tid]["preferred"]
        if p:
            pref["tie" if p == "tie" else sides[p]] += 1
        per_topic[tid] = {"A": round(a, 2), "B": round(b, 2), "winner": outcome}
    n = len(ids)
    mean_a, mean_b = mean(v["A"] for v in per_topic.values()), mean(v["B"] for v in per_topic.values())
    recs = load(folder)
    ma, mb = arm_metrics(recs, "A"), arm_metrics(recs, "B")
    gain = mean_b - mean_a
    share = (wins + ties) / n
    checks = {
        f"mean gain >= {MIN_MEAN_GAIN}": gain >= MIN_MEAN_GAIN,
        f"B wins or ties >= {int(MIN_WIN_TIE_SHARE * 100)}% of topics": share >= MIN_WIN_TIE_SHARE,
        "no render failures that A does not have": mb["render_failures"] <= ma["render_failures"],
        "no more rule-violation topics than A": mb["topics_with_rule_violations"] <= ma["topics_with_rule_violations"],
        f"fallback rate <= {int(MAX_FALLBACK_RATE * 100)}%": mb.get("fallback_rate", 1.0) <= MAX_FALLBACK_RATE,
    }
    verdict = ("B looks better on these topics (directional evidence only)" if all(checks.values())
               else "no evidence that B is better")
    notes = ["n=%d topics, one sample per topic: the result is directional, not statistically conclusive." % n,
             "Rule compliance applies the Director's variety rules to BOTH arms; the rule-based picker was not built "
             "against the stricter ones (palette memory, archetype window), so A can show violations by design."]
    if mb.get("fallback_rate", 0) > STOP_AND_RETHINK_RATE:
        notes.append("Fallback rate above 25%: stop and rethink the Director before drawing any design conclusion.")
    return {
        "topics": n, "mean_subjective": {"A": round(mean_a, 3), "B": round(mean_b, 3), "gain_B_minus_A": round(gain, 3)},
        "win_tie_loss_for_B": {"wins": wins, "ties": ties, "losses": losses},
        "sign_test_p_two_sided": round(sign_test_p(wins, losses), 4), "preferred": pref,
        "criteria_means": {k: {arm: (round(mean(v), 3) if v else None) for arm, v in d.items()} for k, d in crit.items()},
        "median_topic_gain": round(median(v["B"] - v["A"] for v in per_topic.values()), 3),
        "automatic": {"A": ma, "B": mb}, "decision_checks": checks, "verdict": verdict, "notes": notes,
        "per_topic": per_topic,
    }


def analysis_markdown(result: Mapping) -> str:
    lines = ["# Evaluation analysis", "", f"Verdict: **{result['verdict']}**", ""]
    lines += [f"- {n}" for n in result["notes"]]
    ms = result["mean_subjective"]
    wtl = result["win_tie_loss_for_B"]
    lines += ["", "## Blind scores (1-5)", "",
              f"- Mean A {ms['A']}, mean B {ms['B']}, gain {ms['gain_B_minus_A']}",
              f"- B wins {wtl['wins']}, ties {wtl['ties']}, losses {wtl['losses']} "
              f"(sign test p = {result['sign_test_p_two_sided']}, ties excluded)",
              f"- Reviewer preference: {result['preferred']}", "", "| Criterion | A | B |", "|---|---|---|"]
    for key, label in CRITERIA:
        c = result["criteria_means"][key]
        lines.append(f"| {label} | {c['A']} | {c['B']} |")
    lines += ["", "## Decision rules (declared in advance)", ""]
    lines += [f"- [{'x' if ok else ' '}] {name}" for name, ok in result["decision_checks"].items()]
    lines += ["", "## Automatic metrics", "", "```", json.dumps(result["automatic"], indent=2, sort_keys=True), "```", ""]
    return "\n".join(lines)
