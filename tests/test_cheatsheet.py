import copy
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import main
from autopost.cheatsheet import (
    MIN_LESSONS,
    CheatSheetDraft,
    build_user_prompt,
    draft_cheatsheet,
    week_lessons,
)
from autopost.drafter import DraftError
from autopost.pillars import PILLARS
from autopost.publisher import Telegram

NOW = datetime(2026, 12, 13, 4, 30, tzinfo=timezone.utc)  # Sunday 10:00 IST
PILLAR = PILLARS["cheatsheet"]


def lesson(day, headline, pillar="repos", status="published", notes=("n1", "n2"), **extra):
    entry = {"date": f"2026-12-{day:02d}", "pillar": pillar, "headline": headline, "status": status, "urls": []}
    if notes is not None:
        entry["notes"] = list(notes)
    entry.update(extra)
    return entry


HISTORY = [
    lesson(6, "Last Sunday evening post", "research"),  # day 6 is inside the 7-day window
    lesson(5, "Too old"),
    lesson(8, "RAG Triad", "workflows", notes=("Check retrieval", "Check grounding"), try_it="Log 20 questions"),
    lesson(9, "LocalHarness", notes=("OpenAI-compatible", "YAML agents"), try_it="pip install localharness"),
    lesson(10, "Skipped one", status="skipped"),
    lesson(11, "No notes yet", notes=None),
    lesson(11, "Weekly poll?", "poll"),
    lesson(12, "Previous cheat sheet", "cheatsheet"),
    lesson(12, "Agent loop", "workflows", notes=("Plan", "Act", "Reflect")),
]


def card(n, code=()):
    return {
        "title": f"Card {n} title",
        "subtitle": f"Remember {n}",
        "points": [{"head": f"Head {i}", "body": f"Body sentence {i} for card {n}."} for i in range(3)],
        "code": list(code),
    }


def reply(cards=None, **overrides):
    data = {
        "emoji": "🧠",
        "headline": "Weekly cheat sheet: RAG checks and agent loops",
        "intro": "Four ideas from this week worth saving.",
        "cards": cards if cards is not None else [card(i) for i in range(1, 5)],
        "hashtags": ["#AIAgents", "#CheatSheet"],
    }
    data.update(overrides)
    return json.dumps(data)


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs["messages"]))
        reply_ = self.replies.pop(0)
        text, stop = reply_ if isinstance(reply_, tuple) else (reply_, "end_turn")
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop)


def draft(client, history=HISTORY):
    return draft_cheatsheet(client, model="m", handle="@AgenticAIGenAI", pillar=PILLAR, history=history, now=NOW)


class LessonTests(unittest.TestCase):
    def test_only_the_weeks_published_posts_with_notes_count(self):
        names = [e["headline"] for e in week_lessons(HISTORY, NOW)]
        self.assertEqual(names, ["Last Sunday evening post", "RAG Triad", "LocalHarness", "Agent loop"])

    def test_prompt_lists_notes_and_try_it(self):
        prompt = build_user_prompt(week_lessons(HISTORY, NOW), NOW)
        self.assertIn("- RAG Triad: Check retrieval | Check grounding | Try it: Log 20 questions", prompt)
        self.assertIn("Sunday, 13 December 2026", prompt)

    def test_the_cheat_sheet_pillar_is_an_album_without_research(self):
        self.assertTrue(PILLAR.is_album)
        self.assertEqual(PILLAR.searches, ())


