"""The LIVE evaluation runner (P1.3-1b-2c-3): the one module in this package that can reach the real Anthropic API.

It runs the existing experiment (`runner.Experiment`: write-ahead reservations, the $1.00 experiment ceiling, the $0.60
review pause, stage gates, stop rules, the request audit) against a REAL client instead of the simulated one. Nothing
about the experiment changes; only the object passed in does. This module adds the things a real client needs:

* **One key, one variable.** The key comes only from `ANTHROPIC_EVAL_API_KEY` (a dedicated key in a workspace with its
  own spend limit). The production key variable is never read, never named in code, and never a fallback. A missing or
  malformed key stops the command before anything else happens; the message never contains any part of the key.
* **One host.** The command runs inside `guard.NetworkGuard(("api.anthropic.com",))`: every other name lookup or
  connection raises. The client is built with an explicit base URL, so no `*_BASE_URL` variable can redirect it, and the
  command refuses to start when such a variable, a proxy variable, an auth-token variable or SDK debug logging is set.
* **The approved request only.** The client is wrapped by `AuditedSDK`, which refuses any request that differs from the
  approved parameters, and which sends it through the client COPY that `with_options(max_retries=0, timeout=...)` returns
  (a real SDK's `with_options` returns a new client, it does not change the old one). The client itself is also built with
  `max_retries=0` and the 30 s timeout, so there is no second path to a retry.
* **Explicit, one stage at a time.** `--confirm-spend` is required, `--stage` is one of smoke, pilot or main (never "all"),
  and the stage gates of the experiment decide whether the next stage may start. The stage's worst-case cost and the
  ledger's spent / remaining are printed BEFORE any call is made.
* **Nothing leaks.** The key is held only in the client object. Everything printed is scrubbed of the key and of anything
  key-shaped, and after every stage the output folder is scanned for the key; a hit is reported (file names only) and
  turns the exit code to 5.

Never here: a retry, a second request for the same topic, parallelism, a read of any other environment variable, a
Telegram call, a write outside the git-ignored preview/ folder. Production code never imports this module, and nothing in
the pipeline or the workflows can start it. It refuses to run in GitHub Actions or any CI (guard.UNSAFE_ENV).
"""
from __future__ import annotations

import os
import re
from decimal import Decimal
from typing import Callable, Mapping

from ... import brand as B
from ..budget import format_usd
from . import EXPERIMENT_CEILING, SOFT_REVIEW_AT, guard, records, runner
from .ledger import LedgerError

EVAL_KEY_VAR = "ANTHROPIC_EVAL_API_KEY"
ALLOWED_HOSTS = ("api.anthropic.com",)
API_BASE_URL = "https://api.anthropic.com"
LIVE_MODE = "live"  # the ledger mode: a live ledger is never continued by a simulated run, nor the other way round
DEFAULT_OUT = os.path.join(B.ROOT, "preview", "p13-1b2c-eval", "live")
LIVE_STAGES = runner.STAGES  # smoke, pilot, main: one at a time

# Variables that could send the request somewhere else, add a second credential, or log headers. Only their PRESENCE is
# checked (names are printed, values never are).
REFUSED_ENV = (
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_LOG", "ANTHROPIC_API_URL",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
)

_KEY_SHAPE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,400}")
_KEY_LIKE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{6,}|\bsk-[A-Za-z0-9_\-]{12,}")
EXIT_OK, EXIT_NOT_PASSED, EXIT_REFUSED, EXIT_UNSAFE, EXIT_UNEXPECTED, EXIT_LEAK = 0, 1, 2, 3, 4, 5


