"""The rule-based picker: a valid DesignSpec chosen from the content alone, with no Claude call.

It is deterministic (the same post and history give the same design) and keeps the feed varied: it avoids the
archetype and palette of the previous post and does not use one archetype three times in a row. It is the design
engine's default in P1.3-1a, and the fallback when the Claude director (P1.3-1b) fails.
"""
from __future__ import annotations

import hashlib
import re
from typing import Iterable

from .palettes import DARK_IDS, LIGHT_IDS
from .spec import RECIPES, SPEC_VERSION, Content, DesignSpec, parse_spec, shape_issues

_COMPARE = re.compile(r"\b(vs\.?|versus|compared?|comparison)\b", re.I)
STYLE = {"steps": "editorial", "workflow": "technical", "code_spotlight": "technical", "comparison": "editorial",
         "typographic": "minimal"}
BACKGROUNDS = {"technical": ("grid", "gradient", "dots"), "editorial": ("glow", "gradient", "dots"),
               "minimal": ("solid", "gradient")}


def _h(*parts: str) -> int:
    return int(hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest(), 16)


def compatible(content: Content) -> list[tuple[str, str]]:
    """Every (archetype, variant) that can draw this content, in order of preference."""
    order = []
    if content.code:
        order.append("code_spotlight")
    if content.flow:
        order.append("workflow")
    if _COMPARE.search(content.title) and len(content.points) in (3, 4):
        order.append("comparison")
    order += ["steps", "typographic", "comparison"]
    seen, out = set(), []
    for archetype in order:
        if archetype in seen:
            continue
        seen.add(archetype)
        out += [(archetype, v) for v in RECIPES[archetype].variants if not shape_issues(archetype, v, content)]
    return out


CODE_CANDIDATES = 3  # a post with code can be shown as: code spotlight, workflow (if it has a flow), or steps


def _code_archetype(choices: list[str], content: Content, recent: list[dict], seed: str) -> str:
    """For a post with code: whichever of the first few suitable archetypes was used least in the last posts, and not
    the previous post's archetype when another will do. Every layout can show the code (non-spotlight layouts add a
    code panel), so a feed of code posts is not all the same layout. Deterministic: ties go by a hash of the post."""
    pool = [a for a in choices if a in ("code_spotlight", "workflow", "steps")][:CODE_CANDIDATES] or choices[:1]
    last = recent[-1].get("archetype") if recent else None
    pool = [a for a in pool if a != last] or pool
    used = [r.get("archetype") for r in recent]
    fewest = min(used.count(a) for a in pool)
    least = [a for a in pool if used.count(a) == fewest]
    return least[_h(seed, "code-archetype") % len(least)]


def blocks(archetype: str, content: Content) -> list[dict]:
    out = [{"component": "tag_pill", "text_ref": "tag"}, {"component": "title", "text_ref": "title"}]
    if content.subtitle:
        out.append({"component": "subtitle", "text_ref": "subtitle"})
    if archetype == "comparison":
        out.append({"component": "compare_columns", "items_ref": "points"})
    else:
        out.append({"component": "step_cards", "items_ref": "points"})
    if content.flow:
        out.append({"component": "flow_row", "items_ref": "flow"})
    if content.code:
        out.append({"component": "code_panel", "text_ref": "code"})
    if content.try_it:
        out.append({"component": "callout", "text_ref": "try_it"})
    return out


def make_spec(archetype: str, variant: str, palette: str, content: Content, *, background: str | None = None,
              intensity: str = "low", scale: str = "balanced", emphasis: str = "marker", icons: str = "badge",
              concept: str = "") -> dict:
    """A complete, schema-valid spec dict."""
    style = STYLE[archetype]
    frame_blocks = blocks(archetype, content)
    if archetype == "workflow" and variant == "loop":
        frame_blocks = [b if b["component"] != "flow_row" else {"component": "flow_loop", "items_ref": "flow"}
                        for b in frame_blocks]
    spec = {
        "spec_version": SPEC_VERSION,
        "archetype": archetype,
        "variant": variant,
        "style": style,
        "palette": palette,
        "background": {"kind": background or BACKGROUNDS[style][0], "intensity": intensity},
        "typography": {"scale": scale, "title_weight": 700, "title_case": "as_written"},
        "emphasis": {"refs": [f"highlight[{i}]" for i in range(len(content.highlight))], "style": emphasis},
        "icons": {"style": icons},
        "illustration": {"kind": "none"},
        "frames": [{"role": "single", "blocks": frame_blocks}],
        "branding": {"footer": "standard", "logo": "none"},
        "motion": {"intro": "rise", "transition": "cut", "emphasis": "pop", "pace": "calm"},
    }
    if concept:
        spec["concept"] = concept[:140]
    return spec


def pick_spec(content: Content, recent: Iterable[dict] = (), *, allow_light: bool = False) -> dict:
    """Choose a design for this content. `recent` is the design_meta of earlier posts, oldest first."""
    recent = [r for r in recent if isinstance(r, dict)][-6:]
    last = recent[-1] if recent else {}
    last_two = [r.get("archetype") for r in recent[-2:]]
    seed = content.title + content.pillar_key

    options = compatible(content)
    archetypes = list(dict.fromkeys(a for a, _ in options))
    banned = last_two[0] if len(last_two) == 2 and last_two[0] == last_two[1] else None
    choices = [a for a in archetypes if a != banned] or archetypes
    archetype = choices[0]
    if content.code:
        archetype = _code_archetype(choices, content, recent, seed)

    variants = [v for a, v in options if a == archetype]
    last_variant = next((r.get("variant") for r in reversed(recent) if r.get("archetype") == archetype), None)
    fresh = [v for v in variants if v != last_variant] or variants
    variant = fresh[_h(seed, "variant") % len(fresh)]

    pool = list(DARK_IDS) + (list(LIGHT_IDS) if allow_light else [])
    used = {r.get("palette") for r in recent[-2:]}
    start = _h(content.pillar_key, "palette") % len(pool)
    rotated = pool[start:] + pool[:start]
    free = [p for p in rotated if p not in used] or rotated
    palette = free[_h(seed, "palette-pick") % min(3, len(free))]
    if (archetype, palette) == (last.get("archetype"), last.get("palette")) and len(free) > 1:
        palette = next(p for p in free if p != palette)

    style = STYLE[archetype]
    bgs = BACKGROUNDS[style]
    background = bgs[_h(seed, "bg") % len(bgs)]
    return make_spec(archetype, variant, palette, content, background=background,
                     icons="badge" if archetype != "typographic" else "none")


def alternatives(content: Content, spec: DesignSpec) -> list[DesignSpec]:
    """Other archetypes for the same content, keeping the spec's palette, background and scale."""
    out, seen = [], {spec.archetype}
    for archetype, variant in compatible(content):
        if archetype in seen:
            continue
        seen.add(archetype)
        raw = make_spec(archetype, variant, spec.palette, content, background=spec.background,
                        intensity=spec.intensity, scale=spec.scale,
                        emphasis=spec.emphasis if spec.emphasis != "none" else "marker")
        out.append(parse_spec(raw, content))
    return out
