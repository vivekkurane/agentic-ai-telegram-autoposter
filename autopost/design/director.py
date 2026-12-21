"""The offline Creative Director (P1.3-1b-1): a structured design decision for one post, checked and expanded by code.

Three responsibilities stay apart:

* the Director (a client you inject; a fake in every test here) reads the post and returns a `DirectorChoice`, a small
  JSON object of choices from fixed lists. It never returns SVG, coordinates, fonts or copy;
* this module checks that choice (schema, catalogue, archetype/variant pair, topic fit, mood/background pairing),
  applies the variety rules, and expands what is left into a complete DesignSpec;
* the existing engine (engine.py) draws the DesignSpec and remains the final authority on whether it renders.

Whatever goes wrong (no client, an exception, empty or malformed output, an unsupported or inconsistent choice, a
layout that cannot be drawn) the result is the rule-based design from fallback.py and the reason is recorded. One
request per post, no retries, no correction loop. This module makes no network call and imports no API client: the
caller supplies the client. The Anthropic-backed client, the budget and the flagged pipeline step are anthropic_client.py,
budget.py and design_step.py (P1.3-1b-2a); this module still imports no API library.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Iterable, Protocol

from . import fallback as F
from ..card import (CODE_LINES_MAX, CODE_WIDTH_MAX, FLOW_LABEL_MAX, FLOW_MAX, HEAD_MAX, BODY_MAX, HIGHLIGHT_MAX,
                    POINTS_MAX, SUBTITLE_MAX, TITLE_MAX)
from .engine import LayoutError, render
from .palettes import DARK_IDS, PALETTES
from .profiles import TG_CARD
from .spec import IMPLEMENTED, RECIPES, Content, DesignSpec, SpecError, parse_spec, schema_issues, shape_issues

# ----- The catalogue the Director chooses from -------------------------------------------------------------------------

# mood: records the intended visual direction (stored as the spec's `style`) and limits which backgrounds fit it. It does
# not independently change how the engine draws anything yet: the engine ignores `style`, and the look comes from the
# archetype, palette, background, scale, emphasis and icons.
MOODS = ("editorial", "technical", "minimal", "cinematic")
BACKGROUNDS_BY_MOOD = {**F.BACKGROUNDS, "cinematic": ("glow", "gradient")}
INTENSITIES = ("low", "medium")
SCALES = ("compact", "balanced", "display")
TITLE_WEIGHTS = (600, 700)
EMPHASES = ("marker", "underline", "color", "none")
ICON_STYLES = ("badge", "inline", "none")
FLOW_STRIPS = ("auto", "hide")  # auto: drawn when it fits (the engine drops it when it does not); hide: not drawn
TRY_ITS = ("auto", "omit")  # auto: drawn as the callout (dropped when tight); omit: not drawn on the card

# ----- Size limits (all explicit; every one is checked, nothing is silently stretched) -----------------------------
# What the Director returns. A normal reply is about 450 characters; the response limit leaves room for pretty-printing.
MAX_RESPONSE_CHARS = 8_000  # a JSON text, or the JSON a dict would serialise to; larger is rejected before parsing
MAX_RESPONSE_FIELDS = 32  # the object may not hold more keys than this (the schema has 14)
MAX_FIELD_CHARS = 32  # every enum-valued field and every key: the longest legal value is 14 characters
CONCEPT_MAX = 140  # a concept longer than this is cut: it is display-only text and decides nothing ...
RATIONALE_MAX = 240  # ... as is the rationale
CONCEPT_HARD_MAX = 600  # ... but beyond these the whole reply is rejected, not cut
RATIONALE_HARD_MAX = 1_200
FIELD_LIMITS = {"concept": CONCEPT_HARD_MAX, "rationale": RATIONALE_HARD_MAX}
# What the Director is given. Approved cards already obey the card limits; this checks it again at the boundary and
# refuses (rule-based design, no request sent) rather than cutting the post's words.
INPUT_LIMITS = {
    "tag": 40, "pillar_key": 32, "title": TITLE_MAX, "subtitle": SUBTITLE_MAX, "try_it": 300, "point_head": HEAD_MAX,
    "point_body": BODY_MAX, "flow_label": FLOW_LABEL_MAX, "highlight_word": 40,
    "points": POINTS_MAX, "flow_labels": FLOW_MAX, "highlight_words": HIGHLIGHT_MAX,
    "code_lines": CODE_LINES_MAX, "code_line": CODE_WIDTH_MAX,
}
# Earlier designs passed in as history.
MAX_HISTORY_ITEMS = 50  # only the latest are looked at
MAX_RECORD_FIELD_CHARS = 40  # a design_meta value longer than this makes the whole entry unusable and it is skipped

PALETTE_MOODS = {
    "midnight": "deep navy with sky-blue, green and violet accents; the house technical look",
    "graphite": "neutral charcoal with blue, amber and green; calm and editorial",
    "blueprint": "engineering blue with cyan, mint and yellow; systems, pipelines, architecture",
    "aurora": "teal-black with teal, violet and pink; expressive, good for concepts and ideas",
    "carbon": "near-black with white, yellow and sky blue; stark and technical, good for code",
    "paper": "warm off-white with blue, orange and green; light and editorial",
    "sand": "sand with orange, teal and violet; light and warm",
    "frost": "pale blue with blue, teal and violet; light and clean",
}

_PROCESS = re.compile(r"\b(steps?|stages?|pipeline|workflow|loop|how to|guide|checklist|roadmap|playbook)\b", re.I)
_FIT_RANK = {"strong": 0, "good": 1, "weak": 2}

SYSTEM_PROMPT = """You are the creative team behind a Telegram channel's educational post cards, working as one:
- Creative Director: understand the topic, the audience and what the reader should learn; settle on one visual concept.
- Art Director: choose the layout (archetype and variant), palette, mood, typography and emphasis.
- Graphic Designer: express that decision using only the values in the catalogue.
- Production Designer: the card is 1080x1350 (4:5) and is drawn by code; only the listed combinations can be drawn.
- Visual QA Director: a rejected or undrawable choice is replaced by a rule-based design, so choose within the rules.

