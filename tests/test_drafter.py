import copy
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from autopost.drafter import DraftError, build_system_prompt, build_user_prompt, draft_post
from autopost.pillars import PILLARS
from autopost.research import Source

URL = "https://github.com/acme/agents"
SOURCE = Source("Acme Agents", URL, "Acme ships a tiny MCP framework.", "", 1.0)
NOW = datetime(2026, 12, 9, 4, 30, tzinfo=timezone.utc)
LONG_HEADLINE = "Acme Agents now ships a tiny MCP server framework that every Python developer should try today"


def make_post(url=URL, headline="Acme Agents ships a tiny MCP server framework", filler=165):
    body = " ".join(["detail"] * (filler // 3))
    return (
        f"🚀 <b>{headline}</b>\n\nTwo lines summarising what it does.\nSecond line here.\n\n"
        f"• {body}\n• {body}\n• {body}\n\n"
        f'🔗 <a href="{url}">Check it out here</a>'
    )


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


def draft(client, sources=(SOURCE,), model="m"):
    return draft_post(
        client,
        model=model,
        handle="@AgenticAIGenAI",
        pillar=PILLARS["repos"],
        sources=list(sources),
        history=[],
        now=NOW,
    )


class DraftPostTests(unittest.TestCase):
    def test_valid_first_reply_is_accepted(self):
        client = FakeClient([make_post()])
        result = draft(client)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result.urls, [URL])
        self.assertEqual(result.headline, "Acme Agents ships a tiny MCP server framework")
        self.assertTrue(result.text.endswith("Join @AgenticAIGenAI"))

    def test_long_headline_triggers_feedback_retry(self):
        client = FakeClient([make_post(headline=LONG_HEADLINE), make_post()])
        draft(client)
        self.assertEqual(len(client.calls), 2)
        retry = client.calls[1]
        self.assertEqual([m["role"] for m in retry], ["user", "assistant", "user"])
        self.assertIn("Headline is", retry[-1]["content"])

    def test_unusable_reply_restarts_from_the_original_prompt(self):
        client = FakeClient(["Sorry, I can't help with that.", make_post()])
        draft(client)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(len(client.calls[1]), 1)  # no assistant turn carried over
        self.assertEqual(client.calls[1], client.calls[0])

    def test_truncated_reply_is_rejected_even_if_it_looks_complete(self):
        client = FakeClient([(make_post(), "max_tokens"), make_post()])
        result = draft(client)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(len(client.calls[1]), 1)  # restarted from the original prompt
        self.assertEqual(result.urls, [URL])

    def test_only_truncated_replies_raises(self):
        client = FakeClient([(make_post(), "max_tokens")] * 3)
        with self.assertRaises(DraftError):
            draft(client)

    def test_token_limit_leaves_room_for_thinking(self):
        client = FakeClient([make_post()])
        draft(client)
        self.assertGreaterEqual(client.options[0]["max_tokens"], 8000)

    def test_effort_is_sent_only_to_models_that_support_it(self):
        for model, expected in [
            ("claude-sonnet-5-5", {"effort": "medium"}),
            ("claude-sonnet-4-6", {"effort": "medium"}),
            ("claude-3-7-sonnet-latest", None),
            ("claude-haiku-4-5", None),
        ]:
            client = FakeClient([make_post()])
            draft(client, model=model)
            self.assertEqual(client.options[0].get("output_config"), expected, model)

    def test_hard_failure_after_three_attempts_raises(self):
        bad = make_post(url="https://not-in-the-research.example/x")
        client = FakeClient([bad, bad, bad])
        with self.assertRaises(DraftError):
            draft(client)
        self.assertEqual(len(client.calls), 3)


class PromptTests(unittest.TestCase):
    def test_system_prompt_asks_for_primary_source_and_short_headline(self):
        prompt = build_system_prompt("@AgenticAIGenAI")
        self.assertIn("PRIMARY source", prompt)
        self.assertIn("at most 10 words", prompt)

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
