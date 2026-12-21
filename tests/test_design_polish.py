"""P1.3-1b-0 polish of the offline design engine: literal code operators, the 24 px diagram-label floor and flow-strip
drop, short-card balance, the Carbon palette accent, and code-topic layout variety. No API calls anywhere."""
import io
import random
import re
import unittest
from dataclasses import replace

from autopost.card import CardSpec, Point
from autopost.design import archetypes, engine, measure as M, qa, raster
from autopost.design.components import Ctx, Misfit
from autopost.design.engine import LayoutError, _drops, render
from autopost.design.fallback import compatible, make_spec, pick_spec
from autopost.design.palettes import PALETTES, contrast
from autopost.design.profiles import TG_CARD
from autopost.design.samples import SYNTHETIC
from autopost.design.scene import Background, Scene, Text
from autopost.design.spec import Content, parse_spec
from autopost.design.svgout import to_svg

OPERATORS = "if a >= b != c -> d == e:"


def content_of(sample, **over) -> Content:
    c = Content.from_card(sample["card"], tag=sample["tag"], pillar_key=sample["pillar"], handle="@AgenticAIGenAI",
                          try_it=sample["try_it"])
    return replace(c, **over) if over else c


def code_text(line: str) -> Text:
    return Text(x=20, y=20, lines=(((line, "#ffffff"),),), widths=(M.width(line, 30, 400, True),), size=30,
                weight=400, mono=True, line_h=46, baseline=M.baseline(30, 46, 400, True), max_w=900,
                role="text:code", ref="code[0]", bg=("#000000",))


def scene_of(*nodes) -> Scene:
    return Scene(1000, 100, Background("solid", "#000000", "#000000", "#000000", "#000000"), list(nodes))


def pixels(svg: str, w=1000, h=100) -> bytes:
    from PIL import Image

    return Image.open(io.BytesIO(raster.render(svg, w, h))).convert("RGB").tobytes()


class CodeOperatorTests(unittest.TestCase):
    def test_every_code_character_has_its_own_position(self):
        svg = to_svg(scene_of(code_text(OPERATORS)))
        xs = re.search(r'<tspan x="([^"]+)"', svg).group(1).split()
        self.assertEqual(len(xs), len(OPERATORS))
        steps = [float(b) - float(a) for a, b in zip(xs, xs[1:])]
        self.assertLess(max(steps) - min(steps), 0.11)  # monospace: one fixed advance (positions are rounded to 0.1)

    def test_operators_are_drawn_as_typed_not_as_joined_symbols(self):
        """Same pixels as drawing each character as its own <text>; and different from the plain whole-string text,
        which the font turns into symbols such as the single glyphs for >= and !=."""
        node = code_text(OPERATORS)
        engine_svg = to_svg(scene_of(node))
        xs = [float(v) for v in re.search(r'<tspan x="([^"]+)"', engine_svg).group(1).split()]
        y = re.search(r'<text y="([^"]+)"', engine_svg).group(1)
        singles = "".join(
            f'<text x="{x}" y="{y}" font-family="JetBrains Mono" font-size="30" font-weight="400" '
            f'fill="#ffffff" xml:space="preserve">{c.replace("&", "&amp;").replace(">", "&gt;")}</text>'
            for x, c in zip(xs, OPERATORS) if c != " ")
        reference = ('<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="100" viewBox="0 0 1000 100">'
                     '<rect x="0" y="0" width="1000" height="100" fill="#000000"/>' + singles + "</svg>")
        joined = engine_svg.replace(re.search(r'<tspan x="[^"]+"', engine_svg).group(0), "<tspan")
        self.assertEqual(pixels(engine_svg), pixels(reference))
        self.assertNotEqual(pixels(joined), pixels(reference))

    def test_each_operator_alone(self):
        for op in (">=", "!=", "->", "==", "<=", "=>", "<-", "&&", "||", "//", "::"):
            engine_svg = to_svg(scene_of(code_text(f"a {op} b")))
            plain = engine_svg.replace(re.search(r'<tspan x="[^"]+"', engine_svg).group(0), "<tspan")
            xs = re.search(r'<tspan x="([^"]+)"', engine_svg).group(1).split()
            self.assertEqual(len(xs), len(f"a {op} b"), op)
            self.assertIn("tspan", plain)

    def test_markup_characters_stay_escaped(self):
        svg = to_svg(scene_of(code_text('x = a < b && c > "d"')))
        self.assertIn("&lt;", svg)
        self.assertIn("&amp;&amp;", svg)
        self.assertEqual(qa.check_svg(svg.replace('width="1000" height="100"', 'width="1080" height="1350"'), TG_CARD), [])

    def test_a_rendered_code_card_uses_it_and_passes_qa(self):
        c = content_of(SYNTHETIC[2])
        spec = parse_spec(make_spec("code_spotlight", "top", "midnight", c), c)
        result = render(spec, c)
        self.assertIsNotNone(result.png)
        mono_texts = [m for m in re.findall(r"<text [^>]*JetBrains Mono[^>]*>", result.svg)]
        self.assertTrue(mono_texts)
        for tag in mono_texts:
            self.assertNotIn(' x="', tag.replace('<text y=', "<text y=", 1))  # the x list sits on the tspan

    def test_legacy_renderers_do_not_use_the_design_engine(self):
        import pathlib

        for name in ("svgcard.py", "card.py", "main.py"):
            path = pathlib.Path(__file__).resolve().parent.parent / "autopost" / name
            if path.exists():
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"autopost\.design|from \.design|from \. import design", name)


