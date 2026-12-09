import base64
import io
import os
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import requests
from PIL import Image

from autopost import aiimage
from autopost.aiimage import ImageError, Settings
from autopost.card import CardSpec, Point
from autopost.drafter import Draft, with_image
from autopost.pillars import PILLARS

NOW = datetime(2026, 12, 10, 4, 30, tzinfo=timezone.utc)
CARD = CardSpec(
    "Debug RAG: retrieval vs generation", "Test each stage",
    (Point("Gold set", "Store chunk ids.", "search"), Point("Score", "Compute recall.", "bolt"),
     Point("Oracle", "Give the gold chunk.", "build")),
    flow=("Query", "Retrieve", "Answer"),
)


def png_bytes(size=(768, 1024), colour=(10, 20, 60)):
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, "PNG")
    return out.getvalue()


def interactions_reply(png: bytes) -> dict:
    return {"steps": [{"type": "user_input"}, {"type": "model_output", "content": [
        {"type": "text", "text": "here"}, {"type": "image", "data": base64.b64encode(png).decode(), "mime_type": "image/png"}]}]}


def response(status=200, body=None):
    r = mock.Mock()
    r.status_code = status
    r.json.return_value = body if body is not None else {}
    return r


def vision(*replies):
    """A fake Claude client answering with each reply text in turn."""
    client = mock.Mock()
    client.messages.create.side_effect = [
        SimpleNamespace(content=[SimpleNamespace(type="text", text=text)]) for text in replies
    ]
    return client


OK = '{"ok": true, "problems": []}'
BAD = '{"ok": false, "problems": ["title is misspelled"]}'


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.spend = os.path.join(self.dir.name, "image_spend.csv")
        self.settings = Settings(api_key="SECRET-KEY", cost=0.5, cap=2.0, spend_path=self.spend)


class SettingsTests(unittest.TestCase):
    def test_off_without_the_switch_or_the_key(self):
        self.assertIsNone(aiimage.settings_from_env({"GEMINI_API_KEY": "k"}))
        self.assertIsNone(aiimage.settings_from_env({"AI_IMAGES": "true"}))
        self.assertIsNone(aiimage.settings_from_env({"AI_IMAGES": "false", "GEMINI_API_KEY": "k"}))

    def test_defaults_and_overrides(self):
        s = aiimage.settings_from_env({"AI_IMAGES": "true", "GEMINI_API_KEY": " k "})
        self.assertEqual((s.api_key, s.model, s.cap), ("k", aiimage.DEFAULT_MODEL, 10.0))
        s = aiimage.settings_from_env({
            "AI_IMAGES": "on", "GEMINI_API_KEY": "k", "GEMINI_IMAGE_MODEL": "m", "IMAGE_MONTHLY_CAP_USD": "3",
            "GEMINI_IMAGE_COST_USD": "0.1", "GEMINI_IMAGE_ASPECT": "5:4",
        })
        self.assertEqual((s.model, s.cap, s.cost, s.aspect), ("m", 3.0, 0.1, "5:4"))
        bad = aiimage.settings_from_env({"AI_IMAGES": "1", "GEMINI_API_KEY": "k", "IMAGE_MONTHLY_CAP_USD": "abc"})
        self.assertEqual(bad.cap, 10.0)


class BudgetTests(Base):
    def test_spend_is_counted_per_month(self):
        aiimage.record_spend(self.spend, NOW, "post", 0.5)
        aiimage.record_spend(self.spend, NOW, "post", 0.25)
        self.assertAlmostEqual(aiimage.month_spend(self.spend, NOW), 0.75)
        next_month = datetime(2027, 1, 2, 4, 30, tzinfo=timezone.utc)
        self.assertEqual(aiimage.month_spend(self.spend, next_month), 0.0)

    def test_month_follows_india_time(self):
        late = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)  # already 1 January in India
        aiimage.record_spend(self.spend, late, "post", 1.0)
        self.assertEqual(aiimage.month_spend(self.spend, NOW), 0.0)

    def test_cap_blocks_the_next_image(self):
        for _ in range(3):
            aiimage.record_spend(self.spend, NOW, "post", 0.5)
        self.assertTrue(aiimage.within_budget(self.settings, NOW))  # 1.5 + 0.5 = 2.0 is allowed
        aiimage.record_spend(self.spend, NOW, "post", 0.5)
        self.assertFalse(aiimage.within_budget(self.settings, NOW))

    def test_missing_or_damaged_log_is_zero(self):
        self.assertEqual(aiimage.month_spend(self.spend, NOW), 0.0)
        with open(self.spend, "w", encoding="utf-8") as fh:
            fh.write("garbage\nmore,garbage\n")
        self.assertEqual(aiimage.month_spend(self.spend, NOW), 0.0)


class ExtractTests(unittest.TestCase):
    def test_interactions_shape(self):
        self.assertEqual(aiimage.extract_image(interactions_reply(b"abc")), b"abc")

    def test_older_candidates_shape(self):
        data = {"candidates": [{"content": {"parts": [{"text": "x"}, {"inlineData": {"data": base64.b64encode(b"zzz").decode()}}]}}]}
        self.assertEqual(aiimage.extract_image(data), b"zzz")

    def test_no_image(self):
        self.assertIsNone(aiimage.extract_image({"steps": [{"type": "model_output", "content": [{"type": "text", "text": "no"}]}]}))
        self.assertIsNone(aiimage.extract_image({}))