class LiveConfigError(RuntimeError):
    """The live run cannot start: a missing or invalid key, a forbidden variable, a missing confirmation. `code` is
    machine-readable. The message never contains a key or any part of one."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


# ----- The key --------------------------------------------------------------------------------------------------------

def read_eval_key(env: Mapping[str, str]) -> str:
    """The dedicated key from `ANTHROPIC_EVAL_API_KEY`, or LiveConfigError. No other variable is read."""
    raw = env.get(EVAL_KEY_VAR)
    if raw is None or not str(raw).strip():
        raise LiveConfigError("missing_key", f"{EVAL_KEY_VAR} is not set: set it in this terminal only, for this one "
                                             "command, to the dedicated evaluation key (nothing else is used).")
    key = str(raw).strip()
    if not _KEY_SHAPE.fullmatch(key):
        raise LiveConfigError("invalid_key", f"{EVAL_KEY_VAR} does not look like an Anthropic key (it should start with "
                                             "sk-ant- and contain no spaces or quotes); the value is not shown.")
    return key


def scrub(text: object, key: str = "") -> str:
    """`text` with the key, and anything key-shaped, replaced. Used for everything the command prints."""
    out = str(text)
    if key:
        out = out.replace(key, "[redacted]")
    return _KEY_LIKE.sub("[redacted]", out)


def check_live_environment(env: Mapping[str, str]) -> None:
    """On top of guard.check_environment: refuse variables that could redirect, double-authenticate or log the request."""
    present = [name for name in REFUSED_ENV if str(env.get(name) or "").strip()]
    if present:
        raise LiveConfigError("refused_environment", "refusing to run: set in this terminal: " + ", ".join(present)
                              + ". They could send the request elsewhere, add another credential or log headers; "
                                "unset them for this command (values are not shown).")


# ----- The client -----------------------------------------------------------------------------------------------------

def build_client(key: str, factory: Callable | None = None):
    """The real Anthropic client for the evaluation: explicit key and base URL, no retries, the 30 s timeout. Building it
    makes no request. `factory` replaces `anthropic.Anthropic` in tests (it receives exactly the keyword arguments below)."""
    import anthropic  # imported only here: nothing else in the package loads the SDK

    maker = factory or anthropic.Anthropic
    return maker(api_key=key, base_url=API_BASE_URL, max_retries=0,
                 timeout=anthropic.Timeout(float(runner.HARD_MAX_TIMEOUT_SECONDS), connect=5.0))


# ----- Reporting ------------------------------------------------------------------------------------------------------

def stage_worst_case(stage: str, effort: str, topics=runner.TOPICS) -> tuple[int, Decimal]:
    """(topics, worst-case dollars) for a stage, from the computed plan (nothing is assumed)."""
    plan = runner.build_plan(effort, topics)
    wanted = {t.id for t in runner.stage_topics(stage, topics)}
    amounts = [Decimal(r["reservation_usd"]) for r in plan["topics"] if r["topic_id"] in wanted]
    return len(amounts), sum(amounts, Decimal(0))


def leak_scan(folder: str, key: str) -> list[str]:
    """Relative names of files under `folder` that contain the key (an empty list means none). Reads bytes; no output."""
    needle = key.encode("utf-8")
    hits: list[str] = []
    for root, _dirs, files in os.walk(folder):
        for name in files:
            path = os.path.join(root, name)
            try:
                with open(path, "rb") as fh:
                    if needle in fh.read():
                        hits.append(os.path.relpath(path, folder))
            except OSError:
                continue
    return hits


def _call_lines(folder: str, stage: str, topics=runner.TOPICS) -> list[str]:
    topics = {t.id for t in runner.stage_topics(stage, topics)}
    lines = []
    for r in sorted((r for r in records.load(folder) if r.arm == "B" and r.topic_id in topics), key=lambda r: r.order):
        lines.append(f"  {r.topic_id}: outcome={r.outcome or '-'} stop={r.stop_reason or '-'} in={r.input_tokens} "
                     f"out={r.output_tokens} cost=${r.cost_usd} latency_ms={r.latency_ms} source={r.source or '-'}"
                     + (f" fallback={r.fallback_reason}" if r.fallback_reason else ""))
    return lines


# ----- The command ----------------------------------------------------------------------------------------------------

def run(args, out: str, env: Mapping[str, str], *, client_factory: Callable | None = None,
        say: Callable[[str], None] = print, topics=runner.TOPICS) -> int:
    """`live --stage S`: one stage of the real evaluation. Returns an exit code (see EXIT_*). Never raises for a refusal."""
    key = ""

    def tell(text: str = "") -> None:
        say(scrub(text, key).encode("ascii", "replace").decode("ascii"))

    try:
        if not getattr(args, "confirm_spend", False):
            raise LiveConfigError("not_confirmed", "this command spends real money: add --confirm-spend to run it.")
        if args.stage not in LIVE_STAGES:
            raise LiveConfigError("bad_stage", f"stage must be one of {LIVE_STAGES} (one at a time)")
        check_live_environment(env)
        key = read_eval_key(env)
        client = build_client(key, client_factory)
        exp = runner.Experiment(out, client, effort=args.effort, mode=LIVE_MODE, topics=topics)
        if args.acknowledge_review:
            exp.ledger.acknowledge_review()
        count, worst = stage_worst_case(args.stage, args.effort, topics)
        led = exp.ledger
        tell(f"LIVE stage {args.stage}: up to {count} call(s), worst case ${format_usd(worst)}; experiment spent "
             f"${format_usd(led.spent)} of ${format_usd(EXPERIMENT_CEILING)} (remaining ${format_usd(led.remaining)}); "
             f"review pause at ${format_usd(SOFT_REVIEW_AT)}; host {ALLOWED_HOSTS[0]} only")
        with guard.NetworkGuard(ALLOWED_HOSTS):
            result = exp.run_stage(args.stage)
        for line in _call_lines(out, args.stage, topics):
            tell(line)
        tell(f"stage {args.stage}: {result['verdict']} (topics run {result['topics_run']}, spent ${format_usd(led.spent)} "
             f"of ${format_usd(EXPERIMENT_CEILING)}, halt={result.get('halt') or '-'})")
        for issue in result.get("gate_issues", []):
            tell(f"  gate: {issue}")
        hits = leak_scan(out, key)
        if hits:
            tell("SECURITY: the key was found in the output folder (file names only): " + ", ".join(hits)
                 + ". Delete the folder, rotate the key.")
            return EXIT_LEAK
        return EXIT_OK if result["verdict"] == "passed" else EXIT_NOT_PASSED
    except LiveConfigError as exc:
        tell(f"refusing to run ({exc.code}): {exc}")
        return EXIT_UNSAFE
    except (runner.StageRefused, LedgerError) as exc:
        tell(f"refused: {exc}")
        return EXIT_REFUSED
    except guard.UnsafeEnvironment as exc:
        tell(str(exc))
        return EXIT_UNSAFE
    except Exception as exc:  # anything else: the type only, never the message (it could quote a header or a key)
        tell(f"stopped by an unexpected {type(exc).__name__}; the ledger keeps any call that was in flight as charged "
             "in full and the experiment stays halted. Nothing is retried.")
        return EXIT_UNEXPECTED


def check(env: Mapping[str, str], *, say: Callable[[str], None] = print) -> int:
    """`live-check`: is a live run possible from this terminal? Nothing is sent and nothing is written."""
    key = ""
    try:
        check_live_environment(env)
        key = read_eval_key(env)
    except LiveConfigError as exc:
        say(scrub(f"live evaluation is NOT ready ({exc.code}): {exc}", key))
        return EXIT_UNSAFE
    say(f"live evaluation is ready: {EVAL_KEY_VAR} is set and has the expected shape (not shown); only "
        f"{ALLOWED_HOSTS[0]} will be reachable; ceiling ${format_usd(EXPERIMENT_CEILING)}, pause at "
        f"${format_usd(SOFT_REVIEW_AT)}; nothing was sent.")
    return EXIT_OK
