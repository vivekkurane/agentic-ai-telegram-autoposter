import unittest
from unittest import mock

from autopost import instagram
from autopost.caption import PostSpec, TryIt, build_caption as telegram_caption
from autopost.cheatsheet import CheatSheetDraft
from autopost.drafter import Draft
from autopost.pillars import PILLARS
from autopost.publisher import PublishError, Telegram

SPEC = PostSpec(
    emoji="🚀", headline="Tiny agent <framework> & more", summary=("It runs agents.", "Cheap & fast."),
    bullets=("Uses 3 tools", "Runs locally"), try_it=TryIt("command", "pip install tiny"),
    link="https://github.com/a/b?x=1&y=2", hashtags=("#AIAgents", "#MCP"),
)
TELEGRAM_TEXT = telegram_caption(SPEC, PILLARS["repos"], "@AgenticAIGenAI")


class CaptionTests(unittest.TestCase):
    def setUp(self):
        self.caption = instagram.build_caption(TELEGRAM_TEXT, "repos")

    def test_no_links_markup_or_telegram_footer(self):
        for bad in ("http", "<b>", "<a", "&amp;", "&lt;", "🔗", "Forward to an AI builder", "@AgenticAIGenAI"):
            self.assertNotIn(bad, self.caption)

    def test_keeps_the_lesson_with_text_unescaped(self):
        for kept in ("Tiny agent <framework> & more", "• Uses 3 tools", "💡 Try it: pip install tiny", "Cheap & fast."):
            self.assertIn(kept, self.caption)

    def test_points_to_the_bio_and_the_account(self):
        self.assertIn("link in bio", self.caption)
        self.assertIn("@agenticai.genai", self.caption)

    def test_post_hashtags_come_first_without_duplicates(self):
        tags = self.caption.split("\n")[-1].split()
        self.assertEqual(tags[:2], ["#AIAgents", "#MCP"])
        self.assertIn("#OpenSource", tags)
        self.assertEqual(len(tags), len({t.lower() for t in tags}))
        self.assertLessEqual(len(tags), instagram.MAX_HASHTAGS)

    def test_roundup_drops_the_link_anchors(self):
        text = '📅 <b>Top 5</b>\n\nIntro\n\n1️⃣ <b>A</b> - why (<a href="https://a.b">link</a>)\n\n#AINews\n\n📲 Forward'
        caption = instagram.build_caption(text, "roundup")
        self.assertIn("1️⃣ A - why", caption)
        self.assertNotIn("(link)", caption)
        self.assertNotIn("http", caption)

    def test_stays_inside_instagrams_limit(self):
        caption = instagram.build_caption("<b>H</b>\n" + "word " * 700, "repos")
        self.assertLessEqual(len(caption), instagram.CAPTION_MAX)
        self.assertIn("link in bio", caption)


class FakeTg:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def send_document(self, chat_id, data, filename, caption=""):
        if self.fail:
            raise PublishError("down")
        self.calls.append(("doc", chat_id, data, filename, caption))
        return 1

    def send_message(self, chat_id, text, reply_markup=None):
        self.calls.append(("msg", chat_id, text))
        return 2


class KitTests(unittest.TestCase):
    def test_single_card_then_a_copyable_caption(self):
        tg = FakeTg()
        self.assertTrue(instagram.send_kit(tg, "42", Draft(TELEGRAM_TEXT, "H", [], image=b"png"), "repos"))
        self.assertEqual([c[0] for c in tg.calls], ["doc", "msg"])
        self.assertEqual(tg.calls[0][2:4], (b"png", "repos-1.png"))
        self.assertIn("Instagram card 1 of 1", tg.calls[0][4])
        self.assertTrue(tg.calls[1][2].startswith("<pre>") and tg.calls[1][2].endswith("</pre>"))
        self.assertIn("&lt;framework&gt; &amp; more", tg.calls[1][2])  # escaped for Telegram, plain once pasted

    def test_cheat_sheet_sends_every_card(self):
        tg = FakeTg()
        draft = CheatSheetDraft("caption", "Cheat sheet: x", (), images=(b"1", b"2", b"3"))
        self.assertTrue(instagram.send_kit(tg, "42", draft, "cheatsheet"))
        self.assertEqual([c[3] for c in tg.calls if c[0] == "doc"], ["cheatsheet-1.png", "cheatsheet-2.png", "cheatsheet-3.png"])
        self.assertEqual(sum(1 for c in tg.calls if c[0] == "msg"), 1)

    def test_nothing_to_post_without_a_card(self):
        tg = FakeTg()
        self.assertFalse(instagram.send_kit(tg, "42", Draft("text only", "H", []), "repos"))
        self.assertFalse(instagram.send_kit(tg, "", Draft("t", "H", [], image=b"png"), "repos"))
        self.assertEqual(tg.calls, [])

    def test_failures_never_raise(self):
        self.assertFalse(instagram.send_kit(FakeTg(fail=True), "42", Draft("t", "H", [], image=b"png"), "repos"))
        self.assertFalse(instagram.send_kit(object(), "42", Draft("t", "H", [], image=b"png"), "repos"))


class SendDocumentTests(unittest.TestCase):
    def test_uploads_the_file_with_an_optional_caption(self):
        tg = Telegram("token")
        with mock.patch.object(Telegram, "_call", return_value={"message_id": 7}) as call:
            self.assertEqual(tg.send_document("42", b"png", "a.png", "note"), 7)
            self.assertEqual(call.call_args.args[:2], ("sendDocument", {"chat_id": "42", "caption": "note"}))
            self.assertEqual(call.call_args.kwargs["files"], {"document": ("a.png", b"png", "image/png")})
            tg.send_document("42", b"png", "a.png")
            self.assertEqual(call.call_args.args[1], {"chat_id": "42"})


if __name__ == "__main__":
    unittest.main()
