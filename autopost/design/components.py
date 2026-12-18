"""Reusable design blocks. Each one measures itself first (its height is known before anything is placed) and then
places its shapes at a given y. A block that cannot fit at the current scale raises Misfit; the engine then tries a
smaller scale, another variant or another archetype. Text is never cut or shortened.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Callable

from .. import brand as B
from . import measure as M
from .palettes import Palette, best_on, blend, readable
from .profiles import Profile
from .scene import Arc, Circle, Icon, Line, Node, Polygon, Rect, Text
from .spec import Content, DesignSpec

FOOTER_TEXT = B.TEXT["card_footer"]
TRY_IT_LABEL = "Try it"
WINDOW_DOTS = tuple(B.REEL["window_dots"])


class Misfit(Exception):
    """The block does not fit at this scale."""


@dataclass
class Ctx:
    content: Content
    spec: DesignSpec
    pal: Palette
    prof: Profile
    scale: float
    ident: str  # the pillar accent
    page: tuple[str, ...]  # every colour the page background can be under a text
    drop: frozenset[str] = frozenset()

    @property
    def x0(self) -> int:
        return self.prof.margin

    @property
    def x1(self) -> int:
        return self.prof.width - self.prof.margin

    @property
    def w(self) -> int:
        return self.x1 - self.x0

    def s(self, n: float) -> int:
        return round(n * self.scale)

    def size(self, n: float, floor: int) -> int:
        """A font size at this scale, never below `floor` (the profile minimum for that kind of text)."""
        return max(floor, round(n * self.scale))

    def diagram_size(self, n: float) -> int:
        """A diagram label size at this scale. Never shrunk below the profile minimum to squeeze the diagram in:
        the block does not fit instead, and the engine drops the optional strip or tries another layout."""
        value = round(n * self.scale)
        if value < self.prof.min_diagram:
            raise Misfit(f"diagram labels would be {value}px, below {self.prof.min_diagram}px")
        return value


@dataclass
class Section:
    h: float
    place: Callable[[float], list[Node]]
    name: str = ""


@dataclass
class Gap:
    h: float
    flex: bool = False  # may grow when the card has spare room
    lead: bool = False  # the gap between the header and the body: takes extra room on a short card


def _title_words(highlight: tuple[str, ...]) -> set[str]:
    words: set[str] = set()
    for phrase in highlight:
        words.update(w.lower().strip(".,:;!?\"'()") for w in phrase.split())
    return words


def _runs(line: str, fill: str, marked: set[str], mark: str) -> tuple[tuple[str, str], ...]:
    """Split a line into coloured runs; the spaces stay inside the runs so the runs join back into the line."""
    runs: list[list[str]] = []
    words = line.split(" ")
    for i, word in enumerate(words):
        colour = mark if marked and word.lower().strip(".,:;!?\"'()") in marked else fill
        piece = word + (" " if i < len(words) - 1 else "")
        if runs and runs[-1][1] == colour:
            runs[-1][0] += piece
        else:
            runs.append([piece, colour])
    return tuple((text, colour) for text, colour in runs)


def text(ctx: Ctx, value: str, *, x: float, y: float, max_w: float, size: int, fill: str, role: str, ref: str,
         bg: tuple[str, ...], weight: int = 400, mono: bool = False, lh: float = 1.3, max_lines: int = 99,
         container=None, anchor: str = "start", balance: bool = False, marked: set[str] | None = None,
         mark: str = "", emphasis: str = "none") -> Text:
    lines = M.wrap(value, size, max_w, weight=weight, mono=mono, max_lines=max_lines, balance=balance)
    if not lines:
        raise Misfit(f"{ref or role} does not fit")
    line_h = round(size * lh)
    base = M.baseline(size, line_h, weight, mono)
    widths = tuple(M.width(line, size, weight, mono) for line in lines)
    marked = marked or set()
    run_fill = mark if emphasis in ("marker", "color") else fill
    runs = tuple(_runs(line, fill, marked if emphasis in ("marker", "color") else set(), run_fill) for line in lines)
    underlines = []
    if emphasis == "underline" and marked:
        for i, line in enumerate(lines):
            left = x - widths[i] / 2 if anchor == "middle" else x
            offset = 0.0
            for word in line.split(" "):
                ww = M.width(word, size, weight, mono)
                if word.lower().strip(".,:;!?\"'()") in marked:
                    underlines.append((left + offset, y + i * line_h + base + size * 0.14, ww, mark))
                offset += ww + M.width(" ", size, weight, mono)
    return Text(x=x, y=y, lines=runs, widths=widths, size=size, weight=weight, mono=mono, line_h=line_h,
                baseline=base, max_w=max_w, role=role, ref=ref, bg=bg, container=container, anchor=anchor,
                underlines=tuple(underlines))


def single(value: str, *, x: float, y: float, size: int, fill: str, role: str, ref: str, bg: tuple[str, ...],
           weight: int = 400, mono: bool = False, lh: float = 1.2, max_w: float | None = None, container=None) -> Text:
    """One line drawn exactly as given (no wrapping, spaces kept): code lines and fixed brand text."""
    line_h = round(size * lh)
    w = M.width(value, size, weight, mono)
    return Text(x=x, y=y, lines=(((value, fill),),), widths=(w,), size=size, weight=weight, mono=mono,
                line_h=line_h, baseline=M.baseline(size, line_h, weight, mono),
                max_w=max_w if max_w is not None else w * M.SAFETY + 1, role=role, ref=ref, bg=bg,
                container=container)


def shifted(node: Text, dy: float) -> Text:
    """The same text block moved down by dy (blocks are measured at y=0, then placed)."""
    container = node.container
    if container is not None:
        container = (container[0], container[1] + dy, container[2], container[3])
    return replace(node, y=node.y + dy, container=container,
                   underlines=tuple((ux, uy + dy, uw, uc) for ux, uy, uw, uc in node.underlines))


def _h(node: Text) -> float:
    return node.line_h * len(node.lines)


# ----- Header ---------------------------------------------------------------------------------------------------------

def tag_pill(ctx: Ctx) -> Section:
    size = max(ctx.prof.min_text + 2, ctx.s(26))
    pad_x, pad_y = ctx.s(22), ctx.s(10)
    tw = M.width(ctx.content.tag, size, 600)
    w, h = tw * M.SAFETY + 2 * pad_x, round(size * 1.3) + 2 * pad_y
    if w > ctx.w:
        raise Misfit("tag too wide")
    ink = best_on(ctx.ident)

    def place(y: float) -> list[Node]:
        box = (ctx.x0, y, w, h)
        label = text(ctx, ctx.content.tag, x=ctx.x0 + pad_x, y=y + pad_y, max_w=w - 2 * pad_x + 1, size=size,
                     weight=600, fill=ink, role="text:tag", ref="tag", bg=(ctx.ident,), container=box, max_lines=1)
        return [Rect(ctx.x0, y, w, h, ctx.ident, r=h / 2), label]

    return Section(h, place, "tag")


def title(ctx: Ctx, base: float, *, anchor: str = "start") -> Section:
    size = ctx.size(base, 40)
    fill = ctx.pal.text
    mark = ctx.pal.mark if ctx.spec.emphasis == "marker" else readable(ctx.ident, ctx.pal.mark, ctx.page, 3.0)
    x = ctx.x0 + ctx.w / 2 if anchor == "middle" else ctx.x0
    probe = text(ctx, ctx.content.title, x=x, y=0, max_w=ctx.w, size=size, weight=ctx.spec.title_weight, fill=fill,
                 role="text:title", ref="title", bg=ctx.page, lh=1.12, max_lines=3, balance=True, anchor=anchor,
                 marked=_title_words(ctx.content.highlight), mark=mark, emphasis=ctx.spec.emphasis)
    extra = ctx.s(8) if probe.underlines else 0
    return Section(_h(probe) + extra, lambda y: [shifted(probe, y)], "title")


def subtitle(ctx: Ctx, *, anchor: str = "start") -> Section | None:
    if not ctx.content.subtitle:
        return None
    size = ctx.size(34, ctx.prof.min_body)
    x = ctx.x0 + ctx.w / 2 if anchor == "middle" else ctx.x0
    probe = text(ctx, ctx.content.subtitle, x=x, y=0, max_w=ctx.w, size=size, fill=ctx.pal.muted,
                 role="text:subtitle", ref="subtitle", bg=ctx.page, lh=1.35, max_lines=3, anchor=anchor,
                 balance=True)
    return Section(_h(probe), lambda y: [shifted(probe, y)], "subtitle")


# ----- Badges (number or icon) -----------------------------------------------------------------------------------------

def badge(ctx: Ctx, i: int, cx: float, cy: float, d: float, colour: str, bg: tuple[str, ...], container=None,
          style: str | None = None) -> list[Node]:
    """Point i's marker: an icon or its number, in a filled circle ("badge"), bare ("inline") or numbered only."""
    style = style or ctx.spec.icons
    icon = ctx.content.points[i].icon if i < len(ctx.content.points) else ""
    if style == "inline":
        if icon:
            return [Icon(cx, cy, d * 0.8, icon, colour, bg=bg, container=container)]
        num = text(ctx, str(i + 1), x=cx, y=0, max_w=d * 1.2, size=max(ctx.prof.min_text, round(d * 0.62)),
                   weight=700, fill=colour, role="text:number", ref="", bg=bg, lh=1.25, anchor="middle")
        return [replace(shifted(num, cy - num.line_h / 2), container=container)]
    ink = best_on(colour)
    nodes: list[Node] = [Circle(cx, cy, d / 2, colour)]
    if icon and style == "badge":
        nodes.append(Icon(cx, cy, d * 0.56, icon, ink, bg=(colour,), container=(cx - d / 2, cy - d / 2, d, d)))
    else:
        size = max(ctx.prof.min_text, round(d * 0.5))
        num = text(ctx, str(i + 1), x=cx, y=0, max_w=d, size=size, weight=700, fill=ink, role="text:number",
                   ref="", bg=(colour,), lh=1.2, anchor="middle")
        nodes.append(replace(shifted(num, cy - num.line_h / 2), container=(cx - d / 2, cy - d / 2, d, d)))
    return nodes