def with_flow(i: int, **over) -> Content:
    return replace(content_of(SYNTHETIC[i]), flow=("Fetch", "Plan", "Act"), **over)


class FlowLabelTests(unittest.TestCase):
    def setUp(self):
        self.content = content_of(SYNTHETIC[2])  # 5 flow labels, code, a long "Try it": the strip cannot fit

    def test_diagram_size_never_goes_below_the_minimum(self):
        spec = parse_spec(make_spec("steps", "list", "midnight", self.content), self.content)
        pal = PALETTES["midnight"]
        ok = Ctx(self.content, spec, pal, TG_CARD, 1.0, "#38bdf8", (pal.bg,))
        self.assertEqual(ok.diagram_size(26), 26)
        self.assertEqual(replace(ok, scale=0.92).diagram_size(26), 24)
        with self.assertRaises(Misfit):
            replace(ok, scale=0.85).diagram_size(26)  # 22 px would be below 24: refuse, never shrink

    def test_flow_labels_are_never_smaller_than_24px_in_any_design(self):
        for c in [content_of(SYNTHETIC[2])] + [with_flow(i) for i in range(4)]:
            for archetype, variant in compatible(c):
                for pid in ("midnight", "paper"):
                    spec = parse_spec(make_spec(archetype, variant, pid, c), c)
                    try:
                        result = render(spec, c, draw=False)
                    except LayoutError:
                        continue
                    for t in result.scene.texts():
                        if t.role == "text:flow":
                            self.assertGreaterEqual(t.size, TG_CARD.min_diagram, (archetype, variant, t.size))

    def test_strip_is_dropped_when_it_cannot_fit(self):
        c = self.content
        spec = parse_spec(make_spec("steps", "list", "midnight", c), c)
        result = render(spec, c, draw=False)
        self.assertIn("flow", result.meta["dropped"])
        self.assertFalse([t for t in result.scene.texts() if t.role == "text:flow"])
        self.assertEqual(qa.blocking(result.warnings), [])

    def test_strip_is_kept_when_it_fits(self):
        c = with_flow(0)
        spec = parse_spec(make_spec("steps", "list", "midnight", c), c)
        result = render(spec, c, draw=False)
        sizes = [t.size for t in result.scene.texts() if t.role == "text:flow"]
        self.assertEqual(len(sizes), len(c.flow))
        self.assertTrue(all(z >= TG_CARD.min_diagram for z in sizes))
        self.assertNotIn("flow", result.meta["dropped"])

    def test_flow_goes_before_try_it_and_a_workflow_never_drops_its_flow(self):
        c = self.content
        steps = parse_spec(make_spec("steps", "list", "midnight", c), c)
        self.assertEqual(_drops(steps, c), [frozenset(), frozenset({"flow"}), frozenset({"flow", "try_it"})])
        workflow = parse_spec(make_spec("workflow", "row", "midnight", c), c)
        self.assertEqual(_drops(workflow, c), [frozenset(), frozenset({"try_it"})])
        for drop in _drops(workflow, c):
            self.assertNotIn("flow", drop)

    def test_qa_flags_a_small_flow_label(self):
        c = with_flow(0)
        spec = parse_spec(make_spec("workflow", "row", "midnight", c), c)
        scene = render(spec, c, draw=False).scene
        for k, node in enumerate(scene.nodes):
            if isinstance(node, Text) and node.role == "text:flow":
                scene.nodes[k] = replace(node, size=22)
                break
        issues = qa.blocking(qa.check_scene(scene, TG_CARD, c, optional=engine._optional_drawn(spec, c, frozenset())))
        self.assertIn("min_font", {i.code for i in issues})
        # and the unmodified scene is clean
        clean = render(spec, c, draw=False).scene
        self.assertEqual(qa.blocking(qa.check_scene(clean, TG_CARD, c, optional=engine._optional_drawn(spec, c, frozenset()))), [])


