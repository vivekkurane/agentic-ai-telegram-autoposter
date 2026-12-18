"""Scene -> SVG. Plain SVG only: no scripts, no images, no external references, no transforms. Every element has
explicit coordinates, so the same checks that guard Claude's SVG cards (svgcard.safety_issues) pass on this output.
"""
from __future__ import annotations

import math
from dataclasses import replace
from xml.sax.saxutils import escape, quoteattr

from .. import brand as B
from ..icons import ICONS
from . import measure as M
from .scene import Arc, Background, Circle, Icon, Line, Polygon, Rect, Scene, Text

SANS = B.FAMILIES["sans"]
MONO = B.FAMILIES["mono"]
ICON_FAMILY = B.FAMILIES["icons"]


def _n(v: float) -> str:
    return f"{v:.1f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def _opacity(o: float) -> str:
    return "" if o >= 0.999 else f' opacity="{o:.3f}"'


def _background(bg: Background, w: int, h: int) -> str:
    defs, body = [], []
    if bg.kind == "solid":
        body.append(f'<rect x="0" y="0" width="{w}" height="{h}" fill="{bg.bg}"/>')
    else:
        defs.append(f'<linearGradient id="bg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{bg.bg}"/>'
                    f'<stop offset="1" stop-color="{bg.bg2}"/></linearGradient>')
        body.append(f'<rect x="0" y="0" width="{w}" height="{h}" fill="url(#bg)"/>')
    if bg.kind == "grid":
        defs.append(f'<pattern id="pat" x="0" y="0" width="54" height="54" patternUnits="userSpaceOnUse">'
                    f'<path d="M54 0H0V54" fill="none" stroke="{bg.line}" stroke-width="1.5"/></pattern>')
        body.append(f'<rect x="0" y="0" width="{w}" height="{h}" fill="url(#pat)" opacity="{bg.pattern_opacity:.2f}"/>')
    elif bg.kind == "dots":
        defs.append(f'<pattern id="pat" x="0" y="0" width="36" height="36" patternUnits="userSpaceOnUse">'
                    f'<circle cx="18" cy="18" r="2.2" fill="{bg.line}"/></pattern>')
        body.append(f'<rect x="0" y="0" width="{w}" height="{h}" fill="url(#pat)" opacity="{bg.pattern_opacity:.2f}"/>')
    elif bg.kind == "glow":
        defs.append(f'<radialGradient id="glow" cx="0.5" cy="0.5" r="0.5"><stop offset="0" stop-color="{bg.glow}" '
                    f'stop-opacity="{bg.glow_opacity:.2f}"/><stop offset="1" stop-color="{bg.glow}" stop-opacity="0"/>'
                    f'</radialGradient>')
        body.append(f'<circle cx="{w - 140}" cy="110" r="560" fill="url(#glow)"/>')
    return ("<defs>" + "".join(defs) + "</defs>" if defs else "") + "".join(body)


def _arc(a: Arc) -> str:
    if a.a1 - a.a0 >= 359:
        return (f'<circle cx="{_n(a.cx)}" cy="{_n(a.cy)}" r="{_n(a.r)}" fill="none" stroke="{a.stroke}" '
                f'stroke-width="{_n(a.width)}"{_opacity(a.opacity)}/>')
    p0 = (a.cx + a.r * math.sin(math.radians(a.a0)), a.cy - a.r * math.cos(math.radians(a.a0)))
    p1 = (a.cx + a.r * math.sin(math.radians(a.a1)), a.cy - a.r * math.cos(math.radians(a.a1)))
    large = 1 if a.a1 - a.a0 > 180 else 0
    return (f'<path d="M{_n(p0[0])} {_n(p0[1])} A{_n(a.r)} {_n(a.r)} 0 {large} 1 {_n(p1[0])} {_n(p1[1])}" '
            f'fill="none" stroke="{a.stroke}" stroke-width="{_n(a.width)}"{_opacity(a.opacity)}/>')


def _glyph_xs(start: float, text: str, size: int, weight: int) -> str:
    """One x position per character (monospace: a fixed advance). Positioning each character on its own stops the
    font's ligatures, so `>=`, `!=`, `->` and `==` are drawn as typed, not as one joined symbol."""
    advance = M.width("x", size, weight, True)
    return " ".join(_n(round(start + i * advance, 2)) for i in range(len(text)))


