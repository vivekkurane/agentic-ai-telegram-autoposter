"""The layout engine end to end: real and synthetic cards, a seeded fuzz run, the rule-based picker's variety,
the Telegram adapter's never-raise contract, a design golden, speed, and proof the pipeline does not use it yet."""
import hashlib
import io
import os
import random
import re
import time
import unittest

from autopost import brand as B
from autopost.card import BODY_MAX, HEAD_MAX, SUBTITLE_MAX, TITLE_MAX, CardSpec, Point
from autopost.design import qa, raster
from autopost.design.engine import LayoutError, render, render_any
from autopost.design.fallback import compatible, make_spec, pick_spec
from autopost.design.palettes import DARK_IDS, PALETTE_IDS
from autopost.design.profiles import TG_CARD
from autopost.design.samples import SYNTHETIC, history_cards
from autopost.design.spec import Content, parse_spec
from autopost.design.svgout import to_svg
from autopost.design.telegram import design_card
from autopost.icons import ICON_NAMES

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HANDLE = B.TELEGRAM_HANDLE
WORDS = ("agent", "retrieval", "context", "evaluation", "pipeline", "vector", "prompt", "tool", "memory", "latency",
         "model", "rerank", "chunk", "schema", "guardrail", "orchestrate", "observability", "LangGraph", "MCP", "RAG",
         "k", "a", "of", "to", "in", "and", "with", "fine-tuning", "embeddings", "Kubernetes", "TypeScript")


def content_of(sample) -> Content:
    return Content.from_card(sample["card"], tag=sample["tag"], pillar_key=sample["pillar"], handle=HANDLE,
                             try_it=sample["try_it"])


def phrase(rng: random.Random, limit: int, min_len: int = 3) -> str:
    target = rng.randint(min_len, limit)
    out = ""
    while True:
        word = rng.choice(WORDS)
        trial = f"{out} {word}".strip()
        if len(trial) > target:
            return out or word[:limit]
        out = trial


def random_card(rng: random.Random) -> tuple[CardSpec, str]:
    n = rng.randint(3, 5)
    title = phrase(rng, TITLE_MAX, 8)
    words = title.split()
    card = CardSpec(
        title=title,
        subtitle=phrase(rng, SUBTITLE_MAX) if rng.random() < 0.85 else "",
        points=tuple(Point(phrase(rng, HEAD_MAX), phrase(rng, BODY_MAX, 10),
                           rng.choice(ICON_NAMES) if rng.random() < 0.6 else "") for _ in range(n)),
        code=tuple(phrase(rng, 56, 6) for _ in range(rng.randint(1, 3))) if rng.random() < 0.4 else (),
        flow=tuple(phrase(rng, 16, 2) for _ in range(rng.randint(3, 5))) if rng.random() < 0.4 else (),
        highlight=(rng.choice(words),) if rng.random() < 0.6 else (),
    )
    try_it = phrase(rng, 150, 10) if rng.random() < 0.5 else ""
    return card, try_it


class RealContentTests(unittest.TestCase):
    def test_every_stored_and_synthetic_card_is_designed(self):
        samples = history_cards() + SYNTHETIC
        self.assertGreaterEqual(len(samples), len(SYNTHETIC))
        recent = []
        for s in samples:
            png, note, meta = design_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=HANDLE,
                                          try_it=s["try_it"], recent=recent)
            self.assertIsNotNone(png, (s["card"].title, note))
            self.assertTrue(png.startswith(b"\x89PNG"))
            self.assertEqual(meta["director"], "rules")
            recent.append(meta)

    def test_every_compatible_layout_in_every_palette_for_synthetic_cards(self):
        for s in SYNTHETIC[:2]:
            c = content_of(s)
            for pid in PALETTE_IDS:
                for archetype, variant in compatible(c):
                    spec = parse_spec(make_spec(archetype, variant, pid, c), c)
                    result = render(spec, c, draw=False)
                    self.assertEqual(qa.blocking(result.warnings), [])