# ----- Points ----------------------------------------------------------------------------------------------------------

def _head_body(ctx: Ctx, i: int, x: float, max_w: float, head_px: float, body_px: float, bg: tuple[str, ...],
               container=None, head_fill: str | None = None) -> tuple[Text, Text, float]:
    point = ctx.content.points[i]
    head = text(ctx, point.head, x=x, y=0, max_w=max_w, size=ctx.size(head_px, ctx.prof.min_body + 2), weight=600,
                fill=head_fill or ctx.pal.text, role="text:head", ref=f"points[{i}].head", bg=bg, lh=1.2,
                max_lines=2, container=container)
    gap = ctx.s(6)
    body = text(ctx, point.body, x=x, y=_h(head) + gap, max_w=max_w, size=ctx.size(body_px, ctx.prof.min_body),
                fill=ctx.pal.soft, role="text:body", ref=f"points[{i}].body", bg=bg, lh=1.36, container=container)
    return head, body, _h(head) + gap + _h(body)


def steps_list(ctx: Ctx, *, compact: bool = False) -> Section:
    d = ctx.s(52 if compact else 60)
    head_px, body_px = (34, 28) if compact else (40, 31)
    gap = ctx.s(22 if compact else 30)
    tx = ctx.x0 + d + ctx.s(26)
    items = []
    for i in range(len(ctx.content.points)):
        head, body, h = _head_body(ctx, i, tx, ctx.x1 - tx, head_px, body_px, ctx.page)
        items.append((head, body, max(h, d)))
    total = sum(h for *_, h in items) + gap * (len(items) - 1)

    def place(y: float) -> list[Node]:
        out: list[Node] = []
        for i, (head, body, h) in enumerate(items):
            out += badge(ctx, i, ctx.x0 + d / 2, y + d / 2, d, ctx.pal.accent(i), ctx.page)
            out += [shifted(head, y), shifted(body, y)]
            y += h + gap
        return out

    return Section(total, place, "steps_list")


