import copy
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

import main
from autopost import sharing
from autopost.drafter import DraftError

NOW = datetime(2026, 12, 13, 4, 30, tzinfo=timezone.utc)  # Sunday 10:00 IST
CHANNEL = "https://t.me/AgenticAIGenAI"


def entry(day, headline, pillar="repos", **extra):
    base = {
        "date": f"2026-12-{day:02d}", "pillar": pillar, "headline": headline, "status": "published",
        "urls": [f"https://github.com/x/{headline.split()[0].lower()}"], "notes": ["n1", "n2"],
    }
    base.update(extra)
    return base


HISTORY = [
    entry(8, "RAG Triad", "workflows"),
    entry(9, "LocalHarness", try_it="pip install localharness"),
    entry(10, "Top 5 tools", "roundup"),
    entry(11, "Skipped", status="skipped"),
    entry(12, "Fujitsu PHOTON", "research"),
]
LESSONS = sharing.candidates(HISTORY, NOW)


def reply(**overrides):
    data = {
        "pick": 2,
        "linkedin": "I tried a local agent harness. " + "It runs on your own model. " * 25,
        "x": "A local agent harness that works with any OpenAI-compatible endpoint.",
        "reddit": {"title": "LocalHarness runs agents on models you serve", "body": "It works like this. " * 40},
    }
    data.update(overrides)
    return json.dumps(data)


class FakeClient:
    def __init__(self, replies):
        self.replies, self.calls, self.messages = list(replies), [], self

    def create(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs["messages"]))
        item = self.replies.pop(0)
        text, stop = item if isinstance(item, tuple) else (item, "end_turn")
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop)


def make(client, lessons=LESSONS):
    return sharing.draft_sharing(client, model="m", lessons=lessons, channel_url=CHANNEL, now=NOW)


class CandidateTests(unittest.TestCase):
    def test_single_topic_published_posts_only(self):
        self.assertEqual([e["headline"] for e in LESSONS], ["RAG Triad", "LocalHarness", "Fujitsu PHOTON"])

    def test_prompt_numbers_the_lessons(self):
        prompt = sharing.build_user_prompt(LESSONS, NOW)
        self.assertIn("2. LocalHarness: n1 | n2 | Try it: pip install localharness", prompt)


class DraftTests(unittest.TestCase):
    def test_valid_reply_becomes_three_posts_with_exact_links(self):
        kit = make(FakeClient([reply()]))
        self.assertEqual(kit.headline, "LocalHarness")
        self.assertTrue(kit.linkedin.endswith(f"free on Telegram: {CHANNEL}"))
        self.assertTrue(kit.x.endswith(f"\n\n{CHANNEL}"))
        self.assertLessEqual(len(kit.x.rsplit("\n\n", 1)[0]) + sharing.X_LINK_ROOM, 280)
        self.assertIn("Source: https://github.com/x/localharness", kit.reddit_body)
        self.assertTrue(kit.reddit_body.endswith(CHANNEL))
        self.assertEqual(kit.subreddits, ("r/LocalLLaMA", "r/LLMDevs"))

    def test_links_from_the_model_are_a_hard_problem(self):
        bad = reply(x="Try it at https://example.com now")
        with self.assertRaises(DraftError):
            make(FakeClient([bad] * 3))

    def test_too_long_x_post_is_retried_then_fixed(self):
        client = FakeClient([reply(x="x" * 300), reply()])
        kit = make(client)
        self.assertEqual(len(client.calls), 2)
        self.assertIn("The X post is 300 characters", client.calls[1][-1]["content"])
        self.assertLess(len(kit.x), 300)

    def test_bad_pick_or_cut_off_reply_is_unusable(self):
        for bad in (reply(pick=9), reply(pick="2"), "not json", (reply(), "max_tokens")):
            with self.assertRaises(DraftError):
                make(FakeClient([bad] * 3))

    def test_length_misses_are_soft_and_still_publish(self):
        short = reply(linkedin="Short but fine.")
        kit = make(FakeClient([short] * 3))
        self.assertIn("Short but fine.", kit.linkedin)

    def test_needs_at_least_two_topics(self):
        with self.assertRaises(DraftError):
            make(FakeClient([]), lessons=LESSONS[:1])


class FakeTg:
    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, reply_markup=None, *, preview=True):
        self.sent.append((chat_id, text, preview))
        return 1


class SendTests(unittest.TestCase):
    def test_header_then_one_block_per_platform_without_link_cards(self):
        tg = FakeTg()
        sharing.send_kit(tg, "admin", make(FakeClient([reply()])))
        texts = [t for _, t, _ in tg.sent]
        self.assertEqual(len(texts), 4)
        self.assertIn("Sharing kit", texts[0])
        self.assertTrue(texts[1].startswith("<b>LinkedIn</b>\n<pre>"))
        self.assertIn("characters)", texts[2])
        self.assertIn("r/LocalLLaMA or r/LLMDevs", texts[3])
        self.assertTrue(all(chat == "admin" and not preview for chat, _, preview in tg.sent))
        self.assertTrue(all(len(t) < 4096 for t in texts))


class MainHookTests(unittest.TestCase):
    config = SimpleNamespace(model="m", channel_handle="@AgenticAIGenAI", admin_chat_id="admin")

    def test_sends_the_kit(self):
        tg = FakeTg()
        self.assertTrue(main._send_sharing_kit(FakeClient([reply()]), tg, self.config, HISTORY, NOW))
        self.assertEqual(len(tg.sent), 4)

    def test_failure_is_swallowed(self):
        tg = FakeTg()
        self.assertFalse(main._send_sharing_kit(FakeClient(["nope"] * 3), tg, self.config, HISTORY, NOW))
        self.assertFalse(main._send_sharing_kit(FakeClient([]), tg, self.config, [], NOW))
        self.assertEqual(tg.sent, [])


if __name__ == "__main__":
    unittest.main()
