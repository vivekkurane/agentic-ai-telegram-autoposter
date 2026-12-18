"""The Scene: every shape of a design, already measured and positioned, independent of any renderer.

The layout code builds a Scene, Visual QA checks it, and svgout.py turns it into SVG. Each node knows its own box,
so QA can test bounds, overlap and containment without parsing SVG.

Roles: "decor" (backgrounds, panels, lines: may overlap anything), "text:<kind>" and "icon". Text and icons may not
overlap each other and must stay inside the safe area and inside the panel they sit in (`container`).
"""
from __future__ import annotations

from dataclasses import dataclass, field

Box = tuple[float, float, float, float]  # x, y, width, height


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    w: float
    h: float
    fill: str
    r: float = 0
    stroke: str | None = None
    stroke_w: float = 0
    opacity: float = 1.0
    role: str = "decor"

    @property
    def box(self) -> Box:
        return self.x, self.y, self.w, self.h


@dataclass(frozen=True)
class Circle:
    cx: float
    cy: float
    r: float
    fill: str
    stroke: str | None = None
    stroke_w: float = 0
    opacity: float = 1.0
    role: str = "decor"

    @property
    def box(self) -> Box:
        return self.cx - self.r, self.cy - self.r, 2 * self.r, 2 * self.r


@dataclass(frozen=True)
class Line:
    x1: float
    y1: float
    x2: float
    y2: float
    stroke: str
    width: float = 2
    opacity: float = 1.0
    dash: str | None = None
    role: str = "decor"

    @property
    def box(self) -> Box:
        return min(self.x1, self.x2), min(self.y1, self.y2), abs(self.x2 - self.x1), abs(self.y2 - self.y1)


@dataclass(frozen=True)
class Polygon:
    points: tuple[tuple[float, float], ...]
    fill: str
    opacity: float = 1.0
    role: str = "decor"

    @property
    def box(self) -> Box:
        xs, ys = [p[0] for p in self.points], [p[1] for p in self.points]
        return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)


@dataclass(frozen=True)
class Arc:
    """A circular arc from angle a0 to a1 (degrees, 0 = up, clockwise)."""
    cx: float
    cy: float
    r: float
    a0: float
    a1: float
    stroke: str
    width: float = 3
    opacity: float = 1.0
    role: str = "decor"

    @property
    def box(self) -> Box:
        return self.cx - self.r, self.cy - self.r, 2 * self.r, 2 * self.r


Run = tuple[str, str]  # (text, fill colour)


@dataclass(frozen=True)
class Text:
    """A block of one or more lines in one font, size and weight. Each line is a tuple of coloured runs."""
    x: float  # left edge (anchor "start") or centre (anchor "middle")
    y: float  # top of the first line box
    lines: tuple[tuple[Run, ...], ...]
    widths: tuple[float, ...]  # measured width of each line
    size: int
    weight: int
    mono: bool
    line_h: float  # height of one line box
    baseline: float  # from the top of a line box to its baseline
    max_w: float  # the width the block was laid out to
    role: str  # "text:title", "text:body", ...
    ref: str  # the text_ref this block draws ("" for fixed brand text)
    bg: tuple[str, ...]  # the colour(s) the text sits on, for the contrast check
    container: Box | None = None  # the panel the text must stay inside
    anchor: str = "start"
    underlines: tuple[tuple[float, float, float, str], ...] = ()  # (x, y, width, colour): highlight underlines

    @property
    def plain_lines(self) -> tuple[str, ...]:
        return tuple("".join(text for text, _ in line) for line in self.lines)

    @property
    def text(self) -> str:
        return " ".join(line.strip() for line in self.plain_lines)

    @property
    def box(self) -> Box:
        width = max(self.widths) if self.widths else 0.0
        left = self.x - width / 2 if self.anchor == "middle" else self.x
        return left, self.y, width, self.line_h * len(self.lines)

    def line_box(self, i: int) -> Box:
        width = self.widths[i]
        left = self.x - width / 2 if self.anchor == "middle" else self.x
        return left, self.y + i * self.line_h, width, self.line_h


@dataclass(frozen=True)
class Icon:
    cx: float
    cy: float
    size: float
    name: str
    fill: str
    bg: tuple[str, ...] = ()
    container: Box | None = None
    role: str = "icon"

    @property
    def box(self) -> Box:
        return self.cx - self.size / 2, self.cy - self.size / 2, self.size, self.size


Node = Rect | Circle | Line | Polygon | Arc | Text | Icon


@dataclass(frozen=True)
class Background:
    kind: str  # solid | gradient | grid | dots | glow
    bg: str
    bg2: str
    line: str
    glow: str  # the glow colour (the pillar accent)
    intensity: str = "low"

    @property
    def pattern_opacity(self) -> float:
        return 0.5 if self.intensity == "low" else 0.8

    @property
    def glow_opacity(self) -> float:
        return 0.16 if self.intensity == "low" else 0.26


@dataclass
class Scene:
    width: int
    height: int
    background: Background
    nodes: list[Node] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    def texts(self) -> list[Text]:
        return [n for n in self.nodes if isinstance(n, Text)]

    def icons(self) -> list[Icon]:
        return [n for n in self.nodes if isinstance(n, Icon)]
