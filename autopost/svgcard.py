"""Info cards drawn as SVG by Claude, rendered to PNG by resvg (a small Rust renderer, no system libraries).

Claude writes the layout (colours, panels, icons, flow strip) so each card looks like a designed infographic, but
the words always come from the card spec. Before an SVG is used, code checks that:
  * it is plain SVG (no scripts, images or external references) at 1080x1350,
  * every piece of card text is in it and no other words are (so nothing is invented),
  * every line of text fits inside the canvas and inside the panel it sits in (measured with the real fonts).
Anything else, or any error, returns no image and the post uses the standard code-drawn card. A post is never lost.
"""
from __future__ import annotations

import logging
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace

from . import brand as B
from .card import CardSpec, FONT_DIR, WIDTH, HEIGHT, _font, drawable_text, label_text
from .icons import FONT_FILE, ICONS

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 2
MAX_TOKENS = 16000
EDGE = 40  # text must stay this far from the card edge
PANEL_PAD = 12  # and this far inside the panel (rounded rectangle) it sits in
FOOTER_Y = 1225  # below this line only the footer lives
FOOTER_FIXED = ("save", "forward", "to", "an", "ai", "builder", "try", "it")
FORBIDDEN_TAGS = {"image", "script", "foreignobject", "iframe", "audio", "video", "a", "animate", "set", "animatetransform"}
SVG_NS = "{http://www.w3.org/2000/svg}"
SANS, MONO = B.FONT_FILES["sans_variable"], B.FONT_FILES["mono_variable"]
_C, _F = B.TG_COLORS, B.FAMILIES
_STEPS = ", ".join(f"{c} {n}" for c, n in zip(B.TELEGRAM["steps"], ("blue", "green", "purple", "orange")))

# Brand values (brand.json) are filled into the brief, so it reads exactly as before.
SYSTEM = f"""You are a visual designer who writes SVG. You output ONE complete SVG document and nothing else: no Markdown fence, no commentary.

CANVAS: width="1080" height="1350" viewBox="0 0 1080 1350", a 4:5 social-media infographic card. Keep a 72px outer margin; nothing touches the edges or overlaps.
STYLE: dark navy background (a vertical gradient from {_C['bg_top']} to {_C['bg_bottom']}, plus a soft glow of the ACCENT colour in one corner). Polished, professional, generous spacing, clear hierarchy.
- A category pill at the top left (rounded rect, accent colour outline and text), then the title in white bold 62-68px, with the HIGHLIGHT words in yellow {_C['yellow']}, then the subtitle in {_C['muted']} at 30px.
- If a FLOW is given, draw it under the subtitle as a row of equal rounded boxes joined by arrows, labels bold 26px.
- One rounded panel per step (rx 28, 3px border, tinted fill). Cycle accents: {_STEPS}. Inside each panel: a filled circle (diameter 88) with the step's icon glyph centred in it (icon font-size 56, dark {_C['bg_top']} on the accent), a bold step title (34px) and a one- or two-line description (28px, {_C['soft']}).
- If CODE is given, a dark rounded panel ({_C['svg_code_bg']}) with the command(s) in {_F['mono']} 28px, light colour, exactly as given, with no prompt symbol added.
- A full-width yellow {_C['yellow']} rounded bar with dark text: the bold words "Try it:" followed by the TRY IT text (30px; two lines if needed).
- Footer: the handle at the bottom left (bold 28px, accent colour) and "{B.TEXT['svg_footer']}" at the bottom right (24px, {_C['muted']}), around y=1262.

FONTS (only these): font-family="{_F['sans']}" with font-weight 400 or 700; font-family="{_F['mono']}"; font-family="{_F['icons']}" for the icon glyphs, written as the numeric character reference given in the icon list.
SVG DOES NOT WRAP TEXT. Break every paragraph into separate <text> lines yourself, each with explicit x and y. {_F['sans']} averages 0.52 x font-size per character (bold 0.58), {_F['mono']} 0.6. Every line must fit inside its panel with at least 40px to spare on the right: break early, use two lines rather than a long one.
For title lines with highlighted words, use one <text> per line with <tspan> pieces that carry only fill; do not use transform attributes anywhere.
TEXT RULES: use ONLY the text given to you, spelled exactly; the only extra words allowed are "Try it:", the footer text, and step numbers 1-9. Do not add numbers, claims, symbols, logos or other words. Escape & < > in text.
No <image>, no external references, no scripts, no <foreignObject>, no <a>, no animation, no transform attributes."""


