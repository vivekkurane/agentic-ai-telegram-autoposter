"""Command line for the offline evaluation harness: `python -m autopost.design.evaluation <command>`.

Commands (all run inside the network block, after the environment check, and write only under preview/):
  check      verify the environment is safe (no Telegram credentials, no workflow indicators)
  plan       worst-case reservations for the 30 topics and how they group into runs (sends nothing)
  baseline   arm A: the rule-based design for every topic
  simulate   arm B against the SIMULATED SDK, one stage at a time (smoke, pilot, main) or all with gates
  packet     the blind A/B packet and its key
  analyze    un-blind a completed score sheet and compare the arms
  live-init  create the experiment-wide budget file, once (it keeps the $1.00 ceiling across every output folder)
  live-check is a live run possible from this terminal? (no API calls, does not change the budget;
             it may create the state folder and an empty lock file)
  live       ONE stage (smoke, pilot or main) of the evaluation against the REAL Anthropic API (live.py)

Every command except `live` runs inside an empty network allowlist. This module itself reads no API key: only live.py
builds a real client, from the one dedicated evaluation-key variable it documents, with `api.anthropic.com` as the one allowed host,
and only for `live` with `--confirm-spend`. There is no option that takes a key on the command line.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Mapping, Sequence

from ... import brand as B
from . import blind, guard, live, runner, scoring
from .dataset import TOPICS
from .simulated import KINDS, SimulatedSDK

DEFAULT_OUT = os.path.join(B.ROOT, "preview", "p13-1b2c-eval", "sim")


def _script(text: str) -> dict:
    """"3=truncated,7=refusal" -> {3: "truncated", 7: "refusal"} (call numbers are 1-based)."""
    out: dict = {}
    for part in filter(None, (p.strip() for p in (text or "").split(","))):
        number, _, kind = part.partition("=")
        if not number.strip().isdigit() or kind.strip() not in KINDS:
            raise argparse.ArgumentTypeError(f"bad --script item {part!r}; use CALL=KIND with KIND in {KINDS}")
        out[int(number)] = kind.strip()
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m autopost.design.evaluation", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="environment check only")
    sub.add_parser("live-init", help="create the experiment-wide budget file, once (sends nothing, needs no key)")
    sub.add_parser("live-check", help="is a live run possible from this terminal? (makes no API calls and does not change the budget; it may create the state folder and an empty lock file)")
    s = sub.add_parser("live", help="one stage against the REAL API: spends money, needs --confirm-spend")
    s.add_argument("--stage", required=True, choices=live.LIVE_STAGES, help="one stage at a time, never all")
    s.add_argument("--out", default=live.DEFAULT_OUT, help="output folder (must be under preview/); needs a baseline in it")
    s.add_argument("--effort", default=None, choices=("low", "medium", "high"),
                   help="the first live stage pins it for the whole experiment; omit it afterwards")
    s.add_argument("--confirm-spend", action="store_true", help="required: this stage makes real, billed API calls")
    s.add_argument("--acknowledge-review", action="store_true", help="continue after the $0.60 review pause")
    for name, help_ in (("plan", "worst-case reservations and runs"), ("baseline", "arm A"),
                        ("simulate", "arm B against the simulated SDK"), ("packet", "blind A/B packet"),
                        ("analyze", "compare the arms from a completed sheet")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--out", default=DEFAULT_OUT, help="output folder (must be under preview/)")
        if name in ("plan", "simulate"):
            s.add_argument("--effort", default="low", choices=("low", "medium", "high"))
        if name == "simulate":
            s.add_argument("--stage", default="all", choices=(*runner.STAGES, "all"))
            s.add_argument("--scenario", default="ok", choices=KINDS, help="what every simulated call does")
            s.add_argument("--script", type=_script, default={}, help="per-call overrides, e.g. 3=truncated,7=refusal")
            s.add_argument("--acknowledge-review", action="store_true", help="continue after the $0.60 review pause")
        if name == "packet":
            s.add_argument("--seed", type=int, default=1)
        if name == "analyze":
            s.add_argument("--scores", required=True, help="the completed score_sheet.csv")
    return p


def _say(text: str = "") -> None:
    print(text.encode("ascii", "replace").decode("ascii"))


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None, *,
         check_loaded_modules: bool = False) -> int:
    args = build_parser().parse_args(argv)
    try:
        guard.check_environment(os.environ if env is None else env)
        if check_loaded_modules:
            guard.check_modules()
        if args.command == "check":
            _say("environment is safe for the evaluation harness (offline)")
            return 0
        if args.command == "live-init":
            return live.init(say=_say)
        if args.command == "live-check":
            return live.check(os.environ if env is None else env, say=_say)
        out = guard.safe_output_dir(args.out)
        if args.command == "live":  # builds its own guard: the one allowed host is theirs to name, not this module's
            return live.run(args, out, os.environ if env is None else env, say=_say)
        with guard.NetworkGuard():  # empty allowlist: nothing can connect during any other command
            return _dispatch(args, out)
    except guard.UnsafeEnvironment as exc:
        _say(str(exc))
        return 3
    except (runner.StageRefused, blind.PacketError, scoring.SheetError) as exc:
        _say(f"refused: {exc}")
        return 2


def _dispatch(args, out: str) -> int:
    if args.command == "plan":
        plan = runner.build_plan(args.effort)
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, "plan.json"), "w", encoding="utf-8", newline="\n") as fh:
            json.dump(plan, fh, indent=2, sort_keys=True)
            fh.write("\n")
        _say(f"{len(plan['topics'])} topics; sum of worst cases ${plan['sum_of_worst_cases_usd']}; "
             f"{plan['calls_that_fit_under_ceiling']} call(s) fit under ${plan['ceiling_usd']}; "
             f"{len(plan['runs'])} run(s) of at most {plan['per_run']['max_calls']} call(s)")
        return 0
    if args.command == "baseline":
        recs = runner.run_baseline(out)
        _say(f"baseline: {sum(r.rendered for r in recs)}/{len(recs)} cards rendered -> {out}")
        return 0
    if args.command == "simulate":
        return _simulate(args, out)
    if args.command == "packet":
        info = blind.build_packet(out, TOPICS, args.seed)
        _say(f"packet for {info['topics']} topic(s): {info['packet']} (key kept in {os.path.dirname(info['key'])})")
        return 0
    if args.command == "analyze":
        key = os.path.join(out, blind.REVEAL_DIR, blind.KEY_FILE)
        result = scoring.analyze(out, args.scores, key)
        text = scoring.analysis_markdown(result)
        with open(os.path.join(out, "analysis.md"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        _say(f"verdict: {result['verdict']} (analysis.md written)")
        return 0
    raise AssertionError(args.command)


def _simulate(args, out: str) -> int:
    sdk = SimulatedSDK(args.script, args.scenario)
    exp = runner.Experiment(out, sdk, effort=args.effort, mode="simulated")
    if args.acknowledge_review:
        exp.ledger.acknowledge_review()
    stages = runner.STAGES if args.stage == "all" else (args.stage,)
    code = 0
    for stage in stages:
        result = exp.run_stage(stage)
        _say(f"stage {stage}: {result['verdict']} (topics run {result['topics_run']}, "
             f"spent ${exp.ledger.spent}, halt={result.get('halt') or '-'})")
        for issue in result.get("gate_issues", []):
            _say(f"  gate: {issue}")
        if result["verdict"] != "passed":
            code = 1
            break
    return code


if __name__ == "__main__":
    sys.exit(main(check_loaded_modules=True))
