"""P1.2c-1: the scheduling engine (autopost/schedule.py), missed-slot labels, --week-preview and --domain-preflight.

The weekly plan stays `proposed` in this phase, so the most important property is the first one: while proposed, every
slot gets exactly the legacy `SLOT_SCHEDULE` pillar, as before P1.2c. The live behaviour is tested on in-memory or
temporary copies of the curriculum only; the real `curriculum.json` is never changed.
"""
from __future__ import annotations

import ast
import builtins
import dataclasses
import hashlib
import inspect
import io
import json
import os
import shutil
import socket
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import main
from autopost import curriculum as C
from tests.eventenv import schedule_env
from autopost import ledger as L
from autopost import pillars, preflight, schedule, weekpreview
from autopost.config import Config
from autopost.pillars import IST, PILLARS, SLOTS, pillar_for

ROOT = Path(__file__).resolve().parent.parent
REAL = C.load(str(ROOT / "curriculum.json"))
MONDAY = date(2026, 12, 14)
# The approved plan (curriculum.json weekly_plan.days) as pillars: tutorial -> lesson, build -> build.
PLAN = {
    0: ("lesson", "build", "studynotes"),
    1: ("lesson", "repos", "interview"),
    2: ("lesson", "build", "studynotes"),
    3: ("lesson", "workflows", "studynotes"),
    4: ("lesson", "build", "interview"),
    5: ("roundup", "build", "studynotes"),
    6: ("cheatsheet", "repos", "poll"),
}


def at(day: date, slot: str) -> datetime:
    hour, minute = pillars.SLOT_TIME[slot]
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


def week(start: date = MONDAY, days: int = 7):
    for offset in range(days):
        day = start + timedelta(days=offset)
        for slot in SLOTS:
            yield day, slot


def with_plan(cur: C.Curriculum, **changes) -> C.Curriculum:
    return dataclasses.replace(cur, weekly_plan=dataclasses.replace(cur.weekly_plan, **changes))


LIVE = with_plan(REAL, status=C.LIVE)


def live_days(**replace_days) -> C.Curriculum:
    days = {day: list(entries) for day, entries in REAL.weekly_plan.days.items()}
    days.update(replace_days)
    return with_plan(REAL, status=C.LIVE, days=days)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


DOTENV_CALLS = []


def setUpModule():
    # main.run() calls dotenv.load_dotenv() first. A developer's own .env must not put real credentials (Telegram,
    # Anthropic, Tavily) into this test process, so every main.run() in this module gets a stub that only counts.
    patcher = mock.patch("dotenv.load_dotenv", lambda *a, **k: DOTENV_CALLS.append(1) or False)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class ProposedKeepsTheLegacySchedule(unittest.TestCase):
    """Instruction 2: P1.2c-1 must not change actual scheduling behaviour."""

    def test_the_real_plan_is_still_proposed(self):
        self.assertEqual(REAL.weekly_plan.status, C.PROPOSED)
        self.assertFalse(REAL.live)

    def test_every_slot_of_four_weeks_gets_the_legacy_pillar(self):
        for day, slot in week(MONDAY - timedelta(days=7), days=28):
            when = at(day, slot)
            self.assertIs(schedule.schedule_for(when, slot, REAL), pillar_for(when, slot), (day, slot))
            choice = schedule.choose(when, slot, REAL)
            self.assertEqual((choice.source, choice.problem), (schedule.LEGACY, ""))

    def test_every_hour_of_a_week_matches_pillar_for(self):
        start = datetime(2026, 12, 13, 18, 30, tzinfo=timezone.utc)  # Monday 00:00 IST
        for hour in range(7 * 24):
            when = start + timedelta(hours=hour)
            slot = pillars.slot_for(when)
            self.assertIs(schedule.schedule_for(when, slot, REAL), pillar_for(when, slot), when.isoformat())

    def test_no_scheduled_slot_is_a_lesson_while_proposed(self):
        picked = {schedule.schedule_for(at(day, slot), slot, REAL).key for day, slot in week()}
        self.assertFalse(picked & {"lesson", "build"})

    def test_an_unreadable_curriculum_uses_the_legacy_schedule(self):
        for day, slot in week():
            self.assertIs(schedule.schedule_for(at(day, slot), slot, None), pillar_for(at(day, slot), slot))

    def test_a_broken_plan_is_ignored_while_proposed(self):
        broken = with_plan(REAL, days={}, formats={}, slots=())
        with self.assertNoLogs("autopost.schedule", "WARNING"):
            for day, slot in week():
                self.assertIs(schedule.schedule_for(at(day, slot), slot, broken), pillar_for(at(day, slot), slot))

    def test_an_object_that_fails_on_every_read_uses_the_legacy_schedule(self):
        class Exploding:
            @property
            def live(self):
                raise RuntimeError("boom")

            @property
            def weekly_plan(self):
                raise RuntimeError("boom")

        when = at(MONDAY, "am")
        self.assertIs(schedule.schedule_for(when, "am", Exploding()), pillar_for(when, "am"))
        choice = schedule.choose(when, "am", Exploding(), assume_live=True)
        self.assertEqual(choice.source, schedule.LEGACY)
        self.assertIn("could not be read", choice.problem)

    def test_the_legacy_table_and_pillar_for_are_unchanged(self):
        self.assertEqual(pillars.SLOT_SCHEDULE[0], ("repos", "research", "workflows"))
        self.assertFalse(hasattr(pillars, "schedule_for"))  # D2: it lives in autopost/schedule.py