Return one JSON object that matches the schema, and nothing else. Use only values from the catalogue. Never write or
change the post's words: the card text is fixed and drawn by code. Choose from the post's actual topic, prefer
archetypes whose "fit" is "strong", and avoid the repeats listed in the variety rules. Keep concept and rationale short."""


class DirectorClientError(Exception):
    """A failure inside a Director client with a machine-readable `code` (for example "timeout" or "refusal").
    `direct()` records it as the reason code "client_<code>"; any other client exception stays "client_error"."""
    code = "unknown"

    def __init__(self, code: str | None = None, message: str = ""):
        if code:
            self.code = code
        super().__init__(message or self.code)


class DirectorError(ValueError):
    """The Director's output cannot be used. `code` says why; `issues` lists the details."""

    def __init__(self, code: str, issues: list[str] | str):
        self.code = code
        self.issues = [issues] if isinstance(issues, str) else list(issues)
        super().__init__(f"{code}: {'; '.join(self.issues)}")


# ----- Recent and rejected designs -------------------------------------------------------------------------------------

@dataclass(frozen=True)
class DesignRecord:
    """One earlier design (a post's design_meta, or a rejected Director choice)."""
    archetype: str
    variant: str = ""
    palette: str = ""
    background: str = ""
    scale: str = ""

    @classmethod
    def from_meta(cls, meta: object) -> "DesignRecord | None":
        """A record from a design_meta dict, or None when it is unusable: not a dict, no archetype, or any value that
        is not a short string or number (a scale such as 0.92 is a number in design_meta). A record passes through, so
        direct() can hand the records it already made on to build_input without losing them."""
        if isinstance(meta, cls):
            return meta
        if not isinstance(meta, dict) or not isinstance(meta.get("archetype"), str) or not meta["archetype"]:
            return None
        values = []
        for key in ("archetype", "variant", "palette", "background", "scale"):
            value = meta.get(key)
            if value is None:
                value = ""
            if isinstance(value, bool) or not isinstance(value, (str, int, float)) or \
                    len(str(value)) > MAX_RECORD_FIELD_CHARS:
                return None
            values.append(str(value))
        return cls(*values)

    def as_dict(self) -> dict:
        return {"archetype": self.archetype, "variant": self.variant, "palette": self.palette,
                "background": self.background, "scale": self.scale}


def records(items: Iterable[object]) -> list[DesignRecord]:
    """Usable records from the latest MAX_HISTORY_ITEMS entries, oldest first. Never raises on odd input."""
    try:
        latest = list(items or ())[-MAX_HISTORY_ITEMS:]
    except TypeError:
        return []
    return [r for r in (DesignRecord.from_meta(i) for i in latest) if r is not None]


