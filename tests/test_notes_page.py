import json
import unittest
from unittest.mock import patch

import requests

from autopost.drafter import Draft, with_notes_page
from autopost.notes_page import (
    NotesError,
    NotesPage,
    Section,
    build_nodes,
    create_page,
    parse_notes_page,
)
from autopost.pillars import PILLARS
from tests.test_drafter import FakeClient, draft, make_reply

PARAGRAPH = "This is a short paragraph that explains one idea of the paper in plain words for builders. " * 3


def raw_page(sections=3, **overrides):
    data = {
        "title": "DoG: study notes",
        "sections": [
            {"heading": f"Section {i}", "paragraphs": [PARAGRAPH, PARAGRAPH], "bullets": ["a point", "another point"]}
            for i in range(sections)
        ],
    }
    data.update(overrides)
    return data


class ParseTests(unittest.TestCase):
    def test_good_page(self):
        page, issues = parse_notes_page(raw_page())
        self.assertEqual(issues, [])
        self.assertEqual((page.title, len(page.sections)), ("DoG: study notes", 3))
        self.assertGreater(page.words, 150)

    def test_problems_are_reported(self):
        cases = {
            "missing": None,
            "no title": raw_page(title=""),
            "long title": raw_page(title="t" * 81),
            "two sections": raw_page(sections=2),
            "seven sections": raw_page(sections=7),
            "no paragraphs": raw_page(sections=3) | {"sections": [{"heading": "h", "paragraphs": []}] * 3},
            "bad bullets": raw_page(sections=3) | {"sections": [{"heading": "h", "paragraphs": ["p"], "bullets": "x"}] * 3},
            "too short": raw_page(sections=3) | {"sections": [{"heading": "h", "paragraphs": ["tiny"]}] * 3},
        }
        for name, data in cases.items():
            page, issues = parse_notes_page(data)
            self.assertIsNone(page, name)
            self.assertTrue(issues, name)


class NodeTests(unittest.TestCase):
    PAGE = NotesPage("T", (Section("Heading", ("Para one", "Para two"), ("b1", "b2")),))

    def test_nodes_use_telegraphs_format(self):
        nodes = build_nodes(self.PAGE, "https://arxiv.org/abs/1", "@AgenticAIGenAI")
        self.assertEqual(nodes[0], {"tag": "h4", "children": ["Heading"]})
        self.assertEqual(nodes[1], {"tag": "p", "children": ["Para one"]})
        self.assertEqual(nodes[3]["tag"], "ul")
        self.assertEqual(nodes[3]["children"][0], {"tag": "li", "children": ["b1"]})
        self.assertEqual(nodes[4], {"tag": "hr"})
        footer = nodes[5]["children"]
        source = {"tag": "a", "attrs": {"href": "https://arxiv.org/abs/1"}, "children": ["https://arxiv.org/abs/1"]}
        channel = {"tag": "a", "attrs": {"href": "https://t.me/AgenticAIGenAI"}, "children": ["@AgenticAIGenAI"]}
        self.assertIn(source, footer)
        self.assertIn(channel, footer)
        json.dumps(nodes)  # must serialise

    def test_no_footer_without_a_source_or_handle(self):
        self.assertEqual(len(build_nodes(self.PAGE, "", "")), 4)


class Response:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class CreatePageTests(unittest.TestCase):
    PAGE = NotesPage("My title", (Section("H", ("P",)),))

    def test_creates_an_account_then_a_page_and_returns_the_url(self):
        calls = []

        def post(url, data=None, timeout=None):
            calls.append((url, data))
            if url.endswith("createAccount"):
                return Response({"ok": True, "result": {"access_token": "TOK"}})
            return Response({"ok": True, "result": {"url": "https://telegra.ph/My-title-12-09"}})

        url = create_page(self.PAGE, source_url="https://x.y/z", handle="@AgenticAIGenAI", post=post)
        self.assertEqual(url, "https://telegra.ph/My-title-12-09")
        self.assertTrue(calls[0][0].endswith("/createAccount"))
        self.assertEqual(calls[0][1]["short_name"], "AgenticAIGenAI")
        self.assertEqual(calls[1][1]["access_token"], "TOK")
        self.assertEqual(calls[1][1]["title"], "My title")
        self.assertEqual(json.loads(calls[1][1]["content"])[0], {"tag": "h4", "children": ["H"]})

    def test_api_errors_and_network_errors_become_notes_errors(self):
        flood = lambda *a, **k: Response({"ok": False, "error": "FLOOD_WAIT_5"})  # noqa: E731
        with self.assertRaises(NotesError):
            create_page(self.PAGE, source_url="", handle="@x", post=flood)

        def broken(*args, **kwargs):
            raise requests.ConnectionError("down")

        with self.assertRaises(NotesError):
            create_page(self.PAGE, source_url="", handle="@x", post=broken)


class WithNotesPageTests(unittest.TestCase):
    PAGE = NotesPage("T", (Section("H", ("P",)),))
    BASE = Draft(
        '🚀 <b>Headline</b>\n\n🔗 <a href="https://arxiv.org/abs/1">Check it out here</a>\n\n#AI',
        "Headline", ["https://arxiv.org/abs/1"], notes_page=PAGE,
    )

    def test_link_is_added_under_the_source_link(self):
        with patch("autopost.drafter.create_page", return_value="https://telegra.ph/T-12-09") as create:
            result = with_notes_page(self.BASE, "@AgenticAIGenAI")
        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs["source_url"], "https://arxiv.org/abs/1")
        self.assertIn('📖 <a href="https://telegra.ph/T-12-09">Read the full notes</a>', result.text)
        self.assertEqual(result.notes_url, "https://telegra.ph/T-12-09")

    def test_a_failure_only_drops_the_link(self):
        with patch("autopost.drafter.create_page", side_effect=NotesError("down")):
            result = with_notes_page(self.BASE, "@x")
        self.assertEqual(result.text, self.BASE.text)
        self.assertEqual(result.notes_url, "")

    def test_a_caption_that_would_overflow_keeps_no_link(self):
        long = Draft('🔗 <a href="https://a.b">x</a>\n' + "y" * 1000, "H", [], notes_page=self.PAGE)
        with patch("autopost.drafter.create_page", return_value="https://telegra.ph/T"):
            self.assertEqual(with_notes_page(long, "@x").text, long.text)

    def test_posts_without_notes_make_no_request(self):
        with patch("autopost.drafter.create_page") as create:
            with_notes_page(Draft("t", "h", []), "@x")
        create.assert_not_called()


class DraftIntegrationTests(unittest.TestCase):
    def test_research_post_carries_its_notes_page(self):
        result = draft(FakeClient([make_reply(notes_page=raw_page())]), pillar="research")
        self.assertEqual(result.notes_page.title, "DoG: study notes")

    def test_missing_notes_page_gets_feedback_and_then_the_post_goes_out_without_it(self):
        client = FakeClient([make_reply()] * 3)
        result = draft(client, pillar="research")
        self.assertIn("notes_page is missing", client.calls[1][-1]["content"])
        self.assertIsNone(result.notes_page)

    def test_other_pillars_do_not_ask_for_notes(self):
        client = FakeClient([make_reply()])
        result = draft(client, pillar="repos")
        self.assertNotIn("notes_page", client.calls[0][0]["content"])
        self.assertIsNone(result.notes_page)

    def test_only_research_has_notes(self):
        self.assertEqual([k for k, p in PILLARS.items() if p.has_notes], ["research"])


if __name__ == "__main__":
    unittest.main()
