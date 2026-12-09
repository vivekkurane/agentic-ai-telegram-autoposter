import copy
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from autopost.approval import Decision, review
from autopost.drafter import Draft, DraftError
from autopost.pillars import PILLARS
from autopost.poll import (
    PollDraft,
    build_user_prompt,
    draft_poll,
    parse_poll,
    past_questions,
    validate_poll,
    week_headlines,
)
from tests.test_approval import ADMIN, FakeClock, FakeTelegram

NOW = datetime(2026, 12, 13, 13, 30, tzinfo=timezone.utc)  # Sunday 19:00 IST
QUESTION = "Which agent framework do you use most in production?"
OPTIONS = ("LangGraph", "CrewAI", "AutoGen", "Plain Python", "Other")
GOOD_JSON = '{"question": "%s", "options": %s}' % (QUESTION, str(list(OPTIONS)).replace("'", '"'))

HISTORY = [
    {"date": "2026-11-30", "pillar": "repos", "headline": "Old Post", "status": "published", "urls": []},
    {"date": "2026-12-10", "pillar": "research", "headline": "Fresh Post", "status": "published", "urls": []},
    {"date": "2026-12-11", "pillar": "workflows", "headline": "Skipped Post", "status": "skipped", "urls": []},
    {"date": "2026-12-06", "pillar": "poll", "headline": "Which runner do you use?", "status": "published", "urls": []},
]


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs["messages"]))
        reply = self.replies.pop(0)
        text, stop = reply if isinstance(reply, tuple) else (reply, "end_turn")
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop)