class LivePlanDrivesTheSchedule(unittest.TestCase):
    """What P1.2c-2 will switch on, checked on an in-memory live copy only."""

    def test_every_slot_follows_the_plan(self):
        for day, slot in week():
            choice = schedule.choose(at(day, slot), slot, LIVE)
            self.assertEqual(choice.pillar.key, PLAN[day.weekday()][SLOTS.index(slot)], (day, slot))
            self.assertEqual((choice.source, choice.problem), (schedule.PLAN, ""))

    def test_the_week_has_the_approved_mix(self):
        counts = {}
        for day, slot in week():
            key = schedule.schedule_for(at(day, slot), slot, LIVE).key
            counts[key] = counts.get(key, 0) + 1
        self.assertEqual(counts, {"lesson": 5, "build": 4, "studynotes": 4, "interview": 2, "repos": 2, "workflows": 1,
                                  "roundup": 1, "cheatsheet": 1, "poll": 1})

    def test_tracks_map_to_their_one_pillar(self):
        self.assertIs(schedule.track_pillar("learn"), PILLARS["lesson"])
        self.assertIs(schedule.track_pillar("build"), PILLARS["build"])
        self.assertIsNone(schedule.track_pillar("nope"))

    def test_the_plan_format_is_reported(self):
        choice = schedule.choose(at(MONDAY, "am"), "am", LIVE)
        self.assertEqual(choice.plan_format, "tutorial")

    def test_the_ist_date_decides_the_day(self):
        late_sunday_utc = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)  # Monday 00:30 IST
        self.assertEqual(schedule.schedule_for(late_sunday_utc, "am", LIVE).key, "lesson")  # Monday, not Sunday's cheatsheet
        self.assertEqual(schedule.schedule_for(late_sunday_utc, "am", REAL).key, "repos")  # legacy Monday

    def test_assume_live_reads_a_proposed_plan_as_live_in_memory_only(self):
        choice = schedule.choose(at(MONDAY, "am"), "am", REAL, assume_live=True)
        self.assertEqual((choice.pillar.key, choice.source), ("lesson", schedule.PLAN))
        self.assertEqual(REAL.weekly_plan.status, C.PROPOSED)

    def test_labeller_matches_schedule_for_in_both_modes(self):
        for cur in (REAL, LIVE, None):
            label = schedule.labeller(cur)
            for day, slot in week():
                self.assertIs(label(at(day, slot), slot), schedule.schedule_for(at(day, slot), slot, cur))


