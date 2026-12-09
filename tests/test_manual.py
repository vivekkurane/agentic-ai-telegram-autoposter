import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import main
from autopost import history as history_mod

NOW = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)  # already 10 Dec in India


class RecordManualTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "history.json")
        patcher = mock.patch.dict(os.environ, {"HISTORY_PATH": self.path})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_adds_a_published_entry_the_bot_will_see(self):
        self.assertEqual(main._record_manual("RAG in 5 cards", ["https://example.com/rag", " "], NOW), 0)
        entry = history_mod.load_history(self.path)[0]
        self.assertEqual((entry["headline"], entry["status"], entry["pillar"], entry["slot"]), ("RAG in 5 cards", "published", "manual", "manual"))
        self.assertEqual(entry["date"], "2026-12-10")
        self.assertEqual(entry["urls"], ["https://example.com/rag"])
        self.assertIn("example.com/rag", history_mod.seen_urls(history_mod.load_history(self.path)))

    def test_keeps_the_existing_entries(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump([{"date": "2026-12-09", "headline": "Old", "urls": [], "status": "published"}], fh)
        main._record_manual("New", [], NOW)
        self.assertEqual([e["headline"] for e in history_mod.load_history(self.path)], ["Old", "New"])

    def test_needs_a_headline(self):
        self.assertEqual(main._record_manual("  ", [], NOW), 2)
        self.assertFalse(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main()
