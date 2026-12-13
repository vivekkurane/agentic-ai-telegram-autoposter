"""P1.2c cron reliability (Options A + B): late events never post, and the external scheduler's runs are safe.

- autopost/eventslot.py: the cron table, every cron mapping, the 19 real delayed events of 9 to 13 December 2026
  (all must be ignored, each for its own original slot), the 90-minute / 10-minute / window boundaries, wrong-day
  and midnight cases, the external scheduler's bounds, and unreadable payloads.
- The ledger's EXTERNAL trigger: treated like a scheduled run.
- main.run() end to end with a temporary ledger: on-time runs, stale runs (missed note only when a slot was really
  missed), duplicate triggers (one post, no extra notes), a person's dispatch (unchanged), dry runs, bad payloads.
- The workflow and the alert text.

Nothing here sends, fetches or touches the real ledger, history or curriculum.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import main
from autopost import eventslot as E
from autopost import ledger as L
from autopost import runalert
from autopost.config import Config
from autopost.pillars import IST, pillar_for, slot_for, to_ist

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github" / "workflows" / "autopost.yml").read_text(encoding="utf-8")
UTC = timezone.utc


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def ist(day: date, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=IST)


MON = date(2026, 12, 14)

# The 19 scheduled runs GitHub delivered late (preview/cron-delay-root-cause.md, runs of 9 to 13 Dec 2026): the cron,
# when GitHub created the run (UTC), and the slot the event was really for. The first three logged no cron line; their
# cron is inferred from the order of events. Every one of them must be ignored.
REPLAYS = [
    ("30 4", "2026-12-09T18:06:57", "2026-12-09-1000-IST"),
    ("30 8", "2026-12-09T23:37:17", "2026-12-09-1400-IST"),
    ("30 13", "2026-12-10T04:23:49", "2026-12-09-1900-IST"),
    ("30 4", "2026-12-10T19:55:55", "2026-12-10-1000-IST"),
    ("30 8", "2026-12-11T01:49:11", "2026-12-10-1400-IST"),
    ("30 13", "2026-12-11T06:43:29", "2026-12-10-1900-IST"),
    ("10 14", "2026-12-11T07:05:33", "2026-12-10-1900-IST"),
    ("30 4", "2026-12-11T21:08:15", "2026-12-11-1000-IST"),
    ("10 5", "2026-12-11T21:52:20", "2026-12-11-1000-IST"),
    ("30 8", "2026-12-12T01:46:24", "2026-12-11-1400-IST"),
    ("10 9", "2026-12-12T02:22:50", "2026-12-11-1400-IST"),
    ("30 13", "2026-12-12T06:40:25", "2026-12-11-1900-IST"),
    ("10 14", "2026-12-12T07:02:24", "2026-12-11-1900-IST"),
    ("30 4", "2026-12-12T19:53:40", "2026-12-12-1000-IST"),
    ("10 5", "2026-12-12T20:37:01", "2026-12-12-1000-IST"),
    ("30 8", "2026-12-13T00:24:33", "2026-12-12-1400-IST"),
    ("10 9", "2026-12-13T01:05:39", "2026-12-12-1400-IST"),
    ("30 13", "2026-12-13T05:19:34", "2026-12-12-1900-IST"),
    ("10 14", "2026-12-13T05:35:53", "2026-12-12-1900-IST"),
]
JOB_START = timedelta(minutes=3)  # from the run's creation to main.py reading the clock (checkout, install, tests)


def workflow_crons() -> list[str]:
    return re.findall(r'^\s*- cron: "([^"]+)"', WORKFLOW, re.M)


class CronTable(unittest.TestCase):
    def test_the_table_is_exactly_the_workflow_crons(self):
        self.assertEqual(sorted(E.CRON_TABLE), sorted(workflow_crons()))
        self.assertEqual(len(E.CRON_TABLE), 6)

    def test_all_six_cron_mappings(self):
        expected = {
            "30 4 * * *": ("am", False, (10, 0)), "10 5 * * *": ("am", True, (10, 40)),
            "30 8 * * *": ("mid", False, (14, 0)), "10 9 * * *": ("mid", True, (14, 40)),
            "30 13 * * *": ("pm", False, (19, 0)), "10 14 * * *": ("pm", True, (19, 40)),
        }
        self.assertEqual({k: v[:2] for k, v in expected.items()}, E.CRON_TABLE)
        for cron, (slot, backup, (hour, minute)) in expected.items():
            on_time = ist(MON, hour, minute)
            event = E.for_cron(cron, on_time)
            self.assertTrue(event.accepted, cron)
            self.assertEqual((event.slot, event.backup, event.day, event.lateness), (slot, backup, MON, timedelta(0)), cron)
            self.assertEqual(event.slot_id, L.slot_id(MON, slot))
            self.assertEqual(event.intended, on_time.astimezone(UTC))

    def test_spaces_in_the_cron_do_not_matter_but_unknown_crons_are_refused(self):
        self.assertTrue(E.for_cron("  30   4 * * * ", ist(MON, 10, 1)).accepted)
        for cron in ("0 4 * * *", "30 4 * * 1", "", "30 4", "every day"):
            with self.assertRaises(E.EventError, msg=cron):
                E.for_cron(cron, ist(MON, 10, 1))


class HistoricalReplays(unittest.TestCase):
    def test_every_delayed_event_of_9_to_13_december_is_ignored_for_its_own_slot(self):
        self.assertEqual(len(REPLAYS), 19)
        for cron, created, sid in REPLAYS:
            for start in (timedelta(0), JOB_START, timedelta(minutes=30)):
                event = E.for_cron(f"{cron} * * *", utc(created) + start)
                with self.subTest(cron=cron, created=created, start=start):
                    self.assertFalse(event.accepted)
                    self.assertEqual(event.slot_id, sid)
                    self.assertGreater(event.lateness, timedelta(hours=13))
                    self.assertIn("late (limit 90 min)", event.reason)

    def test_the_old_clock_rule_gave_some_of_them_a_different_day_or_slot(self):
        # Why the slot must come from the event: by the clock, the 19:00 events of 12 Dec looked like 13 Dec 10:00.
        wrong = [sid for cron, created, sid in REPLAYS
                 if L.slot_id(to_ist(utc(created)).date(), slot_for(utc(created))) != sid]
        self.assertGreaterEqual(len(wrong), 15)
        self.assertIn("2026-12-12-1900-IST", wrong)


class Boundaries(unittest.TestCase):
    def check(self, cron: str, now: datetime, accepted: bool, sid: str | None = None):
        event = E.for_cron(cron, now)
        self.assertEqual(event.accepted, accepted, (cron, now, event.describe()))
        if sid:
            self.assertEqual(event.slot_id, sid)
        return event

    def test_ninety_minutes_late_is_the_limit(self):
        on_time = ist(MON, 10)
        self.check("30 4 * * *", on_time + timedelta(minutes=89, seconds=59), True)
        self.check("30 4 * * *", on_time + timedelta(minutes=90), True)
        event = self.check("30 4 * * *", on_time + timedelta(minutes=90, seconds=1), False, "2026-12-14-1000-IST")
        self.assertIn("1h 30m 1s late", event.reason)
        self.check("30 8 * * *", ist(MON, 15, 30), True)
        self.check("30 8 * * *", ist(MON, 15, 30, 1), False)
        self.check("30 13 * * *", ist(MON, 20, 30), True)
        self.check("30 13 * * *", ist(MON, 20, 30, 1), False)

    def test_ten_minutes_early_is_tolerated_and_one_second_more_is_yesterdays_event(self):
        self.check("30 4 * * *", ist(MON, 9, 50), True, "2026-12-14-1000-IST")
        event = self.check("30 4 * * *", ist(MON, 9, 49, 59), False, "2026-12-13-1000-IST")
        self.assertGreater(event.lateness, timedelta(hours=23))

    def test_the_slot_window_closes_before_ninety_minutes_for_the_am_backup(self):
        self.check("10 5 * * *", ist(MON, 11, 59, 59), True, "2026-12-14-1000-IST")
        event = self.check("10 5 * * *", ist(MON, 12), False, "2026-12-14-1000-IST")
        self.assertIn("window closed (12:00 IST)", event.reason)

    def test_backups_have_their_own_ninety_minutes(self):
        self.check("10 9 * * *", ist(MON, 16, 10), True, "2026-12-14-1400-IST")
        self.check("10 9 * * *", ist(MON, 16, 10, 1), False)
        self.check("10 14 * * *", ist(MON, 21, 10), True, "2026-12-14-1900-IST")
        self.check("10 14 * * *", ist(MON, 21, 10, 1), False, "2026-12-14-1900-IST")

    def test_around_midnight_an_event_keeps_its_own_day(self):
        # 00:01 IST on Tuesday: a 19:00 Monday event, and a 10:00 Monday event, never Tuesday's slots.
        self.check("30 13 * * *", ist(MON + timedelta(days=1), 0, 1), False, "2026-12-14-1900-IST")
        self.check("30 4 * * *", ist(MON + timedelta(days=1), 0, 5), False, "2026-12-14-1000-IST")
        self.check("10 14 * * *", ist(MON, 23, 59), False, "2026-12-14-1900-IST")

    def test_wrong_day_a_morning_cron_delivered_the_next_morning(self):
        # 10:00 cron delivered at 09:55 the next day: within 10 min early of that day's 10:00, so it counts for it.
        self.check("30 4 * * *", ist(MON + timedelta(days=1), 9, 55), True, "2026-12-15-1000-IST")
        # Delivered at 09:45 the next day: it is still yesterday's event, 23h 45m late.
        self.check("30 4 * * *", ist(MON + timedelta(days=1), 9, 45), False, "2026-12-14-1000-IST")

    def test_an_event_almost_exactly_a_day_late_counts_as_the_next_days_on_time_event(self):
        # Documented limit: the payload has no date. Such an event is accepted for the later slot, at that slot's own
        # time; the ledger still allows one post per slot (see the duplicate tests below).
        event = self.check("30 13 * * *", ist(MON, 19, 5), True, "2026-12-14-1900-IST")
        self.assertEqual(event.lateness, timedelta(minutes=5))
        self.check("30 13 * * *", ist(MON, 17, 29), False, "2026-12-13-1900-IST")  # 22h 29m late: still its own day

    def test_every_accepted_event_is_for_today_inside_posting_hours_and_matches_the_clock_slot(self):
        # Every minute of three days, for every cron: what is accepted is exactly the 10-min-early to 90-min-late
        # range inside the window, and it is always today's slot by the IST clock (so the pillar is unchanged).
        start = ist(MON, 0)
        for cron, (slot, backup) in E.CRON_TABLE.items():
            for minute in range(3 * 24 * 60):
                now = start + timedelta(minutes=minute)
                event = E.for_cron(cron, now)
                in_range = -E.EARLY <= event.lateness <= E.LATE_LIMIT and now < L.window_end(event.day, slot)
                self.assertEqual(event.accepted, in_range, (cron, now))
                if event.accepted:
                    self.assertEqual(event.day, to_ist(now).date())
                    self.assertEqual(slot_for(now), slot)
                    self.assertTrue(L.in_posting_hours(now))


class ExternalScheduler(unittest.TestCase):
    def test_bounds(self):
        cases = [
            ("am", ist(MON, 9, 50), True), ("am", ist(MON, 9, 49, 59), False), ("am", ist(MON, 10, 15), True),
            ("am", ist(MON, 11, 30), True), ("am", ist(MON, 11, 30, 1), False), ("am", ist(MON, 0, 30), False),
            ("mid", ist(MON, 14), True), ("mid", ist(MON, 15, 30, 1), False),
            ("pm", ist(MON, 19, 15), True), ("pm", ist(MON, 20, 30), True), ("pm", ist(MON, 20, 30, 1), False),
            ("pm", ist(MON, 23, 40), False),
        ]
        for slot, now, accepted in cases:
            event = E.for_external(slot, now)
            self.assertEqual(event.accepted, accepted, (slot, now, event.describe()))
            self.assertEqual((event.kind, event.slot, event.day), (E.EXTERNAL, slot, MON))
        self.assertIn("before its time", E.for_external("am", ist(MON, 9, 49, 59)).reason)

    def test_from_env(self):
        now = ist(MON, 10, 1)
        self.assertIsNone(E.from_env({}, now))
        self.assertIsNone(E.from_env({"GITHUB_EVENT_NAME": "workflow_dispatch"}, now))
        self.assertIsNone(E.from_env({"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": "none"}, now))
        self.assertIsNone(E.from_env({"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": " "}, now))
        event = E.from_env({"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": "AM"}, now)
        self.assertEqual((event.kind, event.slot, event.accepted, event.source), (E.EXTERNAL, "am", True, "scheduled_slot=am"))
        for env in (
            {"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": "night"},
            {"SCHEDULED_SLOT": "am"},  # a laptop run
            {"GITHUB_EVENT_NAME": "push", "SCHEDULED_SLOT": "am"},
            {"GITHUB_EVENT_NAME": "schedule", "SCHEDULED_SLOT": "am"},
        ):
            with self.assertRaises(E.EventError, msg=env):
                E.from_env(env, now)


class Payloads(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def payload(self, data) -> str:
        path = os.path.join(self.tmp.name, "event.json")
        with open(path, "wb") as fh:
            fh.write(data if isinstance(data, bytes) else json.dumps(data).encode("utf-8"))
        return path

    def test_the_cron_comes_from_the_payload(self):
        env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_PATH": self.payload({"schedule": "30 13 * * *", "repository": {}})}
        event = E.from_env(env, ist(MON, 19, 3))
        self.assertEqual((event.kind, event.slot, event.accepted), (E.SCHEDULE, "pm", True))

    def test_missing_or_malformed_payloads_raise(self):
        bad = [None, os.path.join(self.tmp.name, "missing.json"), self.payload(b"{not json"), self.payload(b"\xff\xfe"),
               self.payload([1, 2]), self.payload({}), self.payload({"schedule": ""}), self.payload({"schedule": 304}),
               self.payload({"schedule": "0 0 * * *"})]
        for path in bad:
            env = {"GITHUB_EVENT_NAME": "schedule"}
            if path:
                env["GITHUB_EVENT_PATH"] = path
            with self.assertRaises(E.EventError, msg=path):
                E.from_env(env, ist(MON, 10, 1))


class LedgerExternalTrigger(unittest.TestCase):
    SID = "2026-12-14-1000-IST"

    def test_trigger_from_env(self):
        self.assertEqual(L.trigger_from_env({"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": "am"}), L.EXTERNAL)
        self.assertEqual(L.trigger_from_env({"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": "none"}), L.MANUAL)
        self.assertEqual(L.trigger_from_env({"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": ""}), L.MANUAL)
        self.assertEqual(L.trigger_from_env({"GITHUB_EVENT_NAME": "schedule"}), L.SCHEDULE)
        self.assertEqual(L.trigger_from_env({}), L.LOCAL)
        self.assertEqual(L.SCHEDULED_TRIGGERS, (L.SCHEDULE, L.EXTERNAL))

    def test_external_runs_get_the_scheduled_protections(self):
        rec = lambda status, attempts=1: [{"slot_id": self.SID, "date": "2026-12-14", "slot": "am", "status": status, "attempts": attempts}]
        decide = lambda records, trigger, now=ist(MON, 10, 5): L.decide(records, self.SID, trigger=trigger, now=now)
        self.assertFalse(decide([], L.EXTERNAL, ist(MON, 9, 0)).run)  # outside posting hours
        self.assertTrue(decide([], L.MANUAL, ist(MON, 9, 0)).run)  # a person: not limited (unchanged)
        self.assertFalse(decide(rec(L.EXPIRED), L.EXTERNAL).run)  # timeout = skip, never offered again automatically
        self.assertTrue(decide(rec(L.EXPIRED), L.MANUAL).run)
        self.assertFalse(decide(rec(L.FAILED, 2), L.EXTERNAL).run)  # attempt limit
        self.assertTrue(decide(rec(L.FAILED, 1), L.EXTERNAL).run)
        for status in (L.PUBLISHED, L.SKIPPED):
            self.assertFalse(decide(rec(status), L.EXTERNAL).run)
        self.assertTrue(decide(rec(L.PUBLISHING), L.EXTERNAL).uncertain)
        self.assertTrue(decide([], L.EXTERNAL).run)

    def test_the_report_counts_external_delays(self):
        now = ist(MON, 10, 4)
        records = []
        L.begin(records, self.SID, slot="am", pillar="repos", trigger=L.EXTERNAL, now=now, run_id="1")
        text = L.report(records, now=now)
        self.assertIn("by external", text)
        self.assertIn("Scheduled runs started on average 4 min after", text)


def _config(tmp: str) -> Config:
    return Config(anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token="bot", telegram_channel_id="@chan",
                  model="m", channel_handle="@chan", history_path=os.path.join(tmp, "history.json"), require_approval=True,
                  admin_chat_id="42", approval_timeout_min=60)


class EventRunHarness(unittest.TestCase):
    """main.run() with a temporary ledger; drafting, Telegram and the config are faked. No tests of its own (it is
    also used by test_eventgate)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger_path = os.path.join(self.tmp.name, "ledger.json")
        self.payload_path = os.path.join(self.tmp.name, "event.json")
        self.executed: list = []
        self.notes: list = []
        self.outcome = L.PUBLISHED
        case = self

        class Clock(datetime):
            moment = ist(MON, 10, 1)

            @classmethod
            def now(cls, tz=None):
                return cls.moment if tz is None else cls.moment.astimezone(tz)

        self.clock = Clock
        env = {"LEDGER_PATH": self.ledger_path, "HISTORY_PATH": os.path.join(self.tmp.name, "h.json"),
               "CURRICULUM_PATH": "", "FORCE_PILLAR": "", "FORCE_SLOT": "", "FORCE_EXTRA": "", "DRY_RUN": "",
               "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "", "GITHUB_EVENT_PATH": "", "SCHEDULED_SLOT": "",
               "GITHUB_RUN_ID": "1"}
        for patcher in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(main.sys, "argv", ["main.py"]),
            mock.patch("dotenv.load_dotenv", lambda *a, **k: None),
            mock.patch.object(main, "datetime", Clock),
            mock.patch.object(main, "load_config", lambda dry_run: _config(case.tmp.name)),
            mock.patch.object(main, "_execute", self.fake_execute),
            mock.patch.object(main, "_tell_admin", self.fake_tell_admin),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_execute(self, config, dry_run, now, slot, pillar, tracker):
        self.executed.append((slot, pillar.key, dry_run, tracker.slot_id if tracker else None,
                              tracker.record.get("trigger") if tracker else None))
        if tracker is not None:
            tracker.mark(self.outcome)
        return 0

    def fake_tell_admin(self, config, text, *, silent=False):
        self.notes.append((text, silent))

    # -- helpers -------------------------------------------------------------------------------------------------------
    def cron_run(self, cron: str, at: datetime, **env) -> int:
        with open(self.payload_path, "w", encoding="utf-8") as fh:
            json.dump({"schedule": cron}, fh)
        return self.run_at(at, GITHUB_EVENT_NAME="schedule", GITHUB_EVENT_PATH=self.payload_path, SCHEDULED_SLOT="", **env)

    def external_run(self, slot: str, at: datetime, **env) -> int:
        return self.run_at(at, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_EVENT_PATH="", SCHEDULED_SLOT=slot, **env)

    def human_run(self, at: datetime, **env) -> int:
        return self.run_at(at, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_EVENT_PATH="", SCHEDULED_SLOT="none", **env)

    def run_at(self, at: datetime, **env) -> int:
        self.clock.moment = at.astimezone(UTC)
        with mock.patch.dict(os.environ, env):
            return main.run()

    def ledger_bytes(self) -> bytes | None:
        if not os.path.exists(self.ledger_path):
            return None
        with open(self.ledger_path, "rb") as fh:
            return fh.read()

    def seed(self, *sids_and_status):
        records = []
        for sid, status in sids_and_status:
            day, slot = date.fromisoformat(sid[:10]), {"1000": "am", "1400": "mid", "1900": "pm"}[sid[11:15]]
            records.append({"slot_id": sid, "date": day.isoformat(), "slot": slot, "pillar": "repos", "status": status,
                            "attempts": 1, "trigger": "manual", "updated_at": "2026-12-12T10:00:00+05:30"})
        L.save(self.ledger_path, records)

    def slot(self, sid):
        return L.find(L.load(self.ledger_path), sid)



