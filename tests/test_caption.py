import json
import unittest

from autopost.caption import add_notes_link, build_caption, normalize_hashtags, parse_post, spec_issues
from autopost.card import POINTS_MAX, card_from_items, parse_card, truncate
from autopost.jsonutil import extract_json
from autopost.pillars import PILLARS

HANDLE = "@AgenticAIGenAI"
REPOS = PILLARS["repos"]


def reply(**overrides):
    data = {
        "emoji": "🚀",
        "headline": "Acme ships MCP",
        "summary": ["Line one.", "Line two."],
        "bullets": ["a one", "b two", "c three"],
        "try_it": {"kind": "command", "text": "pip install acme"},
        "link": "https://github.com/acme/agents?a=1&b=2",
        "hashtags": ["AI Agents", "#MCP", "#mcp", "#Three"],
        "card": {
            "title": "T", "subtitle": "S",
            "points": [{"head": f"h{i}", "body": f"b{i}"} for i in range(3)], "code": [],
        },
    }
    data.update(overrides)
    return json.dumps(data)


class JsonTests(unittest.TestCase):
    def test_fences_and_chatter_are_tolerated(self):
        self.assertEqual(extract_json('Sure:\n```json\n{"a": 1}\n```\nDone'), {"a": 1})

    def test_non_objects_are_rejected(self):
        for raw in ["", "[1, 2]", "{broken", "no json"]:
            with self.assertRaises(ValueError, msg=raw):
                extract_json(raw)


class CardSpecTests(unittest.TestCase):
    GOOD = {"title": "T", "subtitle": "S", "points": [{"head": "h", "body": "b"}] * 3, "code": ["x = 1"]}

    def test_good_card_parses(self):
        card, issues = parse_card(self.GOOD)
        self.assertEqual(issues, [])
        self.assertEqual((card.title, len(card.points), card.code), ("T", 3, ("x = 1",)))

    def test_problems_are_reported_and_no_card_is_returned(self):
        cases = {
            "missing": None,
            "no title": {**self.GOOD, "title": ""},
            "long title": {**self.GOOD, "title": "t" * 61},
            "two points": {**self.GOOD, "points": self.GOOD["points"][:2]},
            "six points": {**self.GOOD, "points": self.GOOD["points"] * 2},
            "long head": {**self.GOOD, "points": [{"head": "h" * 40, "body": "b"}] * 3},
            "long body": {**self.GOOD, "points": [{"head": "h", "body": "b" * 120}] * 3},
            "empty body": {**self.GOOD, "points": [{"head": "h", "body": ""}] * 3},
            "five code lines": {**self.GOOD, "code": ["x"] * 5},
            "wide code": {**self.GOOD, "code": ["x" * 60]},
        }
        for name, data in cases.items():
            card, issues = parse_card(data)
            self.assertIsNone(card, name)
            self.assertTrue(issues, name)

    def test_truncate_adds_an_ellipsis(self):
        self.assertEqual(truncate("abcdef", 6), "abcdef")
        self.assertEqual(truncate("abcdefg", 6), "abcde…")

    def test_roundup_card_keeps_at_most_five_points_within_limits(self):
        card = card_from_items("H" * 80, "i" * 200, [("n" * 50, "w" * 200)] * 7)
        self.assertEqual(len(card.points), POINTS_MAX)
        self.assertLessEqual(len(card.title), 60)
        self.assertLessEqual(len(card.points[0].body), 110)


class ParseAndBuildTests(unittest.TestCase):
    def test_caption_layout(self):
        spec = parse_post(reply(), REPOS)
        caption = build_caption(spec, REPOS, HANDLE)
        expected = (
            "🚀 <b>Acme ships MCP</b>\n🧰 Open-source tool\n\nLine one.\nLine two.\n\n"
            "• a one\n• b two\n• c three\n\n"
            "💡 <b>Try it:</b> <code>pip install acme</code>\n"
            '🔗 <a href="https://github.com/acme/agents?a=1&amp;b=2">Check it out here</a>\n\n'
            "#AIAgents #MCP #Three\n\n"
            "📲 Forward to an AI builder | Join @AgenticAIGenAI"
        )
        self.assertEqual(caption, expected)

    def test_notes_link_goes_right_under_the_source_link(self):
        caption = build_caption(parse_post(reply(), REPOS), REPOS, HANDLE)
        with_link = add_notes_link(caption, "https://telegra.ph/Notes-12-09?a=1&b=2")
        self.assertIn(
            '🔗 <a href="https://github.com/acme/agents?a=1&amp;b=2">Check it out here</a>\n'
            '📖 <a href="https://telegra.ph/Notes-12-09?a=1&amp;b=2">Read the full notes</a>\n\n#AIAgents',
            with_link,
        )
        self.assertEqual(add_notes_link("no source line", "https://telegra.ph/x"), "no source line")

    def test_hashtags_are_cleaned_deduplicated_and_capped(self):
        self.assertEqual(normalize_hashtags(["AI Agents", "#MCP", "#mcp", "##", 5, "#Three", "#Four"]),
                         (["#AIAgents", "#MCP", "#Three"], 4))
        self.assertEqual(normalize_hashtags("nope"), ([], 0))

    def test_bad_emoji_falls_back_to_the_default(self):
        for emoji in ["", "rocket", "<b>", "x" * 20]:
            self.assertEqual(parse_post(reply(emoji=emoji), REPOS).emoji, "🚀", emoji)

    def test_structural_problems_raise(self):
        for field in ["headline", "summary", "bullets", "link"]:
            data = json.loads(reply())
            del data[field]
            with self.assertRaises(ValueError, msg=field):
                parse_post(json.dumps(data), REPOS)
        with self.assertRaises(ValueError):
            parse_post(reply(link="javascript:alert(1)"), REPOS)
        with self.assertRaises(ValueError):
            parse_post(reply(link='https://x.y/"onmouseover="z'), REPOS)

    def test_unknown_try_it_kind_becomes_an_action_and_blank_text_is_dropped(self):
        self.assertEqual(parse_post(reply(try_it={"kind": "magic", "text": "Do it"}), REPOS).try_it.kind, "action")
        self.assertIsNone(parse_post(reply(try_it={"kind": "command", "text": " "}), REPOS).try_it)
        self.assertIsNone(parse_post(reply(try_it=None), REPOS).try_it)

    def test_style_issues(self):
        spec = parse_post(reply(), REPOS)
        self.assertEqual(spec_issues(spec, REPOS, "pip install acme"), [])
        self.assertTrue(spec_issues(spec, REPOS, "something else entirely"))  # command not in the sources
        bad = parse_post(reply(summary=["only one"], hashtags=["#One"], bullets=["w " * 25, "b", "c"]), REPOS)
        text = " | ".join(spec_issues(bad, REPOS, "pip install acme"))
        self.assertIn("exactly 2", text)
        self.assertIn("hashtags", text)
        self.assertIn("Bullet is", text)


if __name__ == "__main__":
    unittest.main()