class ShortCardBalanceTests(unittest.TestCase):
    SHORT = (0, 1, 3)  # 3-way comparison, 4-way comparison, minimum content

    @staticmethod
    def empty_share(result) -> float:
        area = TG_CARD.content_bottom - TG_CARD.margin
        return result.scene.meta["spare"] / area

    def render_short(self, i, **spec_over):
        c = content_of(SYNTHETIC[i])
        arch, variant = compatible(c)[0]
        spec = parse_spec(make_spec(arch, variant, "midnight", c), c)
        return render(replace(spec, **spec_over) if spec_over else spec, c, draw=False), c

    def test_short_cards_are_balanced_and_stay_clean(self):
        for i in self.SHORT:
            result, c = self.render_short(i)
            self.assertEqual(qa.blocking(result.warnings), [], i)
            self.assertLessEqual(result.meta["scale"], engine.GROW_SCALES[0])
            self.assertLessEqual(self.empty_share(result), 0.42, (i, self.empty_share(result)))

    def test_better_than_before_the_change(self):
        for i in self.SHORT:
            after, _ = self.render_short(i)
            old_grow, old_share = engine.GROW_SPARE, archetypes.LEAD_SHARE
            engine.GROW_SPARE, archetypes.LEAD_SHARE = 10.0, 0.0  # the engine as it was: no growth, no lead gap
            try:
                before, _ = self.render_short(i)
            finally:
                engine.GROW_SPARE, archetypes.LEAD_SHARE = old_grow, old_share
            self.assertLess(self.empty_share(after), self.empty_share(before), i)

    def test_card_grows_only_to_a_listed_size_and_only_when_short(self):
        tiny, _ = self.render_short(3)
        self.assertIn(tiny.meta["scale"], engine.GROW_SCALES)
        self.assertGreater(tiny.meta["scale"], 1.12)  # the minimum-content card is drawn larger than the old 1.12 cap
        stress = content_of(SYNTHETIC[2])
        spec = parse_spec(make_spec("code_spotlight", "top", "midnight", stress), stress)
        self.assertLess(render(spec, stress, draw=False).meta["scale"], 1.0)  # a full card is never enlarged

    def test_compact_cards_are_not_enlarged(self):
        compact, _ = self.render_short(3, scale="compact")
        self.assertLess(compact.meta["scale"], 1.0)

    def test_safe_margins_and_footer_hold(self):
        for i in self.SHORT:
            result, c = self.render_short(i)
            left, top, right, bottom = TG_CARD.safe
            for t in result.scene.texts():
                x, y, w, h = t.box
                self.assertGreaterEqual(x, left - 1)
                self.assertLessEqual(x + w, right + 1)
                self.assertLessEqual(y + h, bottom + 1)
            body = [t for t in result.scene.texts() if t.role not in ("text:brand",)]
            self.assertLessEqual(max(t.box[1] + t.box[3] for t in body), TG_CARD.content_bottom + 1)

    def test_rendered_png_passes_every_check(self):
        c = content_of(SYNTHETIC[1])
        spec = parse_spec(make_spec("comparison", "quadrant", "aurora", c), c)
        result = render(spec, c)
        self.assertEqual(qa.blocking(result.warnings), [])


