"""P1.2c Option B: the external scheduler's source (scheduler/). Static checks, plus its Node tests when Node exists.

The Worker is never deployed or called from here, and no network is used: its Node tests fake every request. On CI
(the posting workflow's test step, where CI=true) the Node tests run only when SCHEDULER_NODE_TESTS=1, so a change of
Node on the runner image can never block a post; the static checks always run.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autopost import eventslot as E
from autopost.pillars import IST, SLOT_TIME

ROOT = Path(__file__).resolve().parent.parent
FOLDER = ROOT / "scheduler"
ENTRY = (FOLDER / "worker.js").read_text(encoding="utf-8")
WORKER = (FOLDER / "lib.js").read_text(encoding="utf-8")
WRANGLER = (FOLDER / "wrangler.toml").read_text(encoding="utf-8")
README = (FOLDER / "README.md").read_text(encoding="utf-8")
NODE = shutil.which("node")
ON_CI = os.environ.get("CI", "").strip().lower() == "true" and os.environ.get("SCHEDULER_NODE_TESTS", "").strip() != "1"


def _wrangler_cron() -> str:
    match = re.search(r'^crons = \["([^"]+)"\]$', WRANGLER, re.M)
    assert match, "no crons line"
    return match.group(1)


class Times(unittest.TestCase):
    def test_the_worker_fires_at_each_slot_and_fifteen_minutes_later(self):
        cron = _wrangler_cron()
        self.assertIn(f'export const CRON = "{cron}";', WORKER)
        minutes, hours = cron.split()[:2]
        fired = {(int(h), int(m)) for h in hours.split(",") for m in minutes.split(",")}
        expected = set()
        for hour, minute in SLOT_TIME.values():
            utc = datetime(2026, 1, 1, hour, minute, tzinfo=IST).astimezone(timezone.utc)
            expected |= {(utc.hour, utc.minute), ((utc + timedelta(minutes=15)).hour, (utc + timedelta(minutes=15)).minute)}
        self.assertEqual(fired, expected)
        self.assertIn("export const SLOT_BY_UTC_HOUR = { 4: \"am\", 8: \"mid\", 13: \"pm\" };", WORKER)

    def test_every_dispatch_and_its_retry_is_accepted_by_eventslot_even_after_a_short_queue(self):
        for hour, minute in SLOT_TIME.values():
            for slot, (h, m) in SLOT_TIME.items():
                if (h, m) != (hour, minute):
                    continue
                for delay in (timedelta(0), timedelta(minutes=15), timedelta(minutes=15 + 60)):  # retry behind a 60-min wait
                    now = datetime(2026, 12, 14, hour, minute, tzinfo=IST) + delay + timedelta(minutes=2)
                    self.assertTrue(E.for_external(slot, now).accepted, (slot, delay))


class SafeDefaults(unittest.TestCase):
    def test_dry_run_until_live_and_no_secret_in_the_config(self):
        self.assertRegex(WRANGLER, r'(?m)^LIVE = "(true|false)"$')  # "true" only after a successful dry-run day
        self.assertIn('DRY_RUN_RETRY = "false"', WRANGLER)
        self.assertNotRegex(WRANGLER, r"(?i)token\s*=|ghp_|github_pat_")
        self.assertIn("workers_dev = false", WRANGLER)
        self.assertIn('return String(env.LIVE ?? "").trim() === "true";', WORKER)

    def test_the_worker_has_no_fetch_handler_and_logs_no_headers(self):
        for source in (ENTRY, WORKER):
            self.assertNotRegex(source, r"async fetch\s*\(|fetch\s*:\s*async")
        self.assertEqual(re.findall(r"^export\s+\S+", ENTRY, re.M), ["export default"])  # the entry exports only the handler
        self.assertIn('main = "worker.js"', WRANGLER)
        for line in WORKER.splitlines():
            if re.search(r"\blog\(|console\.", line):
                self.assertNotRegex(line, r"token\b(?!\")|headers|Authorization|Bearer|request\.body", line)

    def test_local_wrangler_files_are_ignored(self):
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        for entry in ("scheduler/.wrangler/", "scheduler/.dev.vars", "scheduler/node_modules/"):
            self.assertIn(entry, ignored)

    def test_the_docs_cover_the_token_rotation_and_rollback(self):
        for text in ("Expiration: **90 days**", "Actions: Read and write", "Only select repositories",
                     "wrangler secret put GH_DISPATCH_TOKEN", "## Token rotation", "## Rollback", "Revoke the old token",
                     "LIVE = \"true\""):
            self.assertIn(text, README)


@unittest.skipIf(NODE is None, "Node is not installed")
@unittest.skipIf(ON_CI, "Node tests are opt-in on CI (SCHEDULER_NODE_TESTS=1): they must never block the posting workflow")
class NodeTests(unittest.TestCase):
    def test_the_worker_node_tests_pass(self):
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE")}
        result = subprocess.run([NODE, "--test"], cwd=FOLDER, capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(result.returncode, 0, result.stdout[-3000:] + result.stderr[-2000:])
        self.assertRegex(result.stdout, r"# pass [1-9]")
        self.assertIn("# fail 0", result.stdout)


if __name__ == "__main__":
    unittest.main()