def _text(t: Text) -> str:
    family = MONO if t.mono else SANS
    anchor = ' text-anchor="middle"' if t.anchor == "middle" else ""
    out = []
    for i, line in enumerate(t.lines):
        y = t.y + i * t.line_h + t.baseline
        if t.mono:  # code and numerals: place every character, always from the left edge
            left = t.x - t.widths[i] / 2 if t.anchor == "middle" else t.x
            parts, offset = [], 0
            for piece, colour in line:
                xs = _glyph_xs(left + offset, piece, t.size, t.weight)
                parts.append(f'<tspan x="{xs}" fill="{colour}">{escape(piece)}</tspan>')
                offset += M.width("x", t.size, t.weight, True) * len(piece)
            out.append(f'<text y="{_n(y)}" font-family={quoteattr(family)} font-size="{t.size}" '
                       f'font-weight="{t.weight}" fill="{line[0][1]}" xml:space="preserve">{"".join(parts)}</text>')
            continue
        if len(line) == 1:
            inner = escape(line[0][0])
            fill = line[0][1]
        else:
            fill = line[0][1]
            inner = "".join(f'<tspan fill="{colour}">{escape(piece)}</tspan>' for piece, colour in line)
        out.append(f'<text x="{_n(t.x)}" y="{_n(y)}" font-family={quoteattr(family)} font-size="{t.size}" '
                   f'font-weight="{t.weight}" fill="{fill}"{anchor} xml:space="preserve">{inner}</text>')
    for ux, uy, uw, colour in t.underlines:
        out.append(f'<rect x="{_n(ux)}" y="{_n(uy)}" width="{_n(uw)}" height="{max(4, round(t.size * 0.09))}" '
                   f'rx="2" fill="{colour}"/>')
    return "".join(out)


def _icon(ic: Icon) -> str:
    glyph = ICONS.get(ic.name, "")
    # Material Icons glyphs fill the em square above the baseline: put the baseline half an em below the centre
    return (f'<text x="{_n(ic.cx)}" y="{_n(ic.cy + ic.size / 2)}" font-family={quoteattr(ICON_FAMILY)} '
            f'font-size="{_n(ic.size)}" fill="{ic.fill}" text-anchor="middle">{escape(glyph)}</text>')


def node_svg(node) -> str:
    if isinstance(node, Rect):
        stroke = f' stroke="{node.stroke}" stroke-width="{_n(node.stroke_w)}"' if node.stroke else ""
        return (f'<rect x="{_n(node.x)}" y="{_n(node.y)}" width="{_n(node.w)}" height="{_n(node.h)}" '
                f'rx="{_n(node.r)}" fill="{node.fill}"{stroke}{_opacity(node.opacity)}/>')
    if isinstance(node, Circle):
        stroke = f' stroke="{node.stroke}" stroke-width="{_n(node.stroke_w)}"' if node.stroke else ""
        return (f'<circle cx="{_n(node.cx)}" cy="{_n(node.cy)}" r="{_n(node.r)}" fill="{node.fill}"{stroke}'
                f'{_opacity(node.opacity)}/>')
    if isinstance(node, Line):
        dash = f' stroke-dasharray="{node.dash}"' if node.dash else ""
        return (f'<line x1="{_n(node.x1)}" y1="{_n(node.y1)}" x2="{_n(node.x2)}" y2="{_n(node.y2)}" '
                f'stroke="{node.stroke}" stroke-width="{_n(node.width)}" stroke-linecap="round"{dash}'
                f'{_opacity(node.opacity)}/>')
    if isinstance(node, Polygon):
        pts = " ".join(f"{_n(x)},{_n(y)}" for x, y in node.points)
        return f'<polygon points="{pts}" fill="{node.fill}"{_opacity(node.opacity)}/>'
    if isinstance(node, Arc):
        return _arc(node)
    if isinstance(node, Text):
        return _text(node)
    if isinstance(node, Icon):
        return _icon(node)
    raise TypeError(f"unknown node {type(node).__name__}")


def to_svg(scene: Scene, *, text_only: bool = False) -> str:
    """The scene as an SVG document. `text_only` draws just the text and icons on a transparent canvas (used by the
    raster check that compares where ink lands with where the layout put the text)."""
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{scene.width}" height="{scene.height}" '
             f'viewBox="0 0 {scene.width} {scene.height}">']
    if not text_only:
        parts.append(_background(scene.background, scene.width, scene.height))
    for node in scene.nodes:
        if text_only and not isinstance(node, (Text, Icon)):
            continue
        if text_only and isinstance(node, Text) and node.underlines:
            node = replace(node, underlines=())
        parts.append(node_svg(node))
    parts.append("</svg>")
    return "".join(parts)
