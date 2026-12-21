"""The pipeline step that uses the Creative Director (P1.3-1b-2a): off unless DESIGN_ENGINE is switched on, and then only
in a dry run unless DESIGN_ENGINE_LIVE is ALSO switched on (a second, separate switch for real posts).

`DesignStep.from_env(...)` returns None (the whole feature absent) unless `DESIGN_ENGINE` is exactly one of 1, true, yes,
on AND (the run is a dry run OR `DESIGN_ENGINE_LIVE` is also exactly one of those values). `DESIGN_ENGINE_LIVE` alone does
nothing. A live run still needs the admin's approval for every post: nothing here can publish. With None, `main.py` runs
the existing chain untouched and nothing in this file's heavy imports (the Anthropic client, the budget, the engine) is
loaded: they are imported inside the functions that need them.

With a DesignStep, `apply(draft, ...)` asks the Director for a design, draws it with the design engine and attaches the
PNG (image_source "design"), so the Claude SVG card and the Pillow card that normally follow skip themselves. Any
failure of the Director falls back to the rule-based design; a failure of the engine itself returns the draft unchanged
so the existing SVG, Pillow, then text chain carries on. The post's words are never touched: only `image`, `image_source`,
`image_note` and `design_meta` are replaced.

Nothing here publishes, reads or writes history, or changes approval. A simulated Director for tests is passed in
explicitly (`client_factory`); there is no way to get one from the environment.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, replace
from typing import Callable, Mapping

log = logging.getLogger(__name__)

FLAG = "DESIGN_ENGINE"
FLAG_LIVE = "DESIGN_ENGINE_LIVE"  # second switch: without it the Director never runs in a real (non-dry) run
IMAGE_SOURCE = "design"  # Draft.image_source / history image_source for a design-engine card
DEFAULT_EFFORT = "low"
MAX_HISTORY_DESIGNS = 50
DESIGN_IGNORED = ("DESIGN_ENGINE is ignored in a live run: the Creative Director runs there only when DESIGN_ENGINE_LIVE "
                  "is also switched on")

_ON = ("1", "true", "yes", "on")


def design_engine_requested(env: Mapping[str, str] | None = None) -> bool:
    """True only for 1/true/yes/on (any letter case, surrounding spaces ignored). Unset, blank, 0/false/no/off and every
    other value mean OFF. (main._is_off is not used: its default is ON.)"""
    value = (os.environ if env is None else env).get(FLAG)
    return isinstance(value, str) and value.strip().lower() in _ON


def design_engine_live_requested(env: Mapping[str, str] | None = None) -> bool:
    """True only for 1/true/yes/on in DESIGN_ENGINE_LIVE, read exactly like DESIGN_ENGINE. It never enables the Director by
    itself: `from_env` needs DESIGN_ENGINE too."""
    value = (os.environ if env is None else env).get(FLAG_LIVE)
    return isinstance(value, str) and value.strip().lower() in _ON


@dataclass(frozen=True)
class DirectorSettings:
    model: str
    effort: str
    limits: object  # budget.BudgetLimits


def settings_from_env(env: Mapping[str, str]) -> DirectorSettings:
    """DESIGN_DIRECTOR_MODEL / _EFFORT and the budget limits. BudgetError (code bad_config or unknown_model) for anything
    unusable: the model must be in the price allowlist, the effort one of low/medium/high."""
    from .budget import DEFAULT_MODEL, EFFORTS, PRICES, BudgetError, limits_from_env

    model = (env.get("DESIGN_DIRECTOR_MODEL") or "").strip() or DEFAULT_MODEL
    if model not in PRICES:
        raise BudgetError("unknown_model", "DESIGN_DIRECTOR_MODEL has no verified price")
    effort = (env.get("DESIGN_DIRECTOR_EFFORT") or "").strip().lower() or DEFAULT_EFFORT
    if effort not in EFFORTS:
        raise BudgetError("bad_config", f"DESIGN_DIRECTOR_EFFORT must be one of {EFFORTS}")
    return DirectorSettings(model, effort, limits_from_env(env))


class _Unavailable:
    """Stands in for the Director when its configuration is unusable: it fails with a typed code, sends nothing."""

    def __init__(self, code: str):
        self.code = code

    def decide(self, request):
        from .director import DirectorClientError
        raise DirectorClientError(self.code, "the Director is not available")


# ----- design_meta ---------------------------------------------------------------------------------------------------

# Privacy: what may be stored in history.json (a public file) or shown to the admin. ONLY code-controlled values are kept:
# a name from a fixed list (archetype, variant, palette, style, background, mood, source), a short snake_case code (the
# fallback reason code, a QA issue code, a dropped block, a variety code), or a plain number or flag. Nothing the Director
# wrote (its concept, its rationale, any field of a rejected reply) and nothing an exception or a check wrote around such
# values (reason texts, issue details) is ever stored: they stay in memory for the run.
_CODE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_SOURCES = ("director", "rules", "spec")  # design_meta["director"]: the Director's design, the rule-based one, a given spec
_KEEP_SCALAR = ("scale", "attempts", "variety_satisfied")
VARIETY_CODES = ("archetype_changed", "palette_changed", "rejected_design_avoided")  # = director.VARIETY_CODES
_MAX_LISTED = {"director_adjustments": 3, "qa_warnings": 8, "dropped": 8}


def _code(value: object) -> str:
    """`value` if it is a short snake_case code, else "unknown": the only form in which a reason is ever stored or shown."""
    return value if isinstance(value, str) and _CODE.fullmatch(value) else "unknown"


def _vocabulary() -> dict:
    """The fixed lists a stored name must come from. Imported here, not at the top: nothing heavy loads unless a design
    is actually being stored."""
    from .director import MOODS
    from .palettes import PALETTE_IDS
    from .spec import ARCHETYPES, RECIPES, SCHEMA

    props = SCHEMA["properties"]
    return {"archetypes": frozenset(ARCHETYPES), "variants": {k: frozenset(r.variants) for k, r in RECIPES.items()},
            "palettes": frozenset(PALETTE_IDS), "styles": frozenset(props["style"]["enum"]),
            "backgrounds": frozenset(props["background"]["properties"]["kind"]["enum"]), "moods": frozenset(MOODS)}


def _variety_code(item: object) -> str:
    return item if isinstance(item, str) and item in VARIETY_CODES else ""


def _issue_code(item: object) -> str:
    """A QA warning is "code: detail"; only the code (before the first colon) is kept, and only if it is a plain code."""
    head = item.split(":", 1)[0].strip() if isinstance(item, str) else ""
    return head if _CODE.fullmatch(head) else ""


def _block_name(item: object) -> str:
    return item if isinstance(item, str) and _CODE.fullmatch(item) else ""


def _listed(value: object, key: str, accept) -> list[str]:
    """The distinct items of a list that `accept` approves, in order, capped. Anything else is dropped."""
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        item = accept(item)
        if item and item not in out:
            out.append(item)
        if len(out) >= _MAX_LISTED[key]:
            break
    return out


def sanitize_meta(meta: object) -> dict:
    """The part of a design's metadata that may be stored or shown: only code-controlled values (see the privacy note above).
    A name that is not on its fixed list, a code that is not snake_case, any free text and any extra key are dropped. A QA
    warning is stored as its issue code only (the part before the colon), never its detail. Never raises."""
    if not isinstance(meta, dict):
        return {}
    try:
        vocab = _vocabulary()
    except Exception:  # the design package could not be loaded: store nothing rather than something unchecked
        return {}
    out: dict = {}

    def pick(key: str, allowed) -> str:
        value = meta.get(key)
        if isinstance(value, str) and value in allowed:
            out[key] = value
            return value
        return ""

    pick("director", _SOURCES)
    archetype = pick("archetype", vocab["archetypes"])
    if archetype in vocab["variants"]:
        pick("variant", vocab["variants"][archetype])
    pick("palette", vocab["palettes"])
    pick("style", vocab["styles"])
    pick("background", vocab["backgrounds"])
    pick("director_mood", vocab["moods"])
    if isinstance(meta.get("director_fallback"), str) and meta["director_fallback"]:
        out["director_fallback"] = _code(meta["director_fallback"])
    origin = meta.get("fell_back_from")
    if isinstance(origin, str) and origin.count("/") == 1:
        first, second = origin.split("/")
        if first in vocab["variants"] and second in vocab["variants"][first]:
            out["fell_back_from"] = origin
    for key in _KEEP_SCALAR:
        value = meta.get(key)
        if isinstance(value, bool) or (isinstance(value, (int, float)) and value == value and abs(value) < 1e6):
            out[key] = value
    listed = {key: _listed(meta.get(key), key, accept) for key, accept in
              (("director_adjustments", _variety_code), ("qa_warnings", _issue_code), ("dropped", _block_name))}
    out.update({key: items for key, items in listed.items() if items})
    return out


def recent_designs(history: object) -> list[dict]:
    """The `design` metadata stored on earlier history entries (oldest first, at most MAX_HISTORY_DESIGNS). Entries
    without one, and anything that is not a dict, are skipped; old histories simply give an empty list."""
    out: list[dict] = []
    try:
        entries = list(history or ())[-MAX_HISTORY_DESIGNS:]
    except TypeError:
        return out
    for entry in entries:
        design = entry.get("design") if isinstance(entry, dict) else None
        if isinstance(design, dict):
            out.append(design)
    return out


def rejected_designs(drafts: object) -> list[dict]:
    """The design metadata of drafts a person rejected (those that have any)."""
    out = []
    try:
        for draft in drafts or ():
            meta = getattr(draft, "design_meta", None)
            if isinstance(meta, dict) and meta:
                out.append(meta)
    except TypeError:
        pass
    return out


# ----- The step ------------------------------------------------------------------------------------------------------

class DesignStep:
    """One per run. Holds the run's budget; every `apply` is one draft."""

    def __init__(self, anthropic_client: object | None, settings: DirectorSettings | None, *,
                 unavailable: str = "", client_factory: Callable | None = None):
        self._anthropic = anthropic_client
        self.settings = settings
        self.unavailable = unavailable or ("" if settings is not None else "bad_config")
        self._factory = client_factory
        self._drafts = 0
        self.budget = None
        if settings is not None:
            from .budget import BudgetManager
            self.budget = BudgetManager(settings.limits)
        self.results: list = []  # one DirectorResult per draft (display and tests; holds no secrets)
        self.clients: list = []

    @classmethod
    def from_env(cls, anthropic_client: object | None, *, dry_run: bool, env: Mapping[str, str] | None = None,
                 client_factory: Callable | None = None) -> "DesignStep | None":
        """None when the Director must not run: DESIGN_ENGINE is not on, or this is a live run without DESIGN_ENGINE_LIVE."""
        env = os.environ if env is None else env
        if not design_engine_requested(env):
            return None
        if not dry_run and not design_engine_live_requested(env):
            log.warning(DESIGN_IGNORED)
            return None
        try:
            settings, why = settings_from_env(env), ""
        except Exception as exc:  # BudgetError, or anything odd: the Director is unavailable, the rule-based design runs
            settings, why = None, getattr(exc, "code", "bad_config")
            log.warning("Design Director configuration is not usable (%s); using the rule-based design.", why)
        return cls(anthropic_client, settings, unavailable=why, client_factory=client_factory)

    def _director(self, draft_key: str):
        if self.unavailable or self.settings is None:
            return _Unavailable(self.unavailable or "bad_config")
        if self._factory is not None:
            return self._factory(draft_key, self.budget)
        from .anthropic_client import AnthropicDirectorClient  # imported only when a real call could be made
        return AnthropicDirectorClient(self._anthropic, self.budget, effort=self.settings.effort, draft_key=draft_key)

    def apply(self, draft, pillar, handle: str, *, recent: object = (), rejected: object = ()):
        """The draft with a design-engine card attached, or the draft unchanged (with a note) so the existing chain runs.
        Never raises."""
        if getattr(draft, "card", None) is None or getattr(draft, "image", None):
            return draft
        try:
            return self._apply(draft, pillar, handle, list(recent or ()), list(rejected or ()))
        except Exception as exc:
            log.warning("Design step failed (%s); the existing card chain follows.", type(exc).__name__)
            return replace(draft, image_note=f"Design engine skipped ({type(exc).__name__}); using the standard card")

    def _apply(self, draft, pillar, handle: str, recent: list, rejected: list):
        from ..card import label_text
        from .director import DirectorConfig, direct
        from .spec import Content
        from .telegram import design_card

        self._drafts += 1
        key = f"draft-{self._drafts}"
        client = self._director(key)
        if hasattr(client, "records"):
            self.clients.append(client)
        tag = label_text(pillar.label)
        content = Content.from_card(draft.card, tag=tag, pillar_key=pillar.key, handle=handle, try_it=draft.try_it)
        model = self.settings.model if self.settings else None
        tokens = self.settings.limits.max_output_tokens if self.settings else DirectorConfig.max_tokens
        config = DirectorConfig(model=model, max_tokens=tokens, allow_light=False)
        result = direct(content, client, recent=recent, rejected=rejected, config=config)
        self.results.append(result)
        png, note, meta = design_card(draft.card, tag=tag, pillar_key=pillar.key, handle=handle, try_it=draft.try_it,
                                      recent=recent, spec=result.spec, allow_light=False)
        if png is None:
            return replace(draft, image_note=(note or "Design engine skipped") + "; using the standard card")
        stored = sanitize_meta({**meta, **result.meta()})
        line = f"Design engine ({result.source}): {meta.get('archetype', '?')}/{meta.get('variant', '?')}, " \
               f"{meta.get('palette', '?')}"
        if result.reason_code:
            line += f"; Director not used ({_code(result.reason_code)}): rule-based design"
        return replace(draft, image=png, image_source=IMAGE_SOURCE, image_note=line, design_meta=stored)

    def report_lines(self) -> list[str]:
        """What a dry run prints about the Director (no prompts, no replies, no secrets)."""
        if self.budget is None:
            return [f"Design Director: not available ({self.unavailable}); rule-based design used."]
        b = self.budget
        from .budget import format_usd
        lines = [f"Design Director: {b.calls}/{b.limits.max_calls_per_run} call(s), spend ${format_usd(b.spent)} of "
                 f"${format_usd(b.limits.max_run_spend)} (model {self.settings.model}, effort {self.settings.effort})"]
        for r in self.results:
            lines.append(f"  design: {r.design.archetype}/{r.design.variant}, {r.design.palette}, source={r.source}"
                         + (f", fallback={_code(r.reason_code)}" if r.reason_code else ""))
        return lines
