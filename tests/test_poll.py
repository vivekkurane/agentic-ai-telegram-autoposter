import copy
import json
import random
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from autopost.approval import Decision, review
from autopost.drafter import Draft, DraftError
from autopost.pillars import PILLARS
from autopost.poll import (
    QUIZ,
    SURVEY,
    PollDraft,
    build_user_prompt,
    choose_kind,
    draft_poll,
    parse_poll,
    parse_quiz,
    past_questions,
    shuffled,
    validate_poll,
    week_headlines,
)
from autopost.publisher import Telegram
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


LESSONS = [
    {"date": "2026-12-10", "pillar": "repos", "headline": "Tool A", "status": "published", "notes": ["a1", "a2"]},
    {"date": "2026-12-11", "pillar": "workflows", "headline": "Flow B", "status": "published", "notes": ["b1"]},
]
QUIZ_QUESTION = "Which RAG Triad link checks that claims are backed by retrieved text?"
QUIZ_OPTIONS = ("Groundedness", "Context relevance", "Answer relevance", "Query length")
QUIZ_JSON = json.dumps({"question": QUIZ_QUESTION, "options": list(QUIZ_OPTIONS), "correct": 0, "explanation": "Groundedness compares each claim with the retrieved context."})


class KindTests(unittest.TestCase):
    def poll(self, kind, status="published"):
        return {"date": "2026-12-06", "pillar": "poll", "headline": "q?", "status": status, "kind": kind}

    def test_first_poll_is_a_survey(self):
        self.assertEqual(choose_kind(LESSONS, NOW), SURVEY)

    def test_quiz_follows_a_survey_when_there_are_lessons(self):
        self.assertEqual(choose_kind(LESSONS + [self.poll(SURVEY)], NOW), QUIZ)

    def test_survey_follows_a_quiz(self):
        self.assertEqual(choose_kind(LESSONS + [self.poll(QUIZ)], NOW), SURVEY)

    def test_without_lessons_it_stays_a_survey(self):
        self.assertEqual(choose_kind([self.poll(SURVEY)], NOW), SURVEY)
        self.assertEqual(choose_kind(LESSONS[:1] + [self.poll(SURVEY)], NOW), SURVEY)

    def test_skipped_and_rejected_polls_do_not_flip_the_kind(self):
        rejected = {"headline": "draft?", "urls": [], "pillar": "poll"}  # a regenerate extra: no status
        history = LESSONS + [self.poll(SURVEY), self.poll(QUIZ, status="skipped"), rejected]
        self.assertEqual(choose_kind(history, NOW), QUIZ)

    def test_old_polls_without_a_kind_count_as_surveys(self):
        self.assertEqual(choose_kind(LESSONS + [{"pillar": "poll", "headline": "q?", "status": "published"}], NOW), QUIZ)


class QuizTests(unittest.TestCase):
    HISTORY = LESSONS + [{"date": "2026-12-06", "pillar": "poll", "headline": "Old?", "status": "published", "kind": SURVEY}]

    def test_quiz_prompt_lists_the_week_lessons(self):
        prompt = build_user_prompt(self.HISTORY, NOW, QUIZ)
        self.assertIn("- Tool A: a1 | a2", prompt)
        self.assertIn("- Flow B: b1", prompt)

    def test_parse_quiz(self):
        self.assertEqual(parse_quiz(QUIZ_JSON)[2], 0)
        for bad in ['{"question": "q?", "options": ["a","b"], "explanation": "x"}',
                    '{"question": "q?", "options": ["a","b"], "correct": "0", "explanation": "x"}',
                    '{"question": "q?", "options": ["a","b"], "correct": true, "explanation": "x"}',
                    '{"question": "q?", "options": ["a","b"], "correct": 0}']:
            with self.assertRaises(ValueError, msg=bad):
                parse_quiz(bad)

    def test_quiz_validation(self):
        def check(**kw):
            args = {"question": QUIZ_QUESTION, "options": QUIZ_OPTIONS, "kind": QUIZ, "correct": 0, "explanation": "Because."}
            args.update(kw)
            question, options = args.pop("question"), args.pop("options")
            return validate_poll(question, options, set(), **args)

        self.assertEqual(check(), ([], []))
        for name, kw in {"no index": {"correct": None}, "index too big": {"correct": 4}, "negative": {"correct": -1},
                         "no explanation": {"explanation": ""}, "long explanation": {"explanation": "x" * 201},
                         "html explanation": {"explanation": "<b>x</b>"}}.items():
            self.assertTrue(check(**kw)[0], name)

    def test_shuffle_keeps_the_right_answer_marked(self):
        for seed in range(20):
            options, correct = shuffled(QUIZ_OPTIONS, 0, random.Random(seed))
            self.assertEqual(options[correct], "Groundedness")
            self.assertEqual(sorted(options), sorted(QUIZ_OPTIONS))

    def test_draft_quiz_end_to_end(self):
        client = FakeClient([QUIZ_JSON])
        poll = draft_poll(client, model="m", history=self.HISTORY, now=NOW, rng=random.Random(3))
        self.assertEqual(poll.kind, QUIZ)
        self.assertEqual(poll.options[poll.correct], "Groundedness")
        self.assertIn("Groundedness compares", poll.explanation)
        self.assertIn("THIS WEEK'S LESSONS", client.calls[0][0]["content"])

    def test_quiz_with_a_bad_index_gets_feedback(self):
        bad = QUIZ_JSON.replace('"correct": 0', '"correct": 9')
        client = FakeClient([bad, QUIZ_JSON])
        draft_poll(client, model="m", history=self.HISTORY, now=NOW)
        self.assertIn("'correct' must be an index", client.calls[1][-1]["content"])

    def test_quiz_is_sent_with_its_answer_and_explanation(self):
        sent = []

        class Tg:
            def send_poll(self, chat_id, question, options, reply_markup=None, **kw):
                sent.append((chat_id, question, options, reply_markup, kw))
                return 9

        quiz = PollDraft(QUIZ_QUESTION, QUIZ_OPTIONS, QUIZ, 2, "Because.")
        self.assertEqual(quiz.send(Tg(), "42", {"k": 1}), 9)
        self.assertEqual(sent[0][4], {"correct_option_id": 2, "explanation": "Because."})
        self.assertIn("● Answer relevance", quiz.text)
        self.assertIn("Explanation: Because.", quiz.text)

    def test_quiz_payload(self):
        class Response:
            status_code = 200

            def json(self):
                return {"ok": True, "result": {"message_id": 4}}

        with patch("autopost.publisher.requests.post", return_value=Response()) as post:
            Telegram("T").send_poll("42", "q?", ["a", "b"], correct_option_id=1, explanation="why")
            Telegram("T").send_poll("42", "q?", ["a", "b"])
        quiz_payload, survey_payload = (c.kwargs["json"] for c in post.call_args_list)
        self.assertEqual((quiz_payload["type"], quiz_payload["correct_option_id"], quiz_payload["explanation"]), ("quiz", 1, "why"))
        self.assertNotIn("type", survey_payload)


class PillarTests(unittest.TestCase):
    def test_poll_pillar_needs_no_research(self):
        pillar = PILLARS["poll"]
        self.assertTrue(pillar.is_poll)
        self.assertEqual(pillar.searches, ())


if __name__ == "__main__":
    unittest.main()