def steps_cards(ctx: Ctx) -> Section:
    pad = ctx.s(26)
    d = ctx.s(56)
    gap = ctx.s(16)
    tx = ctx.x0 + pad + d + ctx.s(22)
    inner_w = ctx.x1 - pad - tx
    surface = (ctx.pal.surface,)
    items = []
    for i in range(len(ctx.content.points)):
        head, body, h = _head_body(ctx, i, tx, inner_w, 38, 30, surface)
        items.append((head, body, max(h, d) + 2 * pad))
    total = sum(h for *_, h in items) + gap * (len(items) - 1)

    def place(y: float) -> list[Node]:
        out: list[Node] = []
        for i, (head, body, h) in enumerate(items):
            box = (ctx.x0, y, ctx.w, h)
            colour = ctx.pal.accent(i)
            out.append(Rect(ctx.x0, y, ctx.w, h, ctx.pal.surface, r=ctx.s(22), stroke=ctx.pal.line, stroke_w=2))
            out.append(Rect(ctx.x0, y + ctx.s(20), 6, h - 2 * ctx.s(20), colour, r=3))
            out += badge(ctx, i, ctx.x0 + pad + d / 2, y + pad + d / 2, d, colour, surface, container=box)
            out += [replace(shifted(node, y + pad), container=box) for node in (head, body)]
            y += h + gap
        return out

    return Section(total, place, "steps_cards")


