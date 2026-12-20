# Creative Director evaluation harness (P1.3-1b-2c-2)

An **offline** harness that prepares a controlled comparison of the rule-based design engine (**arm A**) with the AI Creative
Director (**arm B**) on 30 authored AI-education topics. In this phase nothing real is called: arm B runs against a
**simulated SDK**. The real-API evaluation is a later phase that needs its own approval (see "The real evaluation" below).

Code: `autopost/design/evaluation/`. Tests: `tests/test_design_evaluation.py`. Nothing in `main.py`, the workflows, the Worker or
the approval/publishing code imports or calls it.

## Safety boundaries (enforced in code, tested)

| Boundary | How |
|---|---|
| No real API call | There is no real client in the package and no command or option that builds one (`anthropic.Anthropic` is never constructed). The only SDK object is `simulated.SimulatedSDK`. |
| No API key | No module reads an API key or any environment value except the *names* in `guard.UNSAFE_ENV` (checked for presence only; values are never printed). The production `ANTHROPIC_API_KEY` is never read. |
| No Telegram | The package imports no Telegram client, publisher, approval, ledger, config or `requests` (an AST test and a subprocess `sys.modules` test check this). `autopost/design/telegram.py` is only the card-drawing adapter the design step already uses. |
| Unsafe environment | Every command refuses (exit 3) when `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `ADMIN_CHAT_ID`, `GITHUB_ACTIONS`, `GITHUB_WORKFLOW`, `GITHUB_RUN_ID`, `GITHUB_EVENT_NAME` or `CI` is set (non-empty, not `0/false/no/off`). `python -m` also refuses if a publishing module is already loaded. |
| No network | Every command runs inside `guard.NetworkGuard()` with an **empty allowlist**: DNS lookups and socket connections raise. |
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

## The real evaluation (NOT implemented, needs separate approval)

Prerequisites (from the Phase 1 plan): a funded Anthropic workspace with a spend limit (about $2) and a dedicated key,
supplied only in the user's own terminal for that process under a variable that is *not* the production one; Python 3.12.

What must be added first, each with its own review: a real-client command that builds the client from that dedicated variable,
passes it to `Experiment` instead of `SimulatedSDK` (everything else, including `AuditedSDK`, the ledger and the stop rules, is
already in place), and extends `NetworkGuard` with an allowlist of `api.anthropic.com` only; a test that the key is never
printed, logged or written; and the mode `live` in the ledger. Then run `smoke`, review, `pilot`, review, `main`. Known
unknowns that only a real request can settle: whether `effort` and `format` combine in one `output_config`, real token counts
against the input bound, truncation at effort `low` (the official guidance warns about it with structured outputs), real
latency including the first-request schema compile, and the account's rate-limit tier.
