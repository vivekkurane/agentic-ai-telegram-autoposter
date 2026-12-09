import copy
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from autopost.drafter import DraftError, build_system_prompt, build_user_prompt, draft_post
from autopost.pillars import PILLARS
from autopost.research import Source

URL = "https://github.com/acme/agents"
SOURCE = Source(
    "Acme Agents",
    URL,
    "Acme ships a tiny MCP framework. Install it with pip install acme-agents and run acme serve.",
    "",
    1.0,
)
NOW = datetime(2026, 12, 9, 4, 30, tzinfo=timezone.utc)
HEADLINE = "Acme Agents ships a tiny MCP server framework"
LONG_HEADLINE = "Acme Agents now ships a tiny MCP server framework that every Python developer should try today"

CARD = {
    "title": "Acme Agents",
    "subtitle": "Expose any Python function as an MCP tool",
    "points": [
        {"head": "Decorate a function", "body": "Add one decorator and the function becomes a typed MCP tool."},
        {"head": "Schemas for free", "body": "JSON schemas are generated from your type hints automatically."},
        {"head": "Serve it", "body": "Run over stdio or HTTP with a single command."},
    ],
    "code": ["pip install acme-agents", "acme serve --http"],
}


def make_reply(**overrides):
    data = {
        "emoji": "🚀",
        "headline": HEADLINE,
        "summary": [
            "Acme lets you expose any Python function as an MCP tool in about five lines of code.",
            "It ships typed schemas and streaming output, so agents can call your code safely.",
        ],
        "bullets": [
            "Decorator based tool registration with generated JSON schemas",
            "Runs over stdio or HTTP with a single command line flag",
            "Includes a small test client you can run in continuous integration",
        ],
        "try_it": {"kind": "command", "text": "pip install acme-agents"},
        "link": URL,
        "hashtags": ["#AIAgents", "#MCP"],
        "card": CARD,
    }
    data.update(overrides)
    return json.dumps(data)


class FakeClient:
    """Stands in for anthropic.Anthropic; records a copy of the messages sent on each call."""

    def __init__(self, replies):
        """Each reply is the text, or a (text, stop_reason) pair."""
        self.replies = list(replies)
        self.calls = []
        self.options = []  # every create() kwarg except messages
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs["messages"]))
        self.options.append({k: v for k, v in kwargs.items() if k != "messages"})
        reply = self.replies.pop(0)
        text, stop_reason = reply if isinstance(reply, tuple) else (reply, "end_turn")
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop_reason)


def draft(client, sources=(SOURCE,), model="m", pillar="repos"):
    return draft_post(
        client,
        model=model,
        handle="@AgenticAIGenAI",
        pillar=PILLARS[pillar],
        sources=list(sources),
        history=[],
        now=NOW,
    )


