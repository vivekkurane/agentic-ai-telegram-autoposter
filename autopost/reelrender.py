"""Frames for a reel: animated scenes drawn as SVG and turned into PNG by resvg.

Style: light dotted background (one dark scene for contrast), a progress tracker (1/N) at the top, a white repo
card, a counting number, short point rows, a typed terminal command, and word-by-word captions at the bottom.
Everything is drawn from a plain spec (see reelscript.py), so no model-written markup is ever rendered.
"""
from __future__ import annotations

import io
import os
import random
from dataclasses import dataclass, field
from functools import lru_cache
from xml.sax.saxutils import escape

from PIL import Image, ImageDraw, ImageFont

from . import brand as B
from .card import FONT_DIR, drawable_text
from .reelvoice import Word

W, H = 1080, 1920
FPS = 30

_FF = B.FONT_FILES
SANS, SANS_BOLD, MONO = _FF["sans_regular"], _FF["sans_bold"], _FF["mono_regular"]
FONT_FILES = (_FF["sans_variable"], _FF["mono_variable"])
SANS_FAMILY, MONO_FAMILY = B.FAMILIES["sans"], B.FAMILIES["mono"]

# The reel's own look (light dotted theme, one dark scene); values live in brand.json under "reel".
LIGHT = B.reel_theme("light")
DARK = B.reel_theme("dark")
_RC = B.REEL_COLORS_MAP
BLUE, ORANGE, GREEN, RED = _RC["blue"], _RC["orange"], _RC["green"], _RC["red"]
TERMINAL = _RC["terminal"]
TERMINAL_TEXT, SHADOW, WHITE, CARD_INK = _RC["terminal_text"], _RC["shadow"], _RC["white"], _RC["card_ink"]
SLOT_LIGHT, SLOT_DARK, BADGE_LIGHT, BADGE_DARK = _RC["slot_light"], _RC["slot_dark"], _RC["badge_light"], _RC["badge_dark"]
STAR, PLANE = _RC["star"], _RC["plane"]
WINDOW_DOTS = B.REEL["window_dots"]


