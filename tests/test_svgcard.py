import unittest
from types import SimpleNamespace
from unittest import mock

from autopost import svgcard
from autopost.card import CardSpec, Point
from autopost.drafter import Draft, with_image
from autopost.pillars import PILLARS

CARD = CardSpec(
    "Debug RAG: retrieval vs generation", "Find which half is failing",
    (Point("Check the chunks", "Print what the retriever returned.", "search"),
     Point("Judge the answer", "Is it faithful to those chunks?", "fact_check"),
     Point("Fix the right half", "Retriever or prompt, never both.", "build")),
    ("python eval.py --top-k 3",), ("Query", "Retrieve", "Answer"), ("RAG",),
)
TRY_IT = "Log the top 3 chunks."
TAG = "Agent workflow"
HANDLE = "@AgenticAIGenAI"


def good_svg(card=CARD, *, drop=(), extra="", body_x=200, body_size=28, panel_w=936, tspans=True):
    """A small hand-written SVG in the shape Claude is asked for."""
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="1350" viewBox="0 0 1080 1350">',
             '<rect width="1080" height="1350" fill="#0b1020"/>']
    t = lambda x, y, text, size=28, weight=400, extra_attrs="": (  # noqa: E731
        f'<text x="{x}" y="{y}" font-family="IBM Plex Sans" font-weight="{weight}" font-size="{size}" fill="#fff"{extra_attrs}>{text}</text>')
    parts.append(f'<rect x="72" y="72" width="260" height="44" rx="22" fill="none" stroke="#a78bfa"/>')
    parts.append(t(96, 102, TAG, 24, 700))
    title = card.title
    if tspans:
        a, b = title.split("RAG", 1)
        parts.append(f'<text x="72" y="200" font-family="IBM Plex Sans" font-weight="700" font-size="44" fill="#fff">'
                     f'{a}<tspan fill="#facc15">RAG</tspan>{b}</text>')
    else:
        parts.append(t(72, 200, title, 44, 700))
    parts.append(t(72, 260, card.subtitle, 30))
    y = 330
    for point in card.points:
        parts.append(f'<rect x="72" y="{y}" width="{panel_w}" height="150" rx="28" fill="#12203a" stroke="#38bdf8" stroke-width="3"/>')
        parts.append(f'<circle cx="146" cy="{y + 75}" r="44" fill="#38bdf8"/>')
        parts.append(f'<text x="146" y="{y + 95}" text-anchor="middle" font-family="Material Icons" font-size="56" fill="#0b1020">&#xe8b6;</text>')
        if point.head not in drop:
            parts.append(t(body_x, y + 60, point.head, 34, 700))
        parts.append(t(body_x, y + 110, point.body, body_size))
        y += 170
    for label in card.flow:
        parts.append(t(72, y + 30, label, 26, 700))
    parts.append(f'<text x="72" y="{y + 100}" font-family="JetBrains Mono" font-size="28" fill="#e2e8f0">{card.code[0]}</text>')
    parts.append(f'<rect x="72" y="1110" width="936" height="96" rx="30" fill="#facc15"/>')
    parts.append(f'<text x="540" y="1168" text-anchor="middle" font-family="IBM Plex Sans" font-size="30" fill="#0b1020"><tspan font-weight="700">Try it:</tspan> {TRY_IT}</text>')
    parts.append(t(72, 1262, HANDLE, 28, 700))
    parts.append(f'<text x="1008" y="1262" text-anchor="end" font-family="IBM Plex Sans" font-size="24" fill="#94a3b8">Save | Forward to an AI builder</text>')
    parts.append(extra)
    parts.append("</svg>")
    return "\n".join(parts)


def issues(svg, card=CARD):
    return svgcard.validate(svg, card, try_it=TRY_IT, tag=TAG, handle=HANDLE)