# ----- Configuration -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class VarietyRules:
    """Soft rules: each is applied only when an alternative that still draws the post exists."""
    avoid_previous_archetype: bool = True
    palette_memory: int = 2  # do not reuse a palette from this many latest designs
    window: int = 6  # the latest `window` designs, counting the new one ...
    max_archetype_uses: int = 2  # ... contain no archetype more than this many times (so never three)
    avoid_rejected: bool = True  # do not repeat an archetype/variant/palette a person already rejected


@dataclass(frozen=True)
class DirectorConfig:
    model: str | None = None  # passed through to the client; None lets the client decide. Nothing is hard-coded here
    max_tokens: int = 1200
    allow_light: bool = False  # dark palettes only until the light palettes' handle/accent contrast is fixed
    check_layout: bool = True  # measure the layout (nothing drawn) so an undrawable choice falls back here
    require_topic_fit: bool = True  # reject a choice whose archetype does not suit the post
    variety: VarietyRules = VarietyRules()


# ----- Topic fit and the catalogue for one post ------------------------------------------------------------------------

def topic_fit(content: Content) -> dict[str, str]:
    """How well each archetype suits this post: "strong", "good" or "weak" (weak ones are not offered to the Director
and a choice of one is rejected)."""
    compare = bool(F._COMPARE.search(content.title)) and len(content.points) in (3, 4)
    process = bool(_PROCESS.search(f"{content.title} {content.subtitle}"))
    fit = {
        "code_spotlight": "strong" if content.code else "weak",
        "workflow": "strong" if content.flow else "weak",
        "comparison": "strong" if compare else "weak",
        "steps": "strong" if process else "good",
        "typographic": ("weak" if content.code else "strong" if len(content.points) <= 3 and not process else "good"),
    }
    return {a: fit[a] for a in IMPLEMENTED}


def allowed_designs(content: Content) -> list[dict]:
    """[{archetype, variants, fit}] for what can draw this post, best topic fit first (weak fits last)."""
    fit = topic_fit(content)
    order = list(dict.fromkeys(a for a, _ in F.compatible(content)))
    out = [{"archetype": a, "variants": [v for ar, v in F.compatible(content) if ar == a], "fit": fit[a]}
           for a in order]
    return sorted(out, key=lambda e: _FIT_RANK[e["fit"]])  # stable: ties keep the engine's own order


def allowed_palettes(config: DirectorConfig) -> list[str]:
    return list(DARK_IDS) + (list(p for p in PALETTES if PALETTES[p].mode == "light") if config.allow_light else [])


def director_schema(palettes: Iterable[str]) -> dict:
    """The structured-output schema for a DirectorChoice. Enums only: lengths are checked in Python, because
    structured outputs do not support length constraints."""
    variants = sorted({v for r in RECIPES.values() for v in r.variants})
    props = {
        "archetype": {"enum": list(IMPLEMENTED)}, "variant": {"enum": variants},
        "palette": {"enum": list(palettes)}, "mood": {"enum": list(MOODS)},
        "background": {"enum": sorted({b for bs in BACKGROUNDS_BY_MOOD.values() for b in bs})},
        "intensity": {"enum": list(INTENSITIES)}, "scale": {"enum": list(SCALES)},
        "title_weight": {"enum": list(TITLE_WEIGHTS)}, "emphasis": {"enum": list(EMPHASES)},
        "icons": {"enum": list(ICON_STYLES)}, "flow_strip": {"enum": list(FLOW_STRIPS)},
        "try_it": {"enum": list(TRY_ITS)}, "concept": {"type": "string"}, "rationale": {"type": "string"},
    }
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


# ----- What the Director is given --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class DirectorRequest:
    """What a client receives. `payload` is the same JSON as `user`, as a dict."""
    system: str
    user: str
    payload: dict
    schema: dict
    model: str | None
    max_tokens: int


class DirectorClient(Protocol):
    """Anything with `decide(request)` that returns the DirectorChoice as a JSON string or a dict. A fake in tests;
    the Anthropic-backed one is anthropic_client.AnthropicDirectorClient (P1.3-1b-2a)."""

    def decide(self, request: DirectorRequest) -> object: ...