def steps_rail(ctx: Ctx) -> Section:
    d = ctx.s(56)
    gap = ctx.s(34)
    tx = ctx.x0 + d + ctx.s(30)
    items = []
    for i in range(len(ctx.content.points)):
        head, body, h = _head_body(ctx, i, tx, ctx.x1 - tx, 38, 30, ctx.page)
        items.append((head, body, max(h, d)))
    total = sum(h for *_, h in items) + gap * (len(items) - 1)

    def place(y: float) -> list[Node]:
        out: list[Node] = []
        cx = ctx.x0 + d / 2
        centres = []
        yy = y
        for _, _, h in items:
            centres.append(yy + d / 2)
            yy += h + gap
        out.append(Line(cx, centres[0], cx, centres[-1], ctx.pal.line, width=4))
        for i, (head, body, h) in enumerate(items):
            colour = ctx.pal.accent(i)
            out.append(Circle(cx, centres[i], d / 2, ctx.pal.bg, stroke=colour, stroke_w=4))
            size = max(ctx.prof.min_text, round(d * 0.46))
            num = text(ctx, str(i + 1), x=cx, y=0, max_w=d, size=size, weight=700, fill=colour, role="text:number",
                       ref="", bg=(ctx.pal.bg,), lh=1.2, anchor="middle")
            out.append(replace(shifted(num, centres[i] - num.line_h / 2),
                               container=(cx - d / 2, centres[i] - d / 2, d, d)))
            out += [shifted(head, y), shifted(body, y)]
            y += h + gap
        return out

    return Section(total, place, "steps_rail")


def typo_points(ctx: Ctx) -> Section:
    num_px = ctx.size(30, ctx.prof.min_text)
    tx = ctx.x0 + ctx.s(86)
    gap = ctx.s(26)
    numeral = readable(ctx.ident, ctx.pal.text, ctx.page, 3.0)
    items = []
    for i in range(len(ctx.content.points)):
        head, body, h = _head_body(ctx, i, tx, ctx.x1 - tx, 38, 30, ctx.page)
        num = text(ctx, f"{i + 1:02d}", x=ctx.x0, y=0, max_w=tx - ctx.x0, size=num_px, weight=700, mono=True,
                   fill=numeral, role="text:number", ref="", bg=ctx.page, lh=1.2)
        items.append((num, head, body, h))
    total = sum(h for *_, h in items) + (2 * gap + 2) * (len(items) - 1)

    def place(y: float) -> list[Node]:
        out: list[Node] = []
        for i, (num, head, body, h) in enumerate(items):
            if i:
                out.append(Line(ctx.x0, y - gap - 1, ctx.x1, y - gap - 1, ctx.pal.line, width=2))
            out += [shifted(num, y + (head.line_h - num.line_h) / 2), shifted(head, y), shifted(body, y)]
            y += h + 2 * gap + 2
        return out

    return Section(total, place, "typo_points")