class SvgError(RuntimeError):
    pass


# --------------------------------------------------------------------------------------------------
# The prompt

def _expected(card: CardSpec, try_it: str, tag: str) -> list[str]:
    clean = drawable_text
    texts = [clean(card.title), clean(card.subtitle), *map(clean, card.flow)]
    for point in card.points:
        texts += [clean(point.head), clean(point.body)]
    texts += list(card.code)
    if try_it:
        texts.append(clean(try_it))
    texts.append(clean(tag))
    return [t for t in texts if t]


def build_prompt(card: CardSpec, *, pillar_key: str, tag: str, try_it: str, handle: str, accent_name: str) -> str:
    icons = {p.icon for p in card.points if p.icon}
    glyphs = "\n".join(f"{name} = &#x{ord(ch):x};" for name, ch in ICONS.items() if name in icons) or "(none: put the step number in the circle instead)"
    clean = drawable_text
    lines = [
        f"CATEGORY PILL: {clean(tag)}",
        f"TITLE: {clean(card.title)}",
        "HIGHLIGHT WORDS (yellow): " + (", ".join(card.highlight) if card.highlight else "none"),
        f"SUBTITLE: {clean(card.subtitle)}",
        "STEPS:",
    ]
    for number, point in enumerate(card.points, 1):
        lines.append(f"{number}. icon {point.icon or 'none'}: TITLE {clean(point.head)} | DESCRIPTION {clean(point.body)}")
    lines.append("FLOW: " + (" -> ".join(map(clean, card.flow)) if card.flow else "none"))
    lines.append("CODE: " + (" ; ".join(card.code) if card.code else "none"))
    lines.append("TRY IT: " + (clean(try_it) or "none (leave the bar out)"))
    lines.append(f"HANDLE: {handle}")
    lines.append(f"ACCENT COLOUR (glow, pill, handle): {accent_name}")
    lines.append("ICON GLYPHS:\n" + glyphs)
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------------
# Checks

def _local(tag: str) -> str:
    return tag.split("}", 1)[-1].lower()


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _number(value, default=None):
    if value is None:
        return default
    match = re.match(r"\s*(-?\d+(?:\.\d+)?)", str(value))
    return float(match.group(1)) if match else default


def parse_svg(svg: str) -> ET.Element:
    try:
        root = ET.fromstring(svg)
    except ET.ParseError as exc:
        raise SvgError(f"the SVG is not valid XML ({exc})") from None
    if _local(root.tag) != "svg":
        raise SvgError("the reply is not an SVG document")
    if _number(root.get("width")) != WIDTH or _number(root.get("height")) != HEIGHT:
        raise SvgError(f"the SVG must be {WIDTH}x{HEIGHT}")
    return root


def safety_issues(root: ET.Element, svg: str) -> list[str]:
    issues = []
    for el in root.iter():
        name = _local(el.tag)
        if name in FORBIDDEN_TAGS:
            issues.append(f"remove the <{name}> element")
        for attr, value in el.attrib.items():
            key = _local(attr)
            if key == "href" and not str(value).startswith("#"):
                issues.append("no external references")
            if key.startswith("on"):
                issues.append("no event attributes")
            if key == "transform":
                issues.append("do not use transform attributes; give each element explicit coordinates")
    if re.search(r"url\(\s*['\"]?\s*(https?:|data:)", svg, re.I) or "@import" in svg:
        issues.append("no external resources")
    return sorted(set(issues))


