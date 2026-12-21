# The Creative Director (P1.3-1b-1 offline Director; P1.3-1b-2a Anthropic client, budget and flag)

`autopost/design/director.py`. **Offline only.** Nothing in the pipeline calls it, there is no feature flag, and it
makes no network call: the code that talks to a model is injected, and every test uses a fake.

## What it does

For one approved post it produces a complete, checked **DesignSpec**: which layout, palette, mood (a recorded direction, see below), type scale and
emphasis suit *this* topic, without repeating the recent feed. The words on the card are never touched.

```
Content (approved post) ──► DirectorInput ──► DirectorClient.decide() ──► DirectorChoice (JSON of enums)
                                                   (injected; a fake in tests)         │
        rule-based design  ◄── any failure ────────────────────────────────────────────┤
        (fallback.pick_spec)                                    validate  ► apply variety ► expand ► parse_spec
                                                                                        │
                                                         engine.render(draw=False) ◄────┘  (layout check, nothing drawn)
                                                                                        ▼
                                                                  DirectorResult.spec  ──► existing engine draws and QA-checks it
```

| Responsibility | Where | Role |
|---|---|---|
| **AI Director** | an injected `DirectorClient` | Creative Director + Art Director: reads the post, returns a `DirectorChoice`. Never SVG, coordinates, fonts or copy. |
| **Python validation layer** | `director.py` | Graphic Designer + Production Designer + Visual QA Director: validates, applies variety, expands to a DesignSpec. |
| **Design engine** | `engine.py`, `qa.py` | Renders the spec; scene, SVG and raster QA stay the final authority. Not duplicated. |

## Input: `DirectorInput`

Only what decides a layout is sent (`DirectorInput.payload()`):

* `post`: tag, pillar, title, subtitle (the objective), "Try it" line, point **heads**, the **length** of each point body
  (not the body), highlight words, code **line count and longest line** (not the code), flow labels.
* `recent_designs` (last 6) and `rejected_designs`: `{archetype, variant, palette, background, scale}`.
* `catalogue`: the archetype/variant pairs that can draw this post, each with a topic `fit` (`strong` / `good`; `weak`
  ones are not offered), the allowed palettes with their mood, moods with their allowed backgrounds, and the option lists.
* `variety_rules` and short `constraints` (1080x1350, copy is fixed, workflow always shows its flow).

`build_request()` wraps it as a `DirectorRequest(system, user, payload, schema, model, max_tokens)`. `schema` is
`director_schema(palettes)`: enums only, `additionalProperties: false`, every field required, no length limits (structured
outputs do not support them; lengths are checked in Python).

## Output: `DirectorChoice`

| Field | Values | Becomes |
|---|---|---|
| `archetype`, `variant` | the implemented archetypes (`steps`, `workflow`, `code_spotlight`, `comparison`, `typographic`) and their variants | `DesignSpec.archetype/variant` |
| `palette` | dark palette ids from `brand.json` (light ones only with `allow_light`) | `palette` |
| `mood` | `editorial`, `technical`, `minimal`, `cinematic` | spec `style`: **recorded only**, and it limits the background (see "What `mood` does today") |
| `background`, `intensity` | `solid/gradient/grid/dots/glow` (must be listed for the mood), `low/medium` | `background` |
| `scale`, `title_weight` | `compact/balanced/display`, `600/700` | `typography` |
| `emphasis`, `icons` | `marker/underline/color/none`, `badge/inline/none` | `emphasis`, `icons` |
| `flow_strip` | `auto`, `hide` (not for a workflow) | flow row block kept or removed |
| `try_it` | `auto`, `omit` | callout block kept or removed |
| `concept`, `rationale` | short free text (cut to 140 / 240, cleaned) | `concept` in the spec; both stay in memory on `DirectorResult.choice` for the run. **Never drawn, never stored, never logged** (see Privacy below) |

### What `mood` does today

`mood` is the Director's statement of the visual direction it intends (for example "technical" for a code post). In this
phase it does exactly two things:

