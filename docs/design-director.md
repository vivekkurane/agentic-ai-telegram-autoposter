# The offline Creative Director (P1.3-1b-1)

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
| `concept`, `rationale` | short free text (cut to 140 / 240, cleaned) | `concept` in the spec and the result's metadata; **never drawn** |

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

`DirectorConfig.model` is `None` by default and is only passed through in `DirectorRequest`; no model name, price or SDK is
referenced in this module and it imports no HTTP or API library (a test checks both). **The model choice (Sonnet 5.5 is the
leading candidate) is pending verification of the official API availability and pricing, and belongs to P1.3-1b-2.** The
client returns the choice as JSON text or a dict. No SDK retries should be enabled when that client is written.

## Preview and results

`DirectorResult` holds `spec` (pass to `design_card(spec=...)` or `parse_spec`), `design`, `source` (`director` or `rules`),
`choice`, `reason_code`, `reason`, `variety`, and the `request` that was sent. `result.meta()` is what would be stored beside
`design_meta`.

## Deferred

* **P1.3-1b-2:** the real client (structured outputs, timeouts, no automatic retries, a per-run call budget), the
  `DESIGN_ENGINE` flag (strictly off by default, dry-run only at first) and the call in `main.py` before the SVG card, with the
  usual fallback chain intact; recording `design_meta` and the Director's rationale in history; light palettes.
* **P1.3-1b-3:** dry-run evidence on the runner, cost and latency measurements, and the decision on turning it on.