def ease_out(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 1 - (1 - x) ** 3


def pop(x: float) -> float:
    """Ease out with a small overshoot, for things that spring in."""
    x = min(max(x, 0.0), 1.0)
    c = 1.70158
    return 1 + (c + 1) * (x - 1) ** 3 + c * (x - 1) ** 2


def prog(t: float, start: float, dur: float = 0.45) -> float:
    return min(max((t - start) / dur, 0.0), 1.0)


@lru_cache(maxsize=64)
def _font(name: str, size: int):
    return ImageFont.truetype(os.path.join(FONT_DIR, name), size)


def text_width(text: str, size: int, bold: bool = False, mono: bool = False) -> float:
    return _font(MONO if mono else SANS_BOLD if bold else SANS, size).getlength(text)


def wrap(text: str, size: int, max_width: float, *, bold: bool = False, mono: bool = False, max_lines: int = 99) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if current and text_width(trial, size, bold, mono) > max_width:
            lines.append(current)
            current = word
        else:
            current = trial
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and text_width(lines[-1] + "…", size, bold, mono) > max_width:
            lines[-1] = lines[-1].rsplit(" ", 1)[0] if " " in lines[-1] else lines[-1][:-1]
        lines[-1] += "…"
    return lines


def fit(text: str, size: int, max_width: float, *, bold: bool = False, mono: bool = False) -> str:
    """One line that fits: the text itself, or cut by characters with an ellipsis (for names with no spaces)."""
    if text_width(text, size, bold, mono) <= max_width:
        return text
    while text and text_width(text + "…", size, bold, mono) > max_width:
        text = text[:-1]
    return text.rstrip(" -_/.") + "…"


@lru_cache(maxsize=2)
def background(dark: bool) -> Image.Image:
    theme = DARK if dark else LIGHT
    image = Image.new("RGB", (W, H), theme["bg"])
    draw = ImageDraw.Draw(image)
    rng = random.Random(7)
    cell = 36
    for gx in range(W // cell + 1):
        for gy in range(H // cell + 1):
            if rng.random() < 0.07:
                draw.rectangle((gx * cell, gy * cell, gx * cell + cell - 4, gy * cell + cell - 4), fill=theme["dots"])
    return image


# ----- SVG helpers ---------------------------------------------------------------------------------------------------

def _t(x, y, text, size, fill, *, bold=False, mono=False, anchor="start", opacity=1.0, extra="") -> str:
    family = MONO_FAMILY if mono else SANS_FAMILY
    weight = 700 if bold else 400
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-family="{family}" font-size="{size}" font-weight="{weight}" fill="{fill}" '
        f'text-anchor="{anchor}" opacity="{opacity:.3f}" {extra}>{escape(drawable_text(text))}</text>'
    )


def _rect(x, y, w, h, r, fill, *, stroke=None, shadow=False, opacity=1.0) -> str:
    """A rounded rectangle; `shadow` adds a soft shadow made of stacked translucent rectangles (blur filters are slow)."""
    out = ""
    if shadow:
        for grow, dy, alpha in ((14, 18, 0.025), (9, 13, 0.035), (4, 8, 0.045)):
            out += (
                f'<rect x="{x - grow:.1f}" y="{y - grow + dy:.1f}" width="{w + 2 * grow:.1f}" height="{h + 2 * grow:.1f}" '
                f'rx="{r + grow}" fill="{SHADOW}" opacity="{alpha * opacity:.3f}"/>'
            )
    st = f' stroke="{stroke}" stroke-width="2"' if stroke else ""
    return out + f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{r}" fill="{fill}"{st} opacity="{opacity:.3f}"/>'


def _group(inner: str, dx=0.0, dy=0.0, scale=1.0, opacity=1.0, cx=0.0, cy=0.0) -> str:
    if opacity <= 0.001:
        return ""
    tf = f"translate({dx + cx:.1f},{dy + cy:.1f}) scale({scale:.4f}) translate({-cx:.1f},{-cy:.1f})"
    return f'<g transform="{tf}" opacity="{opacity:.3f}">{inner}</g>'


def _star(x, y, size, fill) -> str:
    import math

    pts = []
    for i in range(10):
        radius = size if i % 2 == 0 else size * 0.45
        angle = -math.pi / 2 + i * math.pi / 5
        pts.append(f"{x + radius * math.cos(angle):.1f},{y + radius * math.sin(angle):.1f}")
    return f'<polygon points="{" ".join(pts)}" fill="{fill}"/>'


def _plane(x, y, size, fill) -> str:
    s = size
    return f'<polygon points="{x},{y + s * 0.45} {x + s},{y} {x + s * 0.62},{y + s} {x + s * 0.42},{y + s * 0.62}" fill="{fill}"/>'


def _check(x, y, size, colour) -> str:
    return (
        f'<polyline points="{x},{y} {x + size * 0.38},{y + size * 0.4} {x + size},{y - size * 0.45}" fill="none" '
        f'stroke="{colour}" stroke-width="{max(4, size * 0.2):.1f}" stroke-linecap="round" stroke-linejoin="round"/>'
    )


DEFS = ""


# ----- layout ----------------------------------------------------------------------------------------------------------
# Instagram draws its own interface over a reel: roughly the top 250 px (header), the bottom 420-460 px (name, caption,
# audio) and a strip on the right (buttons). Everything that must be read stays inside this box.
SAFE_TOP, SAFE_BOTTOM = 270, 1460
MARGIN = 100
CW = W - 2 * MARGIN  # content width
TRACKER_Y = SAFE_TOP + 10
CAPTION_Y = SAFE_BOTTOM - 46  # text baseline; the chip spans y-84 .. y+44
CONTENT_TOP = 400
CONTENT_BOTTOM = CAPTION_Y - 84 - 30


# ----- tracker and captions ------------------------------------------------------------------------------------------

def tracker(theme: dict, labels: list[str], done: list[float], count_text: str, y: float = TRACKER_Y) -> str:
    """The row of N slots with the k/N label. done[i] is 0..1: how far slot i has turned from '?' into its item."""
    size, gap = 76, 16
    label_w = 150
    total = len(labels) * size + (len(labels) - 1) * gap + 24 + label_w
    x0 = (W - total) / 2
    out = []
    for i, label in enumerate(labels):
        x = x0 + i * (size + gap)
        d = done[i]
        if d < 0.5:
            out.append(_rect(x, y, size, size, 16, SLOT_LIGHT if theme is LIGHT else SLOT_DARK))
            out.append(_t(x + size / 2, y + 52, "?", 46, ORANGE, bold=True, anchor="middle"))
        scale = 1.0 + 0.18 * (1 - abs(2 * d - 1)) if 0 < d < 1 else 1.0
        if d >= 0.5:
            card = _rect(x, y, size, size, 16, WHITE, stroke=theme["line"], shadow=True)
            card += _t(x + size / 2, y + 52, label[:1].upper(), 40, CARD_INK, bold=True, anchor="middle")
            card += f'<circle cx="{x + size - 6}" cy="{y + 6}" r="9" fill="{GREEN}"/>'
            out.append(_group(card, scale=scale, cx=x + size / 2, cy=y + size / 2))
    tx = x0 + len(labels) * (size + gap) + 8
    current, _, total_n = count_text.partition("/")
    out.append(_t(tx, y + 58, current, 60, theme["ink"], bold=True))
    out.append(_t(tx + text_width(current, 60, bold=True), y + 58, "/" + total_n, 60, BLUE, bold=False))
    return "".join(out)


def caption_chunks(words: list[Word], max_chars: int = 20, max_words: int = 4) -> list[list[Word]]:
    chunks: list[list[Word]] = []
    current: list[Word] = []
    for word in words:
        current.append(word)
        text = " ".join(w.text for w in current)
        if len(text) >= max_chars or len(current) >= max_words or word.text[-1:] in ".,?!;:":
            chunks.append(current)
            current = []
    if current:
        chunks.append(current)
    # a one-word tail reads badly on its own: join it to the chunk before when it fits
    if len(chunks) > 1 and len(chunks[-1]) == 1 and len(" ".join(w.text for w in chunks[-2] + chunks[-1])) <= max_chars + 4:
        tail = chunks.pop()
        chunks[-1] = chunks[-1] + tail
    return chunks


def caption(theme: dict, chunks: list[list[Word]], t: float, y: float = CAPTION_Y) -> str:
    """The caption chip for time t (seconds into the scene): spoken words dark, upcoming words grey."""
    shown = None
    for chunk in chunks:
        if t >= chunk[0].start - 0.05:
            shown = chunk
    if shown is None:
        return ""
    size = 64
    while size > 40 and sum(text_width(w.text, size, bold=True) for w in shown) + text_width(" ", size, bold=True) * (len(shown) - 1) > CW - 84:
        size -= 4
    space = text_width(" ", size, bold=True)
    widths = [text_width(w.text, size, bold=True) for w in shown]
    total = sum(widths) + space * (len(shown) - 1)
    chip_w = total + 84
    x0 = (W - total) / 2
    out = [_rect((W - chip_w) / 2, y - 84, chip_w, 128, 30, theme["chip"], shadow=True)]
    x = x0
    for word, width in zip(shown, widths):
        colour = theme["spoken"] if t >= word.start - 0.02 else theme["unspoken"]
        out.append(_t(x, y, word.text, size, colour, bold=True))
        x += width + space
    return "".join(out)


# ----- scenes --------------------------------------------------------------------------------------------------------

@dataclass
class Scene:
    kind: str  # intro | item | outro
    start: float
    duration: float
    words: list[Word]  # word times relative to the scene start
    data: dict = field(default_factory=dict)
    dark: bool = False


def _count(value: int, p: float) -> str:
    return f"{int(round(value * ease_out(p))):,}"


def _repo_card(item: dict, theme: dict, y: float, t: float) -> tuple[str, float]:
    """The white repository card; returns (svg, bottom y)."""
    x, w, pad = MARGIN, CW, 38
    desc = wrap(item.get("description", ""), 31, w - 2 * pad, max_lines=2)
    name_size = 66 if text_width(item["name"], 66, bold=True) < w - 2 * pad else 52
    meta = item.get("stars") is not None or item.get("license") or item.get("language")
    h = pad + 46 + 22 + 74 + 16 + 42 * len(desc) + (26 + 44 if meta else 10) + pad - 6
    owner = item.get("owner") or ""
    out = [_rect(x, y, w, h, 30, theme["card"], stroke=theme["line"], shadow=True)]
    cy = y + pad + 22
    out.append(f'<circle cx="{x + pad + 22}" cy="{cy}" r="22" fill="{BADGE_LIGHT if theme is LIGHT else BADGE_DARK}"/>')
    out.append(_t(x + pad + 22, cy + 11, (owner or item["name"])[:1].upper(), 30, BLUE, bold=True, anchor="middle"))
    if owner:
        out.append(_t(x + pad + 58, cy + 10, owner + " /", 28, BLUE, mono=True))
    out.append(_t(x + w - pad, cy + 8, item.get("label", "Public"), 24, theme["muted"], anchor="end"))
    ny = y + pad + 46 + 22 + 56
    out.append(_t(x + pad, ny, item["name"], name_size, theme["ink"], bold=True))
    nw = text_width(item["name"], name_size, bold=True)
    out.append(f'<rect x="{x + pad}" y="{ny + 10}" width="{nw:.1f}" height="3" fill="{theme["ink"]}"/>')
    dy = ny + 16 + 36
    for line in desc:
        out.append(_t(x + pad, dy, line, 31, theme["muted"]))
        dy += 42
    sy = dy + 26
    sx = x + pad
    if item.get("stars") is not None:
        out.append(_star(sx + 14, sy - 12, 15, STAR))
        out.append(_t(sx + 38, sy, f'{item["stars"]:,}', 29, theme["ink"], bold=True))
        sx += 38 + text_width(f'{item["stars"]:,}', 29, bold=True) + 40
    for key in ("license", "language"):
        if item.get(key):
            if key == "language":
                out.append(f'<circle cx="{sx + 8}" cy="{sy - 10}" r="8" fill="{BLUE}"/>')
                sx += 24
            out.append(_t(sx, sy, item[key], 27, theme["muted"]))
            sx += text_width(item[key], 27) + 36
    return "".join(out), y + h


def _points(points: list[str], theme: dict, y: float, t: float, t0: float, step: float) -> tuple[str, float]:
    out = []
    for i, point in enumerate(points):
        lines = wrap(point, 32, CW - 150, max_lines=2)
        h = 50 + 42 * len(lines)
        p = ease_out(prog(t, t0 + i * step, 0.35))
        row = _rect(MARGIN, y, CW, h, 24, theme["card"], stroke=theme["line"], shadow=True)
        row += f'<circle cx="{MARGIN + 56}" cy="{y + h / 2}" r="22" fill="{GREEN}"/>' + _check(MARGIN + 46, y + h / 2 + 2, 20, WHITE)
        for j, line in enumerate(lines):
            row += _t(MARGIN + 100, y + 25 + 36 + 42 * j, line, 32, theme["ink"])
        out.append(_group(row, dy=(1 - p) * 40, opacity=p))
        y += h + 22
    return "".join(out), y


def _terminal(command: str, y: float, t: float, t0: float) -> tuple[str, float]:
    lines = wrap(command, 30, CW - 120, mono=True, max_lines=2)
    h = 96 + 44 * len(lines)
    p = ease_out(prog(t, t0, 0.35))
    typed_total = sum(len(line) for line in lines)
    typed = int(typed_total * min(max((t - t0 - 0.3) / 0.9, 0), 1))
    body = _rect(MARGIN, y, CW, h, 26, TERMINAL, shadow=True)
    for i, colour in enumerate(WINDOW_DOTS):
        body += f'<circle cx="{MARGIN + 40 + i * 30}" cy="{y + 34}" r="8" fill="{colour}"/>'
    left = typed
    for j, line in enumerate(lines):
        part = line[: max(0, min(len(line), left))]
        left -= len(line)
        prefix = "$ " if j == 0 else "  "
        body += _t(MARGIN + 40, y + 96 + 44 * j - 4, prefix + part, 30, TERMINAL_TEXT, mono=True, extra='xml:space="preserve"')
    return _group(body, dy=(1 - p) * 50, opacity=p), y + h


def _takeaway(text: str, theme: dict, y: float, t: float, fade: float = 1.0) -> str:
    """The idea to remember as big on-screen text (used when there is no star count)."""
    size = 96
    lines = wrap(text, size, CW, bold=True)
    while len(lines) > 3 and size > 60:
        size -= 6
        lines = wrap(text, size, CW, bold=True)
    lines = lines[:3]
    inner = _t(W / 2, y + 36, "THE TAKEAWAY", 28, BLUE, bold=True, anchor="middle", extra='letter-spacing="4"')
    for i, line in enumerate(lines):
        inner += _t(W / 2, y + 36 + 40 + size * (i + 0.85) * 1.1, line, size, theme["ink"], bold=True, anchor="middle")
    p = ease_out(prog(t, 0.5, 0.4))
    return _group(inner, dy=(1 - p) * 40, opacity=p * fade)


def item_switch(item: dict, duration: float) -> float:
    """When the stage under the card swaps from the big number or takeaway (beat 1) to the points and command (beat 2).

    Two beats keep everything inside the safe area and give the eye something new every few seconds.
    """
    if item.get("stars") is None and not item.get("takeaway"):
        return 0.8
    tail = 0.35 * len(item.get("points", [])) + (1.8 if item.get("command") else 0.8)
    return max(1.8, min(max(2.2, duration * 0.42), duration - tail))


def item_scene(scene: Scene, t: float, theme: dict) -> str:
    item = scene.data
    out = []
    card, bottom = _repo_card(item, theme, CONTENT_TOP, t)
    p = ease_out(prog(t, 0.0, 0.4))
    out.append(_group(card, dy=(1 - p) * 60, opacity=p))
    stage = bottom + 30
    switch = item_switch(item, scene.duration)
    fade = 1 - prog(t, switch - 0.25, 0.25)
    if item.get("stars") is not None:
        big = _t(W / 2, stage + 150, _count(item["stars"], prog(t, 0.5, 0.8)), 170, theme["ink"], bold=True, anchor="middle")
        big += _t(W / 2, stage + 228, "GitHub stars", 34, theme["muted"], anchor="middle")
        enter = ease_out(prog(t, 0.5, 0.3))
        out.append(_group(big, dy=(1 - enter) * 40, opacity=enter * fade))
    elif item.get("takeaway"):
        out.append(_takeaway(item["takeaway"], theme, stage, t, fade))
    points = item.get("points", [])
    pts, y = _points(points, theme, stage, t, switch, 0.35)
    out.append(pts)
    if item.get("command"):
        term, y = _terminal(item["command"], y + 6, t, switch + 0.35 * len(points) + 0.1)
        out.append(term)
    return "".join(out)


def intro_scene(scene: Scene, t: float, theme: dict) -> str:
    """The hook: the title is readable on the very first frame, for viewers with the sound off."""
    data = scene.data
    out = []
    top = CONTENT_TOP
    chip = _rect(W / 2 - 150, top, 300, 100, 26, WHITE, stroke=theme["line"], shadow=True)
    chip += _t(W / 2 - 100, top + 68, "AI", 44, BLUE, bold=True, anchor="middle")
    chip += f'<circle cx="{W / 2 - 38}" cy="{top + 50}" r="5" fill="{BLUE}"/><circle cx="{W / 2 - 14}" cy="{top + 50}" r="5" fill="{BLUE}" opacity="0.6"/>'
    chip += f'<circle cx="{W / 2 + 10}" cy="{top + 50}" r="5" fill="{BLUE}" opacity="0.3"/>' + _plane(W / 2 + 62, top + 28, 46, PLANE)
    out.append(chip)
    lines = data["title_lines"]
    size = 112
    while size > 60 and max(text_width(line, size, bold=True) for line in lines) > CW:
        size -= 4
    y = top + 280
    for i, line in enumerate(lines):
        p = ease_out(prog(t, -0.3 + i * 0.12, 0.4))  # already most of the way in at t = 0
        colour = BLUE if i == len(lines) - 1 and len(lines) > 1 else theme["ink"]
        out.append(_group(_t(W / 2, y, line, size, colour, bold=True, anchor="middle"), dy=(1 - p) * 30, opacity=p))
        y += size * 1.18
    n = data["count"]
    box, gap = 150, 22
    total = n * box + (n - 1) * gap
    x0 = (W - total) / 2
    by = max(y + 40, 1010)
    for i in range(n):
        p = pop(prog(t, 0.25 + i * 0.12, 0.4))
        x = x0 + i * (box + gap)
        sq = _rect(x, by, box, box, 28, SLOT_LIGHT, shadow=True) + _t(x + box / 2, by + 106, str(i + 1), 84, WHITE, bold=True, anchor="middle")
        out.append(_group(sq, scale=max(p, 0.001), opacity=min(p * 2, 1), cx=x + box / 2, cy=by + box / 2))
    if data.get("sub"):
        out.append(_t(W / 2, by + box + 80, data["sub"], 30, theme["muted"], anchor="middle", mono=True))
    return "".join(out)


def outro_scene(scene: Scene, t: float, theme: dict) -> str:
    data = scene.data
    out = []
    size = 92
    while size > 52 and text_width(data["cta_title"], size, bold=True) > CW:
        size -= 4
    p = ease_out(prog(t, 0.0, 0.35))
    out.append(_group(_t(W / 2, CONTENT_TOP + 110, data["cta_title"], size, theme["ink"], bold=True, anchor="middle"), dy=(1 - p) * 40, opacity=p))
    p = ease_out(prog(t, 0.15, 0.35))
    out.append(_group(_t(W / 2, CONTENT_TOP + 190, data["cta_sub"], 38, theme["muted"], anchor="middle"), dy=(1 - p) * 30, opacity=p))
    p = pop(prog(t, 0.3, 0.45))
    pill_y = CONTENT_TOP + 250
    pill = _rect(W / 2 - 330, pill_y, 660, 120, 60, BLUE, shadow=True) + _t(W / 2, pill_y + 78, data["handle"], 52, WHITE, bold=True, anchor="middle")
    out.append(_group(pill, scale=max(p, 0.001), opacity=min(p * 2, 1), cx=W / 2, cy=pill_y + 60))
    names = data["recap"]
    y = pill_y + 180
    step = min(112, (CONTENT_BOTTOM - y) / max(len(names), 1))
    h = step - 20
    for i, name in enumerate(names):
        rp = ease_out(prog(t, 0.5 + i * 0.15, 0.35))
        row = _rect(MARGIN + 20, y, CW - 40, h, 22, theme["card"], stroke=theme["line"], shadow=True)
        row += f'<circle cx="{MARGIN + 72}" cy="{y + h / 2}" r="{min(22, h / 2 - 8):.1f}" fill="{GREEN}"/>' + _check(MARGIN + 62, y + h / 2 + 2, 18, WHITE)
        fsize = 34 if h >= 90 else 28
        row += _t(MARGIN + 120, y + h / 2 + 12, fit(name, fsize, CW - 40 - 150, mono=True), fsize, theme["ink"], mono=True)
        out.append(_group(row, dy=(1 - rp) * 40, opacity=rp))
        y += step
    return "".join(out)


SCENES = {"intro": intro_scene, "item": item_scene, "outro": outro_scene}


# ----- frame ---------------------------------------------------------------------------------------------------------

def frame_svg(scene: Scene, t: float, labels: list[str], item_index: int | None, chunks: list[list[Word]]) -> str:
    theme = DARK if scene.dark else LIGHT
    n = len(labels)
    done = []
    for i in range(n):
        if item_index is None:  # intro: nothing yet; outro: everything
            d = 1.0 if scene.kind == "outro" else 0.0
        elif i < item_index:
            d = 1.0
        elif i == item_index:
            d = prog(t, 0.25, 0.4)
        else:
            d = 0.0
        done.append(d)
    count = sum(1 for d in done if d >= 0.5)
    body = SCENES[scene.kind](scene, t, theme)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">{DEFS}'
        f"{tracker(theme, labels, done, f'{count}/{n}')}{body}{caption(theme, chunks, t)}</svg>"
    )


def render_frame(svg: str, dark: bool) -> bytes:
    """One frame as raw RGB bytes."""
    import resvg_py

    fonts = [os.path.join(FONT_DIR, name) for name in FONT_FILES]
    png = bytes(resvg_py.svg_to_bytes(svg_string=svg, font_files=fonts, skip_system_fonts=True, width=W, height=H))
    layer = Image.open(io.BytesIO(png)).convert("RGBA")
    base = background(dark).copy()
    base.paste(layer, (0, 0), layer)
    return base.tobytes()


# ----- cover ---------------------------------------------------------------------------------------------------------
# The profile grid shows only the middle of a cover (a 3:4 crop, and 4:5 in the feed), so the title and the item names
# stay between these lines; the area above and below is background only.
COVER_TOP, COVER_BOTTOM = 330, 1560


def cover_svg(spec: dict) -> str:
    """A still cover for the reel: the title, the items it covers and the handle, inside the grid-safe middle."""
    theme = LIGHT
    out = []
    top = COVER_TOP
    chip = _rect(W / 2 - 150, top, 300, 100, 26, WHITE, stroke=theme["line"], shadow=True)
    chip += _t(W / 2 - 100, top + 68, "AI", 44, BLUE, bold=True, anchor="middle")
    chip += f'<circle cx="{W / 2 - 38}" cy="{top + 50}" r="5" fill="{BLUE}"/><circle cx="{W / 2 - 14}" cy="{top + 50}" r="5" fill="{BLUE}" opacity="0.6"/>'
    chip += f'<circle cx="{W / 2 + 10}" cy="{top + 50}" r="5" fill="{BLUE}" opacity="0.3"/>' + _plane(W / 2 + 62, top + 28, 46, PLANE)
    out.append(chip)

    lines = spec["title_lines"]
    size = 132
    while size > 64 and max(text_width(line, size, bold=True) for line in lines) > CW:
        size -= 4
    y = top + 100 + 60 + size * 0.85
    for i, line in enumerate(lines):
        colour = BLUE if i == len(lines) - 1 and len(lines) > 1 else theme["ink"]
        out.append(_t(W / 2, y, line, size, colour, bold=True, anchor="middle"))
        y += size * 1.16
    y -= size * 0.6  # from the last baseline to just under the title

    pill_h = 110
    pill_y = COVER_BOTTOM - pill_h
    names = [item["name"] for item in spec["items"]]
    rows_bottom = pill_y - 50
    step = min(136, (rows_bottom - y) / max(len(names), 1))
    h = step - 22
    y += (rows_bottom - y - step * len(names)) / 2  # centre the rows between the title and the handle
    font = 46 if h >= 96 else 36 if h >= 70 else 30
    for i, name in enumerate(names):
        row = _rect(MARGIN, y, CW, h, 26, theme["card"], stroke=theme["line"], shadow=True)
        box = h - 28
        row += _rect(MARGIN + 14, y + 14, box, box, 16, SLOT_LIGHT)
        row += _t(MARGIN + 14 + box / 2, y + h / 2 + font * 0.36, str(i + 1), font, WHITE, bold=True, anchor="middle")
        label = fit(name, font, CW - box - 80, bold=True)
        row += _t(MARGIN + box + 44, y + h / 2 + font * 0.36, label, font, theme["ink"], bold=True)
        out.append(row)
        y += step
    out.append(_rect(W / 2 - 330, pill_y, 660, pill_h, 55, BLUE, shadow=True))
    out.append(_t(W / 2, pill_y + 72, spec["handle"], 50, WHITE, bold=True, anchor="middle"))
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">{"".join(out)}</svg>'


def cover_png(spec: dict) -> bytes:
    """The cover as a 1080x1920 PNG."""
    raw = render_frame(cover_svg(spec), False)
    buffer = io.BytesIO()
    Image.frombytes("RGB", (W, H), raw).save(buffer, "PNG", optimize=True)
    return buffer.getvalue()