class InvalidEntriesUseTheLegacyTableForThatSlotOnly(unittest.TestCase):
    """D3: a missing or invalid entry uses the legacy SLOT_SCHEDULE for that slot, with a reason."""

    def assertOnlyMondayAmIsLegacy(self, cur, fragment):
        for day, slot in week():
            choice = schedule.choose(at(day, slot), slot, cur)
            if (day.weekday(), slot) == (0, "am"):
                self.assertEqual(choice.source, schedule.LEGACY)
                self.assertIs(choice.pillar, pillar_for(at(day, slot), slot))
                self.assertIn(fragment, choice.problem)
            else:
                self.assertEqual(choice.pillar.key, PLAN[day.weekday()][SLOTS.index(slot)], (day, slot))

    def test_unknown_format(self):
        self.assertOnlyMondayAmIsLegacy(live_days(monday=["nope", "build", "studynotes"]), "unknown format 'nope'")

    def test_entry_that_is_not_a_name(self):
        self.assertOnlyMondayAmIsLegacy(live_days(monday=[None, "build", "studynotes"]), "not a format name")

    def test_format_with_an_unknown_pillar(self):
        formats = dict(REAL.weekly_plan.formats, odd={"name": "Odd", "category": "x", "pillar": "nope"})
        cur = with_plan(live_days(monday=["odd", "build", "studynotes"]), formats=formats)
        self.assertOnlyMondayAmIsLegacy(cur, "unknown pillar 'nope'")

    def test_format_with_an_unknown_track(self):
        formats = dict(REAL.weekly_plan.formats, odd={"name": "Odd", "category": "x", "track": "dance"})
        cur = with_plan(live_days(monday=["odd", "build", "studynotes"]), formats=formats)
        self.assertOnlyMondayAmIsLegacy(cur, "no single post type runs track 'dance'")

    def test_format_with_both_pillar_and_track(self):
        formats = dict(REAL.weekly_plan.formats, odd={"name": "Odd", "category": "x", "pillar": "repos", "track": "learn"})
        cur = with_plan(live_days(monday=["odd", "build", "studynotes"]), formats=formats)
        self.assertOnlyMondayAmIsLegacy(cur, "exactly one of 'pillar' or 'track'")

    def test_missing_day_and_short_day(self):
        days = {day: list(e) for day, e in REAL.weekly_plan.days.items() if day != "monday"}
        cur = with_plan(REAL, status=C.LIVE, days=days)
        for slot in SLOTS:
            choice = schedule.choose(at(MONDAY, slot), slot, cur)
            self.assertEqual(choice.source, schedule.LEGACY)
            self.assertIn("monday " + schedule.slot_text(slot) + ": no entry for this slot", choice.problem)
        short = live_days(tuesday=["tutorial"])
        self.assertEqual(schedule.choose(at(MONDAY + timedelta(days=1), "am"), "am", short).pillar.key, "lesson")
        self.assertIs(schedule.choose(at(MONDAY + timedelta(days=1), "mid"), "mid", short).pillar,
                      pillar_for(at(MONDAY + timedelta(days=1), "mid"), "mid"))

    def test_slot_list_that_does_not_match_the_slot_times(self):
        cur = with_plan(LIVE, slots=("10:00", "15:00", "19:00"))
        for day, slot in week():
            choice = schedule.choose(at(day, slot), slot, cur)
            if slot == "mid":
                self.assertEqual(choice.source, schedule.LEGACY)
                self.assertIn("no 14:00 slot", choice.problem)
            else:
                self.assertEqual(choice.source, schedule.PLAN)

    def test_schedule_for_logs_the_problem_once_per_call(self):
        cur = live_days(monday=["nope", "build", "studynotes"])
        with self.assertLogs("autopost.schedule", "WARNING") as logs:
            pillar = schedule.schedule_for(at(MONDAY, "am"), "am", cur)
        self.assertIs(pillar, PILLARS["repos"])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("using the legacy schedule (repos)", logs.output[0])

    def test_garbage_never_raises(self):
        for plan_changes in ({"days": None}, {"formats": None}, {"slots": None}, {"days": {"monday": "tutorial"}}):
            cur = with_plan(LIVE, **plan_changes)
            for day, slot in week():
                choice = schedule.choose(at(day, slot), slot, cur)
                self.assertEqual(choice.source, schedule.LEGACY)
                self.assertIs(choice.pillar, pillar_for(at(day, slot), slot))
            with self.assertLogs("autopost.schedule", "WARNING"):
                self.assertIsInstance(schedule.schedule_for(at(MONDAY, "am"), "am", cur), pillars.Pillar)


class MissedSlotLabels(unittest.TestCase):
    """D4: find_missed labels with the run's own choice; without label_for (or if it fails) it is unchanged."""

    NOW = datetime(2026, 12, 15, 23, 45, tzinfo=IST)  # Tuesday night: Monday's and Tuesday's slots are over

    def records(self):
        return [{"slot_id": "2026-12-14-1000-IST", "date": "2026-12-14", "slot": "am", "pillar": "repos",
                 "status": "published", "attempts": 1}]

    def test_without_label_for_the_output_is_unchanged(self):
        default = L.find_missed(self.records(), self.NOW)
        proposed = L.find_missed(self.records(), self.NOW, label_for=schedule.labeller(REAL))
        self.assertEqual([(m["slot_id"], m["pillar"]) for m in proposed], [(m["slot_id"], m["pillar"]) for m in default])
        self.assertEqual([m["pillar"] for m in default], ["research", "workflows", "workflows", "research", "interview"])

    def test_a_live_plan_labels_with_the_plan(self):
        missed = L.find_missed(self.records(), self.NOW, label_for=schedule.labeller(LIVE))
        self.assertEqual([m["pillar"] for m in missed], ["build", "studynotes", "lesson", "repos", "interview"])

    def test_a_failing_label_function_falls_back_to_the_legacy_label(self):
        def broken(when, slot):
            raise RuntimeError("boom")
        missed = L.find_missed(self.records(), self.NOW, label_for=broken)
        self.assertEqual([m["pillar"] for m in missed], ["research", "workflows", "workflows", "research", "interview"])

    def test_open_slot_passes_the_label_function_through(self):
        seen = {}

        def fake_find_missed(records, now, label_for=None):
            seen["label_for"] = label_for
            return []

        label = schedule.labeller(LIVE)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"LEDGER_PATH": os.path.join(tmp, "ledger.json"), "GITHUB_EVENT_NAME": "schedule"}), \
                mock.patch.object(main.ledger, "find_missed", fake_find_missed), \
                mock.patch.object(main.ledger, "decide", lambda *a, **k: L.Verdict(False, "Stop here.")):
            self.assertIsNone(main._open_slot(_config(tmp), self.NOW, "pm", PILLARS["poll"], False, label_for=label))
            self.assertIs(seen["label_for"], label)
            main._open_slot(_config(tmp), self.NOW, "pm", PILLARS["poll"], False)
            self.assertIsNone(seen["label_for"])