@dataclass(frozen=True)
class DirectorInput:
    """The least the Director needs: no body copy and no code text, only what decides a layout."""
    tag: str
    pillar_key: str
    title: str
    subtitle: str
    try_it: str
    point_heads: tuple[str, ...]
    point_body_chars: tuple[int, ...]
    highlight: tuple[str, ...]
    code_lines: int
    code_longest: int
    flow: tuple[str, ...]
    recent: tuple[DesignRecord, ...]
    rejected: tuple[DesignRecord, ...]
    allowed: tuple[dict, ...]
    palettes: tuple[str, ...]
    rules: VarietyRules

    @property
    def objective(self) -> str:
        """What the reader should take away: the subtitle, else the "Try it" line, else the title."""
        return self.subtitle or self.try_it or self.title

    def payload(self) -> dict:
        return {
            "post": {"tag": self.tag, "pillar": self.pillar_key, "title": self.title, "subtitle": self.subtitle,
                     "try_it": self.try_it, "point_heads": list(self.point_heads),
                     "point_body_chars": list(self.point_body_chars), "highlight_words": list(self.highlight),
                     "code": {"lines": self.code_lines, "longest_line": self.code_longest} if self.code_lines else None,
                     "flow_labels": list(self.flow)},
            "recent_designs": [r.as_dict() for r in self.recent],
            "rejected_designs": [r.as_dict() for r in self.rejected],
            "catalogue": {
                "archetypes": list(self.allowed),
                "palettes": [{"id": p, "mode": PALETTES[p].mode, "mood": PALETTE_MOODS.get(p, "")}
                             for p in self.palettes],
                "moods_and_backgrounds": {m: list(b) for m, b in BACKGROUNDS_BY_MOOD.items()},
                "intensity": list(INTENSITIES), "scale": list(SCALES), "title_weight": list(TITLE_WEIGHTS),
                "emphasis": list(EMPHASES), "icons": list(ICON_STYLES), "flow_strip": list(FLOW_STRIPS),
                "try_it": list(TRY_ITS),
            },
            "variety_rules": {
                "avoid_previous_archetype": self.rules.avoid_previous_archetype,
                "palette_not_in_latest": self.rules.palette_memory,
                "no_archetype_more_than": [self.rules.max_archetype_uses, "times in the latest",
                                           self.rules.window, "designs including this one"],
                "avoid_rejected": self.rules.avoid_rejected,
            },
            "constraints": [
                "Card: 1080x1350 (4:5), one frame. The post's words are fixed; do not write or change any.",
                "Only the archetype/variant pairs in the catalogue can draw this post; 'fit' says how well each suits it.",
                "A workflow always shows its flow; flow_strip 'hide' is not allowed for it.",
                "mood records the intended visual direction and limits the background to those listed for it; it does not "
                "change how the card is drawn by itself yet.",
                "concept: one short phrase; rationale: one or two short sentences. Neither appears on the card.",
            ],
        }


def build_input(content: Content, *, recent: Iterable[object] = (), rejected: Iterable[object] = (),
                config: DirectorConfig = DirectorConfig()) -> DirectorInput:
    rules = config.variety
    keep = max(rules.window, rules.palette_memory, 1)
    return DirectorInput(
        tag=content.tag, pillar_key=content.pillar_key, title=content.title, subtitle=content.subtitle,
        try_it=content.try_it, point_heads=tuple(p.head for p in content.points),
        point_body_chars=tuple(len(p.body) for p in content.points), highlight=content.highlight,
        code_lines=len(content.code), code_longest=max((len(line) for line in content.code), default=0),
        flow=content.flow, recent=tuple(records(recent)[-keep:]), rejected=tuple(records(rejected)[-keep:]),
        allowed=tuple(e for e in allowed_designs(content) if e["fit"] != "weak" or not config.require_topic_fit),
        palettes=tuple(allowed_palettes(config)), rules=rules)


def build_request(inp: DirectorInput, config: DirectorConfig = DirectorConfig()) -> DirectorRequest:
    payload = inp.payload()
    return DirectorRequest(system=SYSTEM_PROMPT, user=json.dumps(payload, ensure_ascii=False, sort_keys=True),
                           payload=payload, schema=director_schema(inp.palettes), model=config.model,
                           max_tokens=config.max_tokens)


