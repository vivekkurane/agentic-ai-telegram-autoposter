import json
import os
import re
import tempfile
import unittest

from autopost import ledger as L
from autopost import statefiles as S
from autopost.history import HISTORY_LIMIT


def post(headline, date="2026-12-10", slot="am", status="published", **extra):
    return {"date": date, "slot": slot, "pillar": "repos", "headline": headline, "urls": [], "status": status, **extra}


def slot(sid, status, updated="2026-12-10T10:05:00+05:30", **extra):
    return {"slot_id": sid, "date": sid[:10], "slot": "am", "status": status, "updated_at": updated, **extra}


class HistoryMergeTests(unittest.TestCase):
    def test_entries_added_on_both_sides_are_all_kept(self):
        base = [post("A", "2026-12-09")]
        theirs = base + [post("Recorded by hand", slot="manual")]
        ours = base + [post("Posted by this run", slot="mid")]
        merged = S.merge_history(theirs, ours)
        self.assertEqual([e["headline"] for e in merged], ["A", "Recorded by hand", "Posted by this run"])

    def test_nothing_is_duplicated_and_the_remote_copy_wins_for_the_same_post(self):
        theirs = [post("A", message_id=31)]
        ours = [post("A")]
        self.assertEqual(S.merge_history(theirs, ours), theirs)
        self.assertEqual(S.merge_history(theirs, theirs), theirs)

    def test_a_skipped_and_a_published_post_with_one_headline_are_different_entries(self):
        merged = S.merge_history([post("A", status="skipped")], [post("A")])
        self.assertEqual([e["status"] for e in merged], ["skipped", "published"])

    def test_days_stay_in_order_and_the_file_stays_trimmed(self):
        theirs = [post("new remote", "2026-12-11")]
        ours = [post("ours, the day before", "2026-12-10")]
        self.assertEqual([e["headline"] for e in S.merge_history(theirs, ours)], ["ours, the day before", "new remote"])
        many = [post(f"h{i}", f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}") for i in range(HISTORY_LIMIT + 10)]
        merged = S.merge_history(many, [post("latest", "2026-12-31")])
        self.assertEqual(len(merged), HISTORY_LIMIT)
        self.assertEqual(merged[-1]["headline"], "latest")

    def test_empty_sides(self):
        self.assertEqual(S.merge_history([], [post("A")]), [post("A")])
        self.assertEqual(S.merge_history([post("A")], []), [post("A")])


class LedgerMergeTests(unittest.TestCase):
    def test_records_of_both_sides_are_kept_in_slot_order(self):
        merged = S.merge_ledger([slot("2026-12-10-1400-IST", L.PUBLISHED)], [slot("2026-12-10-1000-IST", L.EXPIRED)])
        self.assertEqual([r["slot_id"] for r in merged], ["2026-12-10-1000-IST", "2026-12-10-1400-IST"])

    def test_the_record_that_got_further_wins_whichever_side_it_is_on(self):
        sid = "2026-12-10-1000-IST"
        done, started = slot(sid, L.PUBLISHED, message_id=31), slot(sid, L.STARTED, "2026-12-10T11:00:00+05:30")
        self.assertEqual(S.merge_ledger([done], [started]), [done])
        self.assertEqual(S.merge_ledger([started], [done]), [done])
        self.assertEqual(S.merge_ledger([slot(sid, L.MISSED)], [slot(sid, L.FAILED)])[0]["status"], L.FAILED)
        self.assertEqual(S.merge_ledger([slot(sid, L.EXPIRED)], [slot(sid, L.PUBLISHING)])[0]["status"], L.PUBLISHING)

    def test_at_the_same_stage_the_newer_record_wins(self):
        sid = "2026-12-10-1000-IST"
        old, new = slot(sid, L.FAILED, attempts=1), slot(sid, L.FAILED, "2026-12-10T10:45:00+05:30", attempts=2)
        self.assertEqual(S.merge_ledger([old], [new])[0]["attempts"], 2)
        self.assertEqual(S.merge_ledger([new], [old])[0]["attempts"], 2)


class CsvMergeTests(unittest.TestCase):
    HEADER = "timestamp,date,slot,pillar,subscribers"

    def test_rows_of_both_logs_are_kept_once_in_time_order(self):
        a = "2026-12-10T09:54+05:30,2026-12-10,am,repos,6"
        b = "2026-12-10T12:52+05:30,2026-12-10,mid,workflows,68"
        c = "2026-12-10T19:02+05:30,2026-12-10,pm,interview,70"
        merged = S.merge_csv(f"{self.HEADER}\n{a}\n{c}\n", f"{self.HEADER}\n{a}\n{b}\n")
        self.assertEqual(merged, f"{self.HEADER}\n{a}\n{b}\n{c}\n")

    def test_one_side_missing(self):
        text = f"{self.HEADER}\n2026-12-10T09:54+05:30,2026-12-10,am,repos,6\n"
        self.assertEqual(S.merge_csv("", text), text)
        self.assertEqual(S.merge_csv(text, ""), text)
        self.assertEqual(S.merge_csv("", ""), "")


class MergeWithTests(unittest.TestCase):
    def test_the_local_files_become_the_merge_with_the_remote_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            ours_history = [post("A", "2026-12-09"), post("Posted by this run")]
            with open(os.path.join(tmp, S.HISTORY_FILE), "w", encoding="utf-8") as fh:
                json.dump(ours_history, fh)
            with open(os.path.join(tmp, S.LEDGER_FILE), "w", encoding="utf-8") as fh:
                json.dump([slot("2026-12-10-1000-IST", L.PUBLISHED)], fh)
            remote = {
                S.HISTORY_FILE: json.dumps([post("A", "2026-12-09"), post("Recorded by hand", slot="manual")]),
                S.SUBSCRIBERS_FILE: "timestamp,date,slot,pillar,subscribers\n2026-12-10T09:54+05:30,2026-12-10,am,repos,6\n",
            }
            changed = S.merge_with("FETCH_HEAD", tmp, remote=lambda ref, name: remote.get(name, ""))
            self.assertEqual(sorted(changed), sorted([S.HISTORY_FILE, S.LEDGER_FILE, S.SUBSCRIBERS_FILE]))
            with open(os.path.join(tmp, S.HISTORY_FILE), encoding="utf-8") as fh:
                self.assertEqual([e["headline"] for e in json.load(fh)], ["A", "Recorded by hand", "Posted by this run"])
            with open(os.path.join(tmp, S.SUBSCRIBERS_FILE), encoding="utf-8") as fh:
                self.assertIn("repos,6", fh.read())
            # A second pass changes nothing: the step can be repeated after a rejected push.
            again = {}
            for name in changed:
                with open(os.path.join(tmp, name), encoding="utf-8") as fh:
                    again[name] = fh.read()
            self.assertEqual(S.merge_with("FETCH_HEAD", tmp, remote=lambda ref, name: again.get(name, "")), [])

    def test_a_broken_remote_file_stops_the_merge_instead_of_being_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, S.HISTORY_FILE), "w", encoding="utf-8") as fh:
                json.dump([post("A")], fh)
            with self.assertRaises(ValueError):
                S.merge_with("FETCH_HEAD", tmp, remote=lambda ref, name: "{broken" if name == S.HISTORY_FILE else "")

    def test_the_merged_history_is_written_the_way_the_bot_saves_it(self):
        from autopost.history import save_history

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, S.HISTORY_FILE)
            save_history(path, [post("A"), post("Ünïcode ✓", slot="mid")])
            with open(path, encoding="utf-8") as fh:
                saved = fh.read()
            self.assertEqual(S.merged_text(S.HISTORY_FILE, saved, saved), saved)  # no noise in the commit


