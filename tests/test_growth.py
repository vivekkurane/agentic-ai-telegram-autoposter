import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from autopost import growth
from autopost.growth import Sample, append_sample, load_samples, record, report, summary_line
from autopost.pillars import IST
from autopost.publisher import PublishError

NOW = datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc)  # 14:00 IST


def at(hours_ago, count, pillar="repos", slot="am"):
    return Sample((NOW - timedelta(hours=hours_ago)).astimezone(IST), slot, pillar, count)


class FileTests(unittest.TestCase):
    def test_round_trip_creates_a_header_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "subscribers.csv")
            append_sample(path, at(10, 5))
            append_sample(path, at(0, 7, "research", "mid"))
            with open(path, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
            self.assertEqual(lines[0], "timestamp,date,slot,pillar,subscribers")
            self.assertEqual(len(lines), 3)
            samples = load_samples(path)
        self.assertEqual([(s.count, s.pillar, s.slot) for s in samples], [(5, "repos", "am"), (7, "research", "mid")])
        self.assertEqual(samples[0].when, at(10, 5).when)

    def test_missing_file_is_empty_and_bad_rows_are_skipped(self):
        self.assertEqual(load_samples("no/such/file.csv"), [])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("timestamp,date,slot,pillar,subscribers\nnot-a-date,x,am,repos,3\n2026-12-10T10:00+05:30,2026-12-10,am,repos,4\n")
            self.assertEqual([s.count for s in load_samples(path)], [4])

    def test_readings_are_sorted_oldest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.csv")
            append_sample(path, at(0, 9))
            append_sample(path, at(30, 4))
            self.assertEqual([s.count for s in load_samples(path)], [4, 9])


class SummaryTests(unittest.TestCase):
    def test_first_reading(self):
        self.assertEqual(summary_line([], 1, NOW), "1 subscriber (first reading)")

    def test_change_against_the_reading_a_day_ago(self):
        samples = [at(30, 4), at(26, 5), at(5, 8)]
        self.assertEqual(summary_line(samples, 9, NOW), "9 subscribers (+4 in 24 h)")  # base: 26 h ago (5)

    def test_young_log_uses_the_first_reading(self):
        self.assertEqual(summary_line([at(5, 8)], 7, NOW), "7 subscribers (-1 in 5 h)")
        self.assertEqual(summary_line([at(5, 8)], 8, NOW), "8 subscribers (0 in 5 h)")


class FakeTg:
    def __init__(self, count=None, error=None):
        self.count, self.error = count, error

    def get_member_count(self, chat_id):
        if self.error:
            raise self.error
        return self.count


class RecordTests(unittest.TestCase):
    def test_saves_the_count_and_returns_a_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.csv")
            self.assertEqual(record(FakeTg(12), "@c", path, NOW, "mid", "repos"), "12 subscribers (first reading)")
            later = NOW + timedelta(hours=5)
            self.assertIn("(+3 in 5 h)", record(FakeTg(15), "@c", path, later, "pm", "workflows"))
            self.assertEqual([(s.count, s.pillar) for s in load_samples(path)], [(12, "repos"), (15, "workflows")])

    def test_failures_never_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.csv")
            self.assertEqual(record(FakeTg(error=PublishError("down")), "@c", path, NOW, "am", "repos"), "")
            self.assertFalse(os.path.exists(path))
            self.assertEqual(record(FakeTg(count="n/a"), "@c", path, NOW, "am", "repos"), "")
            self.assertEqual(record(FakeTg(5), "@c", os.path.join(tmp, "no", "dir", "s.csv"), NOW, "am", "repos"), "")


class ReportTests(unittest.TestCase):
    def test_empty_log(self):
        self.assertIn("No subscriber readings yet", report([]))

    def test_report_shows_totals_days_and_content_types(self):
        samples = [
            at(48, 10, "repos"), at(44, 12, "research"), at(40, 12, "workflows"),
            at(24, 14, "repos"), at(20, 17, "research"), at(1, 17, "workflows"),
        ]
        text = report(samples)
        self.assertIn("Subscribers: 17", text)
        self.assertIn("First reading: 10", text)
        self.assertIn("Total change: +7", text)
        # repos: +2 (10->12) and +3 (14->17); research: 0 (12->12), then a 19 h gap is ignored; workflows: gap ignored
        self.assertIn("Trending Open-Source AI Repos: +2.5 per post (2 posts)", text)
        self.assertIn("Deep-Dive Research & Model Breakdown: +0.0 per post (1 posts)", text)
        self.assertNotIn("Agentic Workflows", text)

    def test_only_the_last_seven_days_are_listed(self):
        samples = [Sample((NOW - timedelta(days=d)).astimezone(IST), "am", "repos", 100 - d) for d in range(10, -1, -1)]
        days = [l for l in report(samples).splitlines() if l.startswith("  2026-")]
        self.assertEqual(len(days), 7)
        self.assertTrue(days[-1].endswith("(+1)"))


if __name__ == "__main__":
    unittest.main()