# ----- The structured decision -----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class DirectorChoice:
    archetype: str
    variant: str
    palette: str
    mood: str
    background: str
    intensity: str
    scale: str
    title_weight: int
    emphasis: str
    icons: str
    flow_strip: str
    try_it: str
    concept: str
    rationale: str

    def __post_init__(self):  # a DirectorChoice can never hold an oversized field, however it was made
        limits = {"concept": CONCEPT_MAX, "rationale": RATIONALE_MAX}
        bad = [k for k in self.__dataclass_fields__
               if isinstance(getattr(self, k), str) and len(getattr(self, k)) > limits.get(k, MAX_FIELD_CHARS)]
        if bad:
            raise DirectorError("oversized_field", [f"{k} is too long" for k in bad])

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def _clean(text: str, limit: int) -> str:
    """One printable line, no control or invisible characters, cut at `limit`."""
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in text)
    return re.sub(r"\s+", " ", text).strip()[:limit].rstrip()


def parse_response(raw: object) -> dict:
    """The client's return value as a dict; DirectorError for anything else. The size is checked first and the reply is
    never cut: an oversized, empty, non-JSON or non-object reply is rejected whole."""
    if raw is None or (isinstance(raw, (str, bytes)) and not raw.strip()):
        raise DirectorError("empty", "the Director returned nothing")
    if isinstance(raw, (str, bytes)):
        if len(raw) > MAX_RESPONSE_CHARS:
            raise DirectorError("oversized_response",
                                f"the reply is {len(raw)} characters; the limit is {MAX_RESPONSE_CHARS}")
        if isinstance(raw, bytes):
            raise DirectorError("malformed", "expected JSON text or an object, got bytes")
        try:
            data = json.loads(raw)
        except RecursionError:
            raise DirectorError("not_json", "not valid JSON (nested too deeply)") from None
        except ValueError as exc:
            raise DirectorError("not_json", f"not valid JSON ({str(exc)[:80]})") from None
        if not isinstance(data, dict):
            raise DirectorError("not_object", f"expected a JSON object, got {type(data).__name__}")
        return _bounded(data)
    if isinstance(raw, dict):
        return _bounded(dict(raw))
    raise DirectorError("malformed", f"expected JSON text or an object, got {type(raw).__name__}")


def _bounded(data: dict) -> dict:
    """`data` if it is no larger than a JSON reply may be (as the JSON it would serialise to); else DirectorError."""
    if len(data) > MAX_RESPONSE_FIELDS:
        raise DirectorError("oversized_response", f"the reply has {len(data)} fields; the limit is {MAX_RESPONSE_FIELDS}")
    try:
        size = len(json.dumps(data, ensure_ascii=False))
    except (TypeError, ValueError, RecursionError):
        raise DirectorError("malformed", "the reply is not plain JSON data") from None
    if size > MAX_RESPONSE_CHARS:
        raise DirectorError("oversized_response", f"the reply is {size} characters; the limit is {MAX_RESPONSE_CHARS}")
    return data


def _field_size_issues(data: dict) -> list[str]:
    out = []
    for key, value in data.items():
        if not isinstance(key, str) or len(key) > MAX_FIELD_CHARS:
            out.append(f"a field name is longer than {MAX_FIELD_CHARS} characters")
        elif isinstance(value, str) and len(value) > FIELD_LIMITS.get(key, MAX_FIELD_CHARS):
            out.append(f"{key} is {len(value)} characters; the limit is {FIELD_LIMITS.get(key, MAX_FIELD_CHARS)}")
    return out


def input_issues(content: Content) -> list[str]:
    """Which parts of the post are larger than the Director's input limits (empty when all are within them)."""
    L, out = INPUT_LIMITS, []

    def over(name: str, value: str, key: str) -> None:
        if len(value) > L[key]:
            out.append(f"{name} is {len(value)} characters; the limit is {L[key]}")

    over("tag", content.tag, "tag")
    over("pillar", content.pillar_key, "pillar_key")
    over("title", content.title, "title")
    over("subtitle", content.subtitle, "subtitle")
    over("try_it", content.try_it, "try_it")
    for name, items, count_key, item_key in (("points", content.points, "points", None), ("flow", content.flow,
                                              "flow_labels", "flow_label"), ("highlight", content.highlight,
                                              "highlight_words", "highlight_word"),
                                             ("code", content.code, "code_lines", "code_line")):
        if len(items) > L[count_key]:
            out.append(f"{name} has {len(items)} items; the limit is {L[count_key]}")
        for item in items if item_key else ():
            over(f"a {name} item", item, item_key)
    for p in content.points:
        over("a point head", p.head, "point_head")
        over("a point body", p.body, "point_body")
    return out