def compare(ctx: Ctx, cols: int) -> Section:
    """Points side by side: 3 columns, or a 2 x 2 grid. Each panel: coloured header band with the head, then body."""
    n = len(ctx.content.points)
    gap = ctx.s(18)
    cw = (ctx.w - gap * (cols - 1)) / cols
    pad = ctx.s(22)
    surface = (ctx.pal.surface,)
    cells = []
    for i in range(n):
        colour = ctx.pal.accent(i)
        ink = best_on(colour)
        head = text(ctx, ctx.content.points[i].head, x=0, y=0, max_w=cw - 2 * pad,
                    size=ctx.size(32 if cols == 2 else 30, ctx.prof.min_body + 2), weight=700, fill=ink,
                    role="text:head", ref=f"points[{i}].head", bg=(colour,), lh=1.2, max_lines=3)
        icon_d = ctx.s(44) if ctx.content.points[i].icon and ctx.spec.icons != "none" else 0
        body = text(ctx, ctx.content.points[i].body, x=0, y=0, max_w=cw - 2 * pad,
                    size=ctx.size(29 if cols == 2 else 28, ctx.prof.min_body), fill=ctx.pal.soft, role="text:body",
                    ref=f"points[{i}].body", bg=surface, lh=1.36)
        cells.append((colour, head, body, icon_d))
    rows = [cells[r * cols:(r + 1) * cols] for r in range(math.ceil(n / cols))]
    band_h = [max(_h(c[1]) for c in row) + 2 * pad for row in rows]
    body_h = [max((c[3] + ctx.s(14) if c[3] else 0) + _h(c[2]) for c in row) + 2 * pad for row in rows]
    total = sum(band_h) + sum(body_h) + gap * (len(rows) - 1)

    def place(y: float) -> list[Node]:
        out: list[Node] = []
        for r, row in enumerate(rows):
            for c, (colour, head, body, icon_d) in enumerate(row):
                x = ctx.x0 + c * (cw + gap)
                panel = (x, y, cw, band_h[r] + body_h[r])
                band = (x, y, cw, band_h[r])
                out.append(Rect(x, y, cw, band_h[r] + body_h[r], ctx.pal.surface, r=ctx.s(20), stroke=ctx.pal.line,
                                stroke_w=2))
                out.append(Rect(x, y, cw, band_h[r], colour, r=ctx.s(20)))
                out.append(Rect(x, y + band_h[r] - ctx.s(20), cw, ctx.s(20), colour))  # square off the band's bottom
                out.append(replace(head, x=x + pad, y=y + pad, container=band))
                by = y + band_h[r] + pad
                if icon_d:
                    out.append(Icon(x + pad + icon_d / 2, by + icon_d / 2, icon_d, ctx.content.points[r * cols + c].icon,
                                    colour, bg=surface, container=panel))
                    by += icon_d + ctx.s(14)
                out.append(replace(body, x=x + pad, y=by, container=panel))
            y += band_h[r] + body_h[r] + gap
        return out

    return Section(total, place, "compare")


# ----- Flow ------------------------------------------------------------------------------------------------------------

def _arrow(x1: float, x2: float, y: float, colour: str, head: float) -> list[Node]:
    return [Line(x1, y, x2 - head * 0.6, y, colour, width=3),
            Polygon(((x2 - head, y - head * 0.6), (x2, y), (x2 - head, y + head * 0.6)), colour)]