class FitTests(unittest.TestCase):
    def test_any_shape_becomes_the_card_size(self):
        for size in ((768, 1024), (1024, 1024), (1200, 900), (500, 2000)):
            out = Image.open(io.BytesIO(aiimage.fit_to_card(png_bytes(size))))
            self.assertEqual(out.size, (aiimage.OUT_WIDTH, aiimage.OUT_HEIGHT), size)


class GenerateTests(Base):
    def test_success_sends_the_key_in_a_header_and_returns_a_card_sized_png(self):
        post = mock.Mock(return_value=response(200, interactions_reply(png_bytes())))
        png = aiimage.generate_image(self.settings, "draw it", post=post)
        self.assertEqual(Image.open(io.BytesIO(png)).size, (1080, 1350))
        args, kwargs = post.call_args
        self.assertEqual(kwargs["headers"]["x-goog-api-key"], "SECRET-KEY")
        self.assertNotIn("SECRET-KEY", args[0])
        body = kwargs["json"]
        self.assertEqual(body["model"], self.settings.model)
        self.assertEqual(body["input"][0]["text"], "draw it")
        self.assertEqual(body["response_format"]["type"], "image")

    def test_http_errors_never_leak_the_key_and_say_whether_to_retry(self):
        bad_model = aiimage_error(self.settings, response(404, {"error": {"message": "model not found"}}))
        self.assertFalse(bad_model.retry)
        self.assertIn("404", str(bad_model))
        self.assertIn("model not found", str(bad_model))
        self.assertTrue(aiimage_error(self.settings, response(503)).retry)
        self.assertTrue(aiimage_error(self.settings, response(429)).retry)
        for error in (bad_model, aiimage_error(self.settings, response(500))):
            self.assertNotIn("SECRET-KEY", str(error))

    def test_no_image_in_the_reply_is_an_error(self):
        error = aiimage_error(self.settings, response(200, {"steps": []}))
        self.assertIn("no image", str(error))

    def test_network_failure_is_a_retryable_error_without_the_url_or_key(self):
        post = mock.Mock(side_effect=requests.ConnectionError("https://x?key=SECRET-KEY"))
        with self.assertRaises(ImageError) as caught:
            aiimage.generate_image(self.settings, "p", post=post)
        self.assertTrue(caught.exception.retry)
        self.assertNotIn("SECRET-KEY", str(caught.exception))

    def test_undecodable_image_is_an_error(self):
        reply = interactions_reply(b"not really a png")
        self.assertIn("decoded", str(aiimage_error(self.settings, response(200, reply))))


def aiimage_error(settings, reply):
    with unittest.TestCase().assertRaises(ImageError) as caught:
        aiimage.generate_image(settings, "p", post=mock.Mock(return_value=reply))
    return caught.exception


class CheckTests(unittest.TestCase):
    def test_pass_and_fail(self):
        self.assertEqual(aiimage.check_image(vision(OK), "claude-sonnet-5-5", png_bytes(), ["Title"]), [])
        self.assertEqual(aiimage.check_image(vision(BAD), "claude-sonnet-5-5", png_bytes(), ["Title"]), ["title is misspelled"])
        self.assertTrue(aiimage.check_image(vision('{"ok": false}'), "claude-sonnet-5-5", png_bytes(), ["T"]))

    def test_the_prompt_lists_the_expected_text_and_the_image_is_attached(self):
        client = vision(OK)
        aiimage.check_image(client, "claude-sonnet-5-5", png_bytes(), ["Debug RAG", "Step one"])
        content = client.messages.create.call_args.kwargs["messages"][0]["content"]
        self.assertEqual(content[0]["type"], "image")
        self.assertIn("- Step one", content[1]["text"])

    def test_a_broken_check_counts_as_a_failure(self):
        client = mock.Mock()
        client.messages.create.side_effect = RuntimeError("boom")
        self.assertTrue(aiimage.check_image(client, "m", png_bytes(), ["T"]))
        self.assertTrue(aiimage.check_image(vision("not json at all"), "m", png_bytes(), ["T"]))