def validate_choice(data: dict, content: Content, config: DirectorConfig = DirectorConfig()) -> DirectorChoice:
    """A DirectorChoice from `data`, or DirectorError. Checks the schema and then everything the schema cannot say:
    the archetype/variant pair, topic fit, the palette list, the mood/background pairing and the workflow rule."""
    if not isinstance(data, dict):
        raise DirectorError("schema", ["choice: must be an object"])
    sizes = _field_size_issues(data)
    if sizes:
        raise DirectorError("oversized_field", sizes)
    schema = director_schema(allowed_palettes(config))
    issues = [i.replace("spec", "choice", 1) for i in schema_issues(data, schema)]
    if issues:
        missing = [i for i in issues if ": missing '" in i]
        enums = [i for i in issues if " is not one of " in i]
        raise DirectorError("missing_fields" if missing else "unsupported" if enums else "schema", issues)
    problems: list[str] = []
    archetype, variant = data["archetype"], data["variant"]
    if variant not in RECIPES[archetype].variants:
        problems.append(f"variant '{variant}' does not exist for {archetype} (use {list(RECIPES[archetype].variants)})")
    else:
        problems += shape_issues(archetype, variant, content)
    if problems:
        raise DirectorError("combination", problems)
    if config.require_topic_fit and topic_fit(content)[archetype] == "weak":
        raise DirectorError("unsuitable", f"{archetype} does not suit this post")
    if data["background"] not in BACKGROUNDS_BY_MOOD[data["mood"]]:
        problems.append(f"background '{data['background']}' does not go with the '{data['mood']}' mood "
                        f"(use {list(BACKGROUNDS_BY_MOOD[data['mood']])})")
    if archetype == "workflow" and data["flow_strip"] == "hide":
        problems.append("a workflow is drawn from its flow: flow_strip cannot be 'hide'")
    rationale = _clean(str(data["rationale"]), RATIONALE_MAX)
    if not rationale:
        problems.append("rationale is empty")
    if problems:
        raise DirectorError("inconsistent", problems)
    return DirectorChoice(
        archetype=archetype, variant=variant, palette=data["palette"], mood=data["mood"],
        background=data["background"], intensity=data["intensity"], scale=data["scale"],
        title_weight=int(data["title_weight"]), emphasis=data["emphasis"], icons=data["icons"],
        flow_strip=data["flow_strip"], try_it=data["try_it"], concept=_clean(str(data["concept"]), CONCEPT_MAX),
        rationale=rationale)


def expand(choice: DirectorChoice, content: Content) -> dict:
    """The complete DesignSpec dict for a choice. Every block points at the post's own text by reference."""
    spec = F.make_spec(choice.archetype, choice.variant, choice.palette, content, background=choice.background,
                       intensity=choice.intensity, scale=choice.scale, emphasis=choice.emphasis, icons=choice.icons,
                       concept=choice.concept)
    spec["style"] = choice.mood
    spec["typography"]["title_weight"] = choice.title_weight
    drop = set()
    if choice.flow_strip == "hide" and choice.archetype != "workflow":
        drop.add("flow_row")
    if choice.try_it == "omit":
        drop.add("callout")
    if drop:
        for frame in spec["frames"]:
            frame["blocks"] = [b for b in frame["blocks"] if b["component"] not in drop]
    return spec


# ----- Variety -------------------------------------------------------------------------------------------------------

def variety_violations(archetype: str, variant: str, palette: str, recent: list[DesignRecord],
                       rejected: list[DesignRecord], rules: VarietyRules) -> list[str]:
    """Which variety rules this design would break, given the designs before it (oldest first)."""
    out = []
    if rules.avoid_previous_archetype and recent and recent[-1].archetype == archetype:
        out.append("previous_archetype")
    before = recent[-max(rules.window - 1, 0):] if rules.window > 1 else []
    if sum(1 for r in before if r.archetype == archetype) + 1 > rules.max_archetype_uses:
        out.append("archetype_window")
    if rules.palette_memory and palette in {r.palette for r in recent[-rules.palette_memory:]}:
        out.append("palette_recent")
    if rules.avoid_rejected and any((r.archetype, r.variant, r.palette) == (archetype, variant, palette)
                                    for r in rejected):
        out.append("rejected_design")
    return out


VARIETY_CODES = ("archetype_changed", "palette_changed", "rejected_design_avoided")  # what meta() may report

_EXPLAIN = {
    "previous_archetype": "repeats the previous post's archetype",
    "archetype_window": "would be the third use of that archetype in the latest six designs",
    "palette_recent": "reuses a palette from the latest designs",
    "rejected_design": "matches a design that was rejected",
}


