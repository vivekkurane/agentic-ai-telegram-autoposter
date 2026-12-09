import io
import os
import unittest

from PIL import Image, ImageDraw, ImageFont

from autopost import card as card_mod
from autopost.card import (
    CardSpec, Point, card_from_dict, card_to_dict, parse_card, render_card, render_wide_card,
)
from autopost.drafter import STANDARD_SPEC
from autopost.icons import FONT_FILE, ICON_NAMES, ICONS, icon_char

FLOW = ("Extract", "Validate", "Repair", "Human review")
RICH = CardSpec(
    "LangGraph Validate-Repair Loop With Human Escalation", "Explicit routing and checkpoints",
    (Point("Define the nodes", "Add extract, validate and repair nodes.", "account_tree"),
     Point("Route on validation", "Conditional edges send ok to END or retry.", "alt_route"),
     Point("Compile with a checkpointer", "A run can pause and resume.", "sync")),
    ("git clone https://example.com/x.git",), FLOW, ("Validate-Repair", "Escalation"),
)


def size(png):
    return Image.open(io.BytesIO(png)).size


def raw_card(**overrides):
    data = {
        "title": "Debug RAG: retrieval vs generation", "subtitle": "s",
        "points": [{"head": f"Head {i}", "body": f"Body {i}", "icon": "search"} for i in range(3)],
        "code": [],
    }
    data.update(overrides)
    return data


class IconTests(unittest.TestCase):
    def test_every_icon_is_a_real_glyph_in_the_bundled_font(self):
        font = ImageFont.truetype(os.path.join(card_mod.FONT_DIR, FONT_FILE), 64)
        def look(char):  # the glyph drawn on a small canvas, as bytes
            canvas = Image.new("L", (96, 96), 0)
            ImageDraw.Draw(canvas).text((8, 8), char, font=font, fill=255)
            return canvas.tobytes()

        missing = look(chr(0xFFFF))  # what a codepoint the font does not have looks like
        for name, char in ICONS.items():
            self.assertNotEqual(look(char), missing, name)

    def test_names_are_unique_and_lookup_is_strict(self):
        self.assertEqual(len(ICON_NAMES), len(set(ICON_NAMES)))
        self.assertTrue(icon_char("search"))
        for bad in ("nope", "", None, 5):
            self.assertEqual(icon_char(bad), "")

    def test_the_drafting_prompt_lists_the_icons(self):
        for name in ("search", "account_tree", "rocket_launch"):
            self.assertIn(name, STANDARD_SPEC)
        self.assertNotIn("ICON_LIST", STANDARD_SPEC)

    def test_the_font_licence_is_bundled(self):
        self.assertTrue(os.path.exists(os.path.join(card_mod.FONT_DIR, "LICENSE-MaterialIcons-Apache-2.0.txt")))


class ParseTests(unittest.TestCase):
    def test_icons_flow_and_highlight_are_kept_when_valid(self):
        card, issues = parse_card(raw_card(flow=["A", "B", "C"], highlight=["RAG", "retrieval"]))
        self.assertEqual(issues, [])
        self.assertEqual([p.icon for p in card.points], ["search"] * 3)
        self.assertEqual(card.flow, ("A", "B", "C"))
        self.assertEqual(card.highlight, ("RAG", "retrieval"))

    def test_unusable_extras_are_dropped_without_failing_the_card(self):
        data = raw_card(flow=["only", "two"], highlight=["notinthetitle", "RAG", "RAG"])
        data["points"][0]["icon"] = "made_up_icon"
        card, issues = parse_card(data)
        self.assertEqual(issues, [])
        self.assertEqual(card.points[0].icon, "")
        self.assertEqual(card.flow, ())
        self.assertEqual(card.highlight, ("RAG",))
        self.assertEqual(parse_card(raw_card(flow=["a" * 17, "b", "c"]))[0].flow, ())
        # a short phrase is fine when every word is in the title; a phrase with a stranger is not
        self.assertEqual(parse_card(raw_card(highlight=["Debug RAG", "RAG banana"]))[0].highlight, ("Debug RAG",))
        self.assertEqual(parse_card(raw_card(highlight=["RAG:"]))[0].highlight, ("RAG:",))
        self.assertEqual(parse_card(raw_card(flow="not a list", highlight=3))[0].flow, ())

    def test_cards_saved_before_this_feature_still_load(self):
        old = {"title": "T", "subtitle": "", "points": [{"head": "H", "body": "B"}] * 3, "code": []}
        card = card_from_dict(old)
        self.assertEqual((card.flow, card.highlight, card.points[0].icon), ((), (), ""))

    def test_round_trip_keeps_the_new_fields(self):
        self.assertEqual(card_from_dict(card_to_dict(RICH)), RICH)
        self.assertNotIn("flow", card_to_dict(CardSpec("T", "s", RICH.points)))


class RenderTests(unittest.TestCase):
    def draw(self, card=RICH, pillar="workflows", **kw):
        return render_card(card, tag="Agent workflow", pillar_key=pillar, handle="@AgenticAIGenAI", **kw)

    def test_rich_card_has_the_standard_size_and_differs_from_the_plain_layout(self):
        rich = self.draw(try_it="Wire three nodes in LangGraph.")
        self.assertEqual(size(rich), (card_mod.WIDTH, card_mod.HEIGHT))
        plain = self.draw(CardSpec(RICH.title, RICH.subtitle, tuple(Point(p.head, p.body) for p in RICH.points)))
        self.assertNotEqual(rich, plain)

    def test_extras_change_the_picture(self):
        bare = CardSpec(RICH.title, RICH.subtitle, RICH.points, RICH.code)
        self.assertNotEqual(self.draw(bare), self.draw(RICH))
        self.assertNotEqual(self.draw(RICH), self.draw(RICH, try_it="Do the thing."))

    def test_every_pillar_and_five_points_still_fit(self):
        crowded = CardSpec(
            "An agent framework title right at the sixty char limit!!", "x" * 100,
            tuple(Point("Point number head text 1234567", "word " * 19, "search") for _ in range(5)),
            ("a" * 56,) * 3, FLOW, ("agent",),
        )
        for pillar in ("repos", "workflows", "research", "roundup", "cheatsheet"):
            self.assertEqual(size(self.draw(crowded, pillar, try_it="word " * 14)), (card_mod.WIDTH, card_mod.HEIGHT))

    def test_an_unknown_icon_falls_back_to_the_number(self):
        odd = CardSpec("T", "s", (Point("a", "b", "not_an_icon"),) * 3)
        self.assertEqual(size(self.draw(odd)), (card_mod.WIDTH, card_mod.HEIGHT))

    def test_wide_card_uses_icons_and_highlights_too(self):
        wide = render_wide_card(RICH, tag="Agent workflow", pillar_key="workflows", handle="@AgenticAIGenAI")
        self.assertEqual(size(wide), (card_mod.WIDE_WIDTH, card_mod.WIDE_HEIGHT))
        bare = CardSpec(RICH.title, RICH.subtitle, tuple(Point(p.head, p.body) for p in RICH.points))
        self.assertNotEqual(wide, render_wide_card(bare, tag="Agent workflow", pillar_key="workflows", handle="@AgenticAIGenAI"))


if __name__ == "__main__":
    unittest.main()
