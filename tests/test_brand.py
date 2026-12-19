"""P1.3-0: brand.json is the single source of the visual identity, and moving the values there changed nothing."""
import copy
import hashlib
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timezone

import main
from autopost import brand as B
from autopost import card, config, icons, imageprompt, instagram, notespdf, reelrender, svgcard, validate
from autopost.card import CardSpec, Point
from autopost.cheatsheet import CheatSheetDraft
from autopost.drafter import Draft
from autopost.history import load_history, save_history
from autopost.pillars import PILLARS
from autopost.poll import PollDraft
from autopost.statefiles import merge_history

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2026, 12, 18, 4, 30, tzinfo=timezone.utc)


def raw_brand() -> dict:
    with open(B.BRAND_PATH, encoding="utf-8") as fh:
        return json.load(fh)


class LoadTests(unittest.TestCase):
    def test_the_shipped_brand_json_loads_and_is_read_only(self):
        brand = B.load()
        self.assertEqual(brand["schema_version"], 1)
        with self.assertRaises(TypeError):
            brand["channel"]["telegram_handle"] = "@someone"  # type: ignore[index]
        with self.assertRaises(TypeError):
            B.BRAND["telegram"]["colors"]["bg_top"] = "#000000"  # type: ignore[index]

    def test_the_fonts_and_logo_it_names_exist(self):
        for name in B.FONT_FILES.values():
            self.assertTrue(os.path.exists(os.path.join(B.FONTS_DIR, name)), name)
        self.assertTrue(os.path.exists(B.LOGO_PATH))
        self.assertEqual(os.path.normcase(B.FONTS_DIR), os.path.normcase(os.path.join(ROOT, "assets", "fonts")))

    def test_rgb_converts_hex(self):
        self.assertEqual(B.rgb("#38bdf8"), (56, 189, 248))
        for bad in ("38bdf8", "#38BDF8", "#38bdf", "#38bdf8ff", None, 12):
            with self.assertRaises(B.BrandError):
                B.rgb(bad)


class InvalidBrandTests(unittest.TestCase):
    def load_with(self, mutate=None, text=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "brand.json")
            if text is None:
                data = raw_brand()
                if mutate:
                    mutate(data)
                text = json.dumps(data)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            return B.load(path)

    def assert_rejected(self, mutate=None, text=None, contains=""):
        with self.assertRaises(B.BrandError) as ctx:
            self.load_with(mutate, text)
        self.assertIn(contains, str(ctx.exception))

    def test_a_copy_of_the_real_file_loads(self):
        self.assertEqual(self.load_with()["channel"]["telegram_link"], "t.me/AgenticAIGenAI")

    def test_a_missing_file_is_reported(self):
        with self.assertRaises(B.BrandError) as ctx:
            B.load(os.path.join(tempfile.gettempdir(), "no-such-dir-p13", "brand.json"))
        self.assertIn("not found", str(ctx.exception))

    def test_broken_json_is_reported(self):
        self.assert_rejected(text="{not json", contains="could not be read")
        self.assert_rejected(text="[]", contains="JSON object")

    def test_a_wrong_schema_version_is_rejected(self):
        self.assert_rejected(lambda d: d.update(schema_version=2), contains="schema_version")

    def test_missing_sections_and_values_are_rejected(self):
        self.assert_rejected(lambda d: d.pop("reel"), contains="reel")
        self.assert_rejected(lambda d: d["telegram"]["accents"].pop("research"), contains="telegram.accents.research")
        self.assert_rejected(lambda d: d["telegram"]["colors"].pop("bg_top"), contains="telegram.colors.bg_top")
        self.assert_rejected(lambda d: d["reel"]["themes"]["dark"].pop("chip"), contains="reel.themes.dark.chip")
        self.assert_rejected(lambda d: d["fonts"]["files"].pop("icons"), contains="fonts.files.icons")
        self.assert_rejected(lambda d: d["text"].update(card_footer="  "), contains="text.card_footer")

    def test_bad_values_are_rejected(self):
        self.assert_rejected(lambda d: d["telegram"]["colors"].update(muted="grey"), contains="telegram.colors.muted")
        self.assert_rejected(lambda d: d["reel"]["colors"].update(blue="#2F4BD8"), contains="reel.colors.blue")
        self.assert_rejected(lambda d: d["telegram"].update(steps=[]), contains="telegram.steps")
        self.assert_rejected(lambda d: d["reel"].update(window_dots=["#ff5f57", "red"]), contains="reel.window_dots[1]")
        self.assert_rejected(lambda d: d["telegram"].update(default_accent="poll"), contains="default_accent")
        self.assert_rejected(lambda d: d["channel"].update(telegram_handle="AgenticAIGenAI"), contains="start with @")
        self.assert_rejected(lambda d: d["text"].update(caption_footer="Join us"), contains="caption_footer")