@dataclass(frozen=True)
class VarietyReport:
    adjustments: tuple[str, ...] = ()  # what was changed to satisfy a rule (readable; in memory, never stored)
    unsatisfied: tuple[str, ...] = ()  # rules the final design still breaks because no valid alternative exists
    codes: tuple[str, ...] = ()  # one fixed code per adjustment (VARIETY_CODES); the only form that may be stored

    @property
    def satisfied(self) -> bool:
        return not self.unsatisfied


def _variant_for(archetype: str, allowed: dict[str, list[str]], recent: list[DesignRecord], prefer: str = "") -> str:
    options = allowed[archetype]
    last = next((r.variant for r in reversed(recent) if r.archetype == archetype), "")
    if prefer in options:
        return prefer
    return next((v for v in options if v != last), options[0])


def apply_variety(choice: DirectorChoice, content: Content, recent: list[DesignRecord], rejected: list[DesignRecord],
                  config: DirectorConfig) -> tuple[DirectorChoice, VarietyReport]:
    """Keep the Director's choice where the rules allow it; otherwise the nearest valid design, never a layout the
    post cannot use. Bounded: a few loops over small fixed lists, no retries."""
    rules = config.variety
    seed = content.title + content.pillar_key
    allowed = {e["archetype"]: e["variants"] for e in allowed_designs(content)}
    fit = topic_fit(content)
    notes: list[str] = []
    codes: list[str] = []  # fixed codes, one per note

    # 1. archetype: fewest archetype-level violations; ties keep the Director's pick, then the engine's own order
    pool = [a for a in allowed if fit[a] != "weak" or not config.require_topic_fit]
    if choice.archetype not in pool:
        pool.append(choice.archetype)

    def arch_cost(a: str) -> int:
        return sum(1 for v in variety_violations(a, "", "", recent, [], replace(rules, palette_memory=0,
                                                                                 avoid_rejected=False)))

    best = min(pool, key=lambda a: (arch_cost(a), a != choice.archetype, pool.index(a)))
    if best != choice.archetype and arch_cost(best) < arch_cost(choice.archetype):
        why = "; ".join(_EXPLAIN[v] for v in variety_violations(
            choice.archetype, "", "", recent, [], replace(rules, palette_memory=0, avoid_rejected=False)))
        notes.append(f"archetype {choice.archetype} -> {best}: {choice.archetype} {why}")
        codes.append("archetype_changed")
        choice = replace(choice, archetype=best, variant=_variant_for(best, allowed, recent),
                         flow_strip="auto" if best == "workflow" else choice.flow_strip)

    # 2. palette: not one of the latest designs' palettes, same mode (light/dark) as the Director's if possible
    pool_p = allowed_palettes(config)
    used = {r.palette for r in recent[-rules.palette_memory:]} if rules.palette_memory else set()
    if choice.palette in used:
        free = [p for p in pool_p if p not in used]
        if free:
            same_mode = [p for p in free if PALETTES[p].mode == PALETTES[choice.palette].mode] or free
            pick = same_mode[F._h(seed, "director-palette") % len(same_mode)]
            notes.append(f"palette {choice.palette} -> {pick}: {choice.palette} was used in the latest "
                         f"{rules.palette_memory} designs")
            codes.append("palette_changed")
            choice = replace(choice, palette=pick)

    # 3. a design a person rejected: another palette (preferring unused ones), then another variant
    if rules.avoid_rejected and variety_violations(choice.archetype, choice.variant, choice.palette, [], rejected,
                                                   rules):
        palettes = [choice.palette] + [p for p in pool_p if p not in used and p != choice.palette] + \
                   [p for p in pool_p if p in used and p != choice.palette]
        variants = [choice.variant] + [v for v in allowed[choice.archetype] if v != choice.variant]
        for v in variants:
            hit = next((p for p in palettes
                        if not variety_violations(choice.archetype, v, p, [], rejected, rules)), None)
            if hit:
                notes.append(f"{choice.variant}/{choice.palette} -> {v}/{hit}: that design was rejected")
                codes.append("rejected_design_avoided")
                choice = replace(choice, variant=v, palette=hit)
                break

    left = tuple(f"{choice.archetype}/{choice.palette}: {_EXPLAIN[v]}"
                 for v in variety_violations(choice.archetype, choice.variant, choice.palette, recent, rejected, rules))
    return choice, VarietyReport(tuple(notes), left, tuple(codes))


