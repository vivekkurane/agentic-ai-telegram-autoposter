import re
import tempfile
import unittest
from unittest import mock

from autopost import cheatsheet, notespdf
from autopost.card import CardSpec, Point
from autopost.cheatsheet import CheatSheetDraft
from autopost.pillars import PILLARS

CARDS = tuple(
    CardSpec(f"Card {n} title", f"Remember {n}", tuple(Point(f"Head {i}", f"Body sentence {i} for card {n}.") for i in range(3)),
             ("pip install thing",) if n % 2 else ())
    for n in range(1, 5)
)


def pages(data: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page(?![a-z])", data))


class BuildTests(unittest.TestCase):
    def build(self, cards=CARDS, headline="Study notes: how agents loop", **kw):
        return notespdf.build_pdf(headline, "A short intro for the set.", cards, pillar_key="studynotes", handle="@AgenticAIGenAI", tag="Study notes", **kw)

    def test_makes_a_real_pdf_with_a_cover_and_content(self):
        data = self.build()
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertGreaterEqual(pages(data), 2)
        self.assertIn(b"IBMPlexSans-Bold", data)  # the bundled fonts are embedded, bold included

    def test_every_pillar_and_odd_text_builds(self):
        for key in PILLARS:
            notespdf.build_pdf("H", "i", CARDS, pillar_key=key, handle="@x")
        odd = (CardSpec("Fast 🚀 <agents> & more " * 2, "s & <b>", (Point("a&b", "x < y > z " * 20),) * 4, ("a" * 56,) * 3),)
        self.assertTrue(self.build(odd, headline="Emoji 🚀 & <tags>").startswith(b"%PDF"))

    def test_many_cards_run_to_more_pages(self):
        many = CARDS * 4
        self.assertGreater(pages(self.build(many)), pages(self.build()))

    def test_missing_fonts_fall_back_to_standard_pdf_fonts(self):
        with tempfile.TemporaryDirectory() as empty, mock.patch.object(notespdf, "FONT_DIR", empty):
            data = self.build()
        self.assertTrue(data.startswith(b"%PDF"))

    def test_text_is_escaped_and_emoji_dropped(self):
        self.assertEqual(notespdf._t("Fast 🚀 <b>&"), "Fast &lt;b&gt;&amp;")

    def test_file_names_are_safe(self):
        self.assertEqual(notespdf.pdf_filename("Study notes: how agent loops work 🚀"), "study-notes-how-agent-loops-work.pdf")
        self.assertEqual(notespdf.pdf_filename("🚀🚀"), "notes.pdf")
        self.assertLessEqual(len(notespdf.pdf_filename("word " * 40)), 64)


class FakeTg:
    def __init__(self, fail_document=False):
        self.calls, self.fail_document = [], fail_document

    def send_media_group(self, chat, images, caption):
        self.calls.append("album")
        return 10

    def send_document(self, chat, data, filename, caption=""):
        if self.fail_document:
            raise RuntimeError("boom")
        self.calls.append(("doc", filename))

    def send_message(self, chat, text, markup=None):
        self.calls.append("message")
        return 11


class SendTests(unittest.TestCase):
    def draft(self, **kw):
        return CheatSheetDraft("cap", "H", (), (b"a", b"b"), b"%PDF-x", "notes.pdf", **kw)

    def test_preview_order_is_album_then_pdf_then_buttons(self):
        tg = FakeTg()
        self.assertEqual(self.draft().send(tg, "1", {"k": 1}), 11)
        self.assertEqual(tg.calls, ["album", ("doc", "notes.pdf"), "message"])

    def test_channel_post_is_album_then_pdf(self):
        tg = FakeTg()
        self.assertEqual(self.draft().send(tg, "1"), 10)
        self.assertEqual(tg.calls, ["album", ("doc", "notes.pdf")])

    def test_a_failed_pdf_never_costs_the_album_or_the_buttons(self):
        tg = FakeTg(fail_document=True)
        self.assertEqual(self.draft().send(tg, "1", {"k": 1}), 11)
        self.assertEqual(tg.calls, ["album", "message"])

    def test_no_pdf_means_no_document(self):
        tg = FakeTg()
        CheatSheetDraft("cap", "H", (), (b"a", b"b")).send(tg, "1")
        self.assertEqual(tg.calls, ["album"])


class FinishTests(unittest.TestCase):
    SPEC = cheatsheet.Spec("🧠", "Study notes: x", "Intro line.", CARDS, (), ("#A", "#B"), 2)

    def test_albums_get_a_pdf_named_from_the_headline(self):
        draft = cheatsheet._finish(self.SPEC, "caption", "@AgenticAIGenAI", PILLARS["studynotes"])
        self.assertTrue(draft.pdf.startswith(b"%PDF"))
        self.assertEqual(draft.pdf_name, "study-notes-x.pdf")
        self.assertEqual(len(draft.images), 4)

    def test_a_pdf_failure_leaves_the_album_intact(self):
        with mock.patch.object(cheatsheet, "build_pdf", side_effect=RuntimeError("no reportlab")):
            draft = cheatsheet._finish(self.SPEC, "caption", "@AgenticAIGenAI", PILLARS["studynotes"])
        self.assertIsNone(draft.pdf)
        self.assertEqual(len(draft.images), 4)


if __name__ == "__main__":
    unittest.main()
