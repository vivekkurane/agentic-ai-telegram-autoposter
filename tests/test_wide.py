import io
import unittest
from datetime import datetime, timezone
from unittest import mock

import main
from autopost import sharing
from autopost.card import (
    CardError, CardSpec, Point, card_from_dict, card_to_dict, render_wide_card, WIDE_HEIGHT, WIDE_WIDTH,
)
from autopost.drafter import Draft
from autopost.pillars import PILLARS

CARD = CardSpec(
    "Debug RAG: retrieval vs generation", "Test each stage on its own",
    (Point("Build a gold set", "Store the gold chunk ID and a checkable answer."),
     Point("Score retrieval", "Compute Recall@K and MRR on the retriever."),
     Point("Run oracle context", "Give the model the gold chunk. Still wrong means model fault."),
     Point("Fourth point", "Only the first three fit on the wide card.")),
    ("pip install x",),
)
NOW = datetime(2026, 12, 13, 4, 30, tzinfo=timezone.utc)


def png_size(data: bytes):
    from PIL import Image

    return Image.open(io.BytesIO(data)).size


class RenderTests(unittest.TestCase):
    def draw(self, card=CARD, pillar="workflows"):
        return render_wide_card(card, tag="⚙️ Agent workflow", pillar_key=pillar, handle="@AgenticAIGenAI")

    def test_is_a_linkedin_sized_png(self):
        data = self.draw()
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertEqual(png_size(data), (WIDE_WIDTH, WIDE_HEIGHT))

    def test_every_pillar_and_long_content_fits(self):
        long_card = CardSpec(
            "An agent framework title right at the sixty char limit!!", "x" * 100,
            tuple(Point("Point number head text 1234567", "word " * 19) for _ in range(5)),
        )
        for pillar in ("repos", "workflows", "research", "roundup", "cheatsheet"):
            self.assertEqual(png_size(self.draw(long_card, pillar)), (WIDE_WIDTH, WIDE_HEIGHT))

    def test_a_title_that_cannot_fit_in_two_lines_is_an_error(self):
        too_long = CardSpec("W" * 200, "s", CARD.points[:3])
        with self.assertRaises(CardError):
            self.draw(too_long)

    def test_different_pillars_get_different_accents(self):
        self.assertNotEqual(self.draw(pillar="repos"), self.draw(pillar="research"))


class CardDataTests(unittest.TestCase):
    def test_round_trip(self):
        self.assertEqual(card_from_dict(card_to_dict(CARD)), CARD)

    def test_missing_or_invalid_data_gives_none(self):
        for bad in (None, {}, {"title": "t"}, "x", {"title": "t", "subtitle": "", "points": [], "code": []}):
            self.assertIsNone(card_from_dict(bad))


class HistoryTests(unittest.TestCase):
    def test_a_published_post_keeps_its_card(self):
        history: list[dict] = []
        main._record(history, NOW, PILLARS["repos"], "am", Draft("t", "H", [], card=CARD), "published")
        self.assertEqual(history[0]["card"], card_to_dict(CARD))

    def test_posts_without_a_card_have_no_field(self):
        history: list[dict] = []
        main._record(history, NOW, PILLARS["repos"], "am", Draft("t", "H", []), "published")
        self.assertNotIn("card", history[0])


class FakeTg:
    def __init__(self):
        self.calls = []

    def send_message(self, chat_id, text, reply_markup=None, *, preview=True):
        self.calls.append(("msg", text))
        return 1

    def send_document(self, chat_id, data, filename, caption=""):
        self.calls.append(("doc", filename, data, caption))
        return 2


def kit(card=CARD):
    return sharing.SharingKit("Debug RAG", "workflows", "li", "x\n\nlink", "title", "body", ("r/AI_Agents",), card)


class SharingImageTests(unittest.TestCase):
    def test_kit_sends_the_wide_image_after_the_header(self):
        tg = FakeTg()
        sharing.send_kit(tg, "admin", kit())
        # header, image, the richer-image prompt, then LinkedIn, X and Reddit
        self.assertEqual([c[0] for c in tg.calls], ["msg", "doc", "msg", "msg", "msg", "msg"])
        self.assertIn("Optional richer image", tg.calls[2][1])
        self.assertIn("1.91:1", tg.calls[2][1])
        self.assertEqual(tg.calls[1][1], "workflows-linkedin-x.png")
        self.assertEqual(png_size(tg.calls[1][2]), (WIDE_WIDTH, WIDE_HEIGHT))
        self.assertIn("wide image below", tg.calls[0][1])

    def test_no_card_means_text_only_and_the_old_hint(self):
        tg = FakeTg()
        sharing.send_kit(tg, "admin", kit(card=None))
        self.assertEqual([c[0] for c in tg.calls], ["msg"] * 4)
        self.assertIn("Instagram kit", tg.calls[0][1])

    def test_a_card_that_cannot_be_drawn_never_blocks_the_text(self):
        tg = FakeTg()
        with mock.patch.object(sharing, "render_wide_card", side_effect=CardError("no font")):
            sharing.send_kit(tg, "admin", kit())
        self.assertEqual([c[0] for c in tg.calls], ["msg"] * 5)  # the prompt still goes out, so the user can make the image

    def test_the_picked_posts_card_comes_from_history(self):
        entry = {"pillar": "workflows", "headline": "H", "notes": ["n"], "urls": [], "card": card_to_dict(CARD)}
        parsed = (entry, "li", "x", "t", "b", [], [])
        self.assertEqual(sharing._assemble(parsed, "https://t.me/x").card, CARD)
        entry.pop("card")
        self.assertIsNone(sharing._assemble(parsed, "https://t.me/x").card)


if __name__ == "__main__":
    unittest.main()