def text_issues(root: ET.Element, card: CardSpec, try_it: str, tag: str, handle: str) -> list[str]:
    chunks = []  # the words drawn: text and tspan content (the tail of a text element is only layout whitespace)
    for el in root.iter():
        name = _local(el.tag)
        if name in ("text", "tspan") and el.text and el.text.strip():
            chunks.append(el.text.strip())
        if name == "tspan" and el.tail and el.tail.strip():
            chunks.append(el.tail.strip())
    flat = _compact("".join(chunks))
    issues = []
    for wanted in _expected(card, try_it, tag):
        if _compact(wanted) not in flat:
            issues.append(f"missing or altered text: {wanted!r}")
    allowed = set(FOOTER_FIXED) | _words(handle) | {str(n) for n in range(10)}
    for wanted in _expected(card, try_it, tag):
        allowed |= _words(wanted)
    # A highlighted word may be drawn in pieces ("Local" + "Harness"), so a piece of an allowed word is fine too.
    extra = sorted({
        w for chunk in chunks for w in _words(chunk)
        if w not in allowed and not (len(w) >= 4 and any(w in a for a in allowed))
    })
    if extra:
        issues.append("words that are not in the card text: " + ", ".join(extra[:10]))
    return issues


def _measure(text: str, family: str, size: float, weight: int) -> float:
    if "material" in family.lower():
        return size * len(text)  # one glyph is about one em wide
    filename = MONO if "mono" in family.lower() else SANS
    font = _font(filename, max(1, round(size)), 400 if "mono" in family.lower() else weight)
    return float(font.getlength(text))


def _style(el: ET.Element, inherited: dict) -> dict:
    out = dict(inherited)
    for key in ("font-family", "font-size", "font-weight", "text-anchor", "x", "y"):
        if el.get(key) is not None:
            out[key] = el.get(key)
    style = el.get("style")
    if style:
        for part in style.split(";"):
            if ":" in part:
                k, v = part.split(":", 1)
                out[k.strip()] = v.strip()
    return out


def _lines(root: ET.Element) -> list[dict]:
    """Every rendered line of text: its start/anchor x, y, anchor and measured width."""
    lines: list[dict] = []

    def weight_of(value) -> int:
        text = str(value or "400").lower()
        if text == "bold":
            return 700
        return int(_number(text, 400))

    for el in root.iter():
        if _local(el.tag) != "text":
            continue
        base = _style(el, {})
        current = None

        def add(text, style, new_line):
            nonlocal current
            if not text.strip() and not new_line:
                return
            if new_line or current is None:
                current = {
                    "x": _number(style.get("x"), 0.0), "y": _number(style.get("y"), 0.0),
                    "anchor": style.get("text-anchor", "start"), "width": 0.0, "size": _number(style.get("font-size"), 16.0),
                    "text": "",
                }
                lines.append(current)
            size = _number(style.get("font-size"), 16.0)
            current["width"] += _measure(text, style.get("font-family", "IBM Plex Sans"), size, weight_of(style.get("font-weight")))
            current["text"] += text
            current["size"] = max(current["size"], size)

        if el.text and el.text.strip():
            add(el.text, base, True)
        for child in el:
            if _local(child.tag) != "tspan":
                continue
            style = _style(child, base)
            starts = child.get("x") is not None or child.get("y") is not None
            if child.text and child.text.strip():
                add(child.text, style, starts or current is None)
            if child.tail and child.tail.strip():
                add(child.tail, base, False)
        current = None
    return lines


def _rects(root: ET.Element) -> list[tuple[float, float, float, float]]:
    out = []
    for el in root.iter():
        if _local(el.tag) != "rect":
            continue
        x, y, w, h = (_number(el.get(k)) for k in ("x", "y", "width", "height"))
        if None in (x, y, w, h) or w < 200 or h < 40 or w >= WIDTH - 10:
            continue
        out.append((x, y, w, h))
    return out


def fit_issues(root: ET.Element) -> list[str]:
    issues = []
    rects = _rects(root)
    for line in _lines(root):
        width, x, anchor = line["width"], line["x"], line["anchor"]
        left = x if anchor == "start" else x - width / 2 if anchor == "middle" else x - width
        right = left + width
        sample = line["text"].strip()[:30]
        if left < EDGE or right > WIDTH - EDGE or line["y"] < EDGE or line["y"] > HEIGHT - EDGE // 2:
            issues.append(f"text runs off the card: {sample!r}")
            continue
        centre_y = line["y"] - line["size"] * 0.3
        # Only text that starts clearly inside a panel is checked against it. The footer sits on the bare background
        # (or a decorative strip), so it is only held to the canvas edges above.
        inside = [r for r in rects if r[0] + 20 <= left <= r[0] + r[2] and r[1] <= centre_y <= r[1] + r[3]]
        if inside and line["y"] < FOOTER_Y:
            panel = min(inside, key=lambda r: r[2] * r[3])
            if right > panel[0] + panel[2] - PANEL_PAD or left < panel[0] + PANEL_PAD:
                issues.append(f"text does not fit inside its panel: {sample!r}")
    return sorted(set(issues))