class CarbonPaletteTests(unittest.TestCase):
    def test_third_accent_is_no_longer_the_muted_grey(self):
        p = PALETTES["carbon"]
        self.assertNotEqual(p.accents[2].lower(), p.muted.lower())
        self.assertNotEqual(p.accents[2].lower(), "#a3a3a3")
        for bg in (p.bg, p.bg2, p.surface):
            self.assertGreaterEqual(contrast(p.accents[2], bg), 4.5)

    def test_accents_are_distinct_and_the_identity_is_kept(self):
        p = PALETTES["carbon"]
        self.assertEqual(len(set(p.accents)), 3)
        self.assertEqual((p.bg, p.mark, p.accents[0], p.accents[1]), ("#0a0a0a", "#facc15", "#f5f5f5", "#facc15"))
        self.assertEqual(p.mode, "dark")


class CodeVarietyTests(unittest.TestCase):
    @staticmethod
    def code_content(n: int, flow: bool) -> Content:
        card = CardSpec(title=f"Code post number {n}: ship it", subtitle="A short subtitle",
                        points=(Point("One", "First."), Point("Two", "Second."), Point("Three", "Third.")),
                        code=("pip install thing",), flow=("A", "B", "C") if flow else ())
        return Content.from_card(card, tag="Agent workflow", pillar_key="workflows", handle="@AgenticAIGenAI")

    def feed(self, flow: bool, posts: int = 24) -> list[str]:
        recent, seen = [], []
        for n in range(posts):
            spec = pick_spec(self.code_content(n, flow), recent)
            recent.append({"archetype": spec["archetype"], "variant": spec["variant"], "palette": spec["palette"]})
            seen.append(spec["archetype"])
        return seen

    def test_code_posts_are_not_all_one_layout(self):
        for flow in (True, False):
            seen = self.feed(flow)
            share = seen.count("code_spotlight") / len(seen)
            self.assertLessEqual(share, 0.5, (flow, seen))
            self.assertGreaterEqual(len(set(seen)), 3 if flow else 2, (flow, seen))
            for a, b in zip(seen, seen[1:]):
                self.assertNotEqual(a, b)

    def test_every_choice_is_a_valid_spec_that_renders(self):
        recent = []
        for n in range(8):
            c = self.code_content(n, flow=bool(n % 2))
            spec = pick_spec(c, recent)
            design = parse_spec(spec, c)
            self.assertIsNotNone(render(design, c, draw=False).scene)
            recent.append({"archetype": spec["archetype"], "variant": spec["variant"], "palette": spec["palette"]})

    def test_deterministic(self):
        c = self.code_content(3, True)
        history = [{"archetype": "steps", "variant": "list", "palette": "midnight"}]
        self.assertEqual(pick_spec(c, history), pick_spec(c, history))
        self.assertEqual(self.feed(True), self.feed(True))

    def test_posts_without_code_are_chosen_as_before(self):
        rng = random.Random(5)
        for n in range(10):
            card = CardSpec(title=f"No code {n}", subtitle="", points=tuple(Point(f"H{i}", "Body.") for i in range(3)))
            c = Content.from_card(card, tag="Open-source tool", pillar_key="repos", handle="@AgenticAIGenAI")
            self.assertEqual(pick_spec(c, [])["archetype"], compatible(c)[0][0])
            rng.random()


if __name__ == "__main__":
    unittest.main()


