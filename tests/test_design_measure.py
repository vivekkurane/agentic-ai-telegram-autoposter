"""Text measurement: parity with what resvg draws, wrapping that never truncates, and glyph coverage."""
import io
import unittest

from autopost.design import measure as M
from autopost.design import raster

SAMPLES = ("Diagnose RAG failures with four Ragas metrics", "pip install some-package --upgrade --quiet")


def ink_width(text: str, size: int, weight: int, mono: bool) -> int:
    from PIL import Image

    family = "JetBrains Mono" if mono else "IBM Plex Sans"
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="3000" height="200"><text x="10" y="120" '
           f'font-family="{family}" font-size="{size}" font-weight="{weight}" fill="#000">{text}</text></svg>')
    alpha = Image.open(io.BytesIO(raster.render(svg, 3000, 200))).getchannel("A").point(lambda v: 255 if v > 48 else 0)
    box = alpha.getbbox()
    return box[2] - 10


class ParityTests(unittest.TestCase):
    def test_measured_width_matches_resvg_within_2_percent(self):
        for mono in (False, True):
            for weight in ((400,) if mono else (400, 700)):
                for size in (20, 26, 34, 56, 96):
                    for text in SAMPLES:
                        ratio = ink_width(text, size, weight, mono) / M.width(text, size, weight, mono)
                        # ink is never wider than measured (beyond 2%), and not much narrower (side bearings only)
                        self.assertLessEqual(ratio, 1.02, (mono, weight, size, text))
                        self.assertGreaterEqual(ratio, 0.96, (mono, weight, size, text))

    def test_weight_axis_applies(self):
        self.assertGreater(M.width(SAMPLES[0], 56, 700), M.width(SAMPLES[0], 56, 400))


class WrapTests(unittest.TestCase):
    def test_wrap_fits_and_keeps_every_word(self):
        text = "Split retrieval problems from generation problems before you tune anything at all"
        lines = M.wrap(text, 34, 500)
        self.assertEqual(" ".join(lines), text)
        for line in lines:
            self.assertTrue(M.fits(line, 34, 500))

    def test_never_truncates(self):
        self.assertIsNone(M.wrap("one two three four five six seven", 40, 200, max_lines=1))
        self.assertIsNone(M.wrap("Supercalifragilisticexpialidocious", 60, 200))  # a word wider than the box

    def test_balance_keeps_line_count_and_evens_lines(self):
        text = "Evaluate Agentic RAG in Three Layers of checks"
        greedy = M.wrap(text, 64, 936, weight=700)
        balanced = M.wrap(text, 64, 936, weight=700, balance=True)
        self.assertEqual(len(greedy), len(balanced))
        widths = [M.width(line, 64, 700) for line in balanced]
        greedy_w = [M.width(line, 64, 700) for line in greedy]
        self.assertLessEqual(max(widths) - min(widths), max(greedy_w) - min(greedy_w))

    def test_empty(self):
        self.assertEqual(M.wrap("", 30, 100), ())


class GlyphTests(unittest.TestCase):
    def test_coverage(self):
        for ch in "aZ09é→–—“”":
            self.assertTrue(M.has_glyph(ch), ch)
        self.assertTrue(M.has_glyph(" "))
        self.assertFalse(M.has_glyph("漢"))
        self.assertEqual(M.missing_glyphs("RAG 漢字"), "字漢")


if __name__ == "__main__":
    unittest.main()