class FuzzTests(unittest.TestCase):
    CASES = 1000
    RASTER_EVERY = 25

    def test_seeded_fuzz(self):
        """Every case ends QA-clean or with LayoutError (nothing else escapes); a raster sample of the clean ones
        also passes the ink check, so passing the Scene checks really means the drawn text sits where measured."""
        rng = random.Random(20261218)
        ok = failed = rastered = 0
        for i in range(self.CASES):
            card, try_it = random_card(rng)
            pillar = rng.choice(sorted(B.TG_ACCENT_HEX))
            c = Content.from_card(card, tag=f"Pillar {pillar}", pillar_key=pillar, handle=HANDLE, try_it=try_it)
            archetype, variant = rng.choice(compatible(c))
            spec = parse_spec(make_spec(archetype, variant, rng.choice(PALETTE_IDS), c,
                                        background=rng.choice(("solid", "gradient", "grid", "dots", "glow")),
                                        scale=rng.choice(("compact", "balanced", "display")),
                                        emphasis=rng.choice(("marker", "underline", "color", "none")),
                                        icons=rng.choice(("badge", "inline", "none"))), c)
            try:
                result = render_any(spec, c, draw=False)
            except LayoutError:
                failed += 1
                continue
            ok += 1
            self.assertEqual(qa.blocking(result.warnings), [], card.title)
            if i % self.RASTER_EVERY == 0:
                scene = result.scene
                png = raster.render(to_svg(scene), TG_CARD.width, TG_CARD.height)
                ink = raster.render(to_svg(scene, text_only=True), TG_CARD.width, TG_CARD.height)
                self.assertEqual(qa.blocking(qa.check_png(png, scene, TG_CARD, ink)), [], card.title)
                rastered += 1
        self.assertEqual(ok + failed, self.CASES)
        self.assertGreaterEqual(ok / self.CASES, 0.9, f"only {ok} of {self.CASES} random cards were designed")
        self.assertGreater(rastered, 0)


class PickerTests(unittest.TestCase):
    def test_deterministic(self):
        c = content_of(SYNTHETIC[0])
        self.assertEqual(pick_spec(c), pick_spec(c))

    def test_prefers_code_flow_and_comparison(self):
        self.assertEqual(compatible(content_of(SYNTHETIC[2]))[0][0], "code_spotlight")
        self.assertEqual(compatible(content_of(SYNTHETIC[0]))[0][0], "comparison")

    def test_variety_over_a_simulated_feed(self):
        rng = random.Random(7)
        recent, seen = [], []
        for _ in range(21):
            card, try_it = random_card(rng)
            c = Content.from_card(card, tag="Agent workflow", pillar_key="workflows", handle=HANDLE, try_it=try_it)
            spec = pick_spec(c, recent)
            meta = {"archetype": spec["archetype"], "variant": spec["variant"], "palette": spec["palette"]}
            if recent:
                self.assertNotEqual((meta["archetype"], meta["palette"]),
                                    (recent[-1]["archetype"], recent[-1]["palette"]))
                self.assertNotEqual(meta["palette"], recent[-1]["palette"])
            if len(recent) >= 2:
                self.assertFalse(recent[-2]["archetype"] == recent[-1]["archetype"] == meta["archetype"])
            recent.append(meta)
            seen.append(meta)
        self.assertGreaterEqual(len({m["palette"] for m in seen}), 4)
        self.assertGreaterEqual(len({(m["archetype"], m["variant"]) for m in seen}), 5)

    def test_light_palettes_only_when_allowed(self):
        rng = random.Random(3)
        for _ in range(30):
            card, try_it = random_card(rng)
            c = Content.from_card(card, tag="x", pillar_key=rng.choice(sorted(B.TG_ACCENT_HEX)), handle=HANDLE)
            self.assertIn(pick_spec(c)["palette"], DARK_IDS)