1. **It records the direction.** It is written to the spec's `style` field and to the result's metadata
   (`director_mood`), so a later phase and the history can see what the Director meant.
2. **It constrains the background.** Only the backgrounds listed for the mood are valid with it: `technical` allows
   grid, gradient and dots; `editorial` glow, gradient and dots; `minimal` solid and gradient; `cinematic` glow and
   gradient. A choice that pairs a mood with another background is rejected as `inconsistent`.

It does **not** independently change what the rendering engine draws. The engine does not read `style` yet, so two
choices that differ only in `mood` (with a background valid for both) draw identically. The visible look comes from the
archetype, variant, palette, background and intensity, scale, title weight, emphasis and icons. Rendering that responds
to `style` would be a change to the engine and is not part of P1.3-1b-1. The request tells the Director the same thing,
so it does not rely on `mood` for visual effect.

## Decision process (`direct(content, client, recent=, rejected=, config=)`)

1. Build the input and ask the client **once**. No retries and no correction call.
2. `parse_response`: a dict or JSON text; anything else is rejected.
3. `validate_choice`: schema, then the catalogue, the archetype/variant pair (`shape_issues`), topic fit, the mood/background
   pairing, the workflow rule and a non-empty rationale.
4. `apply_variety` (below).
5. `expand` builds the DesignSpec through the same `make_spec` the rule-based picker uses; `parse_spec` checks it against
   the schema, the engine and the post's text refs.
6. `render(..., draw=False)` measures the layout without drawing it, so a design the engine cannot lay out falls back here
   instead of failing later.

Topic fit: `code_spotlight` and `workflow` are strong when the post has code / a flow; `comparison` is strong only for a
"vs / compared" title with 3 or 4 points; `steps` is strong for process wording, good otherwise; `typographic` is strong
for a short conceptual post and weak when there is code. A weak choice is rejected (`require_topic_fit`).

## Variety rules (`VarietyRules`, all configurable)

Applied to the Director's valid choice, and only when a design that still draws the post exists:

* the previous post's archetype is not repeated;
* a palette from the previous two designs is not reused (swapped for an unused palette of the same light/dark mode);
* no archetype appears a third time in the latest six designs, counting the new one (`window=6`, `max_archetype_uses=2`).
  This is one reading of "three times in the previous six"; change the two numbers to change it;
* a design (archetype + variant + palette) that was rejected is not repeated (another palette, then another variant).

The Director's own choice is kept when it breaks no rule. When it does, the archetype with the fewest violations and the best
fit replaces it, with the variant and palette adjusted, and each change is recorded in `variety.adjustments`. When no valid
alternative exists the best valid design is kept and what is still broken is listed in `variety.unsatisfied`
(`variety.satisfied` is then false). Variety never moves a post to a layout it cannot use.

## Size limits

Every limit is a named constant in `director.py`. A reply or input over a limit is **rejected whole and the rule-based design
is used**; nothing is cut to make it fit, and the post's words are never changed.

| Constant | Value | Applies to |
|---|---|---|
| `MAX_RESPONSE_CHARS` | 8,000 | the reply as JSON text, bytes, or the JSON a dict would serialise to (a normal reply is about 450); checked **before** parsing |
| `MAX_RESPONSE_FIELDS` | 32 | keys in the reply object (the schema has 14) |
| `MAX_FIELD_CHARS` | 32 | every key and every enum-valued field (longest legal value: 14) |
| `CONCEPT_HARD_MAX` / `RATIONALE_HARD_MAX` | 600 / 1,200 | `concept` / `rationale`: beyond this the reply is rejected |
| `CONCEPT_MAX` / `RATIONALE_MAX` | 140 / 240 | `concept` / `rationale` between these and the hard limits are cleaned and cut. These two fields are display-only text that carries no decision, so this cannot change the design; the structured JSON itself is never cut. `DirectorChoice` itself cannot hold a longer value |
| `INPUT_LIMITS` | the card limits (title 60, subtitle 110, point head 30 and body 95, 3 to 5 points, flow label 16 and 3 to 5 labels, 3 highlight words, 3 code lines of 56), plus tag 40, pillar 32, Try it 300, highlight word 40 | the post given to the Director. Approved cards already obey them; over a limit the client is **not called** (`oversized_input`) |
| `MAX_HISTORY_ITEMS`, `MAX_RECORD_FIELD_CHARS` | 50, 40 | recent and rejected designs: only the latest 50 entries are read, and an entry with a value that is not a short string or number is skipped |