def _config(tmp: str) -> Config:
    return Config(anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token="bot", telegram_channel_id="@chan",
                  model="m", channel_handle="@chan", history_path=os.path.join(tmp, "history.json"), require_approval=True,
                  admin_chat_id="42", approval_timeout_min=60)


class FixedClock(datetime):
    moment = datetime(2026, 12, 14, 4, 40, tzinfo=timezone.utc)  # Monday 10:10 IST

    @classmethod
    def now(cls, tz=None):
        return cls.moment if tz is None else cls.moment.astimezone(tz)


class RunPicksThePillarThroughSchedule(unittest.TestCase):
    """main.run(): the slot's pillar comes from schedule.schedule_for; a forced pillar still wins."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.live_path = os.path.join(self.tmp.name, "live.json")
        data = json.loads((ROOT / "curriculum.json").read_text(encoding="utf-8"))
        data["weekly_plan"]["status"] = "live"
        with open(self.live_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.calls = []
        env = {"LEDGER_PATH": os.path.join(self.tmp.name, "ledger.json"), "HISTORY_PATH": os.path.join(self.tmp.name, "h.json"),
               "CURRICULUM_PATH": "", "FORCE_PILLAR": "", "FORCE_SLOT": "", "FORCE_EXTRA": "", "DRY_RUN": "",
               "GITHUB_ACTIONS": "true", **schedule_env(self.tmp.name, FixedClock.moment)}  # P1.2c: cron 30 4, 10 min late
        for patcher in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(main, "datetime", FixedClock),
            mock.patch.object(main, "load_config", lambda dry_run: _config(self.tmp.name)),
            mock.patch.object(main, "_execute", self.fake_execute),
            mock.patch.object(main, "_open_slot", self.fake_open_slot),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_execute(self, config, dry_run, now, slot, pillar, tracker):
        self.calls.append(("execute", slot, pillar.key, dry_run))
        return 0

    def fake_open_slot(self, config, now, slot, pillar, force, label_for=None, day=None):
        self.calls.append(("open", slot, pillar.key, label_for))
        return None  # "nothing to do": run() returns 0 without drafting

    def run_main(self, *argv):
        with mock.patch.object(main.sys, "argv", ["main.py", *argv]):
            return main.run()

    def test_proposed_runs_get_the_legacy_pillar(self):
        # The real curriculum.json by absolute path (not the working directory), and no warning: the file was read,
        # found proposed, and the legacy table was used for that reason, not because the load failed.
        os.environ["CURRICULUM_PATH"] = str(ROOT / "curriculum.json")
        with self.assertNoLogs("autopost", "WARNING"):
            self.assertEqual(self.run_main("--dry-run"), 0)
        self.assertEqual(self.calls, [("execute", "am", "repos", True)])  # Monday 10:00 legacy

    def test_the_developers_env_file_is_never_loaded(self):
        before = len(DOTENV_CALLS)
        self.assertEqual(self.run_main("--dry-run"), 0)
        self.assertEqual(len(DOTENV_CALLS), before + 1)  # main.run() reached the stub, not the real load_dotenv

    def test_proposed_real_runs_label_missed_slots_like_the_legacy_table(self):
        self.assertEqual(self.run_main(), 0)
        kind, slot, key, label = self.calls[0]
        self.assertEqual((kind, slot, key), ("open", "am", "repos"))
        for day, s in week():
            self.assertIs(label(at(day, s), s), pillar_for(at(day, s), s))

    def test_a_live_plan_gives_the_lesson_slot(self):
        os.environ["CURRICULUM_PATH"] = self.live_path
        self.assertEqual(self.run_main("--dry-run"), 0)
        self.assertEqual(self.calls, [("execute", "am", "lesson", True)])

    def test_a_forced_pillar_still_wins_in_both_modes(self):
        for path in ("", self.live_path):
            self.calls.clear()
            os.environ["CURRICULUM_PATH"] = path
            self.assertEqual(self.run_main("--dry-run", "--pillar", "poll"), 0)
            self.assertEqual(self.calls, [("execute", "am", "poll", True)])

    def test_an_unreadable_curriculum_keeps_the_legacy_schedule(self):
        os.environ["CURRICULUM_PATH"] = os.path.join(self.tmp.name, "missing.json")
        with self.assertLogs("autopost", "WARNING") as logs:
            self.assertEqual(self.run_main("--dry-run"), 0)
        self.assertEqual(self.calls, [("execute", "am", "repos", True)])
        self.assertIn("using the legacy schedule", "\n".join(logs.output))

    def test_live_real_lesson_slots_still_pass_the_d9_gate(self):
        os.environ["CURRICULUM_PATH"] = self.live_path
        os.environ["GITHUB_EVENT_NAME"] = ""  # a laptop
        with self.assertLogs("autopost", "ERROR") as logs:
            self.assertEqual(self.run_main(), 2)
        self.assertIn("lesson posts publish only from GitHub Actions", "\n".join(logs.output))
        self.assertEqual(self.calls, [])

    def test_run_source_uses_schedule_for(self):
        source = inspect.getsource(main.run)
        self.assertIn("schedule.schedule_for(now, slot, plan)", source)
        self.assertNotIn("pillar_for(", source)
        self.assertIn("label_for=schedule.labeller(plan)", source)


class NoWrites:
    """Fails the test on any file write, rename, delete, directory creation or network connection."""

    def __init__(self, case: unittest.TestCase):
        self.case = case
        self.events = []

    def __enter__(self):
        real_open = builtins.open
        events = self.events

        def guarded_open(file, mode="r", *args, **kwargs):
            if any(flag in mode for flag in ("w", "a", "x", "+")):
                events.append(("open", str(file), mode))
                raise AssertionError(f"write attempted: {file} ({mode})")
            return real_open(file, mode, *args, **kwargs)

        def refuse(name):
            def inner(*args, **kwargs):
                events.append((name, args))
                raise AssertionError(f"{name} attempted")
            return inner

        self.patchers = [mock.patch("builtins.open", guarded_open), mock.patch("io.open", guarded_open)]
        for target in ("os.replace", "os.rename", "os.remove", "os.unlink", "os.makedirs", "os.mkdir", "os.rmdir",
                       "shutil.rmtree", "shutil.move", "socket.socket.connect", "socket.create_connection",
                       "socket.getaddrinfo"):
            self.patchers.append(mock.patch(target, refuse(target)))
        for patcher in self.patchers:
            patcher.start()
        return self

    def __exit__(self, *exc):
        for patcher in reversed(self.patchers):
            patcher.stop()
        return False


class WeekPreview(unittest.TestCase):
    def render(self, cur=REAL, **kw):
        return weekpreview.render(cur, MONDAY, [], [], now=at(MONDAY, "am"), **kw)

    def test_proposed_shows_current_legacy_and_hypothetical_live_apart(self):
        text, problems = self.render()
        self.assertEqual(problems, 0)
        self.assertIn("Weekly plan status: proposed. Real runs use the CURRENT column", text)
        self.assertIn("HYPOTHETICAL LIVE: what the weekly plan would schedule if its status were live. It is not in effect.", text)
        self.assertIn("2026-12-14  Mon  10:00  repos [legacy]", text)
        self.assertIn("lesson [plan: tutorial]", text)
        self.assertIn("no eligible LEARN lesson -> workflows", text)
        self.assertIn("needs 3 recent posts in 14 days, else research", text)
        self.assertIn("Missing or invalid plan entries (each uses the legacy table for that slot):\n  none", text)
        self.assertEqual(text.count("[legacy]"), 21)
        self.assertEqual(text.count("[plan: "), 21)

    def test_rows_match_the_engine(self):
        for row in weekpreview.rows(REAL, MONDAY):
            when = at(row.day, row.slot)
            self.assertIs(row.current.pillar, schedule.schedule_for(when, row.slot, REAL))
            self.assertIs(row.hypothetical.pillar, schedule.choose(when, row.slot, REAL, assume_live=True).pillar)

    def test_counts_compare_both_schedules(self):
        text, _ = self.render()
        self.assertIn("  research           5                  0", text)
        self.assertIn("  lesson             0                  5", text)
        self.assertIn("  build              0                  4", text)

    def test_invalid_entries_are_listed_with_their_legacy_fallback(self):
        cur = with_plan(REAL, days={**{d: list(e) for d, e in REAL.weekly_plan.days.items()},
                                    "monday": ["nope", "build", "studynotes"]})
        text, problems = self.render(cur)
        self.assertEqual(problems, 1)
        self.assertIn("repos [LEGACY FALLBACK]", text)
        self.assertIn("  monday 10:00: unknown format 'nope' -> legacy repos", text)

    def test_an_unreadable_plan_says_so_and_shows_the_legacy_schedule(self):
        text, problems = self.render(None, problem_reading="OSError: missing")
        self.assertEqual(problems, 1)
        self.assertIn("Weekly plan: COULD NOT BE READ (OSError: missing)", text)
        self.assertEqual(text.count("[legacy]"), 21)
        self.assertNotIn("Lesson state now", text)

    def test_assume_live_is_labelled_and_keeps_current_on_the_real_status(self):
        text, _ = self.render(assume_live=True)
        self.assertIn("--assume-live: the preview reads the plan as live in memory only. curriculum.json is not changed", text)
        self.assertEqual(text.count("[legacy]"), 21)  # CURRENT still shows what real runs use

    def test_a_live_plan_says_current_equals_hypothetical(self):
        text, _ = self.render(LIVE)
        self.assertIn("Weekly plan status: live. Real runs follow the weekly plan (CURRENT = HYPOTHETICAL LIVE).", text)
        self.assertEqual(text.count("[plan: "), 42)

    def test_lesson_state_is_shown(self):
        text, _ = self.render()
        self.assertIn('LEARN: next eligible lesson is zero-01 "What an LLM actually does"', text)
        self.assertIn("BUILD: Fallback: BUILD is waiting for zero-01 -> a build slot would post repos", text)

    def test_week_start(self):
        self.assertEqual(weekpreview.week_start("2026-12-14", at(MONDAY, "am")), MONDAY)
        self.assertEqual(weekpreview.week_start(None, datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)), MONDAY)

    def test_render_writes_nothing_and_uses_no_network(self):
        with NoWrites(self) as guard:
            text, _ = weekpreview.render(REAL, MONDAY, [], [], assume_live=True, now=at(MONDAY, "am"))
        self.assertEqual(guard.events, [])
        self.assertIn("HYPOTHETICAL LIVE", text)


class WeekPreviewCommand(unittest.TestCase):
    """`python main.py --week-preview` end to end against copies of the state files: nothing written or connected."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        for name in ("curriculum.json", "history.json", "ledger.json"):
            if (ROOT / name).exists():
                shutil.copy(ROOT / name, self.folder / name)
        self.env = {"CURRICULUM_PATH": str(self.folder / "curriculum.json"), "HISTORY_PATH": str(self.folder / "history.json"),
                    "LEDGER_PATH": str(self.folder / "ledger.json"), "DRY_RUN": "", "FORCE_PILLAR": "", "FORCE_SLOT": "",
                    "FORCE_EXTRA": ""}
        self.real_state = {name: sha(ROOT / name) for name in ("curriculum.json", "history.json", "ledger.json", "subscribers.csv")
                           if (ROOT / name).exists()}

    def tearDown(self):
        self.assertEqual({name: sha(ROOT / name) for name in self.real_state}, self.real_state)  # production state untouched

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.folder.iterdir()}

    def run_main(self, *argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(main.sys, "argv", ["main.py", *argv]), \
                mock.patch.object(main, "Telegram", side_effect=AssertionError("no Telegram")), \
                mock.patch.object(main.anthropic, "Anthropic", side_effect=AssertionError("no model")), \
                redirect_stdout(out):
            with NoWrites(self) as guard:
                code = main.run()
        self.assertEqual(guard.events, [])
        return code, out.getvalue()

    def test_the_preview_runs_and_writes_nothing(self):
        before = self.snapshot()
        code, text = self.run_main("--week-preview", "--week-start", "2026-12-14")
        self.assertEqual(code, 0)
        self.assertIn("2026-12-14  Mon  10:00  repos [legacy]", text)
        self.assertEqual(self.snapshot(), before)

    def test_assume_live_does_not_change_the_curriculum_file(self):
        before = self.snapshot()
        code, text = self.run_main("--week-preview", "--assume-live", "--week-start", "2026-12-14")
        self.assertEqual(code, 0)
        self.assertIn("--assume-live", text)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(json.loads((self.folder / "curriculum.json").read_text(encoding="utf-8"))["weekly_plan"]["status"],
                         "proposed")

    def test_an_invalid_entry_gives_exit_code_1(self):
        data = json.loads((self.folder / "curriculum.json").read_text(encoding="utf-8"))
        # Valid for the validator (a known format), invalid for the engine: a slot list that does not match the times.
        data["weekly_plan"]["slots"] = ["10:00", "15:00", "19:00"]
        (self.folder / "curriculum.json").write_text(json.dumps(data), encoding="utf-8")
        code, text = self.run_main("--week-preview", "--week-start", "2026-12-14")
        self.assertEqual(code, 1)
        self.assertIn("monday 14:00: the plan has no 14:00 slot at position 2 -> legacy research", text)

    def test_an_unreadable_curriculum_still_previews_the_legacy_schedule(self):
        (self.folder / "curriculum.json").write_text("{", encoding="utf-8")
        code, text = self.run_main("--week-preview", "--week-start", "2026-12-14")
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT BE READ", text)


class ToolOptionGuards(unittest.TestCase):
    def problem(self, *argv):
        with mock.patch.object(main.sys, "argv", ["main.py", *argv]):
            return main.tool_problem(main.parse_args())

    def test_allowed(self):
        for argv in ((), ("--week-preview",), ("--week-preview", "--assume-live"), ("--week-preview", "--week-start", "2026-12-14"),
                     ("--domain-preflight",), ("--domain-preflight", "--preflight-limit", "3"), ("--dry-run",)):
            self.assertEqual(self.problem(*argv), "", argv)

    def test_refused(self):
        cases = {
            ("--assume-live",): "--assume-live only works with --week-preview",
            ("--week-start", "2026-12-14"): "--week-start only works with --week-preview",
            ("--preflight-limit", "2"): "--preflight-limit only works with --domain-preflight",
            ("--week-preview", "--domain-preflight"): "run separately",
            ("--week-preview", "--dry-run"): "--week-preview cannot be combined with --dry-run",
            ("--week-preview", "--pillar", "lesson"): "cannot be combined with --pillar",
            ("--domain-preflight", "--curriculum-report"): "cannot be combined with --curriculum-report",
            ("--week-preview", "--start-here"): "cannot be combined with --start-here",
            ("--domain-preflight", "--preflight-limit", "0"): "must be 1 or more",
            ("--week-preview", "--week-start", "14/12/2026"): "must be a date",
            ("--week-preview", "--week-start", "2026-1-5"): "must be a date",  # strptime took this; the preview could not
        }
        for argv, fragment in cases.items():
            self.assertIn(fragment, self.problem(*argv), argv)

    def test_a_refused_combination_exits_2_and_sends_nothing(self):
        with mock.patch.object(main.sys, "argv", ["main.py", "--week-preview", "--dry-run"]), \
                mock.patch.object(main, "Telegram", side_effect=AssertionError("no Telegram")), \
                self.assertLogs("autopost", "ERROR") as logs:
            self.assertEqual(main.run(), 2)
        self.assertIn("Nothing was sent", "\n".join(logs.output))


class FakePool:
    def __init__(self, answers=None, fail=()):
        self.answers = answers or {}
        self.fail = set(fail)
        self.calls = []

    def search(self, **kwargs):
        self.calls.append(kwargs)
        domains = tuple(kwargs["include_domains"])
        if domains in self.fail:
            raise RuntimeError("quota")
        return {"results": [{"url": u} for u in self.answers.get(domains, [f"https://{domains[0]}/page"])]}


class DomainPreflight(unittest.TestCase):
    def test_every_lesson_gets_one_search_like_a_lesson_run(self):
        pool = FakePool()
        checks = preflight.run(REAL, pool)
        self.assertEqual(len(checks), REAL.lesson_count)
        self.assertEqual(len(pool.calls), REAL.lesson_count)
        first = REAL.series[0].lessons[0]
        self.assertEqual(pool.calls[0], {"query": main.lessons._query(REAL, first), "search_depth": "advanced", "topic": "general",
                                         "max_results": main.lessons.RESULTS, "include_domains": list(first.sources)})
        self.assertTrue(all(c.passed for c in checks))

    def test_limit(self):
        pool = FakePool()
        self.assertEqual(len(preflight.run(REAL, pool, limit=3)), 3)
        self.assertEqual(len(pool.calls), 3)

    def test_off_domain_results_do_not_count_and_errors_fail(self):
        order = preflight.lesson_order(REAL)
        first = order[0]
        second = next(lesson for lesson in order if tuple(lesson.sources) != tuple(first.sources))
        pool = FakePool(answers={tuple(first.sources): ["https://example.com/x", "https://medium.com/y"]},
                        fail={tuple(second.sources)})
        checks = [preflight.check_lesson(REAL, first, pool), preflight.check_lesson(REAL, second, pool)]
        self.assertEqual((checks[0].hits, checks[0].passed), (0, False))
        self.assertEqual((checks[1].error, checks[1].passed), ("RuntimeError", False))
        text = preflight.report(checks)
        self.assertIn(f"FAIL  {first.id}: no result on", text)
        self.assertIn(f"FAIL  {second.id}: search failed (RuntimeError)", text)
        self.assertIn("0 of 2 lessons passed", text)
        self.assertNotIn("quota", text)  # only the error class, never the message

    def test_subdomains_count(self):
        first = REAL.series[0].lessons[0]
        pool = FakePool(answers={tuple(first.sources): [f"https://www.{first.sources[0]}/a"]})
        check = preflight.run(REAL, pool, limit=1)[0]
        self.assertEqual((check.hits, check.hit_domains[:1]), (1, (first.sources[0],)))

    def test_command_needs_a_tavily_key(self):
        with mock.patch.dict(os.environ, {"TAVILY_API_KEY": "", "TAVILY_API_KEY_2": ""}), \
                mock.patch.object(main.sys, "argv", ["main.py", "--domain-preflight"]), \
                self.assertLogs("autopost", "ERROR") as logs:
            self.assertEqual(main.run(), 2)
        self.assertIn("needs TAVILY_API_KEY", "\n".join(logs.output))

    def test_command_runs_read_only_with_a_fake_pool(self):
        pool = FakePool()
        out = io.StringIO()
        state = {name: sha(ROOT / name) for name in ("curriculum.json", "history.json", "ledger.json") if (ROOT / name).exists()}
        with mock.patch.dict(os.environ, {"TAVILY_API_KEY": "secret-key-value", "CURRICULUM_PATH": ""}), \
                mock.patch.object(main.sys, "argv", ["main.py", "--domain-preflight", "--preflight-limit", "2"]), \
                mock.patch("autopost.research.KeyPool.from_keys", lambda keys: pool), \
                mock.patch.object(main, "Telegram", side_effect=AssertionError("no Telegram")), \
                redirect_stdout(out):
            with NoWrites(self) as guard:
                code = main.run()
        self.assertEqual(code, 0)
        self.assertEqual(guard.events, [])
        self.assertEqual(len(pool.calls), 2)
        self.assertIn("Domain pre-flight: 2 lesson(s)", out.getvalue())
        self.assertIn("2 of 2 lessons passed", out.getvalue())
        self.assertNotIn("secret-key-value", out.getvalue())
        self.assertEqual({n: sha(ROOT / n) for n in state}, state)


class ModuleGuards(unittest.TestCase):
    """The new modules only read: no ledger/history/state writes, no Telegram, no model, no git."""

    def imports(self, module):
        tree = ast.parse(inspect.getsource(module))
        names = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        names |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        return names

    def test_no_writing_or_sending_imports(self):
        banned = {"ledger", "statefiles", "history", "publisher", "approval", "claim", "os", "shutil", "subprocess",
                  "anthropic", "requests", "httpx", "socket", "notes_page", "lessonrec", "resolve"}
        for module in (schedule, weekpreview, preflight):
            self.assertFalse({n.split(".")[-1] for n in self.imports(module)} & banned, module.__name__)

    def test_no_write_calls(self):
        for module in (schedule, weekpreview, preflight):
            source = inspect.getsource(module)
            for word in ("open(", ".write", "save(", "dump(", "mark(", ".send", "claim(", "push"):
                self.assertNotIn(word, source, (module.__name__, word))

    def test_pillars_stays_curriculum_free(self):
        self.assertFalse({n for n in self.imports(pillars) if "curriculum" in n or "schedule" in n})

    def test_workflows_are_unchanged_by_this_phase(self):
        text = (ROOT / ".github" / "workflows" / "autopost.yml").read_text(encoding="utf-8")
        crons = [line.split('"')[1] for line in text.splitlines() if line.strip().startswith("- cron:")]
        self.assertEqual(crons, ["30 4 * * *", "30 8 * * *", "30 13 * * *", "10 5 * * *", "10 9 * * *", "10 14 * * *"])
        for word in ("week-preview", "week_preview", "preflight", "assume", "schedule.py", "curriculum"):
            for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
                self.assertNotIn(word, workflow.read_text(encoding="utf-8"), (workflow.name, word))


if __name__ == "__main__":
    unittest.main()
