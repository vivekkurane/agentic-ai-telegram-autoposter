import unittest
from datetime import datetime, timezone

import main
from autopost.drafter import Draft
from autopost.pillars import PILLARS
from autopost.poll import QUIZ, PollDraft

NOW = datetime(2026, 12, 9, 4, 30, tzinfo=timezone.utc)


class RecordTests(unittest.TestCase):
    def record(self, pillar, draft, status="published"):
        history: list[dict] = []
        main._record(history, NOW, PILLARS[pillar], "am", draft, status)
        return history[0]

    def test_post_entry_keeps_what_it_taught(self):
        entry = self.record("repos", Draft("t", "Headline", ["https://x.y"], notes=("a", "b"), try_it="pip install x"))
        self.assertEqual(entry, {
            "date": "2026-12-09", "slot": "am", "pillar": "repos", "headline": "Headline",
            "urls": ["https://x.y"], "status": "published", "notes": ["a", "b"], "try_it": "pip install x",
            "image_source": "text",  # P1.3-0: no card was attached, so the post went out as text
        })

    def test_post_without_notes_has_no_empty_fields(self):
        entry = self.record("repos", Draft("t", "Headline", []))
        self.assertNotIn("notes", entry)
        self.assertNotIn("try_it", entry)
        self.assertNotIn("kind", entry)

    def test_poll_entry_records_its_kind(self):
        self.assertEqual(self.record("poll", PollDraft("q?", ("a", "b"), QUIZ, 0, "why"))["kind"], QUIZ)
        self.assertEqual(self.record("poll", PollDraft("q?", ("a", "b")), "skipped")["kind"], "survey")


if __name__ == "__main__":
    unittest.main()
