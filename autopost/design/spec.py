"""The DesignSpec: its JSON Schema, a small stdlib validator for it, the post content it refers to, and the checks
that tie a spec to that content.

A spec chooses how a post looks; it never carries the post's words. Every block points at approved text through a
text_ref such as "title", "points[2].body" or "flow". The same SCHEMA will be given to Claude as a structured-output
format in P1.3-1b; here it is checked locally, so a bad spec is rejected before anything is laid out.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..card import CardSpec, drawable_text, label_text
from ..icons import ICONS

SPEC_VERSION = 1

ARCHETYPES = ("steps", "workflow", "architecture", "timeline", "comparison", "code_spotlight",
              "checklist", "big_stat", "editorial", "concept", "typographic", "cinematic")
COMPONENTS = ("tag_pill", "title", "subtitle", "step_cards", "flow_row", "flow_loop", "layer_stack", "timeline",
              "compare_columns", "code_panel", "checklist", "stat", "callout", "glyph_hero", "quote")

_REF = r"^(tag|title|subtitle|code|flow|try_it|highlight(\[[0-4]\])?|points(\[([0-4]|\*)\])?(\.(head|body|icon))?)$"

SCHEMA: dict = {
    "type": "object", "additionalProperties": False,
    "required": ["spec_version", "archetype", "variant", "style", "palette", "background", "typography", "frames",
                 "branding"],
    "properties": {
        "spec_version": {"const": SPEC_VERSION},
        "concept": {"type": "string", "maxLength": 140},
        "archetype": {"enum": list(ARCHETYPES)},
        "variant": {"type": "string", "pattern": "^[a-z_]{2,20}$"},
        "style": {"enum": ["editorial", "technical", "minimal", "cinematic"]},
        "palette": {"type": "string", "pattern": "^[a-z][a-z_-]{1,23}$"},
        "background": {"type": "object", "additionalProperties": False, "required": ["kind"],
                       "properties": {"kind": {"enum": ["solid", "gradient", "grid", "dots", "glow"]},
                                      "intensity": {"enum": ["low", "medium"]}}},
        "typography": {"type": "object", "additionalProperties": False, "required": ["scale"],
                       "properties": {"scale": {"enum": ["compact", "balanced", "display"]},
                                      "title_weight": {"enum": [600, 700]},
                                      "title_case": {"enum": ["sentence", "as_written"]}}},
        "emphasis": {"type": "object", "additionalProperties": False,
                     "properties": {"refs": {"type": "array", "maxItems": 3, "items": {"$ref": "#/$defs/ref"}},
                                    "style": {"enum": ["marker", "underline", "color", "none"]}}},
        "icons": {"type": "object", "additionalProperties": False,
                  "properties": {"style": {"enum": ["badge", "inline", "none"]}}},
        "illustration": {"type": "object", "additionalProperties": False,
                         "properties": {"kind": {"enum": ["none", "glyph_composition", "abstract_shapes"]}}},
        "frames": {"type": "array", "minItems": 1, "maxItems": 5, "items": {"$ref": "#/$defs/frame"}},
        "branding": {"type": "object", "additionalProperties": False, "required": ["footer"],
                     "properties": {"footer": {"const": "standard"},
                                    "logo": {"enum": ["corner_bottom_left", "corner_bottom_right", "none"]}}},
        "motion": {"type": "object", "additionalProperties": False,
                   "properties": {"intro": {"enum": ["rise", "fade", "pop", "none"]},
                                  "transition": {"enum": ["cut", "slide", "fade"]},
                                  "emphasis": {"enum": ["pop", "glow", "none"]},
                                  "pace": {"enum": ["calm", "brisk"]}}},
    },
    "$defs": {
        "ref": {"type": "string", "pattern": _REF},
        "frame": {"type": "object", "additionalProperties": False, "required": ["role", "blocks"],
                  "properties": {"role": {"enum": ["single", "cover", "content", "summary"]},
                                 "blocks": {"type": "array", "minItems": 1, "maxItems": 8,
                                            "items": {"$ref": "#/$defs/block"}}}},
        "block": {"type": "object", "additionalProperties": False, "required": ["component"],
                  "properties": {"component": {"enum": list(COMPONENTS)},
                                 "text_ref": {"$ref": "#/$defs/ref"},
                                 "items_ref": {"$ref": "#/$defs/ref"},
                                 "icon_ref": {"$ref": "#/$defs/ref"},
                                 "columns": {"enum": [1, 2]}}},
    },
}


class SpecError(ValueError):
    """The spec does not match the schema, or does not fit the content it is meant to draw."""

    def __init__(self, issues: list[str]):
        super().__init__("; ".join(issues))
        self.issues = issues


# ----- A small JSON Schema validator (the subset SCHEMA uses) --------------------------------------------------------

def _resolve(node: dict, root: dict) -> dict:
    while "$ref" in node:
        name = node["$ref"].rsplit("/", 1)[-1]
        node = root["$defs"][name]
    return node


def _check(value, node: dict, root: dict, path: str, out: list[str]) -> None:
    node = _resolve(node, root)
    if "const" in node and value != node["const"]:
        out.append(f"{path}: must be {node['const']!r}")
        return
    if "enum" in node and (value not in node["enum"] or isinstance(value, bool)):
        out.append(f"{path}: {value!r} is not one of {node['enum']}")
        return
    kind = node.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            out.append(f"{path}: must be an object")
            return
        props = node.get("properties", {})
        for key in node.get("required", ()):
            if key not in value:
                out.append(f"{path}: missing '{key}'")
        for key, item in value.items():
            if key in props:
                _check(item, props[key], root, f"{path}.{key}", out)
            elif node.get("additionalProperties") is False:
                out.append(f"{path}: unknown field '{key}'")
    elif kind == "array":
        if not isinstance(value, list):
            out.append(f"{path}: must be a list")
            return
        if len(value) < node.get("minItems", 0):
            out.append(f"{path}: needs at least {node['minItems']} items")
        if len(value) > node.get("maxItems", 10 ** 9):
            out.append(f"{path}: at most {node['maxItems']} items")
        for i, item in enumerate(value):
            _check(item, node["items"], root, f"{path}[{i}]", out)
    elif kind == "string":
        if not isinstance(value, str):
            out.append(f"{path}: must be a string")
            return
        if len(value) > node.get("maxLength", 10 ** 9):
            out.append(f"{path}: longer than {node['maxLength']} characters")
        if "pattern" in node and not re.search(node["pattern"], value):
            out.append(f"{path}: {value!r} has the wrong form")


def schema_issues(data: object, schema: dict = SCHEMA) -> list[str]:
    out: list[str] = []
    _check(data, schema, schema, "spec", out)
    return out


# ----- The content a spec refers to ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class PointText:
    head: str
    body: str
    icon: str = ""


@dataclass(frozen=True)
class Content:
    """The approved post text, cleaned the way every renderer cleans it (no emoji or invisible characters)."""
    tag: str
    title: str
    subtitle: str
    points: tuple[PointText, ...]
    code: tuple[str, ...] = ()
    flow: tuple[str, ...] = ()
    highlight: tuple[str, ...] = ()
    try_it: str = ""
    handle: str = ""
    pillar_key: str = ""

    @classmethod
    def from_card(cls, card: CardSpec, *, tag: str, pillar_key: str, handle: str, try_it: str = "") -> "Content":
        return cls(
            tag=label_text(tag),
            title=drawable_text(card.title),
            subtitle=drawable_text(card.subtitle),
            points=tuple(PointText(drawable_text(p.head), drawable_text(p.body), p.icon if p.icon in ICONS else "")
                         for p in card.points),
            code=tuple(line.rstrip() for line in card.code if line.strip()),
            flow=tuple(drawable_text(label) for label in card.flow if drawable_text(label)),
            highlight=tuple(card.highlight),
            try_it=drawable_text(try_it),
            handle=handle,
            pillar_key=pillar_key,
        )

    def required(self) -> dict[str, str]:
        """Every piece of text that must appear on the card exactly once, keyed by its text_ref."""
        out = {"tag": self.tag, "title": self.title}
        if self.subtitle:
            out["subtitle"] = self.subtitle
        for i, p in enumerate(self.points):
            out[f"points[{i}].head"] = p.head
            out[f"points[{i}].body"] = p.body
        for i, line in enumerate(self.code):
            out[f"code[{i}]"] = line
        return out

    def optional(self) -> dict[str, str]:
        """Text that is drawn when the design has room for it: the flow labels and the "Try it" line."""
        out = {f"flow[{i}]": label for i, label in enumerate(self.flow)}
        if self.try_it:
            out["try_it"] = self.try_it
        return out


def ref_exists(ref: str, content: Content) -> bool:
    """True when `ref` points at text this content has."""
    m = re.fullmatch(r"points(?:\[(\d|\*)\])?(?:\.(head|body|icon))?", ref)
    if m:
        index, part = m.groups()
        if not content.points:
            return False
        if index not in (None, "*") and int(index) >= len(content.points):
            return False
        if part == "icon":
            return any(p.icon for p in content.points)
        return True
    m = re.fullmatch(r"highlight(?:\[(\d)\])?", ref)
    if m:
        return bool(content.highlight) and (m.group(1) is None or int(m.group(1)) < len(content.highlight))
    return bool({"tag": content.tag, "title": content.title, "subtitle": content.subtitle, "code": content.code,
                 "flow": content.flow, "try_it": content.try_it}.get(ref))


# ----- Spec checks against the engine and the content ----------------------------------------------------------------

@dataclass(frozen=True)
class Recipe:
    variants: tuple[str, ...]
    required: frozenset[str]  # components the spec must include
    allowed: frozenset[str]  # every component this archetype can draw


_BASE = frozenset({"tag_pill", "title", "subtitle", "flow_row", "code_panel", "callout"})

# What P1.3-1a can draw. The other archetypes and components are in the schema already and arrive in P1.3-1c.
RECIPES: dict[str, Recipe] = {
    "steps": Recipe(("list", "cards", "rail"), frozenset({"step_cards"}), _BASE | {"step_cards"}),
    "workflow": Recipe(("row", "loop"), frozenset({"step_cards"}), _BASE | {"step_cards", "flow_loop"}),
    "code_spotlight": Recipe(("top", "bottom"), frozenset({"code_panel", "step_cards"}), _BASE | {"step_cards"}),
    "comparison": Recipe(("columns", "quadrant"), frozenset({"compare_columns"}), _BASE | {"compare_columns"}),
    "typographic": Recipe(("editorial", "statement"), frozenset({"step_cards"}), _BASE | {"step_cards"}),
}
IMPLEMENTED = tuple(RECIPES)


def shape_issues(archetype: str, variant: str, content: Content) -> list[str]:
    """Why this archetype/variant cannot draw this content (empty when it can)."""
    n = len(content.points)
    if archetype == "workflow" and not content.flow:
        return ["workflow needs flow stages"]
    if archetype == "code_spotlight" and not content.code:
        return ["code_spotlight needs code"]
    if archetype == "comparison":
        if variant == "columns" and n != 3:
            return ["comparison/columns needs exactly 3 points"]
        if variant == "quadrant" and n != 4:
            return ["comparison/quadrant needs exactly 4 points"]
    return []


@dataclass(frozen=True)
class DesignSpec:
    archetype: str
    variant: str
    style: str
    palette: str
    background: str
    intensity: str
    scale: str
    title_weight: int
    emphasis: str
    icons: str
    components: frozenset[str]
    concept: str = ""
    raw: dict = field(default_factory=dict, compare=False, hash=False)

    @property
    def wants_flow(self) -> bool:
        return bool({"flow_row", "flow_loop"} & self.components)


def parse_spec(data: object, content: Content) -> DesignSpec:
    """Check `data` against the schema, the engine and the content; return the DesignSpec or raise SpecError."""
    from .palettes import PALETTES

    issues = schema_issues(data)
    if issues:
        raise SpecError(issues)
    assert isinstance(data, dict)
    archetype, variant = data["archetype"], data["variant"]
    recipe = RECIPES.get(archetype)
    if recipe is None:
        raise SpecError([f"archetype '{archetype}' is not available yet (P1.3-1a draws {', '.join(IMPLEMENTED)})"])
    if variant not in recipe.variants:
        issues.append(f"variant '{variant}' is not one of {list(recipe.variants)} for {archetype}")
    if data["palette"] not in PALETTES:
        issues.append(f"palette '{data['palette']}' is not in brand.json")
    if len(data["frames"]) != 1:
        issues.append("P1.3-1a draws single cards only: use exactly one frame")
    if data["branding"].get("logo", "none") != "none":
        issues.append("logo placement arrives in P1.3-1c: use logo 'none'")
    if data.get("illustration", {}).get("kind", "none") != "none":
        issues.append("illustrations arrive in P1.3-1c: use illustration 'none'")

    components: set[str] = set()
    for frame in data["frames"]:
        for i, block in enumerate(frame["blocks"]):
            comp = block["component"]
            components.add(comp)
            if comp not in recipe.allowed:
                issues.append(f"block {i}: {archetype} cannot draw '{comp}'")
            for key in ("text_ref", "items_ref", "icon_ref"):
                ref = block.get(key)
                if ref and not ref_exists(ref, content):
                    issues.append(f"block {i}: {key} '{ref}' points at text this post does not have")
    missing = recipe.required - components
    if missing:
        issues.append(f"{archetype} needs the block(s): {', '.join(sorted(missing))}")
    if "flow_row" in components and "flow_loop" in components:
        issues.append("use flow_row or flow_loop, not both")
    if archetype == "workflow" and not ({"flow_row", "flow_loop"} & components):
        issues.append("workflow needs a flow_row or flow_loop block")
    if content.code and "code_panel" not in components:
        issues.append("this post has code: include a code_panel block")
    issues += shape_issues(archetype, variant, content)
    for ref in data.get("emphasis", {}).get("refs", ()):
        if not ref.startswith("highlight"):
            issues.append(f"emphasis ref '{ref}' must point at highlight words")
    if issues:
        raise SpecError(issues)

    emphasis = data.get("emphasis", {})
    return DesignSpec(
        archetype=archetype, variant=variant, style=data["style"], palette=data["palette"],
        background=data["background"]["kind"], intensity=data["background"].get("intensity", "low"),
        scale=data["typography"]["scale"], title_weight=data["typography"].get("title_weight", 700),
        emphasis=emphasis.get("style", "marker") if content.highlight else "none",
        icons=data.get("icons", {}).get("style", "badge"), components=frozenset(components),
        concept=data.get("concept", ""), raw=data,
    )