class SameValuesAsBeforeTests(unittest.TestCase):
    """The values the renderers used before P1.3-0, written out. Changing the look later means changing brand.json
    AND this test on purpose, so a colour cannot drift by accident."""

    def test_telegram_card_constants(self):
        self.assertEqual(card.ACCENTS, {
            "repos": (56, 189, 248), "workflows": (167, 139, 250), "research": (52, 211, 153), "roundup": (251, 191, 36),
            "cheatsheet": (244, 114, 182), "interview": (251, 146, 60), "studynotes": (45, 212, 191),
        })
        self.assertEqual(card.DEFAULT_ACCENT, (56, 189, 248))
        self.assertEqual((card.BG_TOP, card.BG_BOTTOM), ((11, 16, 32), (22, 30, 58)))
        self.assertEqual((card.WHITE, card.MUTED, card.SOFT), ((248, 250, 252), (148, 163, 184), (203, 213, 225)))
        self.assertEqual((card.PANEL, card.CODE_BG, card.CODE_TEXT), ((30, 41, 59), (8, 12, 24), (226, 232, 240)))
        self.assertEqual(card.PALETTE, ((56, 189, 248), (52, 211, 153), (167, 139, 250), (251, 146, 60)))
        self.assertEqual((card.YELLOW, card.INK, card.TINT_BASE), ((250, 204, 21), (17, 24, 39), (14, 20, 42)))
        self.assertEqual((card.SANS, card.MONO, icons.FONT_FILE), ("IBMPlexSans.ttf", "JetBrainsMono.ttf", "MaterialIcons-Regular.ttf"))
        self.assertEqual(card.FOOTER_TEXT, "Save  |  Forward to an AI builder")

    def test_handles_links_and_footers(self):
        self.assertEqual(config.DEFAULT_HANDLE, "@AgenticAIGenAI")
        self.assertEqual((imageprompt.TELEGRAM_HANDLE, imageprompt.INSTAGRAM_HANDLE), ("@AgenticAIGenAI", "@agenticai.genai"))
        self.assertEqual(instagram.DEFAULT_HANDLE, "agenticai.genai")
        self.assertEqual(notespdf.LINK, "t.me/AgenticAIGenAI")
        self.assertEqual(validate.footer_for("@X"), "📲 Forward to an AI builder | Join @X")
        self.assertEqual(validate.ensure_footer("Body\n\n📲 Forward to an AI builder | Join @old", "@X"),
                         "Body\n\n📲 Forward to an AI builder | Join @X")

    def test_pdf_constants(self):
        self.assertEqual((notespdf.NAVY, notespdf.NAVY_2, notespdf.INK, notespdf.MUTED), ("#0b1020", "#161e3a", "#0f172a", "#475569"))
        self.assertEqual((notespdf.TITLE, notespdf.RULE, notespdf.CODE_TEXT, notespdf.CODE_BG), ("#ffffff", "#e2e8f0", "#e2e8f0", "#0b1020"))
        self.assertEqual((notespdf.COVER_MUTED, notespdf.COVER_SOFT), ("#94a3b8", "#cbd5e1"))
        self.assertEqual(notespdf.FONT_FILES, {"Body": "IBMPlexSans-Regular.ttf", "Bold": "IBMPlexSans-Bold.ttf", "Mono": "JetBrainsMono-Regular.ttf"})

    def test_reel_constants(self):
        self.assertEqual(reelrender.LIGHT, {
            "bg": (243, 243, 246), "dots": (232, 232, 237), "ink": "#111318", "muted": "#8a8c98", "card": "#ffffff",
            "line": "#e3e3e9", "chip": "#ffffff", "spoken": "#111318", "unspoken": "#a4a6b2",
        })
        self.assertEqual(reelrender.DARK, {
            "bg": (12, 13, 16), "dots": (24, 25, 31), "ink": "#f4f4f7", "muted": "#8d8f9c", "card": "#1b1c22",
            "line": "#2b2c34", "chip": "#1b1c22", "spoken": "#f4f4f7", "unspoken": "#6d6f7c",
        })
        R = reelrender
        self.assertEqual((R.BLUE, R.ORANGE, R.GREEN, R.RED, R.TERMINAL), ("#2f4bd8", "#e0603a", "#22a06b", "#e5484d", "#0b0c0f"))
        self.assertEqual((R.TERMINAL_TEXT, R.SHADOW, R.WHITE, R.CARD_INK), ("#e5e7ef", "#10131f", "#ffffff", "#111318"))
        self.assertEqual((R.SLOT_LIGHT, R.SLOT_DARK, R.BADGE_LIGHT, R.BADGE_DARK, R.STAR, R.PLANE),
                         ("#16171c", "#2a2b33", "#e8ebff", "#2a2c44", "#e6a700", "#2aa3de"))
        self.assertEqual(tuple(R.WINDOW_DOTS), ("#ff5f57", "#febc2e", "#28c840"))
        self.assertEqual((R.SANS, R.SANS_BOLD, R.MONO), ("IBMPlexSans-Regular.ttf", "IBMPlexSans-Bold.ttf", "JetBrainsMono-Regular.ttf"))
        self.assertEqual(R.FONT_FILES, ("IBMPlexSans.ttf", "JetBrainsMono.ttf"))
        self.assertEqual((R.SANS_FAMILY, R.MONO_FAMILY), ("IBM Plex Sans", "JetBrains Mono"))

    def test_the_reel_keeps_two_themes_distinct_from_the_card(self):
        self.assertIsNot(reelrender.LIGHT, reelrender.DARK)
        self.assertNotEqual(B.REEL_COLORS_MAP["blue"], B.TG_ACCENT_HEX["repos"])  # two designs, on purpose


