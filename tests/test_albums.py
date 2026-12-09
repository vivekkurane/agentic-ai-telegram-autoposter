import json
import unittest
from datetime import datetime, timezone

import main
from autopost.cheatsheet import KINDS, build_user_prompt, draft_cheatsheet, previous_headlines, week_lessons
from autopost.drafter import DraftError
from autopost.pillars import PILLARS, SLOT_SCHEDULE
from tests.test_cheatsheet import FakeClient, card, lesson

NOW = datetime(2026, 12, 11, 13, 30, tzinfo=timezone.utc)  # Friday 19:00 IST
INTERVIEW, NOTES = PILLARS["interview"], PILLARS["studynotes"]

HISTORY = [
    lesson(1, "Old but inside two weeks", "research"),
    lesson(3, "RAG Triad", "workflows", notes=("Check retrieval", "Check grounding"), try_it="Log 20 questions"),
    lesson(8, "LocalHarness", notes=("OpenAI-compatible", "YAML agents")),
    lesson(9, "Agent loop", "workflows", notes=("Plan", "Act", "Reflect")),
    lesson(10, "Interview prep: RAG questions", "interview", notes=None),
    lesson(10, "Study notes: agent loops", "studynotes", notes=None),
]


def reply(headline, prefix_cards=3):
    return json.dumps({
        "emoji": "🎯", "headline": headline, "intro": "Questions from what we taught.",
        "cards": [card(i) for i in range(1, prefix_cards + 1)], "hashtags": ["#AIJobs", "#LearnAI"],
    })


class ScheduleTests(unittest.TestCase):
    def test_the_new_pillars_are_albums_with_labels_and_no_research(self):
        for pillar in (INTERVIEW, NOTES):
            self.assertTrue(pillar.is_album)
            self.assertEqual(pillar.searches, ())
            self.assertTrue(pillar.label)
            self.assertIn(pillar.key, KINDS)

    def test_weekly_mix(self):
        counts: dict[str, int] = {}
        for pillars in SLOT_SCHEDULE.values():
            for key in pillars:
                counts[key] = counts.get(key, 0) + 1
        self.assertEqual(sum(counts.values()), 21)
        self.assertEqual(
            counts,
            {"repos": 4, "workflows": 4, "research": 5, "interview": 3, "studynotes": 2, "roundup": 1, "cheatsheet": 1, "poll": 1},
        )

    def test_every_album_slot_has_lessons_to_draw_on_earlier_in_the_day_or_week(self):
        # Evening slots only: the morning and midday posts of the same day are already in history by then.
        for weekday, pillars in SLOT_SCHEDULE.items():
            for slot, key in enumerate(pillars):
                if key in ("interview", "studynotes"):
                    self.assertEqual(slot, 2, f"weekday {weekday}")


class PromptTests(unittest.TestCase):
    def test_each_kind_has_its_own_prompt(self):
        self.assertIn("interview question", KINDS["interview"].system)
        self.assertIn("Follow-up", KINDS["interview"].system)
        self.assertIn("ONE theme", KINDS["studynotes"].system)
        self.assertNotIn("{", KINDS["studynotes"].system.split("Shape:")[0])
        self.assertIn("search", KINDS["interview"].system)  # the icon list is filled in
        self.assertNotIn("ICON_LIST", KINDS["interview"].system)

    def test_lessons_come_from_the_last_two_weeks_and_never_from_earlier_albums(self):
        names = [e["headline"] for e in week_lessons(HISTORY, NOW, KINDS["interview"].lookback)]
        self.assertEqual(names, ["Old but inside two weeks", "RAG Triad", "LocalHarness", "Agent loop"])
        week = [e["headline"] for e in week_lessons(HISTORY, NOW)]
        self.assertNotIn("Old but inside two weeks", week)

    def test_earlier_sets_of_the_same_kind_are_listed_to_avoid_repeats(self):
        self.assertEqual(previous_headlines(HISTORY, "interview"), ["Interview prep: RAG questions"])
        prompt = build_user_prompt(week_lessons(HISTORY, NOW), NOW, previous_headlines(HISTORY, "studynotes"))
        self.assertIn("ALREADY POSTED", prompt)
        self.assertIn("- Study notes: agent loops", prompt)
        self.assertNotIn("ALREADY POSTED", build_user_prompt(week_lessons(HISTORY, NOW), NOW))


class DraftTests(unittest.TestCase):
    def run_kind(self, pillar, client, history=HISTORY):
        return draft_cheatsheet(client, model="m", handle="@AgenticAIGenAI", pillar=pillar, history=history, now=NOW)

    def test_interview_set_has_its_own_caption_wording_and_card_colour(self):
        client = FakeClient([reply("Interview prep: RAG and agent questions")])
        result = self.run_kind(INTERVIEW, client)
        self.assertEqual(len(result.images), 3)
        self.assertIn("Questions in this set:", result.text)
        self.assertIn("before your next interview", result.text)
        self.assertNotIn("Cheat sheet", result.text)
        self.assertEqual(len(client.calls), 1)  # three cards is inside the interview range, so no retry
        self.assertIn("ALREADY POSTED", client.calls[0][0]["content"])
        self.assertEqual(result.notes, ())  # an album is never fed back as a lesson

    def test_study_notes_want_four_or_five_cards(self):
        client = FakeClient([reply("Study notes: how agent loops work", 3)] * 3)
        result = self.run_kind(NOTES, client)  # three cards is a style miss: retried, then published as-is
        self.assertEqual(len(client.calls), 3)
        self.assertIn("Covered in these notes:", result.text)
        client = FakeClient([reply("Study notes: how agent loops work", 4)])
        self.run_kind(NOTES, client)
        self.assertEqual(len(client.calls), 1)  # four cards is inside the range: accepted at once

    def test_too_few_lessons_is_an_error(self):
        with self.assertRaises(DraftError):
            self.run_kind(INTERVIEW, FakeClient([]), history=HISTORY[:2])


class FallbackTests(unittest.TestCase):
    def test_enough_lessons_keeps_the_pillar(self):
        self.assertIs(main._resolve_pillar(INTERVIEW, HISTORY, NOW), INTERVIEW)
        self.assertIs(main._resolve_pillar(NOTES, HISTORY, NOW), NOTES)

    def test_too_few_lessons_runs_a_researched_pillar_instead(self):
        self.assertEqual(main._resolve_pillar(INTERVIEW, [], NOW).key, "workflows")
        self.assertEqual(main._resolve_pillar(NOTES, [], NOW).key, "research")

    def test_albums_are_not_counted_as_lessons_for_polls(self):
        from autopost.poll import recent_posts

        names = [e["headline"] for e in recent_posts(HISTORY, NOW, 14)]
        self.assertNotIn("Interview prep: RAG questions", names)
        self.assertNotIn("Study notes: agent loops", names)


if __name__ == "__main__":
    unittest.main()