class RunWithEvents(EventRunHarness):
    """main.run() end to end for scheduled, external and hand-started runs."""

    # -- on time -------------------------------------------------------------------------------------------------------
    def test_an_on_time_cron_event_posts_in_its_slot(self):
        with self.assertLogs(main.log.name, "INFO") as logs:
            self.assertEqual(self.cron_run("30 4 * * *", ist(MON, 10, 4)), 0)
        self.assertEqual(self.executed, [("am", "repos", False, "2026-12-14-1000-IST", L.SCHEDULE)])
        self.assertIn("Scheduled event (cron 30 4 * * *) for slot 2026-12-14-1000-IST, 4m late.", "\n".join(logs.output))
        self.assertEqual(self.notes, [])

    def test_an_external_run_posts_in_its_slot_and_is_recorded_as_external(self):
        self.assertEqual(self.external_run("mid", ist(MON, 14, 2)), 0)
        legacy = pillar_for(ist(MON, 14, 2), "mid").key  # the plan is still proposed: the legacy table
        self.assertEqual(self.executed, [("mid", legacy, False, "2026-12-14-1400-IST", L.EXTERNAL)])
        self.assertEqual(self.slot("2026-12-14-1400-IST")["trigger"], "external")

    # -- stale ---------------------------------------------------------------------------------------------------------
    def test_a_stale_event_posts_nothing_and_reports_only_slots_that_were_really_missed(self):
        self.seed(("2026-12-12-1000-IST", L.PUBLISHED))
        sunday_morning = datetime(2026, 12, 13, 5, 19, 34, tzinfo=UTC) + JOB_START  # replay 18
        with self.assertLogs(main.log.name, "WARNING") as logs:
            self.assertEqual(self.cron_run("30 13 * * *", sunday_morning), 0)
        self.assertEqual(self.executed, [])
        self.assertIn("for slot 2026-12-12-1900-IST arrived 15h 52m 34s late (limit 90 min); ignored. Nothing to do.",
                      "\n".join(logs.output))
        self.assertEqual(len(self.notes), 1)
        text, silent = self.notes[0]
        self.assertTrue(silent)
        self.assertIn("Missed, nothing was posted", text)
        self.assertEqual({r["slot_id"] for r in L.load(self.ledger_path) if r["status"] == L.MISSED},
                         {"2026-12-12-1400-IST", "2026-12-12-1900-IST"})
        # The backup cron's stale event, a few minutes later: nothing new is missed, so no note and no write.
        before = self.ledger_bytes()
        self.assertEqual(self.cron_run("10 14 * * *", sunday_morning + timedelta(minutes=16)), 0)
        self.assertEqual((len(self.notes), self.executed), (1, []))
        self.assertEqual(self.ledger_bytes(), before)

    def test_a_stale_event_for_a_published_slot_leaves_the_ledger_byte_identical(self):
        self.seed(("2026-12-12-1000-IST", L.PUBLISHED), ("2026-12-12-1400-IST", L.PUBLISHED), ("2026-12-12-1900-IST", L.PUBLISHED))
        before = self.ledger_bytes()
        self.assertEqual(self.cron_run("30 13 * * *", datetime(2026, 12, 13, 5, 22, tzinfo=UTC)), 0)
        self.assertEqual((self.executed, self.notes), ([], []))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self.slot("2026-12-12-1900-IST")["status"], L.PUBLISHED)

    def test_a_stale_event_never_takes_todays_slot(self):
        # Before P1.2c this event (7 PM cron of 12 Dec, delivered 13 Dec 10:52 IST) opened 2026-12-13-1000-IST.
        self.seed(("2026-12-12-1900-IST", L.PUBLISHED))
        self.cron_run("30 13 * * *", datetime(2026, 12, 13, 5, 22, tzinfo=UTC))
        self.assertIsNone(self.slot("2026-12-13-1000-IST"))
        self.assertEqual(self.executed, [])

    def test_a_stale_external_run_before_the_window_closes_sends_no_note(self):
        self.seed(("2026-12-13-1900-IST", L.PUBLISHED))
        before = self.ledger_bytes()
        self.assertEqual(self.external_run("am", ist(MON, 11, 31)), 0)
        self.assertEqual((self.executed, self.notes, self.ledger_bytes()), ([], [], before))
        # The 14:00 run reports the empty 10:00 slot once its window has closed.
        self.assertEqual(self.external_run("mid", ist(MON, 14, 1)), 0)
        self.assertEqual(self.slot("2026-12-14-1000-IST")["status"], L.MISSED)
        self.assertEqual(len(self.notes), 1)

    def test_a_stale_event_returns_before_the_lesson_gate(self):
        live = os.path.join(self.tmp.name, "live.json")
        data = json.loads((ROOT / "curriculum.json").read_text(encoding="utf-8"))
        data["weekly_plan"]["status"] = "live"
        with open(live, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.environ["CURRICULUM_PATH"] = live
        self.assertEqual(self.cron_run("30 4 * * *", ist(MON + timedelta(days=1), 3, 0)), 0)  # stale, not exit 2
        self.assertEqual(self.executed, [])

    def test_a_dry_run_stale_event_touches_nothing(self):
        self.seed(("2026-12-12-1000-IST", L.PUBLISHED))
        before = self.ledger_bytes()
        late = datetime(2026, 12, 13, 5, 22, tzinfo=UTC)
        self.assertEqual(self.cron_run("30 13 * * *", late, DRY_RUN="true"), 0)
        self.assertEqual(self.external_run("pm", late, DRY_RUN="true"), 0)  # 10:52 IST: far before 19:00
        self.assertEqual((self.executed, self.notes, self.ledger_bytes()), ([], [], before))

    def test_a_corrupt_ledger_on_the_stale_path_fails_the_run(self):
        with open(self.ledger_path, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        with self.assertLogs(main.log.name, "ERROR") as logs:
            self.assertEqual(self.cron_run("30 13 * * *", datetime(2026, 12, 13, 5, 22, tzinfo=UTC)), 1)
        self.assertIn("Could not check the ledger for missed slots", "\n".join(logs.output))
        self.assertEqual(self.executed, [])

    # -- duplicates ----------------------------------------------------------------------------------------------------
    def test_external_trigger_retry_cron_and_backup_post_once_and_say_nothing(self):
        self.assertEqual(self.external_run("am", ist(MON, 10, 0, 30)), 0)  # the Worker, on time
        self.assertEqual(self.external_run("am", ist(MON, 10, 15, 30)), 0)  # its retry
        self.assertEqual(self.cron_run("30 4 * * *", ist(MON, 10, 20)), 0)  # GitHub's cron, unusually on time
        self.assertEqual(self.cron_run("10 5 * * *", ist(MON, 10, 45)), 0)  # the backup cron
        self.assertEqual(self.cron_run("30 4 * * *", ist(MON, 11, 50)), 0)  # a copy 1h 50m late: ignored
        self.assertEqual(len(self.executed), 1)
        records = [r for r in L.load(self.ledger_path) if r["slot_id"].startswith("2026-12-14-1000-IST")]
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]["status"], records[0]["attempts"], records[0]["trigger"]), (L.PUBLISHED, 1, L.EXTERNAL))
        self.assertEqual(self.notes, [])

    def test_a_failed_first_run_is_tried_once_more_then_left(self):
        self.outcome = L.FAILED
        self.external_run("am", ist(MON, 10, 0, 30))  # attempt 1 fails before anything is sent
        self.external_run("am", ist(MON, 10, 15, 30))  # the retry: attempt 2, fails too
        self.cron_run("10 5 * * *", ist(MON, 10, 45))  # the backup: the attempt limit is reached, nothing more
        self.assertEqual(len(self.executed), 2)
        self.assertEqual(self.slot("2026-12-14-1000-IST")["attempts"], 2)
        self.assertEqual(self.notes, [])

    def test_an_expired_slot_is_not_offered_again_by_the_retry(self):
        self.outcome = L.EXPIRED
        self.external_run("pm", ist(MON, 19, 0, 20))
        self.external_run("pm", ist(MON, 20, 5))  # the retry, queued behind the 60-minute approval wait
        self.assertEqual(len(self.executed), 1)
        self.assertEqual(self.slot("2026-12-14-1900-IST")["status"], L.EXPIRED)

    # -- unchanged paths -----------------------------------------------------------------------------------------------
    def test_a_persons_dispatch_is_unchanged(self):
        self.seed(("2026-12-14-1000-IST", L.PUBLISHED))
        self.assertEqual(self.human_run(ist(MON, 8, 0)), 0)  # outside posting hours and in a handled slot
        self.assertEqual(self.executed, [])
        self.assertEqual(len(self.notes), 1)
        text, silent = self.notes[0]
        self.assertFalse(silent)
        self.assertIn("ℹ️ Slot 2026-12-14-1000-IST is already published. Nothing was posted.", text)
        self.notes.clear()
        self.assertEqual(self.human_run(ist(MON, 8, 0), FORCE_SLOT="mid"), 0)  # a person may still pick any slot
        slot, _, dry, sid, trigger = self.executed[-1]
        self.assertEqual((slot, dry, sid, trigger), ("mid", False, "2026-12-14-1400-IST", L.MANUAL))

    def test_a_dry_external_run_drafts_without_touching_the_ledger(self):
        self.assertEqual(self.external_run("am", ist(MON, 10, 1), DRY_RUN="true"), 0)
        self.assertEqual(self.executed, [("am", "repos", True, None, None)])
        self.assertIsNone(self.ledger_bytes())

    # -- refusals ------------------------------------------------------------------------------------------------------
    def test_unreadable_payloads_stop_the_run_with_an_error(self):
        cases = [{"GITHUB_EVENT_PATH": ""}, {"GITHUB_EVENT_PATH": os.path.join(self.tmp.name, "nope.json")}]
        for env in cases:
            with self.assertLogs(main.log.name, "ERROR"):
                self.assertEqual(self.run_at(ist(MON, 10, 1), GITHUB_EVENT_NAME="schedule", **env), 2)
        with self.assertLogs(main.log.name, "ERROR") as logs:
            self.assertEqual(self.cron_run("0 4 * * *", ist(MON, 10, 1)), 2)
        self.assertIn("unknown cron", "\n".join(logs.output))
        for slot, event in (("night", "workflow_dispatch"), ("am", "")):
            with self.assertLogs(main.log.name, "ERROR"):
                self.assertEqual(self.run_at(ist(MON, 10, 1), GITHUB_EVENT_NAME=event, SCHEDULED_SLOT=slot), 2)
        self.assertEqual((self.executed, self.notes, self.ledger_bytes()), ([], [], None))

    def test_a_forced_slot_must_match_the_event(self):
        with self.assertLogs(main.log.name, "ERROR") as logs:
            self.assertEqual(self.external_run("am", ist(MON, 10, 1), FORCE_SLOT="pm"), 2)
        self.assertIn("FORCE_SLOT=pm does not match", "\n".join(logs.output))
        self.assertEqual(self.executed, [])
        self.assertEqual(self.external_run("am", ist(MON, 10, 1), FORCE_SLOT="am"), 0)
        self.assertEqual(len(self.executed), 1)