def largest_empty_band(scene) -> float:
    """The tallest empty horizontal strip inside the content area, as a share of that area (the footer is excluded)."""
    top, bottom = TG_CARD.margin, TG_CARD.content_bottom
    spans = sorted((max(n.box[1], top), min(n.box[1] + n.box[3], bottom)) for n in scene.nodes
                   if n.box[1] < bottom - 1 and n.box[3] > 0)
    gaps, cursor = [], top
    for a, b in spans:
        if a > cursor:
            gaps.append(a - cursor)
        cursor = max(cursor, b)
    if bottom > cursor:
        gaps.append(bottom - cursor)
    return max(gaps, default=0) / (bottom - top)


class EmptyBandTests(unittest.TestCase):
    """P1.3-1b-3: short cards are drawn larger (1.30 / 1.22 / 1.12) and the body is centred between the header and the
    footer, so no card has one large empty band (the live evaluation's most visible weakness)."""

    SHORT = (0, 1, 3)

    def render_short(self, i, **spec_over):
        c = content_of(SYNTHETIC[i])
        arch, variant = compatible(c)[0]
        spec = parse_spec(make_spec(arch, variant, "midnight", c), c)
        return render(replace(spec, **spec_over) if spec_over else spec, c, draw=False), c

    def old_behaviour(self, i):
        old = (engine.GROW_SPARE, engine.GROW_SCALES, archetypes.LEAD_SHARE)
        engine.GROW_SPARE, engine.GROW_SCALES, archetypes.LEAD_SHARE = 10.0, (1.12,), 0.0  # no growth, no centring
        try:
            return self.render_short(i)[0]
        finally:
            engine.GROW_SPARE, engine.GROW_SCALES, archetypes.LEAD_SHARE = old

    def test_the_largest_empty_band_is_smaller_than_before(self):
        for i in self.SHORT:
            after, _ = self.render_short(i)
            self.assertLess(largest_empty_band(after.scene), largest_empty_band(self.old_behaviour(i).scene), i)

    def test_short_cards_have_no_large_band(self):
        for i in self.SHORT:
            after, _ = self.render_short(i)
            self.assertLessEqual(largest_empty_band(after.scene), 0.25, (i, largest_empty_band(after.scene)))

    def test_centring_alone_shrinks_the_band(self):
        c = content_of(SYNTHETIC[3])
        spec = parse_spec(make_spec("steps", "list", "midnight", c), c)
        old = (engine.GROW_SPARE, archetypes.LEAD_SHARE)
        try:
            engine.GROW_SPARE, archetypes.LEAD_SHARE = 10.0, 0.0  # growth off in both runs: only the centring differs
            before = largest_empty_band(render(spec, c, draw=False).scene)
            archetypes.LEAD_SHARE = 1.0
            after = largest_empty_band(render(spec, c, draw=False).scene)
        finally:
            engine.GROW_SPARE, archetypes.LEAD_SHARE = old
        self.assertLess(after, before)

    def test_only_listed_sizes_are_used_and_a_full_card_is_never_enlarged(self):
        allowed = set(engine.SCALES) | set(engine.GROW_SCALES)
        for i, sample in enumerate(SYNTHETIC):
            c = content_of(sample)
            arch, variant = compatible(c)[0]
            result = render(parse_spec(make_spec(arch, variant, "midnight", c), c), c, draw=False)
            self.assertIn(result.meta["scale"], allowed, i)
            self.assertEqual(qa.blocking(result.warnings), [], i)
        stress = content_of(SYNTHETIC[2])
        spec = parse_spec(make_spec("code_spotlight", "top", "midnight", stress), stress)
        self.assertLess(render(spec, stress, draw=False).meta["scale"], 1.0)

    def test_a_heading_that_would_wrap_blocks_that_size(self):
        c = content_of(SYNTHETIC[0])
        spec = parse_spec(make_spec("comparison", "columns", "midnight", c), c)
        base = render(spec, c, draw=False).scene
        self.assertFalse(engine._heads_wrap_more(base, base))
        heads = [k for k, n in enumerate(base.nodes) if isinstance(n, Text) and n.role == "text:head"]
        self.assertTrue(heads)
        wrapped = Scene(base.width, base.height, base.background, list(base.nodes))
        node = wrapped.nodes[heads[0]]
        wrapped.nodes[heads[0]] = replace(node, lines=node.lines + node.lines)  # the heading now takes two lines
        self.assertTrue(engine._heads_wrap_more(base, wrapped))

    def test_the_grown_card_keeps_the_safe_margins_and_footer(self):
        for i in self.SHORT:
            result, _ = self.render_short(i)
            left, top, right, bottom = TG_CARD.safe
            for t in result.scene.texts():
                x, y, w, h = t.box
                self.assertGreaterEqual(x, left - 1)
                self.assertLessEqual(x + w, right + 1)
            body = [t for t in result.scene.texts() if t.role != "text:brand"]
            self.assertLessEqual(max(t.box[1] + t.box[3] for t in body), TG_CARD.content_bottom + 1)

    def test_the_rendered_grown_card_passes_every_check(self):
        c = content_of(SYNTHETIC[3])
        spec = parse_spec(make_spec("steps", "list", "aurora", c), c)
        result = render(spec, c)
        self.assertGreater(result.meta["scale"], 1.12)
        self.assertEqual(qa.blocking(result.warnings), [])