# ----- The result ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class DirectorResult:
    spec: dict  # a complete DesignSpec dict; hand it to design_card(spec=...) or parse_spec
    design: DesignSpec
    source: str  # "director" or "rules"
    choice: DirectorChoice | None  # the final choice (after variety adjustments); None when the rules designed it
    reason_code: str  # why the rules were used ("" when the Director's choice was used)
    reason: str
    variety: VarietyReport = field(default_factory=VarietyReport)
    requested: DirectorRequest | None = None

    def meta(self) -> dict:
        """What may be stored next to design_meta: the source, the variety outcome and its fixed codes, the mood (a fixed
        list) and the fallback code. Nothing the Director or an exception wrote: not its concept or rationale (they stay on
        `self.choice`), not the reason text (it stays on `self.reason`), not the readable adjustment notes."""
        out = {"director": self.source, "variety_satisfied": self.variety.satisfied}
        if self.choice:
            out.update(director_mood=self.choice.mood)
        if self.reason_code:
            out["director_fallback"] = self.reason_code
        if self.variety.codes:
            out["director_adjustments"] = list(self.variety.codes)
        return out


def _rules_result(content: Content, recent: list[DesignRecord], rejected: list[DesignRecord], config: DirectorConfig,
                  code: str, reason: str, request: DirectorRequest | None) -> DirectorResult:
    spec = F.pick_spec(content, [r.as_dict() for r in recent], allow_light=config.allow_light)
    design = parse_spec(spec, content)
    left = tuple(f"{design.archetype}/{design.palette}: {_EXPLAIN[v]}" for v in variety_violations(
        design.archetype, design.variant, design.palette, recent, rejected, config.variety))
    return DirectorResult(spec, design, "rules", None, code, reason, VarietyReport((), left), request)


def direct(content: Content, client: DirectorClient | None, *, recent: Iterable[object] = (),
           rejected: Iterable[object] = (), config: DirectorConfig = DirectorConfig()) -> DirectorResult:
    """Design this post. Asks `client` once; uses its choice if it is valid and drawable, else the rule-based design.

    `recent` is earlier posts' design_meta (oldest first); `rejected` is designs a person turned down. Problems with
    the client or its output never raise: they become a rule-based result with `reason_code` and `reason` set."""
    recent_r, rejected_r = records(recent), records(rejected)
    request = None
    if client is None:
        return _rules_result(content, recent_r, rejected_r, config, "no_client", "no Director client was given", None)
    too_big = input_issues(content)
    if too_big:  # nothing is sent and nothing is cut: the post is designed by the rules
        return _rules_result(content, recent_r, rejected_r, config, "oversized_input", "; ".join(too_big)[:300], None)
    try:
        request = build_request(build_input(content, recent=recent_r, rejected=rejected_r, config=config), config)
        raw = client.decide(request)
    except DirectorClientError as exc:  # a typed failure from a real client: its code says what happened
        return _rules_result(content, recent_r, rejected_r, config, f"client_{exc.code}"[:40],
                             f"{type(exc).__name__}: {str(exc)[:160]}", request)
    except Exception as exc:  # a failed call is a fallback, never a stopped post
        return _rules_result(content, recent_r, rejected_r, config, "client_error",
                             f"{type(exc).__name__}: {str(exc)[:160]}", request)
    try:
        choice = validate_choice(parse_response(raw), content, config)
        choice, variety = apply_variety(choice, content, recent_r, rejected_r, config)
        spec = expand(choice, content)
        design = parse_spec(spec, content)
        if config.check_layout:
            render(design, content, TG_CARD, draw=False)
    except DirectorError as exc:
        return _rules_result(content, recent_r, rejected_r, config, exc.code, "; ".join(exc.issues)[:300], request)
    except SpecError as exc:
        return _rules_result(content, recent_r, rejected_r, config, "spec", "; ".join(exc.issues)[:300], request)
    except LayoutError as exc:
        return _rules_result(content, recent_r, rejected_r, config, "layout", str(exc)[:300], request)
    except Exception as exc:  # a bug in checking or expanding is still a fallback, not a stopped post
        return _rules_result(content, recent_r, rejected_r, config, "error",
                             f"{type(exc).__name__}: {str(exc)[:160]}", request)
    return DirectorResult(spec, design, "director", choice, "", "", variety, request)
