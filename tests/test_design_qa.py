"""Visual QA: a clean design passes; each kind of defect, planted in a real scene, is caught by its own check."""
import io
import unittest
from dataclasses import replace

from autopost.design import qa, raster
from autopost.design.engine import render
from autopost.design.fallback import make_spec
from autopost.design.profiles import TG_CARD
from autopost.design.samples import SYNTHETIC
from autopost.design.scene import Icon, Text
from autopost.design.spec import Content, parse_spec
from autopost.design.svgout import to_svg

S = SYNTHETIC[0]
CONTENT = Content.from_card(S["card"], tag=S["tag"], pillar_key=S["pillar"], handle="@AgenticAIGenAI")


def clean_scene():
    spec = parse_spec(make_spec("steps", "cards", "midnight", CONTENT), CONTENT)
    return render(spec, CONTENT, draw=False).scene


def codes(scene, content=CONTENT):
    return {i.code for i in qa.blocking(qa.check_scene(scene, TG_CARD, content))}


def swap(scene, ref, **changes):
    for k, node in enumerate(scene.nodes):
        if isinstance(node, Text) and node.ref == ref:
            scene.nodes[k] = replace(node, **changes)
            return scene
    raise AssertionError(ref)


def find(scene, ref) -> Text:
    return next(n for n in scene.nodes if isinstance(n, Text) and n.ref == ref)


class SceneCheckTests(unittest.TestCase):
    def test_clean_scene_passes(self):
        self.assertEqual(codes(clean_scene()), set())

    def test_min_font(self):
        self.assertIn("min_font", codes(swap(clean_scene(), "points[0].body", size=18)))

    def test_overflow(self):
        scene = clean_scene()
        self.assertIn("overflow", codes(swap(scene, "points[0].body", max_w=find(scene, "points[0].body").max_w / 3)))

    def test_clipped_and_safe_area(self):
        self.assertIn("clipped", codes(swap(clean_scene(), "title", x=1000)))
        self.assertIn("safe_area", codes(swap(clean_scene(), "title", x=40)))

    def test_container(self):
        scene = clean_scene()
        node = find(scene, "points[1].head")
        self.assertIn("container", codes(swap(scene, "points[1].head", container=(node.x, node.y, 10, 10))))

    def test_overlap(self):
        scene = clean_scene()
        title = find(scene, "title")
        self.assertIn("overlap", codes(swap(scene, "subtitle", y=title.y)))

    def test_contrast(self):
        scene = clean_scene()
        node = find(scene, "points[0].body")
        dark = tuple(tuple((t, node.bg[0]) for t, _ in line) for line in node.lines)
        self.assertIn("contrast", codes(swap(scene, "points[0].body", lines=dark)))

    def test_incomplete_duplicate_mismatch(self):
        scene = clean_scene()
        scene.nodes = [n for n in scene.nodes if not (isinstance(n, Text) and n.ref == "points[2].body")]
        self.assertIn("incomplete", codes(scene))
        scene = clean_scene()
        scene.nodes.append(replace(find(scene, "title"), y=700, x=100))
        self.assertIn("duplicate", codes(scene))
        scene = clean_scene()
        node = find(scene, "points[0].head")
        self.assertIn("text_mismatch", codes(swap(scene, "points[0].head", lines=((("Invented", node.lines[0][0][1]),),),
                                                  widths=(100.0,))))

    def test_unexpected_text_and_brand(self):
        scene = clean_scene()
        head = find(scene, "points[0].head")
        scene.nodes.append(replace(head, ref="", y=900, lines=((("Buy now", head.lines[0][0][1]),),), widths=(80.0,)))
        self.assertIn("unexpected_text", codes(scene))
        scene = clean_scene()
        scene.nodes = [n for n in scene.nodes if not (isinstance(n, Text) and n.ref == "footer")]
        self.assertIn("brand", codes(scene))
        scene = clean_scene()
        self.assertIn("brand", codes(swap(scene, "handle", lines=((("@someone", "#ffffff"),),))))

    def test_missing_icon_and_glyph(self):
        scene = clean_scene()
        scene.nodes.append(Icon(500, 1150, 40, "not_an_icon", "#ffffff"))
        self.assertIn("missing_icon", codes(scene))
        cjk = replace(CONTENT, title="RAG 漢字")
        scene = clean_scene()
        node = find(scene, "title")
        self.assertIn("glyph", codes(swap(scene, "title", lines=((("RAG 漢字", node.lines[0][0][1]),),),
                                          widths=(200.0,)), cjk))

    def test_dimensions(self):
        scene = clean_scene()
        scene.width = 1000
        self.assertIn("dimensions", codes(scene))


class SvgAndPngCheckTests(unittest.TestCase):
    def test_engine_svg_is_safe(self):
        self.assertEqual(qa.check_svg(to_svg(clean_scene()), TG_CARD), [])

    def test_bad_svg(self):
        self.assertEqual(qa.check_svg("<svg", TG_CARD)[0].code, "invalid_svg")
        unsafe = '<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="1350"><script>x</script></svg>'
        self.assertIn("unsafe_svg", {i.code for i in qa.check_svg(unsafe, TG_CARD)})
        small = '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"/>'
        self.assertIn("dimensions", {i.code for i in qa.check_svg(small, TG_CARD)})

    def test_png_checks(self):
        from PIL import Image

        scene = clean_scene()
        svg = to_svg(scene)
        png = raster.render(svg, 1080, 1350)
        ink = raster.render(to_svg(scene, text_only=True), 1080, 1350)
        self.assertEqual(qa.check_png(png, scene, TG_CARD, ink), [])

        buf = io.BytesIO()
        Image.new("RGB", (1080, 1350), "black").save(buf, "PNG")
        self.assertIn("blank", {i.code for i in qa.check_png(buf.getvalue(), scene, TG_CARD)})
        buf = io.BytesIO()
        Image.new("RGB", (500, 500), "black").save(buf, "PNG")
        self.assertIn("dimensions", {i.code for i in qa.check_png(buf.getvalue(), scene, TG_CARD)})

        stray = Image.open(io.BytesIO(ink)).convert("RGBA")
        stray.paste((255, 0, 0, 255), (5, 5, 30, 30))  # ink in the top-left corner, where no text was laid out
        buf = io.BytesIO()
        stray.save(buf, "PNG")
        self.assertIn("ink_outside", {i.code for i in qa.check_png(png, scene, TG_CARD, buf.getvalue())})


if __name__ == "__main__":
    unittest.main()