class WorkflowTests(unittest.TestCase):
    """Cheap text checks on the workflow file, so a later edit cannot quietly undo the reliability rules."""

    @classmethod
    def setUpClass(cls):
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".github", "workflows", "autopost.yml")
        with open(path, encoding="utf-8") as fh:
            cls.text = fh.read()

    def test_no_cron_runs_at_minute_zero_and_every_slot_has_a_backup(self):
        crons = re.findall(r'cron: "(\d+) (\d+) \* \* \*"', self.text)
        self.assertEqual(len(crons), 6)
        self.assertTrue(all(minute != "0" for minute, _ in crons))
        self.assertEqual({(int(h), int(m)) for m, h in crons}, {(4, 30), (8, 30), (13, 30), (5, 10), (9, 10), (14, 10)})

    def test_the_state_is_saved_even_when_the_run_failed(self):
        save = self.text[self.text.index("- name: Save history, ledger and subscriber log"):]
        self.assertIn("if: always()", save[:300])
        self.assertIn("for file in history.json ledger.json subscribers.csv", save)
        self.assertIn("python -m autopost.statefiles FETCH_HEAD", save)
        self.assertNotIn("pull --rebase", self.text)

    def test_failures_and_cancellations_reach_the_admin(self):
        # Detailed checks of the alert step live in tests/test_runalert.py.
        self.assertIn("- name: Tell the admin when the run failed or was cancelled\n        ", self.text)
        self.assertIn("if: failure() || cancelled()", self.text)

    def test_the_checkout_reads_the_branch_tip_when_the_job_starts(self):
        # Without a ref, actions/checkout uses the commit from when the run was queued. A run that waited behind
        # another one would then miss that run's saved ledger and could offer the same slot again.
        # P1.2c: two checkouts (the gate job's and the posting job's); both read the branch tip.
        checkouts = re.findall(r"- uses: actions/checkout@\S+\n((?:[ \t]+.*\n)*)", self.text)
        self.assertEqual(len(checkouts), 2)
        for checkout in checkouts:
            self.assertRegex(checkout, r"(?m)^\s+with:\s*$")
            self.assertRegex(checkout, r"(?m)^\s+ref: \$\{\{ github\.ref_name \}\}\s*$")
            self.assertNotRegex(checkout, r"github\.sha")

    def test_the_cron_that_triggered_the_run_is_logged_right_after_checkout(self):
        start = self.text.index("- name: Show what triggered this run")
        step = self.text[start:self.text.index("- uses:", start)]
        self.assertIn("CRON: ${{ github.event.schedule }}", step)
        self.assertIn('echo "Cron: ', step)
        self.assertNotIn("secrets.", step)
        self.assertLess(self.text.index("actions/checkout"), start)
        self.assertLess(start, self.text.index("- name: Generate and publish post"))

    def test_approval_stays_on_by_default_and_runs_do_not_overlap(self):
        self.assertIn("REQUIRE_APPROVAL: ${{ vars.REQUIRE_APPROVAL || 'true' }}", self.text)
        self.assertIn("cancel-in-progress: false", self.text)
        self.assertIn("FORCE_EXTRA: ${{ inputs.extra_post }}", self.text)


if __name__ == "__main__":
    unittest.main()
