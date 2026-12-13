"""P1.2c gate job (autopost/eventgate.py and the `gate` job in autopost.yml).

The gate decides, before a run joins the posting job's one-at-a-time queue, whether the run has anything to do. A late
GitHub cron run ends there, unless a slot was genuinely missed (then the posting job records it and tells the admin,
as before). The gate never blocks a post: an error, an unreadable event or an unreadable ledger all mean "go".
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from autopost import eventgate as G
from autopost import ledger as L
from autopost import runalert as A
from tests.test_eventslot import JOB_START, MON, REPLAYS, WORKFLOW, EventRunHarness, ist, utc

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc


def records_for(*pairs):
    out = []
    for sid, status in pairs:
        slot = {"1000": "am", "1400": "mid", "1900": "pm"}[sid[11:15]]
        out.append({"slot_id": sid, "date": sid[:10], "slot": slot, "pillar": "repos", "status": status, "attempts": 1,
                    "trigger": "external", "updated_at": f"{sid[:10]}T10:00:00+05:30"})
    return out


def full_days(first: date, last: date, status=L.PUBLISHED):
    """Every slot from `first` to `last` handled: nothing can be missed."""
    pairs, day = [], first
    while day <= last:
        pairs += [(L.slot_id(day, s), status) for s in ("am", "mid", "pm")]
        day += timedelta(days=1)
    return records_for(*pairs)


class Decisions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = os.path.join(self.tmp.name, "ledger.json")
        self.payload = os.path.join(self.tmp.name, "event.json")

    def cron_env(self, cron):
        with open(self.payload, "w", encoding="utf-8") as fh:
            json.dump({"schedule": cron}, fh)
        return {"GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_PATH": self.payload}

    def save(self, records):
        L.save(self.ledger, records)
        with open(self.ledger, "rb") as fh:
            return fh.read()

    def decide(self, env, now):
        return G.decide(env, now, self.ledger)

    def test_runs_started_by_hand_and_on_time_events_go(self):
        self.save(full_days(MON - timedelta(days=3), MON))
        self.assertTrue(self.decide({}, ist(MON, 3, 0))[0])
        self.assertTrue(self.decide({"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": "none"}, ist(MON, 3, 0))[0])
        self.assertTrue(self.decide({"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": "am"}, ist(MON, 10, 1))[0])
        self.assertTrue(self.decide(self.cron_env("30 4 * * *"), ist(MON, 10, 4))[0])

    def test_bad_events_go_so_the_posting_job_alerts(self):
        go, why = self.decide({"GITHUB_EVENT_NAME": "schedule"}, ist(MON, 10, 1))
        self.assertTrue(go)
        self.assertIn("will stop with this error and alert", why)
        self.assertTrue(self.decide({"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": "night"}, ist(MON, 10, 1))[0])
        self.assertTrue(self.decide(self.cron_env("0 0 * * *"), ist(MON, 10, 1))[0])

    def test_every_replayed_late_event_stops_at_the_gate_when_nothing_was_missed(self):
        for cron, created, sid in REPLAYS:
            now = utc(created) + JOB_START
            before = self.save(full_days(date(2026, 12, 5), L.to_ist(now).date()))
            go, why = self.decide(self.cron_env(f"{cron} * * *"), now)
            with self.subTest(cron=cron, created=created):
                self.assertFalse(go)
                self.assertIn(f"for slot {sid}", why)
                self.assertIn("ends here without joining the queue", why)
                with open(self.ledger, "rb") as fh:
                    self.assertEqual(fh.read(), before)  # read-only

    def test_a_late_event_goes_when_a_slot_was_genuinely_missed(self):
        # The external scheduler is down: the last record is from Saturday. Sunday's slots were missed.
        before = self.save(full_days(date(2026, 12, 12), date(2026, 12, 12)))
        go, why = self.decide(self.cron_env("30 13 * * *"), utc("2026-12-14T05:22:00"))
        self.assertTrue(go)
        self.assertIn("Slots to record as missed: 2026-12-13-1000-IST, 2026-12-13-1400-IST, 2026-12-13-1900-IST", why)
        with open(self.ledger, "rb") as fh:
            self.assertEqual(fh.read(), before)  # the posting job records them, not the gate

    def test_a_late_event_in_a_dry_run_stops(self):
        self.save(records_for(("2026-12-12-1000-IST", L.PUBLISHED)))
        env = dict(self.cron_env("30 13 * * *"), DRY_RUN="true")
        go, why = self.decide(env, utc("2026-12-14T05:22:00"))
        self.assertFalse(go)
        self.assertIn("Dry run", why)

    def test_a_late_external_run_before_the_window_closes_stops(self):
        self.save(full_days(MON - timedelta(days=2), MON - timedelta(days=1)))
        env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "SCHEDULED_SLOT": "am"}
        self.assertFalse(self.decide(env, ist(MON, 11, 31))[0])
        self.assertTrue(self.decide(env, ist(MON, 12, 1))[0])  # after 12:00 the empty am slot is missed

    def test_main_writes_the_answer_and_never_fails(self):
        out = os.path.join(self.tmp.name, "out.txt")
        self.save(full_days(MON - timedelta(days=3), MON))
        env = dict(self.cron_env("30 4 * * *"), GITHUB_OUTPUT=out, LEDGER_PATH=self.ledger)
        with mock.patch("builtins.print") as printed:
            self.assertEqual(G.main(env, ist(MON + timedelta(days=1), 3, 0)), 0)
        self.assertIn("Stop:", printed.call_args[0][0])
        with open(self.ledger, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        with mock.patch("builtins.print") as printed:
            self.assertEqual(G.main(env, ist(MON + timedelta(days=1), 3, 0)), 0)  # unreadable ledger: go
        self.assertIn("could not decide", printed.call_args[0][0])
        with mock.patch.object(G, "decide", side_effect=RuntimeError("boom")), mock.patch("builtins.print"):
            self.assertEqual(G.main(env, ist(MON, 10, 1)), 0)
        with open(out, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "go=false\ngo=true\ngo=true\n")
        with mock.patch("builtins.print"):
            self.assertEqual(G.main({}, ist(MON, 10, 1)), 0)  # no GITHUB_OUTPUT (a laptop): prints only

    def test_it_runs_with_the_standard_library_only(self):
        # As in the workflow: no pip install. Any third-party import (except tzdata, which Windows needs for zoneinfo
        # and Linux does not) fails, and the gate still answers. On Linux, zoneinfo asks sysconfig for TZPATH, which
        # loads the build-specific _sysconfigdata_* module; it ships with Python but is not in stdlib_module_names.
        script = (
            "import sys, importlib.abc\n"
            "class Block(importlib.abc.MetaPathFinder):\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        top = name.split('.')[0]\n"
            "        if (top in sys.stdlib_module_names or top in ('autopost', 'tzdata')\n"
            "                or top.startswith('_sysconfig')):\n"
            "            return None\n"
            "        raise ImportError('blocked: ' + name)\n"
            "sys.meta_path.insert(0, Block())\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from autopost import eventgate\n"
            "sys.exit(eventgate.main())\n"
        )
        self.save(full_days(MON - timedelta(days=3), MON))
        out = os.path.join(self.tmp.name, "out.txt")
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "TMP")}
        env.update(GITHUB_EVENT_NAME="workflow_dispatch", SCHEDULED_SLOT="none", GITHUB_OUTPUT=out, LEDGER_PATH=self.ledger)
        result = subprocess.run([sys.executable, "-I", "-B", "-c", script, str(ROOT)], capture_output=True, text=True,
                                env=env, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Go: No scheduled event", result.stdout)
        with open(out, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "go=true\n")


class GateAgreesWithThePostingJob(EventRunHarness):
    """Whenever the gate stops a late run, the posting job would have done nothing either: no note, no ledger write."""

    def gate(self, env, at):
        return G.decide(dict(os.environ, **env), at.astimezone(UTC), self.ledger_path)[0]

    def test_gate_stop_means_the_posting_job_does_nothing(self):
        scenarios = [
            ((("2026-12-12-1000-IST", L.PUBLISHED),), "30 13 * * *", datetime(2026, 12, 13, 5, 22, tzinfo=UTC)),  # missed
            ((("2026-12-12-1000-IST", L.PUBLISHED), ("2026-12-12-1400-IST", L.PUBLISHED), ("2026-12-12-1900-IST", L.PUBLISHED)),
             "30 13 * * *", datetime(2026, 12, 13, 5, 22, tzinfo=UTC)),  # nothing missed
            ((("2026-12-13-1900-IST", L.PUBLISHED),), "30 4 * * *", ist(MON, 11, 40)),  # late, window still open
            ((("2026-12-13-1900-IST", L.PUBLISHED),), "30 4 * * *", ist(MON, 12, 5)),  # late, am window closed: missed
        ]
        for seed, cron, at in scenarios:
            with self.subTest(cron=cron, at=at):
                if os.path.exists(self.ledger_path):
                    os.remove(self.ledger_path)
                self.notes.clear()
                self.seed(*seed)
                with open(self.payload_path, "w", encoding="utf-8") as fh:
                    json.dump({"schedule": cron}, fh)
                go = self.gate({"GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_PATH": self.payload_path}, at)
                before = self.ledger_bytes()
                self.assertEqual(self.cron_run(cron, at), 0)
                acted = bool(self.notes) or self.ledger_bytes() != before
                self.assertEqual(go, acted)
                self.assertEqual(self.executed, [])


class Watchdog(unittest.TestCase):
    @staticmethod
    def job(name, *steps):
        return {"name": name, "steps": [{"name": n, "status": "completed", "conclusion": c} for n, c in steps]}

    GATE_OK = ("gate", ("Set up job", "success"), ("Run actions/checkout@v4", "success"),
               ("Decide whether this run has anything to do", "success"))

    def test_a_queued_posting_job_replaced_by_a_newer_run_is_not_an_alert(self):
        for post in ([], [self.job("post")], [self.job("post", ("Set up job", "skipped"))]):
            jobs = [self.job(*self.GATE_OK)] + post
            alert, why, _ = A.watchdog_decision("cancelled", jobs)
            self.assertFalse(alert, post)
            self.assertIn("cancelled before it started", why)
            self.assertEqual(A._post_outcome(jobs), "skipped")

    def test_a_posting_job_that_failed_without_its_alert_still_alerts(self):
        jobs = [self.job(*self.GATE_OK), self.job("post", ("Set up job", "success"), ("Generate and publish post", "cancelled"))]
        alert, _, bad = A.watchdog_decision("timed_out", jobs)
        self.assertTrue(alert)
        self.assertEqual(bad, ["Generate and publish post"])
        handled = [self.job(*self.GATE_OK), self.job("post", ("Run tests", "failure"), (A.ALERT_STEP_NAME, "success"))]
        self.assertFalse(A.watchdog_decision("failure", handled)[0])

    def test_a_failed_gate_job_alerts(self):
        jobs = [self.job("gate", ("Set up job", "success"), ("Decide whether this run has anything to do", "failure")),
                self.job("post")]
        alert, why, bad = A.watchdog_decision("failure", jobs)
        self.assertTrue(alert)
        self.assertEqual(bad, ["Decide whether this run has anything to do"])
        self.assertEqual(A._post_outcome(jobs), "skipped")
        self.assertTrue(A.watchdog_decision("failure", [self.job("gate"), self.job("post")])[0])  # nothing started


class Workflow(unittest.TestCase):
    def job(self, name: str) -> str:
        start = WORKFLOW.index(f"\n  {name}:\n")
        nxt = [WORKFLOW.find(f"\n  {other}:\n", start + 1) for other in ("gate", "post")]
        ends = [n for n in nxt if n > start]
        return WORKFLOW[start:min(ends)] if ends else WORKFLOW[start:]

    def test_the_gate_runs_first_without_secrets_install_or_the_queue(self):
        gate = self.job("gate")
        self.assertLess(WORKFLOW.index("\n  gate:\n"), WORKFLOW.index("\n  post:\n"))
        self.assertNotIn("secrets.", gate)
        self.assertNotIn("concurrency", gate)
        self.assertNotIn("setup-python", gate)
        self.assertNotIn("pip ", gate)
        self.assertIn("permissions:\n      contents: read\n", gate)
        self.assertIn("timeout-minutes: 5", gate)
        self.assertIn("persist-credentials: false", gate)
        self.assertEqual(gate.count("continue-on-error: true"), 2)  # neither step can fail the job
        self.assertIn("run: python3 -m autopost.eventgate", gate)
        self.assertIn("go: ${{ steps.gate.outputs.go }}", gate)
        self.assertIn("DRY_RUN: ${{ inputs.dry_run }}", gate)

    def test_the_posting_job_waits_for_the_gate_and_holds_the_queue(self):
        post = self.job("post")
        self.assertIn("    needs: gate\n", post)
        self.assertIn("    if: needs.gate.outputs.go != 'false'\n", post)  # a missing answer means run
        self.assertIn("    concurrency:\n      group: autopost\n      cancel-in-progress: false\n", post)
        self.assertNotRegex(WORKFLOW, r"(?m)^concurrency:")  # no workflow-level queue: the gate stays outside it
        self.assertIn("exec python main.py", post)
        self.assertIn(A.ALERT_STEP_NAME, post)

    def test_the_watchdog_knows_the_gate_job_name(self):
        self.assertEqual(A.GATE_JOB, "gate")
        self.assertIn("\n  gate:\n", WORKFLOW)
        self.assertNotRegex(self.job("gate"), r"(?m)^    name:")  # the job's name stays its id, "gate"


if __name__ == "__main__":
    unittest.main()