class ParseTests(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(parse_poll(GOOD_JSON), (QUESTION, OPTIONS))

    def test_fenced_json_with_chatter(self):
        raw = "Here you go:\n```json\n" + GOOD_JSON + "\n```\nHope that helps!"
        self.assertEqual(parse_poll(raw), (QUESTION, OPTIONS))

    def test_rejects_non_json_and_wrong_shapes(self):
        for raw in ["no json here", '{"question": "q?"}', '{"question": 5, "options": ["a", "b"]}', "{broken"]:
            with self.assertRaises(ValueError, msg=raw):
                parse_poll(raw)


class ValidateTests(unittest.TestCase):
    def check(self, question=QUESTION, options=OPTIONS, asked=frozenset()):
        return validate_poll(question, tuple(options), set(asked))

    def test_good_poll_has_no_issues(self):
        self.assertEqual(self.check(), ([], []))

    def test_hard_issues(self):
        cases = {
            "empty question": self.check(question=""),
            "question too long": self.check(question="q" * 301),
            "one option": self.check(options=("only",)),
            "eleven options": self.check(options=tuple(f"opt {i}" for i in range(11))),
            "option too long": self.check(options=("a" * 101, "b", "c", "d")),
            "duplicate options": self.check(options=("Same", "same", "C", "D")),
            "html": self.check(options=("<b>Bold</b>", "B", "C", "D")),
            "markdown": self.check(question="Which **tool** do you use?"),
            "already asked": self.check(asked={"which agent framework do you use most in production"}),
        }
        for name, (hard, _soft) in cases.items():
            self.assertTrue(hard, name)

    def test_soft_issues(self):
        for name, (hard, soft) in {
            "no question mark": self.check(question="Tell us your framework"),
            "three options": self.check(options=("A", "B", "C")),
            "long option": self.check(options=("x" * 60, "B", "C", "D")),
            "long question": self.check(question="Which " + "very " * 40 + "good framework?"),
        }.items():
            self.assertEqual(hard, [], name)
            self.assertTrue(soft, name)


class HistoryTests(unittest.TestCase):
    def test_week_headlines_keep_only_recent_published_posts(self):
        self.assertEqual(week_headlines(HISTORY, NOW), ["Fresh Post"])

    def test_past_questions(self):
        self.assertEqual(past_questions(HISTORY), ["Which runner do you use?"])

    def test_prompt_lists_posts_and_earlier_polls(self):
        prompt = build_user_prompt(HISTORY, NOW)
        self.assertIn("- Fresh Post", prompt)
        self.assertNotIn("Old Post", prompt)
        self.assertIn("- Which runner do you use?", prompt)

    def test_prompt_handles_an_empty_history(self):
        prompt = build_user_prompt([], NOW)
        self.assertIn("no posts this week", prompt)
        self.assertIn("(none yet)", prompt)


class DraftPollTests(unittest.TestCase):
    def draft(self, client, history=HISTORY):
        return draft_poll(client, model="m", history=history, now=NOW)

    def test_valid_reply_is_accepted(self):
        client = FakeClient([GOOD_JSON])
        poll = self.draft(client)
        self.assertEqual((poll.question, poll.options), (QUESTION, OPTIONS))
        self.assertEqual(len(client.calls), 1)

    def test_invalid_json_restarts_from_the_original_prompt(self):
        client = FakeClient(["Sorry, I can't do that.", GOOD_JSON])
        self.draft(client)
        self.assertEqual(client.calls[1], client.calls[0])

    def test_repeated_question_gets_feedback_then_a_new_one(self):
        repeated = GOOD_JSON.replace(QUESTION, "Which runner do you use?")
        client = FakeClient([repeated, GOOD_JSON])
        poll = self.draft(client)
        self.assertEqual(poll.question, QUESTION)
        retry = client.calls[1]
        self.assertEqual([m["role"] for m in retry], ["user", "assistant", "user"])
        self.assertIn("already asked", retry[-1]["content"])

    def test_truncated_reply_is_rejected(self):
        client = FakeClient([(GOOD_JSON, "max_tokens"), GOOD_JSON])
        self.draft(client)
        self.assertEqual(len(client.calls), 2)

    def test_three_hard_failures_raise(self):
        with self.assertRaises(DraftError):
            self.draft(FakeClient(["nope"] * 3))

    def test_soft_issues_only_still_publish_after_retries(self):
        three = '{"question": "Pick one?", "options": ["A", "B", "C"]}'
        poll = self.draft(FakeClient([three] * 3))
        self.assertEqual(poll.options, ("A", "B", "C"))


class SendTests(unittest.TestCase):
    def test_poll_draft_sends_a_poll_and_looks_like_a_draft(self):
        sent = []

        class Tg:
            def send_poll(self, chat_id, question, options, reply_markup=None):
                sent.append((chat_id, question, options, reply_markup))
                return 7

        poll = PollDraft(QUESTION, OPTIONS)
        self.assertEqual(poll.send(Tg(), "42", {"k": 1}), 7)
        self.assertEqual(sent, [("42", QUESTION, list(OPTIONS), {"k": 1})])
        self.assertEqual((poll.headline, poll.urls), (QUESTION, []))
        self.assertIn(QUESTION, poll.text)

    def test_text_draft_sends_a_message(self):
        sent = []

        class Tg:
            def send_message(self, chat_id, text, reply_markup=None):
                sent.append((chat_id, text, reply_markup))
                return 3

        self.assertEqual(Draft("hello", "h", []).send(Tg(), "42"), 3)
        self.assertEqual(sent, [("42", "hello", None)])


class PollApprovalTests(unittest.TestCase):
    def test_poll_preview_goes_through_the_normal_approval_flow(self):
        class PollTelegram(FakeTelegram):
            def send_poll(self, chat_id, question, options, reply_markup=None):
                self.sent.append((question, reply_markup))
                return len(self.sent)

        clock = FakeClock()
        tg = PollTelegram(clock, [("approve", 42, False)])
        poll = PollDraft(QUESTION, OPTIONS)
        decision, result = review(
            tg, ADMIN, poll, lambda rejected: poll, deadline=3600, clock=clock, sleep=lambda s: None
        )
        self.assertEqual(decision, Decision.APPROVED)
        self.assertEqual(result, poll)
        self.assertEqual([t for t, _ in tg.previews], [QUESTION])  # previewed as a poll with buttons


class PillarTests(unittest.TestCase):
    def test_poll_pillar_needs_no_research(self):
        pillar = PILLARS["poll"]
        self.assertTrue(pillar.is_poll)
        self.assertEqual(pillar.searches, ())


if __name__ == "__main__":
    unittest.main()