Malformed JSON (including text cut off part-way, or nested too deeply) is `not_json`; a valid decision is never recovered from a
broken or truncated reply.

## Validation and fallback

Every failure produces the **existing rule-based design** (`fallback.pick_spec` with the same history), so it is deterministic,
and sets `reason_code` and `reason` on the result:

`no_client`, `client_error` (the client raised), `empty`, `malformed`, `not_json`, `not_object`, `oversized_response`,
`oversized_field`, `oversized_input`, `missing_fields`, `schema`
(unknown field or wrong type), `unsupported` (a value outside a catalogue list, including a light palette), `combination`
(variant not valid for the archetype, or the post cannot be drawn that way), `unsuitable` (poor topic fit), `inconsistent`
(mood/background, workflow with hidden flow, empty rationale), `spec` (the engine's own checks refused it), `layout`
(`LayoutError` from the measured layout), `error` (a bug while checking). An invalid choice never reaches the renderer.
`direct` does not raise for a Director problem; it could only raise if the rule-based picker itself cannot design the post
(a card that breaks the engine's own spec limits), and `design_card` already wraps that.

## Model boundary

`director.py` itself still names no model, price or SDK and imports no HTTP or API library (a test checks it):
`DirectorConfig.model` is passed through in `DirectorRequest`, and a client returns the choice as JSON text or a dict. The
Anthropic-backed client, its price list and its budget live in separate modules (next section).

## The Anthropic client, budget and feature flag (P1.3-1b-2a)

**This phase made no live API call: every test uses a fake SDK object, and production is unchanged because the flag is OFF.
Switching the Director on in any run, the workflow inputs and the Stage D live evaluation are separate approvals.**

### Files

| File | Role |
|---|---|
| `autopost/design/anthropic_client.py` | `AnthropicDirectorClient.decide(request)`: one budgeted structured-output request, typed errors, no retries, no logging of prompts or replies. Imported only when the Director runs. |
| `autopost/design/budget.py` | The price allowlist, the conservative input estimate, `BudgetManager` (reserve before, settle after), limits and their environment parsing. Stdlib only. |
| `autopost/design/design_step.py` | The flag, the settings, `DesignStep.apply(draft, ...)` for the pipeline, `design_meta` sanitising. Loads nothing heavy until the flag is on. |

### The flags (two switches)

`DESIGN_ENGINE` is OFF unless it is exactly `1`, `true`, `yes` or `on` (any letter case, surrounding spaces ignored). Unset,
blank, `0`, `false`, `no`, `off` and every other value (`maybe`, `2`, `enabled`, ...) mean OFF. (`main._is_off`, whose default is
ON, is not used.) It is required for every execution of the Director.

| `DESIGN_ENGINE` | `DESIGN_ENGINE_LIVE` | dry run | live (real) run |
|---|---|---|---|
| off or unset | anything | off | off |
| on | off or unset | Director runs | **ignored**, logged, nothing built |
| on | on | Director runs | Director runs |

`DESIGN_ENGINE_LIVE` is read exactly like `DESIGN_ENGINE` and is a separate, second switch for real posts. On its own it does
nothing. In a live run with `DESIGN_ENGINE` on and `DESIGN_ENGINE_LIVE` not on, "DESIGN_ENGINE is ignored in a live run: the
Creative Director runs there only when DESIGN_ENGINE_LIVE is also switched on" is logged and the existing chain runs. The
workflow passes neither variable (P1.3 step 1 changes no workflow), so nothing can turn the Director on in a scheduled or manual
run until a later, separately approved step does. When the Director is OFF `main.py` constructs no client and no budget, calls
nothing, and does not import the Anthropic client, the budget or the engine: the existing SVG, standard-card and text chain is
exactly what it was. To switch it off at once, make either variable not true (delete it, or set it to `false`): it is read at the
start of each run.

**A live run is still approved by the admin.** The step runs before the draft is sent to the admin, replaces only the picture
(and its note and metadata), and cannot approve, skip, publish, read or write history or change the ledger. Every Director
failure (API error, timeout, invalid reply, no budget, bad configuration) gives the rule-based design with a visible note in the
approval preview ("Director not used (reason)"); if the design engine itself fails, the standard card follows with a note.
In a live run the run log gets one report at the end (after the review and any regenerations):
`Design Director: n/4 call(s), spend $x of $0.150000 (model ..., effort ...)` and one `  design: archetype/variant, palette,
source=...` line per draft, with no post text, prompt, reply, concept or key.

### Settings (environment, all optional; blank means the default; anything invalid disables the Director for the run)

The approved limits are **hard ceilings**: each default below is also the maximum. A variable may lower a limit; a value above
its ceiling (or zero, negative, non-numeric, in exponent form, or otherwise malformed) is rejected, the Director is unavailable
for that run (reason `client_bad_config`) and the rule-based design is used. A rejected value never becomes a different, larger
one.

| Variable | Default (= ceiling) | Allowed |
|---|---|---|
| `DESIGN_ENGINE` | OFF | see above |
| `DESIGN_ENGINE_LIVE` | OFF | same values as `DESIGN_ENGINE`; needed in addition for a live run, never enough alone |
| `DESIGN_DIRECTOR_MODEL` | `claude-sonnet-5-5` | only models in the price allowlist |
| `DESIGN_DIRECTOR_EFFORT` | `low` | `low`, `medium`, `high` |
| `DESIGN_DIRECTOR_MAX_CALLS_PER_DRAFT` | 1 | 1 |
| `DESIGN_DIRECTOR_MAX_CALLS_PER_RUN` | 4 | 1 to 4 |
| `DESIGN_DIRECTOR_MAX_OUTPUT_TOKENS` | 2000 | 1 to 2000 |
| `DESIGN_DIRECTOR_MAX_INPUT_TOKENS` | 8000 | 1 to 8000 (an upper bound, see below) |
| `DESIGN_DIRECTOR_MAX_RUN_SPEND_USD` | 0.15 | above 0 and at most 0.15, plain decimal |
| `DESIGN_DIRECTOR_TIMEOUT_SECONDS` | 30 | 1 to 30 |

SDK retries are always 0 (not configurable), the connect timeout is 5 s (fixed), light palettes stay disabled, and the request sets
`output_config={"effort": ..., "format": {"type": "json_schema", "schema": <director_schema>}}`. Invalid values (negative, zero,
non-numeric, above a ceiling, unknown model) never fall back to a larger budget: the Director is unavailable for that run and
the rule-based design is used (reason code `client_bad_config` or `client_unknown_model`).

### Prices (allowlist)

| Model | Input / million tokens | Output / million tokens |
|---|---|---|
| `claude-sonnet-5-5` | $2 | $10 |

Source: Anthropic pricing page (platform.claude.com/docs/en/about-claude/pricing) and models overview, verified 2026-12-18. A model
that is not listed is refused (`unknown_model`); no default price is ever assumed. Add a model only after verifying its price and
recording the source and date in `budget.py`.

### Budget method

Before every request `BudgetManager.reserve(...)`:

1. refuses when the budget is locked, the model has no listed price, `max_tokens` is above the output limit, the draft or run
   call limit is reached;
2. bounds the **whole request**: the system prompt, the user prompt and the JSON schema, each as UTF-8 bytes counted as one token
   per byte, plus a fixed allowance of 1,500 tokens for the request framing and the instruction the API adds for structured
   outputs. Limits of this method: real tokenizers produce far fewer tokens than bytes, so it overstates the cost on purpose;
   "never more tokens than bytes" is an assumption about byte-level tokenizers that the API does not promise; the allowance is
   an estimate, not a measurement. The real count only exists in the response's `usage`;
3. refuses when the bound is above the input limit;
4. reserves `bound x input price + max_tokens x output price` and refuses when `spent + reserved + reservation` exceeds the run
   limit. All arithmetic is `decimal.Decimal`.

The largest real Director request in the samples (six recent and six rejected designs) bounds at under 8,000 tokens, which with
2,000 output tokens is at most about $0.036; four such calls are about $0.144, inside the $0.15 default.

After the response the reservation is replaced by the cost of the reported usage (cache tokens, if reported, are billed as input at the
full input price). **Missing or malformed usage is charged at the whole reservation and locks the budget**, so the current reply
may still be used but no further call is made (`missing_usage`). A call that failed after being sent (timeout, HTTP error) is also
charged its whole reservation, because whether it was billed cannot be known. A call that cost more than its reservation is charged
what it cost and locks the run. The $0.15 run cap is not the Stage D evaluation cap; Stage D is not part of this phase.

### Failure codes and fallback

Every failure becomes the rule-based design (`direct()` records `reason_code` = `client_<code>`), the card is still drawn by the
design engine, and the post continues. If the engine itself cannot draw, the draft passes on unchanged and the existing SVG, then
standard card, then text chain runs. Nothing retries.

| Code | Meaning | Stops further calls this run |
|---|---|---|
| `timeout` | per-phase SDK timeout, HTTP 408 or 504, or the overall deadline passing | no (the overall deadline also locks: `request_in_flight`) |
| `request_in_flight` | an earlier request passed its deadline and may still be running; refused locally | yes |
| `network` | connection failure | no |
| `overloaded` | HTTP 529 | no |
| `api_error` | other HTTP 5xx | no |
| `rate_limited` | HTTP 429 (including a spend limit) | yes |
| `authentication`, `permission`, `billing` | HTTP 401, 403, 402 | yes |
| `invalid_request` | HTTP 400, 404, 409, 413, 422 | yes |
| `refusal`, `truncated` | `stop_reason` refusal / `max_tokens` | no |
| `malformed_response` | no single text block, not a JSON object, unexpected `stop_reason` or shape | no |
| `missing_usage` | usage absent or malformed (current reply still used) | yes |
| `unknown` | anything else | no |
| `unknown_model`, `output_limit`, `input_too_large`, `call_limit_draft`, `call_limit_run`, `spend_limit`, `bad_config` | refused by the budget before any request | per the budget |

Exceptions are mapped by class and HTTP status only; their messages are never copied. The reply is then checked by the usual
Director validation (size, schema, catalogue, combination, topic fit, variety, measured layout). Enum fields are brought to the exact
catalogue spelling when a reply differs only by letter case or edge spaces and exactly one value matches (structured outputs do not
guarantee capitalisation); everything else is left for the validator to reject.

### Timeouts: connect, read/write, and the overall deadline

Three different things, enforced in different places (the installed SDK is 2.18.0 on `httpx2`; httpx has no total-duration
timeout and the SDK exposes none):

| Setting | Value | Enforced by | Means |
|---|---|---|---|
| connect timeout | 5 s | SDK transport (`anthropic.Timeout(connect=5)`) | opening the connection |
| read / write / pool timeout | the configured limit (default and maximum 30 s) each | SDK transport | the longest wait for any one network operation (a read is the wait for the next bytes). It is **not** a total: a server that keeps sending data slowly can outlast it |
| **overall deadline** | the configured limit (default and maximum 30 s) | `AnthropicDirectorClient` (`_run_with_deadline`) | the longest `decide()` waits for the whole request |

The request runs on a named daemon thread; `decide()` waits for it at most the deadline. If it is still running then,
`decide()` raises `timeout`, charges the whole reservation, and locks the budget with `request_in_flight`. Guarantees and limits,
stated exactly:

* `decide()` returns within the deadline plus thread scheduling time, however the transport behaves. This is enforced and tested.
* The in-flight HTTP request **cannot be cancelled** from Python. It is abandoned: it ends by itself when its own per-phase
  timeouts expire (or when the server answers), its result is discarded (never parsed, used or charged again), and the daemon
  thread cannot keep the process alive at exit. Anthropic may still bill for it; that is why the whole reservation is charged.
* Nothing is repeated: `max_retries=0`, no retry loop exists, and the lock refuses every later Director call in the run, so no
  second request is sent while the first may still be running.
* So "a hard 30 s wall-clock cap on the HTTP request itself" is **not** claimed; "a hard 30 s cap on how long the pipeline waits,
  with no retry or duplicate" is.

### Logging and metadata

One line per call: `DESIGN_DIRECTOR model=... outcome=... in=... out=... cost_usd=... latency_ms=... request_id=... calls=n/4
spend_usd=x/0.150000`. No prompt, reply, concept, key or exception text is logged. `Draft` and `LessonDraft` gain an optional
`design_meta` (sanitised: fixed keys, and only fixed names, short codes, numbers and flags), shown only in the admin preview note and stored
only as an optional `design` field on a history entry whose `image_source` is `design`. It is never put in a caption, old history
entries are untouched, and a dry run writes no history. Regeneration passes the rejected drafts' `design_meta` back as `rejected`.

#### Privacy: what history.json keeps (and what it does not)

`history.json` is committed to a public repository, so it keeps **only code-controlled values**: names from fixed lists, short
snake_case codes, numbers and flags. No string written by the model, and no fragment of a rejected reply, is stored. The
Director's `concept` and `rationale` are internal notes that carry no decision once the reply is validated; they, and the readable
`reason` and variety notes, exist only in memory for the run (`DirectorResult.choice`, `.reason`, `.variety.adjustments`). They
are not in `design_meta`, not in the history entry, not in the admin note and not in any log line.

Two places enforce this: `DirectorResult.meta()` emits only codes, and `sanitize_meta` (the only writer of the `design` field,
called from `main._record`) re-checks every value against a fixed list or pattern and drops anything else. Tests fail if either
changes.

Stored: `director` (`director`, `rules` or `spec`); `archetype`, `variant` (only if valid for that archetype), `palette`, `style`,
`background` and `director_mood`, each only if it is on its fixed list; `scale`, `attempts`, `variety_satisfied`;
`director_fallback` (a code such as `client_timeout`, `unsupported` or `combination`; anything that is not a plain code becomes
`unknown`); `fell_back_from` (`archetype/variant`, both valid); `director_adjustments` (only `archetype_changed`,
`palette_changed`, `rejected_design_avoided`); `qa_warnings` (the issue code only, such as `contrast`, never its detail); and
`dropped` (code-like block names).

Not stored at all: `director_fallback_reason` (the text could quote a value from a rejected reply, so the field was removed, not
trimmed), the readable adjustment notes, QA warning details, the concept and the rationale.

Migration: none needed. The history on `main` has no entry with a `design` field (the Director has not run in a live post), and
this change rewrites nothing. If an older entry ever does carry `director_concept` or `director_rationale`, it is left exactly as
it is (history entries are never silently rewritten); it can be removed by hand in a separate, reviewed change.

### Pipeline

`main.py` builds `DesignStep.from_env(client, dry_run=dry_run)` once per run (None when off) and calls `design.apply(draft, ...)`
immediately before `with_svg_image` in the lesson and regular paths. A draft that already has a picture is left alone, so the
SVG and standard cards skip themselves after a design card. The Director never changes the post's words: the draft's text, card,
try-it and caption are carried over untouched; only `image`, `image_source`, `image_note` and `design_meta` change.

## Preview and results

`DirectorResult` holds `spec` (pass to `design_card(spec=...)` or `parse_spec`), `design`, `source` (`director` or `rules`),
`choice`, `reason_code`, `reason`, `variety`, and the `request` that was sent. `result.meta()` is what would be stored beside
`design_meta`.

## Deferred

* **P1.3-1b-2b / 2c (not approved):** workflow input and runner dry run; the first live API evaluation under its own spend cap
  (Stage D); light palettes.
* **P1.3-1b-3:** evidence, cost and latency measurements, and the decision on turning it on. Production activation
  (a live run using the Director) needs its own approval.