class WorkflowAndAlert(unittest.TestCase):
    def test_the_scheduled_slot_input(self):
        self.assertIn(
            "      scheduled_slot:\n"
            '        description: "Set only by the external scheduler (scheduler/): the slot this on-time run is for. Leave as none."\n'
            "        type: choice\n        default: none\n        options: [none, am, mid, pm]\n",
            WORKFLOW,
        )

    def test_scheduled_slot_reaches_the_post_and_alert_steps(self):
        steps = WORKFLOW.split("\n      - ")
        post = next(s for s in steps if "id: post" in s)
        alert = next(s for s in steps if "Tell the admin" in s)
        trigger = next(s for s in steps if "id: trigger" in s)
        gate = next(s for s in steps if "id: gate" in s)
        for step in (post, alert, trigger, gate):
            self.assertIn("SCHEDULED_SLOT: ${{ inputs.scheduled_slot }}", step)
        self.assertEqual(WORKFLOW.count("inputs.scheduled_slot"), 4)

    def test_crons_concurrency_and_dry_run_default_are_unchanged(self):
        self.assertEqual(workflow_crons(), ["30 4 * * *", "30 8 * * *", "30 13 * * *", "10 5 * * *", "10 9 * * *", "10 14 * * *"])
        # The queue is unchanged, but sits on the posting job since the gate job was added (test_eventgate).
        self.assertIn("    concurrency:\n      group: autopost\n      cancel-in-progress: false\n", WORKFLOW)
        self.assertRegex(WORKFLOW, r"dry_run:\n\s+description: [^\n]+\n\s+type: boolean\n\s+default: true\n")
        self.assertNotIn("GH_DISPATCH_TOKEN", WORKFLOW)

    def test_the_alert_names_external_runs(self):
        self.assertEqual(runalert.trigger_text({"RUN_EVENT": "workflow_dispatch", "SCHEDULED_SLOT": "pm"}),
                         "external scheduler run (slot pm)")
        self.assertEqual(runalert.trigger_text({"RUN_EVENT": "workflow_dispatch", "SCHEDULED_SLOT": "am", "DRY_RUN": "true"}),
                         "external scheduler run (slot am), dry run")
        self.assertEqual(runalert.trigger_text({"RUN_EVENT": "workflow_dispatch", "SCHEDULED_SLOT": "none"}), "manual run")
        self.assertEqual(runalert.trigger_text({"RUN_EVENT": "schedule", "CRON": "30 4 * * *", "SCHEDULED_SLOT": ""}),
                         "scheduled run (cron 30 4 * * *)")


if __name__ == "__main__":
    unittest.main()