class AdapterTests(unittest.TestCase):
    def test_bad_director_spec_falls_back_to_rules(self):
        s = SYNTHETIC[0]
        png, note, meta = design_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=HANDLE,
                                      spec={"archetype": "nonsense"})
        self.assertIsNotNone(png)
        self.assertIn("rejected", note)
        self.assertEqual(meta["director"], "rules")

    def test_good_spec_is_used(self):
        s = SYNTHETIC[1]
        c = content_of(s)
        png, note, meta = design_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=HANDLE,
                                      spec=make_spec("comparison", "quadrant", "frost", c))
        self.assertEqual((meta["archetype"], meta["palette"], meta["director"]), ("comparison", "frost", "spec"))
        self.assertEqual(note, "")

    def test_never_raises(self):
        from unittest import mock

        s = SYNTHETIC[0]
        for target in ("autopost.design.telegram.render_any", "autopost.design.telegram.pick_spec"):
            with mock.patch(target, side_effect=RuntimeError("boom")):
                png, note, meta = design_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=HANDLE)
            self.assertIsNone(png)
            self.assertIn("design engine skipped", note)
            self.assertEqual(meta, {})
        cjk = CardSpec(title="漢字 漢字", subtitle="", points=(Point("一", "二"), Point("三", "四"), Point("五", "六")))
        png, note, _ = design_card(cjk, tag="x", pillar_key="repos", handle=HANDLE)
        self.assertIsNone(png)  # the font cannot draw it: no design, a reason instead
        self.assertIn("glyph", note)


class GoldenAndSpeedTests(unittest.TestCase):
    # A coordinate-free signature of one design (layout chosen, every node's kind, role, ref, colours and text).
    # Coordinates are left out on purpose: they come from FreeType, whose version may differ on the runner, and a
    # golden that breaks there would stop the "Run tests" step before a post. Update deliberately, after reviewing
    # the preview contact sheet, when the design is meant to change.
    SIGNATURE_SHA256 = "77baae1f4afce486d1c7f7f9b0999d940cdeb69020821601ada02a936201bf96"

    @staticmethod
    def signature(result) -> str:
        parts = [repr(sorted((k, v) for k, v in result.meta.items() if k in ("archetype", "variant", "palette",
                                                                           "background", "scale", "dropped")))]
        for node in result.scene.nodes:
            fields = [type(node).__name__, node.role]
            for name in ("ref", "fill", "stroke", "name", "size", "weight", "mono", "anchor"):
                if hasattr(node, name):
                    fields.append(repr(getattr(node, name)))
            if hasattr(node, "lines"):
                fields.append(repr(node.text))
                fields.append(repr(sorted({colour for line in node.lines for _, colour in line})))
            parts.append("|".join(fields))
        return "\n".join(parts)

    def _result(self):
        c = content_of(SYNTHETIC[1])
        spec = parse_spec(make_spec("comparison", "quadrant", "midnight", c, background="grid"), c)
        return render(spec, c, draw=False)

    def test_design_golden(self):
        digest = hashlib.sha256(self.signature(self._result()).encode("utf-8")).hexdigest()
        self.assertEqual(digest, self.SIGNATURE_SHA256)

    def test_svg_is_deterministic(self):
        self.assertEqual(to_svg(self._result().scene), to_svg(self._result().scene))

    def test_render_time(self):
        c = content_of(history_cards()[0] if history_cards() else SYNTHETIC[0])
        spec = parse_spec(pick_spec(c), c)
        render_any(spec, c)  # warm the font caches
        started = time.perf_counter()
        result = render_any(spec, c)
        elapsed = time.perf_counter() - started
        self.assertIsNotNone(result.png)
        self.assertLess(elapsed, 3.0)  # budget 1.0 s locally, 1.5 s on the runner; generous here to avoid flakes


class NotWiredYetTests(unittest.TestCase):
    def test_pipeline_does_not_import_the_design_engine(self):
        # P1.3-1b-2a: main.py imports exactly one light module, design_step (it loads the engine only behind the flag).
        for name in ("main.py", os.path.join("autopost", "drafter.py"), os.path.join("autopost", "svgcard.py"),
                     os.path.join("autopost", "card.py"), os.path.join("autopost", "config.py")):
            with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
                text = fh.read()
            if name == "main.py":
                allowed = "from autopost.design import design_step"
                self.assertEqual(text.count(allowed), 1)
                text = text.replace(allowed, "")
            self.assertIsNone(re.search(r"autopost\.design|from \.design|import design", text), name)

    def test_no_design_flag_yet(self):
        with open(os.path.join(ROOT, "autopost", "config.py"), encoding="utf-8") as fh:
            self.assertNotIn("DESIGN_ENGINE", fh.read())


if __name__ == "__main__":
    unittest.main()
