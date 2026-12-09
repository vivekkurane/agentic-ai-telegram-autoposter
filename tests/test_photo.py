import io
import json
import unittest
from unittest.mock import patch

from PIL import Image

from autopost import card as card_mod
from autopost.card import CardError, CardSpec, Point, drawable_text, label_text, parse_card, render_card
from autopost.drafter import Draft, with_image
from autopost.pillars import PILLARS
from autopost.publisher import PublishError, Telegram

SPEC = CardSpec(
    "Acme Agents: a tiny MCP framework",
    "Expose any Python function as an MCP tool",
    (
        Point("Decorate a function", "One decorator turns it into a typed MCP tool."),
        Point("Schemas for free", "JSON schemas come from your type hints."),
        Point("Serve it", "Run over stdio or HTTP with one command."),
    ),
    ("pip install acme-agents", "acme serve --http"),
)


def render(card=SPEC, key="repos"):
    return render_card(card, tag="Open-source tool", pillar_key=key, handle="@AgenticAIGenAI")


class RenderTests(unittest.TestCase):
    def test_card_is_a_portrait_png(self):
        image = Image.open(io.BytesIO(render()))
        self.assertEqual(image.format, "PNG")
        self.assertEqual(image.size, (1080, 1350))

    def test_every_pillar_has_an_accent_and_renders(self):
        for key in list(card_mod.ACCENTS) + ["unknown"]:
            self.assertTrue(render(key=key), key)

    def test_realistic_maximum_content_still_fits(self):
        card, issues = parse_card({
            "title": "t" * 20 + " " + "u" * 20 + " " + "v" * 17,
            "subtitle": "s" * 50 + " " + "s" * 58,
            "points": [{"head": "h" * 29, "body": ("word " * 19)[:95]}] * 4,
            "code": ["x" * 56] * 3,
        })
        self.assertEqual(issues, [])
        self.assertTrue(render(card))

    def test_text_that_cannot_fit_raises_card_error(self):
        too_much = CardSpec("T", "S", tuple(Point("Head", "word " * 60) for _ in range(5)), ("x",) * 3)
        with self.assertRaises(CardError):
            render(too_much)

    def test_a_title_needing_four_lines_raises_card_error(self):
        with self.assertRaises(CardError):
            render(CardSpec("w" * 400, "S", SPEC.points))

    def test_missing_fonts_raise_card_error(self):
        card_mod._font.cache_clear()
        try:
            with patch.object(card_mod, "FONT_DIR", "no/such/dir"):
                with self.assertRaises(CardError):
                    render()
        finally:
            card_mod._font.cache_clear()

    def test_emoji_and_symbols_are_dropped_from_card_text(self):
        self.assertEqual(drawable_text("🚀 Ship it ✅ now‍"), "Ship it now")
        self.assertEqual(label_text("🧰 Open-source tool"), "Open-source tool")
        self.assertTrue(render(CardSpec("🚀 Emoji title", "✅ ok", SPEC.points)))

    def test_numbering_added_by_the_model_is_removed_from_point_heads(self):
        card, issues = parse_card({
            "title": "T", "subtitle": "S",
            "points": [{"head": f"{i}. Step {i}", "body": "b"} for i in (1, 2, 3)],
        })
        self.assertEqual(issues, [])
        self.assertEqual([p.head for p in card.points], ["Step 1", "Step 2", "Step 3"])


class WithImageTests(unittest.TestCase):
    DRAFT = Draft("text", "Headline", ["https://x.y"], card=SPEC)

    def test_image_is_attached(self):
        result = with_image(self.DRAFT, PILLARS["repos"], "@AgenticAIGenAI")
        self.assertTrue(result.image.startswith(b"\x89PNG"))
        self.assertEqual(result.text, "text")

    def test_no_card_means_no_image(self):
        plain = Draft("text", "Headline", [])
        self.assertIsNone(with_image(plain, PILLARS["repos"], "@x").image)

    def test_a_render_failure_falls_back_to_text_only(self):
        with patch("autopost.drafter.render_card", side_effect=CardError("no fonts")):
            result = with_image(self.DRAFT, PILLARS["repos"], "@x")
        self.assertIsNone(result.image)
        self.assertEqual(result.text, "text")


class FakeTg:
    def __init__(self):
        self.calls = []

    def send_photo(self, chat_id, image, caption, reply_markup=None):
        self.calls.append(("photo", chat_id, image, caption, reply_markup))
        return 11

    def send_message(self, chat_id, text, reply_markup=None):
        self.calls.append(("message", chat_id, text, reply_markup))
        return 12


class DraftSendTests(unittest.TestCase):
    def test_draft_with_image_is_sent_as_a_photo(self):
        tg = FakeTg()
        draft = Draft("caption", "H", [], image=b"png")
        self.assertEqual(draft.send(tg, "42", {"k": 1}), 11)
        self.assertEqual(tg.calls, [("photo", "42", b"png", "caption", {"k": 1})])

    def test_draft_without_image_is_sent_as_a_message(self):
        tg = FakeTg()
        self.assertEqual(Draft("caption", "H", []).send(tg, "42"), 12)
        self.assertEqual(tg.calls, [("message", "42", "caption", None)])


class Response:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


class SendPhotoTests(unittest.TestCase):
    def test_photo_is_uploaded_as_multipart_with_json_keyboard(self):
        keyboard = {"inline_keyboard": [[{"text": "OK", "callback_data": "a"}]]}
        with patch("autopost.publisher.requests.post", return_value=Response({"ok": True, "result": {"message_id": 5}})) as post:
            message_id = Telegram("TOKEN").send_photo("42", b"png-bytes", "<b>cap</b>", keyboard)
        self.assertEqual(message_id, 5)
        _, kwargs = post.call_args
        self.assertEqual(kwargs["files"]["photo"], ("card.png", b"png-bytes", "image/png"))
        self.assertEqual(kwargs["data"]["caption"], "<b>cap</b>")
        self.assertEqual(kwargs["data"]["parse_mode"], "HTML")
        self.assertEqual(json.loads(kwargs["data"]["reply_markup"]), keyboard)
        self.assertNotIn("json", kwargs)

    def test_api_errors_never_contain_the_token(self):
        failing = Response({"ok": False, "error_code": 400, "description": "Bad Request: wrong file"}, 400)
        with patch("autopost.publisher.requests.post", return_value=failing):
            with self.assertRaises(PublishError) as ctx:
                Telegram("SECRET-TOKEN").send_photo("42", b"x", "cap")
        self.assertNotIn("SECRET-TOKEN", str(ctx.exception))
        self.assertIn("sendPhoto error 400", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
