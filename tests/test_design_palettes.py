"""Design palettes in brand.json: validation, WCAG contrast of every palette, and no colour literals in the engine."""
import copy
import glob
import json
import os
import re
import unittest

from autopost import brand as B
from autopost.design.palettes import PALETTES, best_on, blend, contrast, identity, readable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class BrandDesignSectionTests(unittest.TestCase):
    def setUp(self):
        with open(B.BRAND_PATH, encoding="utf-8") as fh:
            self.data = json.load(fh)

    def test_eight_palettes_loaded(self):
        self.assertEqual(set(PALETTES), {"midnight", "graphite", "blueprint", "aurora", "carbon", "paper", "sand",
                                         "frost"})
        self.assertEqual(PALETTES["midnight"].bg, B.TG_COLORS["bg_top"])  # the current card look is one palette

    def test_section_is_optional(self):
        data = copy.deepcopy(self.data)
        del data["design"]
        B.validate(data)  # no error

    def test_invalid_palettes_rejected(self):
        cases = [
            lambda p: p["midnight"].update(bg="#GGGGGG"),
            lambda p: p["midnight"].update(mode="sepia"),
            lambda p: p["midnight"].update(accents=["#ffffff"]),
            lambda p: p["midnight"].pop("text"),
            lambda p: p.update({"Bad Id": dict(p["midnight"])}),
        ]
        for mutate in cases:
            data = copy.deepcopy(self.data)
            mutate(data["design"]["palettes"])
            with self.assertRaises(B.BrandError):
                B.validate(data)
        data = copy.deepcopy(self.data)
        data["design"]["palettes"] = {}
        with self.assertRaises(B.BrandError):
            B.validate(data)


class ContrastTests(unittest.TestCase):
    def test_wcag_formula(self):
        self.assertAlmostEqual(contrast("#000000", "#ffffff"), 21.0, places=2)
        self.assertAlmostEqual(contrast("#777777", "#777777"), 1.0, places=5)

    def test_every_palette_reads_well(self):
        for p in PALETTES.values():
            for role in ("text", "soft", "muted"):
                for bg in (p.bg, p.bg2, p.surface):
                    self.assertGreaterEqual(contrast(getattr(p, role), bg), 4.5, f"{p.id} {role} on {bg}")
            self.assertGreaterEqual(contrast(p.code_text, p.code_bg), 4.5, p.id)
            for bg in (p.bg, p.bg2):
                self.assertGreaterEqual(contrast(p.mark, bg), 3.0, f"{p.id} mark")
            for accent in p.accents:
                for bg in (p.bg, p.bg2, p.surface):
                    self.assertGreaterEqual(contrast(accent, bg), 3.0, f"{p.id} accent {accent}")
                self.assertGreaterEqual(contrast(best_on(accent), accent), 4.5, f"{p.id} text on {accent}")

    def test_pillar_pill_text_always_readable(self):
        for key in B.TG_ACCENT_HEX:
            self.assertGreaterEqual(contrast(best_on(identity(key)), identity(key)), 4.5, key)

    def test_helpers(self):
        self.assertEqual(blend("#ffffff", "#000000", 0.5), "#808080")
        self.assertEqual(readable("#ffffff", "#000000", ("#ffffff",)), "#000000")
        self.assertEqual(identity("unknown"), B.TG_ACCENT_HEX[B.TG_DEFAULT_ACCENT])


class NoColourLiteralsTests(unittest.TestCase):
    def test_engine_reads_colours_from_brand_json(self):
        files = glob.glob(os.path.join(ROOT, "autopost", "design", "*.py"))
        self.assertTrue(files)
        for path in files:
            with open(path, encoding="utf-8") as fh:
                source = fh.read()
            self.assertIsNone(re.search(r"#[0-9a-fA-F]{6}\b", source), path)


if __name__ == "__main__":
    unittest.main()