class PromptGoldenTests(unittest.TestCase):
    """The prompt texts are byte-identical to the ones before P1.3-0 (hashes recorded from the old code)."""

    CARD = CardSpec(
        title="Build a RAG eval loop in four steps", subtitle="Split retrieval problems from generation problems before tuning",
        points=(Point("Collect questions", "Pull 20 real user questions from logs.", "search"),
                Point("Score retrieval", "Check context precision and recall.", "analytics"),
                Point("Score answers", "Faithfulness and answer relevance.", "check_circle")),
        code=("pip install ragas",), flow=("Query", "Retrieve", "Generate", "Judge"), highlight=("RAG", "eval"),
    )

    @staticmethod
    def sha(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def test_svg_card_system_prompt_is_unchanged(self):
        self.assertEqual(self.sha(svgcard.SYSTEM), "0d26656917728628ac67606c4d1645c75d37b26bdbb2266aecbbf47b35ba2684")
        self.assertIn("Cycle accents: #38bdf8 blue, #34d399 green, #a78bfa purple, #fb923c orange.", svgcard.SYSTEM)

    def test_svg_accent_names_are_unchanged(self):
        self.assertEqual(svgcard.ACCENT_NAMES, {
            "repos": "sky blue #38bdf8", "workflows": "violet #a78bfa", "research": "emerald green #34d399",
            "roundup": "amber #fbbf24", "cheatsheet": "pink #f472b6", "interview": "orange #fb923c", "studynotes": "teal #2dd4bf",
        })
        self.assertEqual(svgcard.DEFAULT_ACCENT_NAME, "sky blue #38bdf8")

    def test_image_prompts_are_unchanged(self):
        self.assertEqual(self.sha(imageprompt.build_prompt(self.CARD, pillar_key="repos", try_it="Run it")), "6ac1d656c93cac82817ecf0aebb2b67da2f2febf980035c3617b7c835a8a6031")
        self.assertEqual(self.sha(imageprompt.build_prompt(self.CARD, pillar_key="unknown", wide=True)), "a332854f63ed014b96fcf61b73cb769cdf0b4034ea3c833580fd291c09ff0eaa")
        self.assertIn("(#0B1020 to #161E3A)", imageprompt.build_prompt(self.CARD, pillar_key="repos"))


class NoStrayBrandLiteralsTests(unittest.TestCase):
    """Brand colours, handles, fonts and footers in the migrated renderers come from brand.json, not from literals."""

    FILES = ("card.py", "svgcard.py", "imageprompt.py", "notespdf.py", "reelrender.py", "config.py", "instagram.py", "icons.py", "validate.py")
    PATTERNS = (
        re.compile(r"#[0-9a-fA-F]{6}\b"),
        re.compile(r"AgenticAIGenAI|agenticai\.genai"),
        re.compile(r"Forward to an AI builder"),
        re.compile(r"IBMPlex\w*\.ttf|JetBrainsMono\w*\.ttf|MaterialIcons\w*\.ttf"),
    )

    def test_no_brand_literal_is_left_in_code_lines(self):
        for name in self.FILES:
            with open(os.path.join(ROOT, "autopost", name), encoding="utf-8") as fh:
                for number, line in enumerate(fh, 1):
                    if line.lstrip().startswith("#"):  # a comment line may describe a value
                        continue
                    for pattern in self.PATTERNS:
                        self.assertIsNone(pattern.search(line), f"{name}:{number}: {line.strip()}")


class ImageSourceHistoryTests(unittest.TestCase):
    def record(self, pillar, draft, status="published"):
        history: list[dict] = []
        main._record(history, NOW, PILLARS[pillar], "am", draft, status)
        return history[0]

    def test_each_kind_of_picture_is_recorded(self):
        self.assertEqual(self.record("repos", Draft("t", "H", [], image=b"png", image_source="svg"))["image_source"], "svg")
        self.assertEqual(self.record("repos", Draft("t", "H", [], image=b"png"))["image_source"], "card")
        self.assertEqual(self.record("repos", Draft("t", "H", []))["image_source"], "text")
        album = CheatSheetDraft("t", "Album", (), images=(b"a", b"b"))
        self.assertEqual(self.record("cheatsheet", album)["image_source"], "album")
        self.assertEqual(self.record("cheatsheet", CheatSheetDraft("t", "Album", ()))["image_source"], "text")
        self.assertNotIn("image_source", self.record("poll", PollDraft("q?", ("a", "b"))))

    def test_the_values_are_the_documented_ones(self):
        self.assertEqual(main.IMAGE_SOURCES, ("svg", "card", "album", "text", "design"))  # "design": P1.3-1b-2a, dry runs only

    def test_old_entries_without_the_field_still_load_merge_and_save(self):
        old = [{"date": "2026-12-09", "slot": "am", "pillar": "repos", "headline": "Old post", "urls": ["https://x.y"],
                "status": "published", "message_id": 40}]
        new = self.record("repos", Draft("t", "New post", [], image=b"png"))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "history.json")
            save_history(path, old + [new])
            loaded = load_history(path)
        self.assertNotIn("image_source", loaded[0])
        self.assertEqual(loaded[1]["image_source"], "card")
        self.assertEqual(loaded[0], old[0])  # untouched, not migrated
        # The same post with and without the field is still one post when two runs' files are merged.
        with_field = dict(old[0], image_source="card")
        self.assertEqual(len(merge_history([old[0]], [with_field])), 1)
        self.assertEqual(len(merge_history([with_field], copy.deepcopy(old))), 1)

    def test_the_real_history_file_still_loads(self):
        entries = load_history(os.path.join(ROOT, "history.json"))
        self.assertTrue(entries)
        for entry in entries:
            source = entry.get("image_source")
            self.assertIn(source, (None, *main.IMAGE_SOURCES))


if __name__ == "__main__":
    unittest.main()