class DraftPostTests(unittest.TestCase):
    def test_valid_first_reply_is_accepted(self):
        client = FakeClient([make_reply()])
        result = draft(client)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result.urls, [URL])
        self.assertEqual(result.headline, HEADLINE)
        self.assertTrue(result.text.endswith("Join @AgenticAIGenAI"))
        self.assertIn("🧰 Open-source tool", result.text)
        self.assertIn("#AIAgents #MCP", result.text)
        self.assertIn("<code>pip install acme-agents</code>", result.text)

    def test_result_carries_the_lesson_and_the_card(self):
        result = draft(FakeClient([make_reply()]))
        self.assertEqual(len(result.notes), 3)
        self.assertEqual(result.try_it, "pip install acme-agents")
        self.assertEqual(result.card.title, "Acme Agents")
        self.assertEqual(len(result.card.points), 3)
        self.assertIsNone(result.image)

    def test_markup_in_model_text_is_escaped(self):
        result = draft(FakeClient([make_reply(headline="Acme <b>& friends</b> ship MCP")]))
        self.assertIn("<b>Acme &lt;b&gt;&amp; friends&lt;/b&gt; ship MCP</b>", result.text)

    def test_long_headline_triggers_feedback_retry(self):
        client = FakeClient([make_reply(headline=LONG_HEADLINE), make_reply()])
        draft(client)
        self.assertEqual(len(client.calls), 2)
        retry = client.calls[1]
        self.assertEqual([m["role"] for m in retry], ["user", "assistant", "user"])
        self.assertIn("Headline is", retry[-1]["content"])

    def test_unusable_reply_restarts_from_the_original_prompt(self):
        client = FakeClient(["Sorry, I can't help with that.", make_reply()])
        draft(client)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(len(client.calls[1]), 1)  # no assistant turn carried over
        self.assertEqual(client.calls[1], client.calls[0])

    def test_reply_missing_a_required_field_restarts(self):
        broken = json.loads(make_reply())
        del broken["link"]
        client = FakeClient([json.dumps(broken), make_reply()])
        draft(client)
        self.assertEqual(client.calls[1], client.calls[0])

    def test_truncated_reply_is_rejected_even_if_it_looks_complete(self):
        client = FakeClient([(make_reply(), "max_tokens"), make_reply()])
        result = draft(client)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(len(client.calls[1]), 1)  # restarted from the original prompt
        self.assertEqual(result.urls, [URL])

    def test_only_truncated_replies_raises(self):
        client = FakeClient([(make_reply(), "max_tokens")] * 3)
        with self.assertRaises(DraftError):
            draft(client)

    def test_token_limit_leaves_room_for_thinking(self):
        client = FakeClient([make_reply()])
        draft(client)
        self.assertGreaterEqual(client.options[0]["max_tokens"], 8000)

    def test_effort_is_sent_only_to_models_that_support_it(self):
        for model, expected in [
            ("claude-sonnet-5-5", {"effort": "medium"}),
            ("claude-sonnet-4-6", {"effort": "medium"}),
            ("claude-3-7-sonnet-latest", None),
            ("claude-haiku-4-5", None),
        ]:
            client = FakeClient([make_reply()])
            draft(client, model=model)
            self.assertEqual(client.options[0].get("output_config"), expected, model)

    def test_hard_failure_after_three_attempts_raises(self):
        bad = make_reply(link="https://not-in-the-research.example/x")
        client = FakeClient([bad, bad, bad])
        with self.assertRaises(DraftError):
            draft(client)
        self.assertEqual(len(client.calls), 3)

    def test_caption_too_long_for_a_photo_is_a_hard_failure(self):
        wordy = make_reply(summary=["word " * 120, "word " * 120])
        with self.assertRaises(DraftError):
            draft(FakeClient([wordy] * 3))

    def test_invented_command_gets_feedback_then_is_replaced(self):
        invented = make_reply(try_it={"kind": "command", "text": "npm install -g acme-magic"})
        client = FakeClient([invented, make_reply()])
        result = draft(client)
        self.assertIn("not in the research material", client.calls[1][-1]["content"])
        self.assertEqual(result.try_it, "pip install acme-agents")

    def test_try_it_may_be_an_action_or_absent(self):
        action = make_reply(try_it={"kind": "action", "text": "Clone the repo and run the quickstart."})
        self.assertIn("💡 <b>Try it:</b> Clone the repo and run the quickstart.", draft(FakeClient([action])).text)
        none = draft(FakeClient([make_reply(try_it=None)]))
        self.assertNotIn("Try it", none.text)

    def test_unusable_card_is_dropped_so_the_post_goes_out_as_text(self):
        no_card = make_reply(card={"title": "Only a title"})
        result = draft(FakeClient([no_card] * 3))
        self.assertIsNone(result.card)
        self.assertEqual(result.urls, [URL])

    def test_roundup_builds_its_card_from_the_five_items(self):
        items = [
            {"name": f"Tool {i}", "why": f"Why builders care about tool {i} this week", "link": f"https://example.com/{i}"}
            for i in range(1, 6)
        ]
        sources = [Source(f"S{i}", f"https://example.com/{i}", "text", "", 1.0) for i in range(1, 6)]
        reply = json.dumps({
            "emoji": "📰", "headline": "Top 5 agent drops this week", "intro": "Five launches worth your time.",
            "items": items, "hashtags": ["#AIAgents", "#Weekly"],
        })
        result = draft(FakeClient([reply]), sources=sources, pillar="roundup")
        self.assertEqual(len(result.urls), 5)
        self.assertIn("1️⃣ <b>Tool 1</b>", result.text)
        self.assertEqual(len(result.card.points), 5)
        self.assertEqual(result.notes[0], "Tool 1: Why builders care about tool 1 this week")


class PromptTests(unittest.TestCase):
    def test_system_prompt_asks_for_primary_source_and_short_headline(self):
        prompt = build_system_prompt("@AgenticAIGenAI")
        self.assertIn("PRIMARY source", prompt)
        self.assertIn("at most 10 words", prompt)

    def test_user_prompt_asks_for_the_json_shape_of_the_pillar(self):
        self.assertIn('"bullets"', build_user_prompt(PILLARS["repos"], [SOURCE], [], NOW))
        self.assertIn('"items"', build_user_prompt(PILLARS["roundup"], [SOURCE], [], NOW))

    def test_links_found_inside_a_page_are_listed_for_the_model(self):
        news = Source(
            "News write-up",
            "https://news.example.com/acme-launch",
            "Acme launched today. Code: https://github.com/acme/agents. Docs at https://acme.dev/docs.",
            "",
            1.0,
        )
        prompt = build_user_prompt(PILLARS["repos"], [news], [], NOW)
        self.assertIn("Links mentioned: https://github.com/acme/agents, https://acme.dev/docs", prompt)

    def test_page_without_other_links_has_no_links_line(self):
        self.assertNotIn("Links mentioned", build_user_prompt(PILLARS["repos"], [SOURCE], [], NOW))


if __name__ == "__main__":
    unittest.main()