class DraftTests(unittest.TestCase):
    def test_valid_reply_makes_an_album_with_one_card_per_lesson_set(self):
        result = draft(FakeClient([reply()]))
        self.assertEqual(len(result.cards), 4)
        self.assertEqual(len(result.images), 4)
        self.assertTrue(all(image.startswith(b"\x89PNG") for image in result.images))
        self.assertIn("1️⃣ Card 1 title", result.text)
        self.assertIn("In this set:", result.text)
        self.assertIn("👉 Swipe through and save it for later.", result.text)
        self.assertTrue(result.text.endswith("Join @AgenticAIGenAI"))
        self.assertEqual((result.urls, result.notes, result.try_it), ([], (), ""))

    def test_too_few_lessons_raise(self):
        with self.assertRaises(DraftError):
            draft(FakeClient([reply()]), history=HISTORY[:3])

    def test_unusable_reply_restarts_from_the_original_prompt(self):
        client = FakeClient(["Sorry.", reply()])
        draft(client)
        self.assertEqual(client.calls[1], client.calls[0])

    def test_invalid_cards_get_feedback_and_are_dropped_if_still_bad(self):
        bad = card(5)
        bad["points"] = bad["points"][:1]
        client = FakeClient([reply(cards=[card(1), card(2), card(3), card(4), bad])] * 3)
        result = draft(client)
        self.assertIn("Card 5", client.calls[1][-1]["content"])
        self.assertEqual(len(result.cards), 4)

    def test_fewer_than_three_usable_cards_is_a_hard_failure(self):
        with self.assertRaises(DraftError):
            draft(FakeClient([reply(cards=[card(1), card(2)])] * 3))

    def test_invented_command_is_flagged(self):
        client = FakeClient([reply(cards=[card(1, ("npm install magic",)), card(2), card(3), card(4)]), reply()])
        draft(client)
        self.assertIn("not in the lessons", client.calls[1][-1]["content"])

    def test_command_taken_from_the_lessons_is_accepted(self):
        client = FakeClient([reply(cards=[card(1, ("pip install localharness",)), card(2), card(3), card(4)])])
        draft(client)
        self.assertEqual(len(client.calls), 1)

    def test_caption_over_the_limit_is_rejected(self):
        long_titles = [dict(card(i), title="t" * 55) for i in range(1, 7)]
        with self.assertRaises(DraftError):
            draft(FakeClient([reply(cards=long_titles, intro="word " * 150)] * 3))

    def test_a_drawing_failure_leaves_a_text_only_cheat_sheet(self):
        with patch("autopost.cheatsheet.render_card", side_effect=RuntimeError("no fonts")):
            result = draft(FakeClient([reply()]))
        self.assertEqual(result.images, ())
        self.assertEqual(len(result.cards), 4)


class FakeTg:
    def __init__(self):
        self.calls = []

    def send_media_group(self, chat_id, images, caption):
        self.calls.append(("album", chat_id, len(images), caption))
        return 21

    def send_message(self, chat_id, text, reply_markup=None):
        self.calls.append(("message", chat_id, text, reply_markup))
        return 22


class SendTests(unittest.TestCase):
    SHEET = CheatSheetDraft("caption", "Headline", (), (b"a", b"b", b"c"))

    def test_publishing_sends_just_the_album(self):
        tg = FakeTg()
        self.assertEqual(self.SHEET.send(tg, "@channel"), 21)
        self.assertEqual(tg.calls, [("album", "@channel", 3, "caption")])

    def test_preview_adds_a_message_that_carries_the_buttons(self):
        tg = FakeTg()
        markup = {"inline_keyboard": []}
        self.assertEqual(self.SHEET.send(tg, "42", markup), 22)  # the id the approval step clears buttons from
        self.assertEqual(tg.calls[0], ("album", "42", 3, "caption"))
        self.assertEqual(tg.calls[1][3], markup)

    def test_without_images_it_is_a_text_post(self):
        tg = FakeTg()
        self.assertEqual(CheatSheetDraft("caption", "H", ()).send(tg, "42", {"k": 1}), 22)
        self.assertEqual(tg.calls, [("message", "42", "caption", {"k": 1})])

    def test_album_payload_attaches_every_card_and_captions_the_first(self):
        class Response:
            status_code = 200

            def json(self):
                return {"ok": True, "result": [{"message_id": 7}, {"message_id": 8}]}

        with patch("autopost.publisher.requests.post", return_value=Response()) as post:
            first = Telegram("T").send_media_group("42", [b"one", b"two"], "<b>cap</b>")
        self.assertEqual(first, 7)
        kwargs = post.call_args.kwargs
        media = json.loads(kwargs["data"]["media"])
        self.assertEqual([m["media"] for m in media], ["attach://card0", "attach://card1"])
        self.assertEqual((media[0]["caption"], media[0]["parse_mode"]), ("<b>cap</b>", "HTML"))
        self.assertNotIn("caption", media[1])
        self.assertEqual(set(kwargs["files"]), {"card0", "card1"})
        self.assertEqual(kwargs["files"]["card1"], ("card1.png", b"two", "image/png"))


class FallbackTests(unittest.TestCase):
    def test_cheat_sheet_runs_when_there_are_enough_lessons(self):
        self.assertIs(main._resolve_pillar(PILLAR, HISTORY, NOW), PILLAR)

    def test_roundup_runs_instead_when_there_are_too_few(self):
        self.assertEqual(main._resolve_pillar(PILLAR, HISTORY[:3], NOW).key, "roundup")
        self.assertEqual(main._resolve_pillar(PILLAR, [], NOW).key, "roundup")
        self.assertGreaterEqual(MIN_LESSONS, 2)

    def test_other_pillars_are_untouched(self):
        self.assertEqual(main._resolve_pillar(PILLARS["repos"], [], NOW).key, "repos")


if __name__ == "__main__":
    unittest.main()