class MakeTests(Base):
    def run_make(self, post, client, settings=None):
        return aiimage.make_ai_image(
            settings or self.settings, client, "claude-sonnet-5-5", CARD, pillar_key="workflows",
            tag="Agent workflow", try_it="Log the chunks.", now=NOW, post=post, sleep=lambda s: None,
        )

    def test_first_image_passes(self):
        post = mock.Mock(return_value=response(200, interactions_reply(png_bytes())))
        png, reason = self.run_make(post, vision(OK))
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(reason, "")
        self.assertEqual(post.call_count, 1)
        self.assertAlmostEqual(aiimage.month_spend(self.spend, NOW), 0.5)

    def test_fail_then_pass_pays_for_both(self):
        post = mock.Mock(return_value=response(200, interactions_reply(png_bytes())))
        png, _ = self.run_make(post, vision(BAD, OK))
        self.assertIsNotNone(png)
        self.assertEqual(post.call_count, 2)
        self.assertAlmostEqual(aiimage.month_spend(self.spend, NOW), 1.0)

    def test_three_failures_fall_back_when_the_budget_allows(self):
        settings = Settings(api_key="k", cost=0.1, cap=10, spend_path=self.spend)
        post = mock.Mock(return_value=response(200, interactions_reply(png_bytes())))
        png, reason = self.run_make(post, vision(BAD, BAD, BAD), settings)
        self.assertIsNone(png)
        self.assertEqual(post.call_count, 3)
        self.assertIn("text check failed", reason)
        self.assertIn("misspelled", reason)

    def test_the_cap_stops_further_attempts(self):
        post = mock.Mock(return_value=response(200, interactions_reply(png_bytes())))
        png, reason = self.run_make(post, vision(BAD, BAD, BAD))  # cap 2.0, cost 0.5: that is 4 images, so only 3 attempts happen
        self.assertIsNone(png)
        aiimage.record_spend(self.spend, NOW, "post", 5.0)
        post.reset_mock()
        png, reason = self.run_make(post, vision())
        self.assertIsNone(png)
        self.assertIn("cap", reason)
        post.assert_not_called()

    def test_a_service_error_that_cannot_be_retried_stops_at_once_and_costs_nothing(self):
        post = mock.Mock(return_value=response(404, {"error": {"message": "model not found"}}))
        png, reason = self.run_make(post, vision())
        self.assertIsNone(png)
        self.assertEqual(post.call_count, 1)
        self.assertIn("model not found", reason)
        self.assertEqual(aiimage.month_spend(self.spend, NOW), 0.0)

    def test_a_retryable_error_tries_again_and_can_recover(self):
        post = mock.Mock(side_effect=[response(503), response(200, interactions_reply(png_bytes()))])
        png, _ = self.run_make(post, vision(OK))
        self.assertIsNotNone(png)
        self.assertAlmostEqual(aiimage.month_spend(self.spend, NOW), 0.5)  # the failed call returned no image: not billed


class WithAiImageTests(Base):
    PILLAR = PILLARS["workflows"]

    def draft(self):
        return Draft("<b>Post</b>", "Headline", ["https://x.example"], ("n",), "Log the chunks.", CARD)

    def test_switched_off_changes_nothing(self):
        draft = self.draft()
        self.assertIs(aiimage.with_ai_image(draft, self.PILLAR, None, vision(), "m", NOW), draft)

    def test_no_card_changes_nothing(self):
        draft = Draft("t", "h", [])
        self.assertIs(aiimage.with_ai_image(draft, self.PILLAR, self.settings, vision(), "m", NOW), draft)

    def test_success_attaches_the_image_and_the_code_card_is_not_drawn_over_it(self):
        post = mock.Mock(return_value=response(200, interactions_reply(png_bytes())))
        out = aiimage.with_ai_image(self.draft(), self.PILLAR, self.settings, vision(OK), "m", NOW, post=post, sleep=lambda s: None)
        self.assertEqual(out.image_source, "ai")
        self.assertTrue(out.image)
        self.assertIs(with_image(out, self.PILLAR, "@AgenticAIGenAI").image, out.image)

    def test_failure_keeps_no_image_and_explains_why(self):
        post = mock.Mock(return_value=response(404, {"error": {"message": "model not found"}}))
        out = aiimage.with_ai_image(self.draft(), self.PILLAR, self.settings, vision(), "m", NOW, post=post, sleep=lambda s: None)
        self.assertIsNone(out.image)
        self.assertEqual(out.image_source, "card")
        self.assertIn("code-drawn card", out.image_note)
        self.assertTrue(with_image(out, self.PILLAR, "@AgenticAIGenAI").image)  # the code card still follows

    def test_an_unexpected_crash_never_escapes(self):
        post = mock.Mock(side_effect=RuntimeError("boom"))
        out = aiimage.with_ai_image(self.draft(), self.PILLAR, self.settings, vision(), "m", NOW, post=post, sleep=lambda s: None)
        self.assertIsNone(out.image)
        self.assertIn("RuntimeError", out.image_note)


class PreviewNoteTests(unittest.TestCase):
    def test_the_approval_preview_shows_why_a_code_card_was_used(self):
        from autopost.approval import Decision, review

        tg = mock.Mock()
        tg.send_photo.return_value = 7
        tg.send_message.return_value = 8
        draft = Draft("t", "h", [], image=png_bytes(), image_note="AI image skipped (x); using the code-drawn card")
        with mock.patch("autopost.approval._wait_for_tap", return_value=("skip", "cb", 1)):
            decision, _ = review(tg, "1", draft, lambda r: draft, deadline=1e12)
        self.assertIs(decision, Decision.SKIPPED)
        sent = [c.args[1] for c in tg.send_message.call_args_list]
        self.assertTrue(any("code-drawn card" in text for text in sent))


if __name__ == "__main__":
    unittest.main()