def flow_row(ctx: Ctx, *, hero: bool) -> Section:
    labels = ctx.content.flow
    n = len(labels)
    gap = ctx.s(46 if hero else 38)
    pw = (ctx.w - gap * (n - 1)) / n
    pad = ctx.s(16 if hero else 12)
    size = ctx.diagram_size(30 if hero else 26)
    fill_bg = (ctx.pal.surface,) if hero else ctx.page
    texts = [text(ctx, label, x=0, y=0, max_w=pw - 2 * pad, size=size, weight=600, fill=ctx.pal.text,
                  role="text:flow", ref=f"flow[{i}]", bg=fill_bg, lh=1.2, max_lines=2, anchor="middle")
             for i, label in enumerate(labels)]
    top_bar = ctx.s(6) if hero else 0
    ph = max(_h(t) for t in texts) + 2 * pad + top_bar

    def place(y: float) -> list[Node]:
        out: list[Node] = []
        for i, t in enumerate(texts):
            x = ctx.x0 + i * (pw + gap)
            box = (x, y, pw, ph)
            if hero:
                out.append(Rect(x, y, pw, ph, ctx.pal.surface, r=ctx.s(16), stroke=ctx.pal.line, stroke_w=2))
                out.append(Rect(x + ctx.s(16), y, pw - 2 * ctx.s(16), top_bar, ctx.pal.accent(i), r=3))
            else:
                out.append(Rect(x, y, pw, ph, ctx.pal.surface, r=ph / 2 if ph < 80 else ctx.s(16), stroke=ctx.pal.line,
                                stroke_w=2, opacity=1.0))
            ty = y + top_bar + (ph - top_bar - _h(t)) / 2
            out.append(replace(t, x=x + pw / 2, y=ty, container=box, bg=(ctx.pal.surface,)))
            if i < n - 1:
                out += _arrow(x + pw + ctx.s(8), x + pw + gap - ctx.s(8), y + ph / 2, ctx.pal.muted, ctx.s(14))
        return out

    return Section(ph, place, "flow_row")


def flow_loop(ctx: Ctx) -> Section:
    labels = ctx.content.flow
    n = len(labels)
    radius = ctx.s(205)
    node_w = ctx.s(250)
    pad = ctx.s(14)
    size = ctx.diagram_size(28)
    texts = [text(ctx, label, x=0, y=0, max_w=node_w - 2 * pad, size=size, weight=600, fill=ctx.pal.text,
                  role="text:flow", ref=f"flow[{i}]", bg=(ctx.pal.surface,), lh=1.2, max_lines=2, anchor="middle")
             for i, label in enumerate(labels)]
    node_h = max(_h(t) for t in texts) + 2 * pad
    total = 2 * radius + node_h

    def place(y: float) -> list[Node]:
        cx, cy = ctx.x0 + ctx.w / 2, y + node_h / 2 + radius
        out: list[Node] = [Arc(cx, cy, radius, 0, 359.9, ctx.pal.line, width=4)]
        for k in range(n):  # arrow heads half-way between nodes, pointing clockwise
            a = math.radians((k + 0.5) * 360 / n)
            px, py = cx + radius * math.sin(a), cy - radius * math.cos(a)
            tx, ty = math.cos(a), math.sin(a)  # tangent (clockwise)
            nx, ny = -ty, tx
            hl = ctx.s(16)
            out.append(Polygon(((px + tx * hl, py + ty * hl), (px - tx * hl * 0.6 + nx * hl * 0.7, py - ty * hl * 0.6 + ny * hl * 0.7),
                                (px - tx * hl * 0.6 - nx * hl * 0.7, py - ty * hl * 0.6 - ny * hl * 0.7)), ctx.pal.accent(k)))
        out.append(Icon(cx, cy, ctx.s(110), "sync", readable(ctx.ident, ctx.pal.muted, ctx.page, 3.0), bg=ctx.page))
        for i, t in enumerate(texts):
            a = math.radians(i * 360 / n)
            nx_, ny_ = cx + radius * math.sin(a), cy - radius * math.cos(a)
            box = (nx_ - node_w / 2, ny_ - node_h / 2, node_w, node_h)
            out.append(Rect(*box, ctx.pal.surface, r=ctx.s(18), stroke=ctx.pal.accent(i), stroke_w=3))
            out.append(replace(t, x=nx_, y=ny_ - _h(t) / 2, container=box))
        return out

    return Section(total, place, "flow_loop")


# ----- Code, callout, footer -------------------------------------------------------------------------------------------