class CheckTests(unittest.TestCase):
    def test_a_well_formed_card_passes(self):
        self.assertEqual(issues(good_svg()), [])

    def test_a_title_drawn_in_pieces_still_passes(self):
        self.assertEqual(issues(good_svg(tspans=False)), [])
        self.assertEqual(issues(good_svg(tspans=True)), [])

    def test_bad_documents(self):
        self.assertIn("not valid XML", issues("<svg><oops></svg>")[0])
        self.assertIn("must be 1080x1350", issues('<svg xmlns="http://www.w3.org/2000/svg" width="500" height="500"/>')[0])
        self.assertIn("not an SVG", issues("<html/>")[0])

    def test_unsafe_content_is_rejected(self):
        for extra, fragment in (
            ('<image href="http://x/y.png" width="10" height="10"/>', "<image>"),
            ("<script>alert(1)</script>", "<script>"),
            ('<g transform="translate(5,5)"/>', "transform"),
            ('<use href="http://evil/x.svg#a"/>', "external"),
            ('<rect width="5" height="5" fill="url(http://evil/x)"/>', "external"),
        ):
            self.assertTrue(any(fragment in i for i in issues(good_svg(extra=extra))), extra)

    def test_missing_text_is_caught(self):
        found = issues(good_svg(drop=("Judge the answer",)))
        self.assertTrue(any("Judge the answer" in i for i in found), found)

    def test_invented_words_are_caught(self):
        extra = '<text x="72" y="1300" font-family="IBM Plex Sans" font-size="20">Trusted by 10,000 developers</text>'
        found = issues(good_svg(extra=extra))
        self.assertTrue(any("not in the card text" in i and "trusted" in i for i in found), found)

    def test_step_numbers_and_the_prompt_symbol_do_not_count_as_new_words(self):
        extra = '<text x="400" y="1300" font-family="IBM Plex Sans" font-size="20">1</text>'
        self.assertEqual(issues(good_svg(extra=extra)), [])

    def test_text_running_off_the_card_is_caught(self):
        extra = '<text x="900" y="700" font-family="IBM Plex Sans" font-size="40">Retrieve Answer Query</text>'
        found = issues(good_svg(extra=extra))
        self.assertTrue(any("runs off the card" in i for i in found), found)

    def test_text_wider_than_its_panel_is_caught(self):
        long_card = CardSpec(CARD.title, CARD.subtitle, (
            Point("Check the chunks", "Print what the retriever returned for every single failing question you have", "search"),
        ) + CARD.points[1:], CARD.code, CARD.flow, CARD.highlight)
        found = issues(good_svg(long_card, body_x=200, panel_w=500), long_card)
        self.assertTrue(any("inside its panel" in i for i in found), found)

    def test_the_footer_is_only_held_to_the_canvas(self):
        extra = '<rect x="72" y="1230" width="936" height="60" rx="20" fill="#111"/>'
        self.assertEqual(issues(good_svg(extra=extra)), [])


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs["messages"])
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        text, stop = reply if isinstance(reply, tuple) else (reply, "end_turn")
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop)


def make(client):
    return svgcard.make_svg_card(client, "claude-sonnet-5-5", CARD, pillar_key="workflows", tag="⚙️ Agent workflow", try_it=TRY_IT, handle=HANDLE)


