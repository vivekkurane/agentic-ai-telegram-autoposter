import unittest

from autopost import instagram
from autopost.card import CardSpec, Point
from autopost.drafter import Draft
from autopost.imageprompt import build_prompt, expected_texts

CARD = CardSpec(
    "Debug RAG: retrieval vs generation", "Test each stage on its own",
    (Point("Build a gold set", "Store the gold chunk ID and a checkable answer."),
     Point("Score retrieval", "Compute Recall@K and MRR on the retriever."),
     Point("Run oracle context", "Give the model the gold chunk."),
     Point("Include NOT_FOUND cases", "See whether the system admits it.")),
    ("pip install ragcheck",),
)


class PromptTests(unittest.TestCase):
    def test_contains_every_piece_of_card_text_exactly(self):
        prompt = build_prompt(CARD, pillar_key="workflows", try_it="Write 20 gold questions.")
        for text in (
            "Debug RAG: retrieval vs generation", "Test each stage on its own", "Build a gold set",
            "Store the gold chunk ID and a checkable answer.", "Include NOT_FOUND cases", "pip install ragcheck",
            "Try it: Write 20 gold questions.", "AGENT WORKFLOW", "@AgenticAIGenAI", "@agenticai.genai",
        ):
            self.assertIn(text, prompt)
        self.assertIn("portrait 4:5", prompt)
        self.assertIn("violet", prompt)
        self.assertIn("ONLY the text given above", prompt)

    def test_wide_variant_is_landscape_with_three_rows_and_no_try_it_or_code(self):
        prompt = build_prompt(CARD, pillar_key="repos", try_it="Write 20 gold questions.", wide=True)
        self.assertIn("1.91:1", prompt)
        self.assertIn("Run oracle context", prompt)
        self.assertNotIn("Include NOT_FOUND cases", prompt)
        self.assertNotIn("Try it", prompt)
        self.assertNotIn("pip install", prompt)
        self.assertIn("t.me/AgenticAIGenAI", prompt)

    def test_emoji_the_card_cannot_draw_are_left_out(self):
        card = CardSpec("Fast 🚀 agents", "s", CARD.points[:3])
        self.assertIn("Fast agents", build_prompt(card, pillar_key="repos"))

    def test_expected_texts_match_what_the_prompt_allows(self):
        texts = expected_texts(CARD, try_it="Write 20 gold questions.", tag="Agent workflow")
        self.assertIn("Try it: Write 20 gold questions.", texts)
        self.assertIn("pip install ragcheck", texts)
        self.assertEqual(texts[0], "Debug RAG: retrieval vs generation")
        self.assertNotIn("pip install ragcheck", expected_texts(CARD, wide=True))


class FakeTg:
    def __init__(self):
        self.calls = []

    def send_document(self, chat_id, data, filename, caption=""):
        self.calls.append(("doc", filename))

    def send_message(self, chat_id, text, reply_markup=None, *, preview=True):
        self.calls.append(("msg", text))


class KitTests(unittest.TestCase):
    def test_instagram_kit_adds_the_prompt_for_a_card_post(self):
        tg = FakeTg()
        draft = Draft("<b>H</b>", "H", [], image=b"png", card=CARD, try_it="Do it.")
        self.assertTrue(instagram.send_kit(tg, "42", draft, "workflows"))
        self.assertEqual([c[0] for c in tg.calls], ["doc", "msg", "msg"])
        self.assertIn("Optional richer image", tg.calls[2][1])
        self.assertIn("Debug RAG: retrieval vs generation", tg.calls[2][1])
        self.assertLess(len(tg.calls[2][1]), 4096)

    def test_no_prompt_without_a_card_and_none_for_an_ai_image(self):
        tg = FakeTg()
        instagram.send_kit(tg, "42", Draft("t", "H", [], image=b"png"), "repos")
        self.assertEqual(len(tg.calls), 2)
        tg = FakeTg()
        draft = Draft("t", "H", [], image=b"png", card=CARD)
        object.__setattr__(draft, "image_source", "ai")
        instagram.send_kit(tg, "42", draft, "repos")
        self.assertEqual(len(tg.calls), 2)


if __name__ == "__main__":
    unittest.main()
