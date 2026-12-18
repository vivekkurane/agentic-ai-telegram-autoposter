"""Visual QA: deterministic checks on the Scene (before drawing), on the SVG and on the PNG (after drawing).

A "block" issue means the design is not used (the engine tries another variant, scale or archetype). A "warn" issue
is logged with the design. What these checks cannot judge (balance, hierarchy, whether it looks premium, whether a
diagram's meaning is right) needs a vision review, planned as advisory-only in a later phase.
"""
from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from ..icons import ICONS
from . import measure as M
from .components import FOOTER_TEXT, TRY_IT_LABEL
from .palettes import contrast
from .profiles import Profile
from .scene import Scene, Text
from .spec import Content

TOL = 1.0  # px tolerance for box tests (sub-pixel rounding)
INK_PAD = 4  # px around a text line or icon where its ink may land
MAX_PNG_BYTES = 10 * 1024 * 1024  # Telegram's photo limit
FIXED_TEXT = {TRY_IT_LABEL} | {str(i) for i in range(1, 10)} | {f"{i:02d}" for i in range(1, 10)}


@dataclass(frozen=True)
class Issue:
    code: str
    severity: str  # "block" | "warn"
    detail: str

    def __str__(self) -> str:
        return f"{self.code}: {self.detail}"


def _inside(box, outer, tol: float = TOL) -> bool:
    x, y, w, h = box
    ox, oy, ow, oh = outer
    return x >= ox - tol and y >= oy - tol and x + w <= ox + ow + tol and y + h <= oy + oh + tol


def _overlap(a, b) -> float:
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return w * h if w > TOL and h > TOL else 0.0


def _min_size(t: Text, prof: Profile) -> int:
    if t.role == "text:code":
        return prof.min_code
    if t.role in ("text:body", "text:subtitle", "text:try_it"):
        return prof.min_body
    if t.role == "text:flow":
        return prof.min_diagram
    return prof.min_text


def _large(t: Text) -> bool:
    """WCAG 'large text': 24px+ regular-ish or 18.66px+ bold; we use 32px, or 24px at weight 600+."""
    return t.size >= 32 or (t.size >= 24 and t.weight >= 600)


def check_scene(scene: Scene, prof: Profile, content: Content, *, optional: dict[str, str] | None = None) -> list[Issue]:
    """All Scene checks. `optional` is the optional text the design chose to draw (flow labels, "Try it")."""
    issues: list[Issue] = []
    add = lambda code, detail, sev="block": issues.append(Issue(code, sev, detail))  # noqa: E731

    if (scene.width, scene.height) != (prof.width, prof.height):
        add("dimensions", f"{scene.width}x{scene.height}, expected {prof.width}x{prof.height}")
    canvas = (0, 0, prof.width, prof.height)
    left, top, right, bottom = prof.safe
    safe = (left, top, right - left, bottom - top)

    texts, icons = scene.texts(), scene.icons()
    for t in texts:
        label = t.ref or t.role
        if t.size < _min_size(t, prof):
            add("min_font", f"{label} is {t.size}px, minimum {_min_size(t, prof)}px")
        for i, line in enumerate(t.plain_lines):
            if M.width(line, t.size, t.weight, t.mono) * M.SAFETY > t.max_w + TOL:
                add("overflow", f"{label} line {i + 1} is wider than its box")
        if not _inside(t.box, canvas):
            add("clipped", f"{label} goes past the canvas edge")
        elif not _inside(t.box, safe):
            add("safe_area", f"{label} is outside the safe margins")
        if t.container is not None and not _inside(t.box, t.container):
            add("container", f"{label} spills out of its panel")
        need = 3.0 if _large(t) else 4.5
        for line in t.lines:
            for _, colour in line:
                worst = min(contrast(colour, bg) for bg in t.bg)
                if worst < need:
                    add("contrast", f"{label} contrast {worst:.2f}:1, needs {need}:1")
                    break
        missing = M.missing_glyphs(t.text, t.mono)
        if missing:
            add("glyph", f"{label} has characters the font cannot draw: {missing!r}")

    for ic in icons:
        if ic.name not in ICONS:
            add("missing_icon", f"icon '{ic.name}' is not in icons.ICONS")
        if not _inside(ic.box, safe):
            add("safe_area", f"icon '{ic.name}' is outside the safe margins")
        if ic.container is not None and not _inside(ic.box, ic.container):
            add("container", f"icon '{ic.name}' spills out of its panel")
        if ic.bg and min(contrast(ic.fill, bg) for bg in ic.bg) < 3.0:
            add("contrast", f"icon '{ic.name}' contrast below 3:1")

    boxes = []  # (owner, box, label) for every text line and icon
    for n, t in enumerate(texts):
        boxes += [(("t", n), t.line_box(i), t.ref or t.role) for i in range(len(t.lines))]
    boxes += [(("i", n), ic.box, ic.name) for n, ic in enumerate(icons)]
    for a in range(len(boxes)):
        for b in range(a + 1, len(boxes)):
            if boxes[a][0] != boxes[b][0] and _overlap(boxes[a][1], boxes[b][1]) > 0:
                add("overlap", f"{boxes[a][2]} overlaps {boxes[b][2]}")

    # Completeness: every required text once, exactly as approved; no other words.
    expected = dict(content.required())
    expected.update(optional or {})
    seen: dict[str, list[str]] = {}
    for t in texts:
        if t.ref:
            seen.setdefault(t.ref, []).append(t.text)
        elif t.text not in FIXED_TEXT:
            add("unexpected_text", f"text {t.text!r} is not from the post")
    for ref, value in expected.items():
        drawn = seen.get(ref, [])
        if not drawn:
            add("incomplete", f"{ref} is missing")
        elif len(drawn) > 1:
            add("duplicate", f"{ref} is drawn {len(drawn)} times")
        elif " ".join(drawn[0].split()) != " ".join(value.split()):
            add("text_mismatch", f"{ref} differs from the approved text")
    for ref in seen:
        if ref not in expected and ref not in ("handle", "footer"):
            add("unexpected_text", f"{ref} is drawn but was not asked for")

    # Brand anchors.
    if seen.get("handle") != [content.handle]:
        add("brand", "the channel handle is missing or wrong")
    if seen.get("footer") != [FOOTER_TEXT]:
        add("brand", "the footer text is missing or wrong")
    return issues


