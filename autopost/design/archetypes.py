"""Archetypes: which blocks a card is made of, in which order and style, for each archetype and variant.

`build(ctx)` stacks the header, the archetype's body and the optional extras (flow strip, code, "Try it"), checks
that they fit above the footer, shares out the spare height, and returns the finished Scene.
"""
from __future__ import annotations

from . import components as C
from .components import Ctx, Gap, Misfit, Section
from .scene import Background, Scene

TITLE_BASE = {"display": 72, "balanced": 64, "compact": 58}
FLEX_CAP = 56  # the most a flexible gap may grow
LEAD_SHARE = 1.0  # 1.0 centres the body between the header and the footer (equal empty bands above and below); 0 = off
LEAD_CAP = 400  # the most the gap between header and body may take in addition (at scale 1)


def _body(ctx: Ctx) -> list[Section | Gap]:
    a, v = ctx.spec.archetype, ctx.spec.variant
    if a == "steps":
        return [{"list": C.steps_list, "cards": C.steps_cards, "rail": C.steps_rail}[v](ctx)]
    if a == "workflow":
        flow = C.flow_row(ctx, hero=True) if v == "row" else C.flow_loop(ctx)
        return [flow, Gap(ctx.s(40), flex=True), C.steps_list(ctx, compact=True)]
    if a == "code_spotlight":
        code = C.code_panel(ctx, hero=True)
        if v == "top":
            return [code, Gap(ctx.s(36), flex=True), C.steps_list(ctx, compact=True)]
        return [C.steps_cards(ctx), Gap(ctx.s(30), flex=True), code]
    if a == "comparison":
        return [C.compare(ctx, 3 if v == "columns" else 2)]
    if a == "typographic":
        return [C.typo_points(ctx)]
    raise Misfit(f"no layout for {a}/{v}")


def _extras(ctx: Ctx) -> list[Section]:
    out: list[Section] = []
    a = ctx.spec.archetype
    if ctx.content.flow and "flow_row" in ctx.spec.components and a != "workflow" and "flow" not in ctx.drop:
        out.append(C.flow_row(ctx, hero=False))
    if ctx.content.code and a != "code_spotlight":
        out.append(C.code_panel(ctx, hero=False))
    call = C.callout(ctx) if "callout" in ctx.spec.components else None
    if call:
        out.append(call)
    return out


def sequence(ctx: Ctx) -> list[Section | Gap]:
    a = ctx.spec.archetype
    base = TITLE_BASE[ctx.spec.scale]
    if a == "typographic":
        base += 14 if ctx.spec.variant == "statement" else 6
    items: list[Section | Gap] = [C.tag_pill(ctx), Gap(ctx.s(34)), C.title(ctx, base)]
    sub = C.subtitle(ctx)
    if sub:
        items += [Gap(ctx.s(16)), sub]
    if a == "typographic":
        items.append(Gap(ctx.s(30), flex=True))
        items.append(Section(4, lambda y: [C.Rect(ctx.x0, y, 96, 4, ctx.ident, r=2)], "rule"))
    items.append(Gap(ctx.s(40), flex=True, lead=True))
    items += _body(ctx)
    for extra in _extras(ctx):
        items += [Gap(ctx.s(28), flex=True), extra]
    return items


def build(ctx: Ctx, background: Background) -> Scene:
    items = sequence(ctx)
    top, bottom = ctx.prof.margin, ctx.prof.content_bottom
    used = sum(item.h for item in items)
    if used > bottom - top:
        raise Misfit(f"content is {used - (bottom - top):.0f}px too tall")
    spare = bottom - top - used
    flex = [item for item in items if isinstance(item, Gap) and item.flex]
    grow = min(FLEX_CAP * ctx.scale, spare / len(flex)) if flex else 0.0
    # A short card: after the ordinary gaps are as wide as they go, the room that is still left is shared so the empty band
    # between the header and the body equals the one between the body and the footer: the body is centred and the card
    # reads as balanced, with no single large void.
    lead_base = sum(item.h + grow for item in items if isinstance(item, Gap) and item.lead)
    left_over = spare - grow * len(flex)
    lead_extra = min(max(0.0, (left_over - lead_base) / 2) * LEAD_SHARE, LEAD_CAP * ctx.scale) if flex else 0.0
    scene = Scene(ctx.prof.width, ctx.prof.height, background)
    y = float(top)
    for item in items:
        if isinstance(item, Gap):
            y += item.h + (grow if item.flex else 0) + (lead_extra if item.lead else 0)
        else:
            scene.nodes += item.place(y)
            y += item.h
    scene.nodes += C.footer(ctx)
    scene.meta.update(content_end=y, spare=bottom - y)
    return scene