def code_panel(ctx: Ctx, *, hero: bool) -> Section:
    lines = ctx.content.code
    pad = ctx.s(26)
    inner = ctx.w - 2 * pad - (0 if hero else 10)
    size = max(ctx.prof.min_code, min(30 if hero else 26, ctx.s(30 if hero else 26)))
    while size >= ctx.prof.min_code and not all(M.fits(line, size, inner, mono=True) for line in lines):
        size -= 1
    if size < ctx.prof.min_code:
        raise Misfit("a code line is too long")
    line_h = round(size * 1.55)
    dots_h = ctx.s(34) if hero else 0
    h = 2 * pad + dots_h + line_h * len(lines)

    def place(y: float) -> list[Node]:
        out: list[Node] = [Rect(ctx.x0, y, ctx.w, h, ctx.pal.code_bg, r=ctx.s(20), stroke=ctx.pal.line, stroke_w=2)]
        box = (ctx.x0, y, ctx.w, h)
        tx = ctx.x0 + pad
        if hero:
            for k, colour in enumerate(WINDOW_DOTS):
                out.append(Circle(ctx.x0 + pad + 8 + k * 26, y + pad + 4, 8, colour))
        else:
            out.append(Rect(ctx.x0, y + ctx.s(20), 6, h - 2 * ctx.s(20), ctx.ident, r=3))
            tx += 10
        for i, line in enumerate(lines):
            out.append(single(line, x=tx, y=y + pad + dots_h + i * line_h, size=size, fill=ctx.pal.code_text,
                              role="text:code", ref=f"code[{i}]", bg=(ctx.pal.code_bg,), mono=True, lh=1.55,
                              max_w=inner, container=box))
        return out

    return Section(h, place, "code_panel")


def callout(ctx: Ctx) -> Section | None:
    if not ctx.content.try_it or "try_it" in ctx.drop:
        return None
    fill = blend(ctx.ident, ctx.pal.surface, 0.14)
    pad = ctx.s(22)
    label_px = ctx.size(26, ctx.prof.min_text + 2)
    label_fill = readable(ctx.ident, ctx.pal.text, (fill,), 4.5)
    lw = M.width(TRY_IT_LABEL, label_px, 700) * M.SAFETY
    tx = ctx.x0 + pad + 10 + lw + ctx.s(18)
    body = text(ctx, ctx.content.try_it, x=tx, y=0, max_w=ctx.x1 - pad - tx, size=ctx.size(29, ctx.prof.min_body),
                fill=ctx.pal.text, role="text:try_it", ref="try_it", bg=(fill,), lh=1.32, max_lines=3)
    h = _h(body) + 2 * pad

    def place(y: float) -> list[Node]:
        box = (ctx.x0, y, ctx.w, h)
        label = text(ctx, TRY_IT_LABEL, x=ctx.x0 + pad + 10, y=0, max_w=lw + 2, size=label_px, weight=700,
                     fill=label_fill, role="text:label", ref="", bg=(fill,), lh=1.32, max_lines=1)
        first = body.line_h
        return [Rect(ctx.x0, y, ctx.w, h, fill, r=ctx.s(18)),
                Rect(ctx.x0, y + ctx.s(16), 6, h - 2 * ctx.s(16), ctx.ident, r=3),
                replace(shifted(label, y + pad + (first - label.line_h) / 2), container=box),
                replace(shifted(body, y + pad), container=box)]

    return Section(h, place, "callout")


def footer(ctx: Ctx) -> list[Node]:
    """The fixed brand footer: rule with the pillar-accent segment, handle on the left, footer text on the right."""
    foot_y = ctx.prof.height - ctx.prof.margin
    rule_y = foot_y - ctx.prof.footer + 24
    handle_fill = readable(ctx.ident, ctx.pal.text, ctx.page, 4.5)
    handle = single(ctx.content.handle, x=ctx.x0, y=0, size=34, weight=700, fill=handle_fill, role="text:brand",
                    ref="handle", bg=ctx.page)
    note_w = M.width(FOOTER_TEXT, 26) * M.SAFETY
    note = single(FOOTER_TEXT, x=ctx.x1 - note_w, y=0, size=26, fill=ctx.pal.muted, role="text:brand", ref="footer",
                  bg=ctx.page)
    return [
        Line(ctx.x0, rule_y, ctx.x1, rule_y, ctx.pal.line, width=2),
        Rect(ctx.x0, rule_y - 2, 120, 4, ctx.ident, r=2),
        shifted(handle, foot_y - 20 - handle.baseline),
        shifted(note, foot_y - 20 - note.baseline),
    ]