def check_svg(svg: str, prof: Profile) -> list[Issue]:
    from ..svgcard import safety_issues

    try:
        root = ET.fromstring(svg)
    except ET.ParseError as exc:
        return [Issue("invalid_svg", "block", f"not valid XML ({exc})")]
    if root.tag.rsplit("}", 1)[-1] != "svg":
        return [Issue("invalid_svg", "block", "the root element is not <svg>")]
    issues = []
    if root.get("width") != str(prof.width) or root.get("height") != str(prof.height):
        issues.append(Issue("dimensions", "block", "SVG size does not match the profile"))
    issues += [Issue("unsafe_svg", "block", text) for text in safety_issues(root, svg)]
    return issues


def check_png(png: bytes, scene: Scene, prof: Profile, ink_png: bytes | None = None) -> list[Issue]:
    """Size, not blank, file size, and (with `ink_png`, the text-only render) that no ink lands outside the
    boxes the layout gave the text and icons: this catches any drift between measuring and drawing."""
    from PIL import Image, ImageChops, ImageDraw, ImageStat

    issues: list[Issue] = []
    image = Image.open(io.BytesIO(png))
    if image.size != (prof.width, prof.height):
        issues.append(Issue("dimensions", "block", f"PNG is {image.size}, expected {prof.width}x{prof.height}"))
    if max(ImageStat.Stat(image.convert("L")).stddev) < 2:
        issues.append(Issue("blank", "block", "the image is blank"))
    if len(png) > MAX_PNG_BYTES:
        issues.append(Issue("file_size", "block", f"PNG is {len(png)} bytes"))
    if ink_png is not None:
        alpha = Image.open(io.BytesIO(ink_png)).convert("RGBA").getchannel("A").point(lambda v: 255 if v > 48 else 0)
        allowed = Image.new("L", alpha.size, 0)
        draw = ImageDraw.Draw(allowed)
        for t in scene.texts():
            for i in range(len(t.lines)):
                x, y, w, h = t.line_box(i)
                draw.rectangle((x - INK_PAD, y - INK_PAD, x + w + INK_PAD, y + h + INK_PAD), fill=255)
        for ic in scene.icons():
            x, y, w, h = ic.box
            draw.rectangle((x - INK_PAD, y - INK_PAD, x + w + INK_PAD, y + h + INK_PAD), fill=255)
        stray = ImageChops.subtract(alpha, allowed).getbbox()
        if stray:
            issues.append(Issue("ink_outside", "block", f"ink drawn outside the laid-out text boxes at {stray}"))
    return issues


def blocking(issues: list[Issue]) -> list[Issue]:
    return [i for i in issues if i.severity == "block"]
