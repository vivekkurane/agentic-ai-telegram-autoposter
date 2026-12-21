# Creative Director evaluation harness (P1.3-1b-2c-2)

A harness for a controlled comparison of the rule-based design engine (**arm A**) with the AI Creative Director (**arm B**) on
30 authored AI-education topics. Every command is **offline** (arm B against a **simulated SDK**) except `live`, which runs
one stage against the real API (see "The live evaluation" below). The live command is built but has never been run; running it
needs its own approval and a dedicated key.

Code: `autopost/design/evaluation/`. Tests: `tests/test_design_evaluation.py` (offline) and
`tests/test_design_evaluation_live.py`, `tests/test_design_evaluation_budget.py` and `tests/test_design_evaluation_lock.py` (the
live runner, with fake SDK objects, the real SDK over a mock HTTP transport, and real separate processes for the lock; never
a real request). Nothing in `main.py`, the workflows, the
Worker or the approval/publishing code imports or calls it.

## Safety boundaries (enforced in code, tested)

| Boundary | How |
|---|---|
| No real API call offline | Only `live.py` can build a real client, and only the `live` command runs it. Every other module is checked to be free of it (`test_the_harness_has_no_real_client_path`); `check`, `plan`, `baseline`, `simulate`, `packet` and `analyze` use `simulated.SimulatedSDK` or no SDK. |
| No API key offline | Outside `live.py` no module reads an API key or any environment value except the *names* in `guard.UNSAFE_ENV` (presence only; values are never printed). The production `ANTHROPIC_API_KEY` is never read anywhere in the package, and its name does not appear in `live.py`. |
| No Telegram | The package imports no Telegram client, publisher, approval, ledger, config or `requests` (an AST test and a subprocess `sys.modules` test check this). `autopost/design/telegram.py` is only the card-drawing adapter the design step already uses. |
| Unsafe environment | Every command refuses (exit 3) when `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `ADMIN_CHAT_ID`, `GITHUB_ACTIONS`, `GITHUB_WORKFLOW`, `GITHUB_RUN_ID`, `GITHUB_EVENT_NAME` or `CI` is set (non-empty, not `0/false/no/off`). `python -m` also refuses if a publishing module is already loaded. |
| No network | Every command except `live` runs inside `guard.NetworkGuard()` with an **empty allowlist**: DNS lookups and socket connections raise. `live` runs its one stage inside a guard whose allowlist is `api.anthropic.com` alone. |
| No production files touched | The dataset is authored in code. `history.json`, `ledger.json`, `subscribers.csv` are never read or written. |
| Output location | Only under the git-ignored `preview/` folder (or the temp folder in tests). Anything else is refused. |
| Same request as production | Arm B runs the production `DesignStep` and `AnthropicDirectorClient`. `AuditedSDK` checks every request against the approved parameters (model, effort, `max_tokens` <= 2000, exactly `max_retries=0` and a timeout <= 30 s, exactly the five request fields, one user message) **before** it reaches the SDK; a mismatch is not sent and halts the experiment (`configuration_drift`). |
| No retries, no parallelism | The harness is a single sequential loop; the client's `max_retries=0` is audited; a topic that was attempted is never attempted again (even after a failure). |
| Production limits unchanged | The per-run ceilings (1 call/draft, 4/run, 2,000 output tokens, 8,000 input tokens, $0.15/run, 30 s) are the existing hard-coded ones. The harness only adds an experiment-level ceiling above them. |

## Commands

```
python -m autopost.design.evaluation check
python -m autopost.design.evaluation plan     [--out DIR] [--effort low|medium|high]
python -m autopost.design.evaluation baseline [--out DIR]
python -m autopost.design.evaluation simulate [--out DIR] [--stage smoke|pilot|main|all] [--scenario KIND] [--script 3=truncated,7=refusal] [--acknowledge-review]
python -m autopost.design.evaluation packet   [--out DIR] [--seed N]
python -m autopost.design.evaluation analyze  [--out DIR] --scores score_sheet.csv
python -m autopost.design.evaluation live-init
python -m autopost.design.evaluation live-check
python -m autopost.design.evaluation live --stage smoke|pilot|main --confirm-spend [--out DIR] [--effort low|medium|high] [--acknowledge-review]
```

`--out` defaults to `preview/p13-1b2c-eval/sim`. `--scenario`/`--script` choose what the *simulated* calls do
(`ok, truncated, refusal, missing_usage, malformed, bad_json, invalid_request, rate_limited, overloaded, timeout, billing`).
Rendering takes about 2 s per card, so a full 30-topic baseline plus simulated run takes a few minutes.

## Execution flow

1. `check`: environment guard.
2. `plan`: for each of the 30 topics, the worst-case reservation is computed from the request that would be built for it
   (same price list and input bound as `BudgetManager`), then how many calls fit under $1.00 and how they group into runs
   (at most 4 calls and $0.15 per run). Nothing is assumed to fit; the numbers are computed.
3. `baseline`: arm A for all topics, in order, each with its own chain of "recent designs".
4. `simulate`: arm B in **stages**: `smoke` (topic 1), `pilot` (topics 2-5), `main` (topics 6-30). A stage needs the
   baseline, and the previous stage's gate to have passed; a stage never runs twice.
   For each topic: build the request, compute its reservation, **write it to the experiment ledger first**, call
   `DesignStep.apply`, read the client's own call record, settle the ledger, append a record, then evaluate the stop rules.
   A new `DesignStep` (a new run, a new $0.15 budget) opens when the run already has 4 calls or the next reservation does not fit.
5. `packet`: blind A/B packet and key.
6. A person fills `score_sheet.csv`; `analyze` un-blinds it and applies the pre-declared rules.

Output folder: `ledger.json` (experiment budget and stage state), `results.jsonl` (one record per topic and arm),
`arm_a/`, `arm_b/` (PNGs, named by topic, **not blind**), `packet/` (blind), `reveal/blind_key.json`, `plan.json`, `analysis.md`.

## Budget

* Experiment ceiling **$1.00** (`EXPERIMENT_CEILING`; the ledger refuses to be built with more). Per call, the worst case is
  held first: `spent + in-flight + reservation <= ceiling`, else the call is refused (`experiment_ceiling`) and nothing is sent.
* Reservation = price(`input_token_bound(system, user, schema)`, `max_tokens`) with the allowlisted price of `claude-sonnet-5-5`
  ($2 / $10 per MTok). About $0.032 per call, so 30 calls are about $0.96 by reservation; this is *computed*, not assumed.
  Expected real spend is far lower (settled from reported usage).
* A call that fails after being sent is charged at its full reservation (it may have been billed). A reply with missing or
  malformed usage is charged in full and halts the run (`missing_usage`).
* A call is on disk as `pending` before it is made. If the process dies in between, the next start charges it in full and halts
  (`interrupted_call`).
* Soft pause at **$0.60** actual spend (`review_required`): resume only with `--acknowledge-review`.

## Stop rules (halt is sticky: delete the output folder to start over)

`configuration_drift` · `request_rejected_on_first_call` (a 400 on call 1: suspect `effort`+`format`) · `api_authentication |
permission | billing | rate_limited` · `unknown_outcome` · `call_cost_over_limit` (> $0.03, judged on reported usage only) ·
`missing_usage` · `truncation_pattern` (2 truncations in the first 4 calls) · `consecutive_failures` · `design_step_error` ·
`budget_locked_*` · `experiment_ceiling` · `interrupted_call` · `gate_failed_*`.
A single isolated failure (refusal, bad reply, overload) is recorded, the card falls back to the rules, and the run continues.

Gates: **smoke** = outcome ok, `stop_reason` end_turn, usage reported, latency < 30 s, the Director's design was used, the card
rendered. **pilot** = at least 3 of 4 usable, none cut off at `max_tokens`, no call with reported usage at or above $0.02.

## Dataset

30 topics in `dataset.py` (8 comparison, 8 workflow/diagram, 7 process, 7 concept/code/typographic; beginner, intermediate and
advanced; agentic AI, GenAI, agents and workflows, RAG, MCP and tool calling, LLM architecture, AI coding, automation,
security and safety, practical projects, cheat sheet). Each has authored card content within the card limits, an audience, an
objective, an expected visual direction and "what makes a good design decision". The expected archetype is a hint for
reviewers, not a constraint. Reviewers see only topic, audience and objective.

## Rubric, blind comparison and decision rules

Seven criteria scored 1-5 per card (relevance, layout, diagram (NA allowed), typography, brand, hierarchy, appeal), plus a
preference. Automatic metrics: render failures, rule compliance, variety, fallback rate, latency p50/p95/max, cost per call
and total. The rule-compliance metric uses the Director's variety rules for both arms; the rule-based picker was not built
against the stricter ones, so A can show violations by design.

Decision rules are constants in `scoring.py`, declared before any result: B needs a mean gain >= 0.5, a win-or-tie share >=
60%, no extra render failures or rule-violation topics, and a fallback rate <= 10% (above 25%: stop and rethink). Otherwise
the verdict is "no evidence that B is better". With 30 topics, one sample each and usually one reviewer the evidence is
directional; a paired sign test is reported but nothing is claimed beyond it.

The blind packet uses neutral names (`T07_left.png`), pixel-only PNGs with no metadata, a seeded balanced left/right shuffle
and a separate key file. `check_no_leak` fails the build if a file name, image metadata or text names a system.

## The live evaluation (built, not yet run; separate approval for every stage)

`autopost/design/evaluation/live.py` passes a real Anthropic client into the existing `Experiment` instead of the simulated one.
Everything else is unchanged: `AuditedSDK`, the write-ahead ledger (mode `live`), the $1.00 experiment ceiling, the $0.60 review
pause, the stage gates and the stop rules.

**Prerequisites (the user's, not the code's):** a funded Anthropic workspace with its own spend limit (about $2) and a dedicated
key in it; Python 3.12; the arm-A baseline present in the output folder (`baseline --out DIR` first); and the experiment budget
file, created once with `live-init`. The key is supplied only
in your own terminal, for that command, as `ANTHROPIC_EVAL_API_KEY`. It is never a command-line option, never written to a
file and never read from `.env`.

| Safeguard | How |
|---|---|
| Dedicated key only | `live.read_eval_key` reads `ANTHROPIC_EVAL_API_KEY` and nothing else. A missing, blank or malformed value stops the command (exit 3) with a message that contains no part of the key. The production key variable is never read and is not a fallback. |
| One host | The stage runs inside `NetworkGuard(("api.anthropic.com",))`. A name lookup of any other host, a connection to any other host, and a connection to any address that the allowed host did not resolve to, raise. The client has an explicit base URL, and the command refuses to start when `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_LOG`, `ANTHROPIC_API_URL` or a proxy variable is set (names are shown, values never are). |
| No retries | The client is built with `max_retries=0` and a 30 s timeout (5 s connect), and `AuditedSDK` also sets `with_options(max_retries=0, timeout=...)`. It now sends the request through the client copy that `with_options` returns (the SDK returns a copy; the old code called the original) and refuses a copy whose `max_retries` is not 0. A topic that was attempted is never sent again. |
| Budget | $1.00 experiment ceiling and $0.60 review pause (neither can be changed from the command line or the environment); per run at most 4 calls, $0.15, 2,000 output and 8,000 input tokens; one call per draft. Each call's worst case is written to the ledger **before** the request; a process that dies in between is charged that worst case on the next open and the experiment halts. |
| One budget for the whole experiment | The ceiling, the pause, the money spent, the call in flight, the halts that concern money or the account and the pinned effort live in **one file**, `preview/p13-1b2c-eval/_state/live_budget.json` (`budget_store.py`), not in an output folder. A different `--out`, or a deleted output folder or `ledger.json`, cannot reset them: every folder ledger is attached to the store, mirrors its figures and writes its reservation to the store first. The path is a constant (no option or variable moves it). The store is created only by `live-init` and is never recreated: a missing, unreadable, malformed or inconsistent file (including a folder that has spent more than the store records, or that belongs to a different experiment id) stops the command before a client is built (exit 2). `live-init` also refuses when live folder ledgers already exist, so a lost file cannot silently turn into "$0 spent". Authentication, permission, billing, rate-limit, missing-usage, unknown-outcome, over-cost, ceiling and interrupted-call halts apply to every folder; a failed stage gate or a truncation pattern stays in its folder (its money still counts). To start a NEW experiment, delete the file and the live folders by hand. |
| One process at a time | `live-init`, every live stage (smoke, pilot, main) and `live-check` take an exclusive lock (`lock.py`, `_state/live_budget.lock`) **before** they read or change the budget and hold it until they return. If another process holds it the command fails at once (exit 2, `experiment_locked`, naming the holder's pid and command) having read and changed nothing; it never waits. The lock is an operating-system file lock (`msvcrt.locking` / `fcntl.flock`), so it is freed by the OS however the holder ends (return, exception, Ctrl-C, `kill`, crash): there is no stuck lock to clear by hand. The lock file is never deleted and never trusted: its pid/time/command text is shown in the error message only. A file left by a dead process holds no lock and is reused (the run says the earlier process did not end cleanly); a file that looks abandoned but whose lock is held is refused. What a dead holder left unfinished is handled by the budget: a call in flight is charged in full and halts the experiment (`interrupted_call`). Keep `preview/` on a local disk (an OS lock on a network share may not be honoured by other machines). Offline commands never take it. |
| One effort | The first live execution pins `--effort` in the store (and mirrors it in the folder ledger). Every later stage, in any folder, must use the same effort; a different `--effort` is refused (exit 2) before a client is built, and leaving `--effort` out continues at the pinned one (the default is `low`). |
| Sticky halts | Authentication, permission, billing and rate-limit errors, a rejected first request, missing usage, configuration drift and an interrupted call halt the experiment for good; delete the output folder to start over. A halted folder never sends again, whatever flags are passed. |
| Explicit and staged | `--confirm-spend` is required, `--stage` is one of smoke, pilot, main (never "all"), and each stage needs the previous one to have passed. The stage's worst-case cost and the ledger's spent/remaining are printed before any call. |
| No leak | Every printed line is scrubbed of the key and of key-shaped text; an unexpected error prints only its type; after each stage the output folder is scanned for the key (file names only are reported, exit 5). |
| CI | The command refuses to run under `CI` or `GITHUB_ACTIONS` (`guard.UNSAFE_ENV`), and no workflow or production module references it. |

Exit codes: 0 stage passed, 1 stage failed or paused, 2 refused (halted, order, mode mismatch, no baseline), 3 unsafe or missing
configuration, 4 unexpected error, 5 the key was found in the output.

Procedure (each step only after approval): `live-init` (once), `live-check`, then `live --stage smoke --confirm-spend`, review the output and
`results.jsonl`, then `pilot`, review, then `main`. If the experiment pauses at $0.60 review the spend, then rerun the same stage
with `--acknowledge-review`. Known unknowns that only a real request can settle: whether `effort` and `format` combine in one
`output_config`, real token counts against the input bound, truncation at effort `low` (the official guidance warns about it with
structured outputs), real latency including the first-request schema compile, and the account's rate-limit tier.