# --------------------------------------------------------------------------------------------------
# Rendering

def render_png(svg: str) -> bytes:
    import resvg_py

    fonts = [os.path.join(FONT_DIR, n) for n in (SANS, MONO, FONT_FILE)]
    png = bytes(resvg_py.svg_to_bytes(svg_string=svg, font_files=fonts, skip_system_fonts=True, width=WIDTH, height=HEIGHT))
    if not png.startswith(b"\x89PNG"):
        raise SvgError("the renderer returned no image")
    return png


def validate(svg: str, card: CardSpec, *, try_it: str, tag: str, handle: str) -> list[str]:
    try:
        root = parse_svg(svg)
    except SvgError as exc:
        return [str(exc)]
    return safety_issues(root, svg) or (text_issues(root, card, try_it, tag, handle) + fit_issues(root))


def _extract(raw: str) -> str:
    match = re.search(r"<svg\b.*</svg>", raw, re.S)
    if not match:
        raise SvgError("the reply contained no SVG")
    return match.group(0)


ACCENT_NAMES = {key: f"{B.TG_ACCENT_NAME[key]} {B.TG_ACCENT_HEX[key]}" for key in B.TG_ACCENT_HEX}
DEFAULT_ACCENT_NAME = ACCENT_NAMES[B.TG_DEFAULT_ACCENT]


def make_svg_card(client, model: str, card: CardSpec, *, pillar_key: str, tag: str, try_it: str, handle: str) -> tuple[bytes | None, str]:
    """(png, '') when Claude's SVG passed every check, else (None, reason): the caller draws the standard card."""
    from .drafter import request_options

    tag = label_text(tag)
    prompt = build_prompt(card, pillar_key=pillar_key, tag=tag, try_it=try_it, handle=handle, accent_name=ACCENT_NAMES.get(pillar_key, DEFAULT_ACCENT_NAME))
    messages: list[dict] = [{"role": "user", "content": prompt}]
    reason = "no attempt was made"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client.messages.create(model=model, max_tokens=MAX_TOKENS, system=SYSTEM, messages=messages, **request_options(model))
            raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
            if getattr(response, "stop_reason", None) == "max_tokens":
                raise SvgError("the reply was cut off")
            svg = _extract(raw)
            issues = validate(svg, card, try_it=try_it, tag=tag, handle=handle)
            if not issues:
                return render_png(svg), ""
        except SvgError as exc:
            issues, svg = [str(exc)], ""
        except Exception as exc:  # a network or renderer failure: no point retrying here
            log.warning("SVG card step failed: %s", exc)
            return None, f"SVG card skipped ({type(exc).__name__})"
        reason = "; ".join(issues)[:200]
        log.warning("SVG card attempt %d rejected: %s", attempt, "; ".join(issues))
        if svg:
            messages = [messages[0], {"role": "assistant", "content": svg},
                        {"role": "user", "content": "Fix these problems and reply with the complete corrected SVG only:\n- " + "\n- ".join(issues)}]
    return None, f"SVG card skipped ({reason})"


def with_svg_image(draft, pillar, handle: str, client, model: str):
    """Attach the SVG card when it passes every check; otherwise return the draft with a note, and the standard
    card follows. Never raises."""
    if getattr(draft, "card", None) is None or draft.image:
        return draft
    try:
        png, reason = make_svg_card(
            client, model, draft.card, pillar_key=pillar.key, tag=pillar.label, try_it=draft.try_it, handle=handle,
        )
    except Exception as exc:
        log.warning("SVG card step failed: %s", exc)
        return replace(draft, image_note=f"SVG card skipped ({type(exc).__name__}); using the standard card")
    if png is None:
        return replace(draft, image_note=reason + "; using the standard card")
    return replace(draft, image=png, image_source="svg")
