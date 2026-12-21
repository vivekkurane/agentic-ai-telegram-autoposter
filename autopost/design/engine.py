"""The layout engine: DesignSpec + Content -> checked Scene -> SVG -> PNG.

For the spec's archetype it tries the chosen variant first, then smaller type, then without the optional extras
(the flow strip first: it is decoration and its labels never shrink below the diagram minimum; then "Try it"),
then the archetype's other variants. A card that passes with room to spare is rebuilt larger (1.30x, 1.22x or 1.12x: the largest that passes). Each attempt is measured only (no drawing)
until one passes every Scene check; that one is drawn and checked again as SVG and PNG. If nothing passes, LayoutError
lists the last issues, and `render_any` moves on to other archetypes that suit the content.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace

from . import qa, raster
from .archetypes import build
from .components import Ctx, Misfit
from .palettes import PALETTES, blend, identity
from .profiles import TG_CARD, Profile
from .scene import Background, Scene
from .spec import RECIPES, Content, DesignSpec, shape_issues
from .svgout import to_svg

SCALES = (1.12, 1.0, 0.92, 0.85, 0.78, 0.72)
START = {"display": 0, "balanced": 1, "compact": 2}
MAX_BUILDS = 60  # measured layouts per archetype (each is a few ms; nothing is drawn until one passes)
GROW_SPARE = 0.12  # a card whose content leaves more than this share of the page empty may be drawn larger
GROW_SCALES = (1.30, 1.22, 1.12)  # the sizes a short card may be drawn at, largest first (every one must pass every check)
WRAP_OK_SPARE = 0.20  # a size that wraps a heading is used only when no other size works AND this share of the page would stay empty


class LayoutError(RuntimeError):
    def __init__(self, issues: list, attempts: int):
        detail = "; ".join(str(i) for i in issues[:3]) or "no layout fits"
        super().__init__(f"no layout passed after {attempts} attempts: {detail}")
        self.issues = issues
        self.attempts = attempts


@dataclass
class RenderResult:
    png: bytes | None
    svg: str | None
    scene: Scene
    warnings: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)


def background_for(spec: DesignSpec, palette, ident: str) -> tuple[Background, tuple[str, ...]]:
    """The background and every colour a text on the page may sit on (for the contrast check: worst case counts)."""
    bg = Background(spec.background, palette.bg, palette.bg2, palette.line, ident, spec.intensity)
    page = [palette.bg] if spec.background == "solid" else [palette.bg, palette.bg2]
    if spec.background in ("grid", "dots"):
        page += [blend(palette.line, c, bg.pattern_opacity) for c in tuple(page)]
    if spec.background == "glow":
        page += [blend(ident, palette.bg, bg.glow_opacity), blend(ident, palette.bg2, bg.glow_opacity)]
    return bg, tuple(dict.fromkeys(page))


def _drops(spec: DesignSpec, content: Content) -> list[frozenset[str]]:
    """What may be left out, in order: nothing, then the optional flow strip, then the "Try it" line as well.
    (The flow strip goes first: it is decoration, "Try it" is something the reader can act on.) A workflow's flow
    is its main diagram and is never dropped."""
    drops = [frozenset()]
    droppable_flow = bool(content.flow) and spec.archetype != "workflow" and "flow_row" in spec.components
    has_try = bool(content.try_it) and "callout" in spec.components
    if droppable_flow:
        drops.append(frozenset({"flow"}))
    if has_try:
        drops.append(frozenset({"try_it"}) if not droppable_flow else frozenset({"flow", "try_it"}))
    return drops


def _optional_drawn(spec: DesignSpec, content: Content, drop: frozenset[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    if content.flow and spec.wants_flow and "flow" not in drop:
        out.update({f"flow[{i}]": label for i, label in enumerate(content.flow)})
    if content.try_it and "callout" in spec.components and "try_it" not in drop:
        out["try_it"] = content.try_it
    return out


def _heads_wrap_more(base: Scene, bigger: Scene) -> bool:
    """True when a heading (a column or step title) that fitted on one line now wraps: "Low (0 to / 0.3)" reads worse than
    the smaller size it came from, so such a size is normally not used (see WRAP_OK_SPARE in `_grow`)."""
    before = {t.ref: len(t.lines) for t in base.texts() if t.role == "text:head"}
    return any(len(t.lines) > before.get(t.ref, len(t.lines)) for t in bigger.texts() if t.role == "text:head")


def _grow(scene, ctx, background, vspec, content, optional, prof, spec):
    """For a short card (the content left a lot of the page empty at the size it first fitted): the same layout at the
    largest size in GROW_SCALES that fits and passes every Scene check, so the content fills the page instead of
    leaving a band of empty space. A size that would wrap a heading onto a second line is skipped, unless no other size
    works and the card would otherwise keep more than WRAP_OK_SPARE of the page empty: a two-line heading reads better
    than a quarter-page void. A card the author asked to be compact is left alone. Returns (scene, issues, scale) or None."""
    area = prof.content_bottom - prof.margin
    if spec.scale == "compact" or scene.meta.get("spare", 0) <= GROW_SPARE * area:
        return None
    wrapped = None  # the largest size that passes every check but wraps a heading
    for size in GROW_SCALES:
        if size <= ctx.scale:
            break
        try:
            bigger = build(replace(ctx, scale=size), background)
        except Misfit:
            continue
        issues = qa.check_scene(bigger, prof, content, optional=optional)
        if qa.blocking(issues):
            continue
        if _heads_wrap_more(scene, bigger):
            wrapped = wrapped or (bigger, issues, size)
            continue
        return bigger, issues, size
    if wrapped is not None and scene.meta.get("spare", 0) > WRAP_OK_SPARE * area:
        return wrapped
    return None


def render(spec: DesignSpec, content: Content, prof: Profile = TG_CARD, *, draw: bool = True) -> RenderResult:
    started = time.perf_counter()
    palette = PALETTES[spec.palette]
    ident = identity(content.pillar_key)
    background, page = background_for(spec, palette, ident)
    variants = [spec.variant] + [v for v in RECIPES[spec.archetype].variants
                                 if v != spec.variant and not shape_issues(spec.archetype, v, content)]
    attempts = 0
    last: list = []
    for variant in variants:
        vspec = replace(spec, variant=variant)
        for drop in _drops(vspec, content):
            for scale in SCALES[START[spec.scale]:]:
                if attempts >= MAX_BUILDS:
                    raise LayoutError(last, attempts)
                attempts += 1
                ctx = Ctx(content, vspec, palette, prof, scale, ident, page, drop)
                try:
                    scene = build(ctx, background)
                except Misfit as exc:
                    last = [qa.Issue("misfit", "block", str(exc))]
                    continue
                optional = _optional_drawn(vspec, content, drop)
                issues = qa.check_scene(scene, prof, content, optional=optional)
                if qa.blocking(issues):
                    last = issues
                    continue
                grown = _grow(scene, ctx, background, vspec, content, optional, prof, spec)
                if grown is not None:  # a short card: the same layout drawn larger filled the page better and passed
                    scene, issues, scale = grown
                    attempts += 1
                meta = {
                    "archetype": vspec.archetype, "variant": variant, "palette": palette.id, "style": vspec.style,
                    "background": vspec.background, "scale": scale, "dropped": sorted(drop), "attempts": attempts,
                }
                scene.meta.update(meta)
                if not draw:
                    return RenderResult(None, None, scene, issues, meta)
                svg = to_svg(scene)
                svg_issues = qa.check_svg(svg, prof)
                if qa.blocking(svg_issues):
                    last = svg_issues
                    continue
                png = raster.render(svg, prof.width, prof.height)
                ink = raster.render(to_svg(scene, text_only=True), prof.width, prof.height)
                png_issues = qa.check_png(png, scene, prof, ink)
                if qa.blocking(png_issues):
                    last = png_issues
                    continue
                meta["render_ms"] = round((time.perf_counter() - started) * 1000)
                return RenderResult(png, svg, scene, issues + svg_issues + png_issues, meta)
    raise LayoutError(last, attempts)


def render_any(spec: DesignSpec, content: Content, prof: Profile = TG_CARD, *, draw: bool = True) -> RenderResult:
    """`render`, then other archetypes that suit the content (same palette and background) if the spec's fails."""
    from .fallback import alternatives

    try:
        return render(spec, content, prof, draw=draw)
    except LayoutError as first:
        error = first
    for alt in alternatives(content, spec):
        try:
            result = render(alt, content, prof, draw=draw)
        except LayoutError as exc:
            error = exc
            continue
        result.meta["fell_back_from"] = f"{spec.archetype}/{spec.variant}"
        return result
    raise error