class MakeTests(unittest.TestCase):
    def test_a_good_svg_becomes_a_card_sized_png(self):
        import io

        from PIL import Image

        client = FakeClient(["Here you go:\n```svg\n" + good_svg() + "\n```"])
        png, reason = make(client)
        self.assertEqual(reason, "")
        self.assertEqual(Image.open(io.BytesIO(png)).size, (1080, 1350))
        self.assertEqual(len(client.calls), 1)

    def test_the_prompt_carries_the_exact_text_and_icon_codes(self):
        client = FakeClient([good_svg()])
        make(client)
        prompt = client.calls[0][0]["content"]
        for text in ("Debug RAG: retrieval vs generation", "Check the chunks", "Log the top 3 chunks.", "python eval.py --top-k 3", "Query -> Retrieve -> Answer"):
            self.assertIn(text, prompt)
        self.assertIn("search = &#xe8b6;", prompt)
        self.assertIn("Agent workflow", prompt)
        self.assertNotIn("⚙", prompt)  # the emoji cannot be drawn, so it is not requested

    def test_a_rejected_svg_is_retried_with_the_problems_listed(self):
        client = FakeClient([good_svg(drop=("Judge the answer",)), good_svg()])
        png, reason = make(client)
        self.assertIsNotNone(png)
        self.assertEqual(len(client.calls), 2)
        retry = client.calls[1]
        self.assertEqual([m["role"] for m in retry], ["user", "assistant", "user"])
        self.assertIn("Judge the answer", retry[2]["content"])

    def test_two_failures_fall_back_with_a_reason(self):
        client = FakeClient([good_svg(drop=("Judge the answer",))] * 2)
        png, reason = make(client)
        self.assertIsNone(png)
        self.assertIn("SVG card skipped", reason)
        self.assertEqual(len(client.calls), 2)

    def test_no_svg_in_the_reply_and_cut_off_replies_fall_back(self):
        self.assertIsNone(make(FakeClient(["Sorry, I cannot.", "Still no."]))[0])
        png, reason = make(FakeClient([(good_svg(), "max_tokens")] * 2))
        self.assertIsNone(png)
        self.assertIn("cut off", reason)

    def test_a_service_error_falls_back_at_once_without_retrying(self):
        client = FakeClient([RuntimeError("boom")])
        png, reason = make(client)
        self.assertIsNone(png)
        self.assertIn("RuntimeError", reason)
        self.assertEqual(len(client.calls), 1)

    def test_a_renderer_failure_falls_back(self):
        with mock.patch.object(svgcard, "render_png", side_effect=ImportError("no resvg")):
            png, reason = make(FakeClient([good_svg()]))
        self.assertIsNone(png)
        self.assertIn("ImportError", reason)


class WiringTests(unittest.TestCase):
    PILLAR = PILLARS["workflows"]

    def draft(self):
        return Draft("<b>Post</b>", "Headline", [], (), TRY_IT, CARD)

    def run_with(self, replies):
        return svgcard.with_svg_image(self.draft(), self.PILLAR, HANDLE, FakeClient(replies), "claude-sonnet-5-5")

    def test_success_attaches_the_svg_card_and_the_standard_card_is_not_drawn_over_it(self):
        out = self.run_with([good_svg()])
        self.assertEqual(out.image_source, "svg")
        self.assertTrue(out.image)
        self.assertIs(with_image(out, self.PILLAR, HANDLE).image, out.image)

    def test_failure_leaves_no_image_and_a_note_and_the_standard_card_follows(self):
        out = self.run_with(["no svg", "no svg"])
        self.assertIsNone(out.image)
        self.assertEqual(out.image_source, "card")
        self.assertIn("standard card", out.image_note)
        self.assertTrue(with_image(out, self.PILLAR, HANDLE).image)

    def test_drafts_without_a_card_are_untouched(self):
        plain = Draft("t", "h", [])
        self.assertIs(svgcard.with_svg_image(plain, self.PILLAR, HANDLE, FakeClient([]), "m"), plain)

    def test_the_instagram_kit_skips_the_paste_prompt_for_an_svg_card(self):
        from autopost import instagram

        class Tg:
            def __init__(self):
                self.calls = []

            def send_document(self, *a, **k):
                self.calls.append("doc")

            def send_message(self, *a, **k):
                self.calls.append("msg")

        for source, expected in (("svg", 2), ("card", 3)):
            tg = Tg()
            draft = Draft("t", "H", [], image=b"png", card=CARD, try_it="x", image_source=source)
            instagram.send_kit(tg, "1", draft, "workflows")
            self.assertEqual(len(tg.calls), expected, source)

    def test_the_approval_preview_says_why_the_standard_card_was_used(self):
        from autopost.approval import Decision, review

        tg = mock.Mock()
        tg.send_photo.return_value = 7
        tg.send_message.return_value = 8
        draft = Draft("t", "h", [], image=b"png", image_note="SVG card skipped (x); using the standard card")
        with mock.patch("autopost.approval._wait_for_tap", return_value=("skip", "cb", 1)):
            decision, _ = review(tg, "1", draft, lambda r: draft, deadline=1e12)
        self.assertIs(decision, Decision.SKIPPED)
        self.assertTrue(any("standard card" in c.args[1] for c in tg.send_message.call_args_list))


if __name__ == "__main__":
    unittest.main()