class WrappedHeadingGrowthTests(unittest.TestCase):
    """P1.3-1b-3 follow-up: a size that wraps a heading is normally skipped, but a card that would otherwise keep a
    large void (the live validation's "MCP vs function calling", band 0.289) is drawn at the largest size that passes."""

    @staticmethod
    def topic(tid):
        from autopost.design.evaluation.dataset import TOPICS
        from autopost.design.evaluation.runner import _content
        return _content(next(t for t in TOPICS if t.id == tid), "@AgenticAIGenAI")

    @staticmethod
    def spec_for(c):
        return parse_spec(make_spec("comparison", "columns", "midnight", c), c)

    def test_a_big_void_is_filled_even_though_a_heading_wraps(self):
        c = self.topic("T09")
        result = render(self.spec_for(c), c, draw=False)
        self.assertGreater(result.meta["scale"], 1.12)
        self.assertLessEqual(largest_empty_band(result.scene), 0.20)
        self.assertEqual(qa.blocking(result.warnings), [])
        heads = [len(t.lines) for t in result.scene.texts() if t.role == "text:head"]
        self.assertGreater(max(heads), 1)  # the price of filling the page: one heading takes two lines

    def test_without_the_exception_the_card_keeps_the_void(self):
        c = self.topic("T09")
        old = engine.WRAP_OK_SPARE
        engine.WRAP_OK_SPARE = 10.0  # the exception is off: wrapped sizes are never used
        try:
            result = render(self.spec_for(c), c, draw=False)
        finally:
            engine.WRAP_OK_SPARE = old
        self.assertLessEqual(result.meta["scale"], 1.0)
        self.assertGreater(largest_empty_band(result.scene), 0.20)

    def test_a_clean_size_is_preferred_over_a_wrapped_one(self):
        c = self.topic("T13")
        result = render(self.spec_for(c), c, draw=False)
        self.assertGreater(result.meta["scale"], 1.0)
        self.assertEqual(max(len(t.lines) for t in result.scene.texts() if t.role == "text:head"), 1)

    def test_the_exception_needs_a_large_void(self):
        c = self.topic("T09")
        result = render(self.spec_for(c), c, draw=False)
        old = engine.WRAP_OK_SPARE
        engine.WRAP_OK_SPARE = 0.95  # the card would have to be 95% empty: not the case
        try:
            held = render(self.spec_for(c), c, draw=False)
        finally:
            engine.WRAP_OK_SPARE = old
        self.assertLess(held.meta["scale"], result.meta["scale"])

    def test_the_rendered_card_passes_every_check(self):
        c = self.topic("T09")
        result = render(self.spec_for(c), c)
        self.assertEqual(qa.blocking(result.warnings), [])
