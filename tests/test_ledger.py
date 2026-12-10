import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from unittest import mock

import main
from autopost import ledger as L
from autopost.approval import Decision
from autopost.config import Config
from autopost.pillars import IST, PILLARS
from autopost.poll import PollDraft
from autopost.publisher import PublishError


def ist(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


DAY = date(2026, 12, 10)
SID = "2026-12-10-1000-IST"


def record(status, sid=SID, attempts=1, **extra):
    slot = {"1000": "am", "1400": "mid", "1900": "pm"}.get(sid[11:15], "am")
    return {"slot_id": sid, "date": sid[:10], "slot": slot, "pillar": "repos", "status": status, "attempts": attempts, **extra}


class SlotIdTests(unittest.TestCase):
    def test_the_id_holds_the_date_the_slot_time_and_the_zone(self):
        self.assertEqual(L.slot_id(DAY, "am"), "2026-12-10-1000-IST")
        self.assertEqual(L.slot_id(DAY, "mid"), "2026-12-10-1400-IST")
        self.assertEqual(L.slot_id(DAY, "pm"), "2026-12-10-1900-IST")

    def test_the_trigger_comes_from_the_github_event(self):
        self.assertEqual(L.trigger_from_env({"GITHUB_EVENT_NAME": "schedule"}), L.SCHEDULE)
        self.assertEqual(L.trigger_from_env({"GITHUB_EVENT_NAME": "workflow_dispatch"}), L.MANUAL)
        self.assertEqual(L.trigger_from_env({}), L.LOCAL)

    def test_the_delay_is_counted_from_the_slot_time(self):
        self.assertEqual(L.delay_minutes(record(L.PUBLISHED, started_at="2026-12-10T10:42:00+05:30")), 42)
        self.assertEqual(L.delay_minutes(record(L.PUBLISHED, started_at="2026-12-10T04:23:00+00:00")), -7)  # 09:53 IST
        self.assertIsNone(L.delay_minutes(record(L.MISSED)))


class DecideTests(unittest.TestCase):
    def decide(self, records, trigger=L.SCHEDULE, now=None, force=False):
        return L.decide(records, SID, trigger=trigger, now=now or ist(10, 10, 5), force=force)

    def test_a_new_slot_runs(self):
        self.assertTrue(self.decide([]).run)
        self.assertTrue(self.decide([record(L.PUBLISHED, sid="2026-12-09-1900-IST")]).run)

    def test_a_handled_slot_is_never_posted_again_by_a_scheduled_run(self):
        for status in (L.PUBLISHED, L.SKIPPED, L.EXPIRED):
            verdict = self.decide([record(status)])
            self.assertFalse(verdict.run, status)
            self.assertIn(SID, verdict.reason)
            self.assertFalse(verdict.uncertain)

    def test_a_manual_run_needs_force_for_a_published_or_skipped_slot(self):
        for status in (L.PUBLISHED, L.SKIPPED):
            self.assertFalse(self.decide([record(status)], trigger=L.MANUAL).run)
            self.assertTrue(self.decide([record(status)], trigger=L.MANUAL, force=True).run)

    def test_only_a_manual_run_offers_an_expired_slot_again(self):
        self.assertFalse(self.decide([record(L.EXPIRED)]).run)
        self.assertTrue(self.decide([record(L.EXPIRED)], trigger=L.MANUAL).run)
        self.assertTrue(self.decide([record(L.EXPIRED)], trigger=L.LOCAL).run)

    def test_a_slot_that_stopped_while_publishing_is_not_posted_again(self):
        for trigger in (L.SCHEDULE, L.MANUAL):
            verdict = self.decide([record(L.PUBLISHING)], trigger=trigger)
            self.assertFalse(verdict.run)
            self.assertTrue(verdict.uncertain)
        self.assertTrue(self.decide([record(L.PUBLISHING)], trigger=L.MANUAL, force=True).run)

    def test_a_failed_or_interrupted_slot_gets_one_automatic_retry(self):
        for status in (L.FAILED, L.STARTED, L.AWAITING):
            self.assertTrue(self.decide([record(status, attempts=1)]).run, status)
            self.assertFalse(self.decide([record(status, attempts=2)]).run, status)
            self.assertTrue(self.decide([record(status, attempts=2)], trigger=L.MANUAL).run, status)

    def test_a_missed_slot_can_be_run_by_hand(self):
        self.assertTrue(self.decide([record(L.MISSED, attempts=0)], trigger=L.MANUAL).run)

    def test_scheduled_runs_post_only_in_posting_hours(self):
        for now in (ist(10, 5, 7), ist(10, 9, 29), ist(10, 23, 30), ist(10, 23, 59), ist(10, 0, 10)):
            verdict = self.decide([], now=now)
            self.assertFalse(verdict.run, now)
            self.assertIn("outside posting hours", verdict.reason)
        for now in (ist(10, 9, 30), ist(10, 14, 0), ist(10, 23, 29)):
            self.assertTrue(self.decide([], now=now).run, now)

    def test_a_manual_run_is_not_limited_by_posting_hours(self):
        self.assertTrue(self.decide([], trigger=L.MANUAL, now=ist(10, 5, 7)).run)
        self.assertTrue(self.decide([], trigger=L.LOCAL, now=ist(10, 23, 45)).run)

    def test_utc_times_are_read_as_ist(self):
        late_evening_cron = datetime(2026, 12, 9, 23, 37, tzinfo=timezone.utc)  # 05:07 IST: the run seen on 10 Dec
        self.assertFalse(self.decide([], now=late_evening_cron).run)


class BeginTests(unittest.TestCase):
    def begin(self, records, **kwargs):
        options = {"slot": "am", "pillar": "repos", "trigger": L.SCHEDULE, "now": ist(10, 10, 12), "run_id": "77"}
        options.update(kwargs)
        return L.begin(records, SID, **options)

    def test_a_new_record_is_opened(self):
        records: list[dict] = []
        rec = self.begin(records)
        self.assertEqual(records, [rec])
        self.assertEqual(
            (rec["slot_id"], rec["date"], rec["slot"], rec["pillar"], rec["status"], rec["trigger"], rec["run_id"], rec["attempts"]),
            (SID, "2026-12-10", "am", "repos", L.STARTED, L.SCHEDULE, "77", 1),
        )
        self.assertEqual(rec["started_at"], "2026-12-10T10:12:00+05:30")

    def test_a_retry_reuses_the_record_and_counts_the_attempt(self):
        records = [record(L.FAILED, reason="boom")]
        rec = self.begin(records)
        self.assertEqual(len(records), 1)
        self.assertEqual((rec["status"], rec["attempts"]), (L.STARTED, 2))
        self.assertNotIn("reason", rec)

    def test_an_extra_post_gets_its_own_record(self):
        records = [record(L.PUBLISHED, message_id=31)]
        rec = self.begin(records, extra=True, trigger=L.MANUAL)
        self.assertEqual(rec["slot_id"], SID + "+2")
        self.assertEqual(records[0]["status"], L.PUBLISHED)
        self.assertEqual(self.begin(records, extra=True)["slot_id"], SID + "+3")

    def test_force_on_an_unfinished_slot_just_retries_it(self):
        records = [record(L.FAILED)]
        self.assertEqual(self.begin(records, extra=True)["slot_id"], SID)
        self.assertEqual(len(records), 1)

    def test_mark_updates_the_status_and_keeps_filled_fields(self):
        rec = self.begin([])
        L.mark(rec, L.PUBLISHED, ist(10, 10, 20), message_id=31, headline="", reason=None)
        self.assertEqual((rec["status"], rec["message_id"], rec["updated_at"]), (L.PUBLISHED, 31, "2026-12-10T10:20:00+05:30"))
        self.assertNotIn("headline", rec)


class MissedTests(unittest.TestCase):
    def test_an_empty_ledger_reports_nothing(self):
        self.assertEqual(L.find_missed([], ist(10, 15)), [])

    def test_slots_whose_window_closed_without_a_run_are_marked(self):
        records = [record(L.PUBLISHED, sid="2026-12-09-1400-IST", slot="mid")]
        records[0]["slot"] = "mid"
        missed = L.find_missed(records, ist(10, 12, 30))  # 12:30: yesterday evening and this morning are over
        self.assertEqual([m["slot_id"] for m in missed], ["2026-12-09-1900-IST", "2026-12-10-1000-IST"])
        self.assertTrue(all(m["status"] == L.MISSED for m in missed))
        self.assertEqual(missed[0]["pillar"], "studynotes")  # Wednesday evening
        self.assertEqual(missed[1]["pillar"], "repos")  # Thursday morning
        self.assertEqual([r["slot_id"] for r in records], sorted(r["slot_id"] for r in records))

    def test_the_slot_still_open_is_not_missed(self):
        records = [record(L.PUBLISHED, sid="2026-12-10-1000-IST")]
        self.assertEqual(L.find_missed(records, ist(10, 16, 59)), [])  # midday's window is open until 17:00
        self.assertEqual([m["slot_id"] for m in L.find_missed(records, ist(10, 17, 0))], ["2026-12-10-1400-IST"])

    def test_a_missed_slot_is_reported_once(self):
        records = [record(L.PUBLISHED, sid="2026-12-10-1000-IST")]
        self.assertEqual(len(L.find_missed(records, ist(10, 18))), 1)
        self.assertEqual(L.find_missed(records, ist(10, 18, 30)), [])

    def test_slots_before_the_first_record_are_not_reported(self):
        records = [record(L.PUBLISHED, sid="2026-12-10-1400-IST")]
        records[0]["slot"] = "mid"
        self.assertEqual(L.find_missed(records, ist(10, 18)), [])

    def test_the_evening_slot_is_missed_after_posting_hours_end(self):
        records = [record(L.PUBLISHED, sid="2026-12-10-1400-IST")]
        records[0]["slot"] = "mid"
        self.assertEqual(L.find_missed(records, ist(10, 23, 29)), [])
        self.assertEqual([m["slot_id"] for m in L.find_missed(records, ist(10, 23, 31))], ["2026-12-10-1900-IST"])


class FileTests(unittest.TestCase):
    def test_save_and_load_round_trip_and_trim(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.json")
            self.assertEqual(L.load(path), [])
            L.save(path, [record(L.PUBLISHED, sid=f"s{i:04d}") for i in range(L.LIMIT + 5)])
            loaded = L.load(path)
            self.assertEqual(len(loaded), L.LIMIT)
            self.assertEqual(loaded[-1]["slot_id"], f"s{L.LIMIT + 4:04d}")
            self.assertEqual(os.listdir(tmp), ["ledger.json"])  # no temp file left behind

    def test_a_corrupt_file_is_never_overwritten_silently(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write('{"not": "a list"}')
            with self.assertRaises(ValueError):
                L.load(path)

    def test_the_tracker_saves_every_step_and_survives_a_disk_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.json")
            records: list[dict] = []
            rec = L.begin(records, SID, slot="am", pillar="repos", trigger=L.LOCAL, now=ist(10, 10))
            tracker = L.Tracker(path, records, rec, clock=lambda: ist(10, 10, 3))
            tracker.mark(L.PUBLISHING, headline="H")
            self.assertEqual(L.load(path)[0]["status"], L.PUBLISHING)
            with mock.patch.object(L, "save", side_effect=OSError("disk full")):
                tracker.mark(L.PUBLISHED, message_id=5)  # must not raise
            self.assertEqual((tracker.status, tracker.slot_id), (L.PUBLISHED, SID))

    def test_the_report_lists_slots_delays_and_totals(self):
        records = [
            record(L.PUBLISHED, started_at="2026-12-10T10:42:00+05:30", trigger=L.SCHEDULE, message_id=31),
            record(L.MISSED, sid="2026-12-10-1400-IST", attempts=0, reason="No run started in this slot's window."),
            record(L.PUBLISHED, sid="2026-11-01-1000-IST"),
        ]
        text = L.report(records, ist(10, 20))
        self.assertIn("2026-12-10-1000-IST  published", text)
        self.assertIn("started 42 min late", text)
        self.assertIn("message 31", text)
        self.assertIn("No run started", text)
        self.assertIn("missed 1, published 1", text)
        self.assertIn("on average 42 min", text)
        self.assertNotIn("2026-11-01", text)
        self.assertIn("No slots", L.report([], ist(10, 20)))


class FakeTelegram:
    """Stands in for publisher.Telegram: remembers what was sent where."""

    instances: list = []

    def __init__(self, token="t"):
        self.sent: list[tuple] = []
        FakeTelegram.instances.append(self)

    def send_message(self, chat_id, text, reply_markup=None, *, preview=True, silent=False):
        self.sent.append(("message", chat_id, text, silent))
        return 900

    def send_poll(self, chat_id, question, options, reply_markup=None, **kwargs):
        self.sent.append(("poll", chat_id, question, False))
        return 31

    def get_member_count(self, chat_id):
        return 68

    @classmethod
    def all_sent(cls):
        return [item for tg in cls.instances for item in tg.sent]

    @classmethod
    def to_channel(cls):
        return [item for item in cls.all_sent() if item[1] == "@chan"]


class RunFlowTests(unittest.TestCase):
    """main._open_slot + main._execute against a temp folder, with the poll pillar (no research, no card)."""

    NOW = datetime(2026, 12, 13, 13, 35, tzinfo=timezone.utc)  # Sunday 19:05 IST: the poll slot
    SID = "2026-12-13-1900-IST"

    def setUp(self):
        FakeTelegram.instances = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger_path = os.path.join(self.tmp.name, "ledger.json")
        self.config = Config(
            anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token="bot", telegram_channel_id="@chan", model="m",
            channel_handle="@chan", history_path=os.path.join(self.tmp.name, "history.json"), require_approval=True,
            admin_chat_id="42", approval_timeout_min=60,
        )
        self.draft = PollDraft("Which agent framework do you use?", ("LangGraph", "CrewAI", "AutoGen", "None yet"))
        self.decision = Decision.APPROVED
        env = {
            "LEDGER_PATH": self.ledger_path, "SUBSCRIBERS_PATH": os.path.join(self.tmp.name, "subscribers.csv"),
            "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ID": "555", "INSTAGRAM_KIT": "off", "SHARING_KIT": "off",
        }
        for patcher in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(main, "Telegram", FakeTelegram),
            mock.patch.object(main.anthropic, "Anthropic", lambda **kw: object()),
            mock.patch.object(main, "draft_poll", lambda *a, **kw: self.draft),
            mock.patch.object(main, "review", self.fake_review),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_review(self, tg, admin_chat_id, draft, regenerate, **kwargs):
        self.review_label = kwargs["label"]
        self.status_during_review = L.load(self.ledger_path)[-1]["status"]
        return self.decision, draft

    def run_slot(self, now=None, force=False):
        """What main.run() does for a real run, after the arguments are read."""
        now = now or self.NOW
        tracker = main._open_slot(self.config, now, "pm", PILLARS["poll"], force)
        if tracker is None:
            return None
        main._execute(self.config, False, now, "pm", PILLARS["poll"], tracker)
        return tracker

    def ledger(self):
        return L.load(self.ledger_path)

    def history(self):
        return main.history_mod.load_history(self.config.history_path)

    def test_a_published_slot_is_recorded_step_by_step(self):
        tracker = self.run_slot()
        self.assertEqual(self.status_during_review, L.AWAITING)
        self.assertIn(f"slot {self.SID}", self.review_label)
        self.assertNotIn("late", self.review_label)  # 5 minutes is not worth a remark
        rec = self.ledger()[0]
        self.assertEqual(
            (rec["slot_id"], rec["status"], rec["message_id"], rec["trigger"], rec["run_id"], rec["attempts"], rec["pillar"]),
            (self.SID, L.PUBLISHED, 31, L.SCHEDULE, "555", 1, "poll"),
        )
        self.assertEqual(rec["headline"], self.draft.question)
        self.assertEqual(tracker.status, L.PUBLISHED)
        entry = self.history()[0]
        self.assertEqual((entry["status"], entry["message_id"], entry["slot"]), ("published", 31, "pm"))
        self.assertEqual(len(FakeTelegram.to_channel()), 1)

    def test_a_second_run_in_the_same_slot_posts_nothing(self):
        self.run_slot()
        self.assertIsNone(self.run_slot(datetime(2026, 12, 13, 14, 10, tzinfo=timezone.utc)))  # the backup cron
        self.assertEqual(len(FakeTelegram.to_channel()), 1)
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(len(self.ledger()), 1)

    def test_a_manual_second_run_is_told_why_and_force_posts_an_extra(self):
        self.run_slot()
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_dispatch"}):
            self.assertIsNone(self.run_slot())
            note = FakeTelegram.all_sent()[-1]
            self.assertEqual(note[1], "42")
            self.assertIn("already published", note[2])
            self.assertIsNotNone(self.run_slot(force=True))
        self.assertEqual(len(FakeTelegram.to_channel()), 2)
        self.assertEqual([r["slot_id"] for r in self.ledger()], [self.SID, self.SID + "+2"])

    def test_an_expired_approval_is_recorded_and_never_offered_again_automatically(self):
        self.decision = Decision.EXPIRED
        self.run_slot()
        self.assertEqual(self.ledger()[0]["status"], L.EXPIRED)
        self.assertEqual(FakeTelegram.to_channel(), [])
        self.assertEqual(self.history(), [])
        self.assertIsNone(self.run_slot(datetime(2026, 12, 13, 14, 10, tzinfo=timezone.utc)))
        self.assertEqual(FakeTelegram.to_channel(), [])

    def test_a_skipped_draft_is_recorded_in_both_files(self):
        self.decision = Decision.SKIPPED
        self.run_slot()
        self.assertEqual(self.ledger()[0]["status"], L.SKIPPED)
        self.assertEqual(self.history()[0]["status"], "skipped")
        self.assertNotIn("message_id", self.history()[0])
        self.assertEqual(FakeTelegram.to_channel(), [])

    def test_a_refused_post_is_failed_and_retried_once(self):
        with mock.patch.object(PollDraft, "send", side_effect=PublishError("Telegram sendPoll error 400: bad")):
            tracker = main._open_slot(self.config, self.NOW, "pm", PILLARS["poll"], False)
            with self.assertRaises(main.RunFailed):
                main._execute(self.config, False, self.NOW, "pm", PILLARS["poll"], tracker)
            self.assertEqual(main._close_failed(tracker, "Telegram sendPoll error 400: bad"), "Nothing was published.")
        rec = self.ledger()[0]
        self.assertEqual((rec["status"], rec["attempts"]), (L.FAILED, 1))
        self.assertIn("400", rec["reason"])
        self.run_slot(datetime(2026, 12, 13, 14, 10, tzinfo=timezone.utc))  # the backup cron tries again
        rec = self.ledger()[0]
        self.assertEqual((rec["status"], rec["attempts"]), (L.PUBLISHED, 2))
        self.assertNotIn("reason", rec)
        self.assertEqual(len(FakeTelegram.to_channel()), 1)

    def test_a_send_with_no_answer_is_left_as_publishing_and_not_repeated(self):
        error = PublishError("Telegram sendPoll request failed: ReadTimeout")
        error.uncertain = True
        with mock.patch.object(PollDraft, "send", side_effect=error):
            tracker = main._open_slot(self.config, self.NOW, "pm", PILLARS["poll"], False)
            with self.assertRaises(main.RunFailed):
                main._execute(self.config, False, self.NOW, "pm", PILLARS["poll"], tracker)
            self.assertIn("may or may not", main._close_failed(tracker, "timeout"))
        self.assertEqual(self.ledger()[0]["status"], L.PUBLISHING)
        for _ in range(2):  # later runs do not post, and the admin is told once
            self.assertIsNone(self.run_slot(datetime(2026, 12, 13, 14, 10, tzinfo=timezone.utc)))
        self.assertEqual(FakeTelegram.to_channel(), [])
        warnings = [item for item in FakeTelegram.all_sent() if "stopped while publishing" in item[2]]
        self.assertEqual(len(warnings), 1)

    def test_a_failure_after_publishing_says_the_post_is_out(self):
        tracker = self.run_slot()
        self.assertIn("WAS published", main._close_failed(tracker, "disk full"))
        self.assertEqual(self.ledger()[0]["status"], L.PUBLISHED)

    def test_a_scheduled_run_in_the_night_posts_nothing_and_reports_the_missed_slot(self):
        L.save(self.ledger_path, [record(L.PUBLISHED, sid="2026-12-12-1400-IST")])
        night = datetime(2026, 12, 12, 23, 37, tzinfo=timezone.utc)  # 05:07 IST on the 13th
        self.assertIsNone(main._open_slot(self.config, night, "am", PILLARS["cheatsheet"], False))
        self.assertEqual([(r["slot_id"], r["status"]) for r in self.ledger()], [
            ("2026-12-12-1400-IST", L.PUBLISHED), ("2026-12-12-1900-IST", L.MISSED),
        ])
        notes = FakeTelegram.all_sent()
        self.assertEqual(len(notes), 1)
        self.assertTrue(notes[0][3])  # silent: it may arrive in the night
        self.assertIn("12 Dec, 7:00 PM IST", notes[0][2])
        self.assertEqual(FakeTelegram.to_channel(), [])

    def test_a_late_start_is_shown_in_the_review_message(self):
        self.run_slot(datetime(2026, 12, 13, 15, 20, tzinfo=timezone.utc))  # 20:50 IST
        self.assertIn("started 110 min late", self.review_label)

    def test_a_dry_run_never_touches_the_ledger(self):
        with mock.patch("builtins.print"):
            main._execute(self.config, True, self.NOW, "pm", PILLARS["poll"])
        self.assertFalse(os.path.exists(self.ledger_path))
        self.assertEqual(FakeTelegram.all_sent(), [])


if __name__ == "__main__":
    unittest.main()
