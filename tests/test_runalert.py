import ast
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest import mock
from urllib.parse import parse_qs

import main
from autopost import redact as R
from autopost import runalert as A

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN = "123456789:AAH-fake_token_value_for_tests_only_xyz"
CHAT = "987654321"
URL = "https://github.com/o/r/actions/runs/555"


def outcomes(**changes):
    base = {"checkout": "success", "trigger": "success", "python": "success", "install": "success", "tests": "success",
            "post": "success", "save": "success"}
    base.update(changes)
    return base


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def http_error(code, body=b""):
    return urllib.error.HTTPError(f"https://api.telegram.org/bot{TOKEN}/sendMessage", code, "error", {}, io.BytesIO(body))


class Opener:
    """Records what would be sent to Telegram instead of sending it. `errors` are raised one per call, in order."""

    def __init__(self, reply=b'{"ok": true}', error=None, errors=()):
        self.reply, self.errors, self.requests = reply, list(errors) or ([error] if error else []), []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if self.errors:
            raise self.errors.pop(0)
        return FakeResponse(self.reply)

    def text(self, index=-1):
        return parse_qs(self.requests[index].data.decode())["text"][0]


def no_sleep(seconds):
    raise AssertionError("did not expect a wait")


def _imports(name):
    """Top-level modules a file in autopost/ imports (and no relative imports)."""
    with open(os.path.join(ROOT, "autopost", name), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    assert not any(isinstance(node, ast.ImportFrom) and node.level for node in ast.walk(tree)), "relative import"
    modules = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    return modules | {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}


class RedactionTests(unittest.TestCase):
    def test_exact_secret_values_are_removed(self):
        env = {"TELEGRAM_BOT_TOKEN": TOKEN, "ADMIN_CHAT_ID": CHAT, "SECRET_ANTHROPIC": "plain-value-123", "SECRET_EMPTY": "",
               "GITHUB_TOKEN": "gh-actions-token-1", "OTHER": "visible"}
        text = R.redact(f"token {TOKEN} chat {CHAT} key plain-value-123 gh gh-actions-token-1 other visible", R.env_secrets(env))
        for value in (TOKEN, CHAT, "plain-value-123", "gh-actions-token-1"):
            self.assertNotIn(value, text)
        self.assertIn("visible", text)

    def test_known_secret_shapes_are_removed_even_without_the_value(self):
        text = R.redact(
            "url https://api.telegram.org/bot999999999:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123/sendMessage "
            "anthropic sk-ant-api03-abcdefghijk tavily tvly-abcdefghijkl gh ghp_abcdefghijklmnopqrstuvwx "
            "api_key=hunter2 Authorization: Bearer"
        )
        for leaked in ("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123", "sk-ant-api03", "tvly-abcdefghijkl", "ghp_abcdef", "hunter2"):
            self.assertNotIn(leaked, text)

    def test_a_bot_token_right_after_bot_in_a_path_is_caught(self):  # L1
        text = R.redact("Max retries exceeded with url: /bot999999999:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123/getUpdates")
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123", text)
        self.assertIn("/bot[redacted bot token]/getUpdates", text)

    def test_short_values_are_not_used_for_redaction(self):
        self.assertEqual(R.env_secrets({"ADMIN_CHAT_ID": "1", "SECRET_X": "ab"}), [])

    def test_the_redaction_module_needs_nothing_outside_the_standard_library(self):
        self.assertTrue(_imports("redact.py") <= set(sys.stdlib_module_names) | {"__future__"})


class DecisionTests(unittest.TestCase):
    def test_without_a_marker_every_failure_alerts(self):
        for step in ("install", "tests", "post", "save", "checkout", "trigger"):
            self.assertTrue(A.should_alert(outcomes(**{step: "failure"}), False)[0], step)

    def test_a_posting_failure_main_py_already_reported_is_not_repeated(self):
        alert, why = A.should_alert(outcomes(post="failure"), True)
        self.assertFalse(alert)
        self.assertIn("already", why)

    def test_a_save_failure_after_a_reported_posting_failure_still_alerts(self):
        alert, why = A.should_alert(outcomes(post="failure", save="failure"), True)
        self.assertTrue(alert)
        self.assertIn("save", why)

    def test_a_cancelled_run_alerts_even_with_a_marker(self):
        self.assertTrue(A.should_alert(outcomes(post="cancelled"), True, "cancelled")[0])


class DetailsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, step, text):
        with open(os.path.join(self.tmp.name, f"{step}.log"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_test_failures_are_named(self):
        self.write("tests", "test_a ... ok\ntest_b ... FAIL\n" + "noise\n" * 50
                   + "FAIL: test_b (tests.test_x.T.test_b)\nTraceback (most recent call last):\nRan 419 tests in 25s\nFAILED (failures=1)\n")
        text = A.details("tests", self.tmp.name)
        self.assertIn("FAIL: test_b (tests.test_x.T.test_b)", text)
        self.assertIn("FAILED (failures=1)", text)
        self.assertNotIn("noise", text)

    def test_install_errors_are_picked_out(self):
        self.write("install", "Collecting x\n" * 30 + "ERROR: Could not find a version that satisfies the requirement nope==9\n")
        self.assertIn("ERROR: Could not find a version", A.details("install", self.tmp.name))

    def test_error_lines_mentioning_echo_are_kept(self):  # L3
        self.write("save", "ok\nERROR: echo server refused the push\n")
        self.assertIn("echo server refused", A.details("save", self.tmp.name))

    def test_without_error_lines_the_last_lines_are_used_and_capped(self):
        self.write("post", "".join(f"line {i}\n" for i in range(40)))
        text = A.details("post", self.tmp.name)
        self.assertEqual(text.splitlines(), [f"line {i}" for i in range(30, 40)])
        self.assertLessEqual(len(text), A.MAX_DETAIL_CHARS)

    def test_tail_mode_gives_the_last_lines_even_with_errors_earlier(self):  # L6
        self.write("post", "ERROR early problem\n" + "".join(f"waiting {i}\n" for i in range(12)))
        self.assertEqual(A.details("post", self.tmp.name, tail=True).splitlines()[-1], "waiting 11")

    def test_a_secret_cut_by_the_length_limit_leaves_no_fragment(self):  # M2
        secret = "S3CRETVALUE-" * 20  # 240 characters
        # The secret sits where the 1200-character cut falls: without redacting first, its tail would survive.
        filler = ("ERROR " + "x" * 130 + "\n") * 8
        self.write("post", f"ERROR key {secret}\n" + filler)
        self.assertIn("S3CRETVALUE", A.details("post", self.tmp.name))  # the case is real: the cut falls inside it
        self.assertNotIn("S3CRETVALUE", A.details("post", self.tmp.name, [secret]))

    def test_a_missing_log_gives_no_details(self):
        self.assertEqual(A.details("tests", "/nowhere"), "")
        self.assertEqual(A.details("tests", ""), "")


class LedgerNoteTests(unittest.TestCase):
    def note(self, records, run_id="555", dry=False, post="failure"):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(records, fh)
            return A.ledger_note(path, run_id, dry, post)

    def test_a_published_post_is_called_out(self):
        text = self.note([{"slot_id": "S1", "status": "published", "run_id": "555", "message_id": 40}, {"slot_id": "S0", "status": "published", "run_id": "1"}])
        self.assertIn("S1: the post WAS published (message 40)", text)
        self.assertIn("Skip any second draft", text)
        self.assertNotIn("S0", text)

    def test_an_unclear_send_and_other_states(self):
        self.assertIn("may or may not be in the channel", self.note([{"slot_id": "S1", "status": "publishing", "run_id": "555"}]))
        self.assertIn("awaiting_approval, nothing was published", self.note([{"slot_id": "S1", "status": "awaiting_approval", "run_id": "555"}]))

    def test_an_unsaved_ledger_warns_that_the_slot_will_be_offered_again(self):
        publishing = [{"slot_id": "S1", "status": "publishing", "run_id": "555"}]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(publishing + [{"slot_id": "S2", "status": "published", "run_id": "555", "message_id": 9}], fh)
            unsaved = A.ledger_note(path, "555", post_outcome="cancelled", save_failed=True)
            saved = A.ledger_note(path, "555", post_outcome="cancelled", save_failed=False)
        self.assertIn("may or may not be in the channel." + " Check the channel before running this slot again." + A.NOT_SAVED, unsaved)
        self.assertIn("S2: the post WAS published (message 9). Skip any second draft for this slot. The ledger was not saved, "
                      "so the next run will offer this slot again.", unsaved)
        self.assertNotIn("not saved", saved)  # once on GitHub, the next run refuses the slot by itself
        self.assertIn("a later run will offer this slot again", A.NO_RECORD)

    def test_nothing_published_is_said_only_when_certain(self):  # M4
        self.assertEqual(self.note([], post="skipped"), A.NOT_RUN)
        self.assertEqual(self.note([], post=""), A.NOT_RUN)
        for post in ("failure", "success", "cancelled", None):  # the posting step ran (or nobody knows): no record is no proof
            text = self.note([], post=post)
            self.assertEqual(text, A.NO_RECORD, post)
            self.assertNotIn("nothing was published", text)

    def test_dry_run_and_unreadable_ledger(self):
        self.assertIn("Dry run", self.note([], dry=True))
        self.assertEqual(A.ledger_note("/nowhere/ledger.json", "555", post_outcome="failure"), A.NO_RECORD)
        self.assertEqual(A.ledger_note("/nowhere/ledger.json", "555", post_outcome="skipped"), A.NOT_RUN)


class MessageTests(unittest.TestCase):
    def test_a_failed_run_names_the_step_details_and_link(self):
        text = A.build_message(status="failure", trigger="scheduled run (cron 30 13 * * *)", outcomes=outcomes(tests="failure", post="skipped"),
                               detail="FAIL: test_b", note=A.NOT_RUN, run_url=URL)
        self.assertTrue(text.startswith("⚠️ Autopost run FAILED (scheduled run (cron 30 13 * * *))"))
        self.assertIn("Failed step: Run tests", text)
        self.assertIn("tests failure", text)
        self.assertIn("post skipped", text)
        self.assertIn("Details:\nFAIL: test_b", text)
        self.assertIn(f"Run: {URL}", text)

    def test_a_cancelled_run_says_where_it_stopped(self):
        text = A.build_message(status="cancelled", trigger="manual run", outcomes=outcomes(post="cancelled", save="success"), detail="", note="", run_url=URL)
        self.assertIn("CANCELLED", text)
        self.assertIn("Stopped during: Generate and publish post", text)

    def test_an_unnamed_failure_still_says_so(self):  # L2
        text = A.build_message(status="failure", trigger="manual run", outcomes=outcomes(), detail="", note="", run_url=URL)
        self.assertIn("Failed step: not identified (see the run)", text)
        self.assertIn("Failed step: Show what triggered this run",
                      A.build_message(status="failure", trigger="run", outcomes=outcomes(trigger="failure"), detail="", note="", run_url=""))

    def test_a_posting_failure_already_reported_is_marked_as_such(self):  # L4
        text = A.build_message(status="failure", trigger="run", outcomes=outcomes(post="failure", save="failure"),
                               detail="", note="", run_url="", already_reported=True)
        self.assertIn("Failed step: Generate and publish post (already reported in its own alert), Save history", text)

    def test_secrets_never_reach_the_message_and_it_stays_short(self):
        text = A.build_message(status="failure", trigger="manual run", outcomes=outcomes(post="failure"),
                               detail=f"boom {TOKEN} {CHAT} " + "x" * 5000, note="", run_url=URL, secrets=[TOKEN, CHAT])
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(CHAT, text)
        self.assertLessEqual(len(text), A.MAX_MESSAGE_CHARS)

    def test_trigger_text(self):
        self.assertEqual(A.trigger_text({"RUN_EVENT": "schedule", "CRON": "10 14 * * *"}), "scheduled run (cron 10 14 * * *)")
        self.assertEqual(A.trigger_text({"RUN_EVENT": "workflow_dispatch", "DRY_RUN": "true"}), "manual run, dry run")
        self.assertEqual(A.trigger_text({"RUN_EVENT": "workflow_dispatch", "DRY_RUN": "false"}), "manual run")


class SendTests(unittest.TestCase):
    def send(self, opener, sleep=no_sleep):
        with redirect_stdout(io.StringIO()) as out:
            ok = A.send(TOKEN, CHAT, "hello", opener, secrets=[TOKEN, CHAT], sleep=sleep)
        return ok, out.getvalue()

    def test_sends_plain_text_to_the_admin(self):
        opener = Opener()
        ok, out = self.send(opener)
        self.assertTrue(ok)
        self.assertEqual(opener.text(), "hello")
        self.assertNotIn("parse_mode", opener.requests[0].data.decode())
        self.assertEqual(out.strip(), "Telegram alert sent.")

    def test_errors_print_only_a_short_status_never_the_token(self):
        for error in (http_error(400, f'{{"ok": false, "error_code": 400, "description": "Bad Request: chat {CHAT} not found"}}'.encode()),
                      urllib.error.URLError(f"connect to api.telegram.org/bot{TOKEN} failed"), TimeoutError("timed out")):
            opener = Opener(error=error)
            ok, out = self.send(opener)
            self.assertFalse(ok)
            self.assertEqual(len(opener.requests), 1)  # no retry: 400 is final, and a timeout may have delivered it
            self.assertNotIn(TOKEN, out)
            self.assertNotIn(CHAT, out)
            self.assertTrue(out.startswith("Telegram alert failed: "), out)

    def test_telegrams_reason_is_printed(self):  # L7
        _, out = self.send(Opener(error=http_error(403, b'{"ok": false, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}')))
        self.assertIn("HTTP 403 (403: Forbidden: bot was blocked by the user)", out)
        ok, out = self.send(Opener(reply=b'{"ok": false, "error_code": 400, "description": "Bad Request: chat not found"}'))
        self.assertFalse(ok)
        self.assertIn("not accepted: 400: Bad Request: chat not found", out)

    def test_a_rate_limit_is_retried_once_after_the_wait_telegram_asks_for(self):  # L5
        waits = []
        opener = Opener(errors=[http_error(429, b'{"ok": false, "error_code": 429, "parameters": {"retry_after": 7}}')])
        ok, out = self.send(opener, waits.append)
        self.assertTrue(ok)
        self.assertEqual((len(opener.requests), waits), (2, [7]))
        self.assertIn("Retrying once in 7 s.", out)

    def test_the_wait_is_capped_and_there_is_only_one_retry(self):  # L5
        waits = []
        busy = b'{"ok": false, "error_code": 429, "parameters": {"retry_after": 600}}'
        opener = Opener(errors=[http_error(429, busy), http_error(429, busy), http_error(429, busy)])
        ok, _ = self.send(opener, waits.append)
        self.assertFalse(ok)
        self.assertEqual((len(opener.requests), waits), (2, [A.MAX_RETRY_WAIT]))

    def test_a_server_error_is_retried_once(self):  # L5
        waits = []
        opener = Opener(errors=[http_error(502), http_error(502)])
        ok, _ = self.send(opener, waits.append)
        self.assertFalse(ok)
        self.assertEqual((len(opener.requests), waits), (2, [A.SERVER_ERROR_WAIT]))


class InRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.marker = os.path.join(self.tmp.name, "autopost-alert-sent")
        self.env = {
            "TELEGRAM_BOT_TOKEN": TOKEN, "ADMIN_CHAT_ID": CHAT, "SECRET_ANTHROPIC": "sk-ant-api03-realvalue", "JOB_STATUS": "failure",
            "RUN_EVENT": "schedule", "CRON": "30 13 * * *", "ALERT_LOG_DIR": self.tmp.name, A.MARKER_ENV: self.marker,
            "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "555",
            "LEDGER_PATH": os.path.join(self.tmp.name, "ledger.json"),
        }
        self.set_outcomes(outcomes())

    def set_outcomes(self, values):
        for step, outcome in values.items():
            self.env[f"OUTCOME_{step.upper()}"] = outcome

    def log(self, step, text):
        with open(os.path.join(self.tmp.name, f"{step}.log"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def run_alert(self, opener=None):
        opener = opener or Opener()
        with redirect_stdout(io.StringIO()) as out:
            code = A.in_run(self.env, opener, sleep=no_sleep)
        return code, opener, out.getvalue()

    def test_an_install_failure_is_reported_with_its_error(self):
        self.set_outcomes(outcomes(install="failure", tests="skipped", post="skipped"))
        self.log("install", "ERROR: No matching distribution found for resvg-py>=99\n")
        code, opener, out = self.run_alert()
        self.assertEqual(code, 0)
        text = opener.text()
        self.assertIn("Failed step: Install dependencies", text)
        self.assertIn("No matching distribution", text)
        self.assertIn("scheduled run (cron 30 13 * * *)", text)
        self.assertIn(A.NOT_RUN, text)
        self.assertIn(URL, text)
        self.assertNotIn(TOKEN, text + out)
        self.assertNotIn(CHAT, text + out)

    def test_a_test_failure_is_reported(self):
        self.set_outcomes(outcomes(tests="failure", post="skipped"))
        self.log("tests", "FAIL: test_x (tests.test_y.Z.test_x)\nFAILED (failures=1)\n")
        _, opener, _ = self.run_alert()
        self.assertIn("FAIL: test_x", opener.text())

    def test_one_alert_per_failure_when_main_py_already_reported_it(self):
        self.set_outcomes(outcomes(post="failure"))
        with open(self.marker, "w", encoding="utf-8") as fh:
            fh.write("No unseen research results found.\n")
        code, opener, out = self.run_alert()
        self.assertEqual((code, opener.requests), (0, []))
        self.assertIn("Alert needed: no", out)

    def test_a_config_error_in_the_posting_step_is_reported(self):
        # main.py exits with code 2 without alerting (no marker): this step must say why.
        self.set_outcomes(outcomes(post="failure"))
        self.log("post", "2026-12-10 10:00:00,000 ERROR Missing required environment variables: ANTHROPIC_API_KEY\n")
        _, opener, _ = self.run_alert()
        text = opener.text()
        self.assertIn("Missing required environment variables: ANTHROPIC_API_KEY", text)
        self.assertIn(A.NO_RECORD, text)  # the posting step ran: no claim that nothing was published

    def test_a_save_failure_after_a_publish_warns_about_a_second_draft(self):
        self.set_outcomes(outcomes(save="failure"))
        with open(self.env["LEDGER_PATH"], "w", encoding="utf-8") as fh:
            json.dump([{"slot_id": "2026-12-10-1900-IST", "status": "published", "run_id": "555", "message_id": 41}], fh)
        _, opener, _ = self.run_alert()
        text = opener.text()
        self.assertIn("Failed step: Save history, ledger and subscriber log", text)
        self.assertIn("the post WAS published (message 41)", text)

    def test_a_cancel_during_the_send_with_a_failed_save_warns_about_the_next_draft(self):
        self.env["JOB_STATUS"] = "cancelled"
        self.set_outcomes(outcomes(post="cancelled", save="failure"))
        with open(self.env["LEDGER_PATH"], "w", encoding="utf-8") as fh:
            json.dump([{"slot_id": "2026-12-10-1900-IST", "status": "publishing", "run_id": "555"}], fh)
        _, opener, _ = self.run_alert()
        text = opener.text()
        self.assertIn("Slot 2026-12-10-1900-IST: the post may or may not be in the channel.", text)
        self.assertIn(A.NOT_SAVED.strip(), text)
        self.set_outcomes(outcomes(post="cancelled", save="success"))  # saved: the next run refuses the slot itself
        _, opener, _ = self.run_alert()
        self.assertNotIn("not saved", opener.text())

    def test_a_save_failure_after_a_reported_posting_failure_quotes_only_the_save(self):  # L4
        self.set_outcomes(outcomes(post="failure", save="failure"))
        with open(self.marker, "w", encoding="utf-8") as fh:
            fh.write("reason\n")
        self.log("post", "ERROR the posting problem\n")
        self.log("save", "::error::Could not save the history, ledger and subscriber log\n")
        _, opener, _ = self.run_alert()
        text = opener.text()
        self.assertIn("(already reported in its own alert)", text)
        self.assertIn("Could not save", text)
        self.assertNotIn("the posting problem", text)

    def test_a_cancelled_run_is_reported_with_its_last_lines(self):  # L6
        self.env["JOB_STATUS"] = "cancelled"
        self.set_outcomes(outcomes(post="cancelled"))
        self.log("post", "INFO Draft sent to the admin\nINFO Waiting for approval\nWARNING Run cancelled (SIGINT). Nothing was published.\n")
        _, opener, _ = self.run_alert()
        text = opener.text()
        self.assertIn("Autopost run CANCELLED", text)
        self.assertIn("Stopped during: Generate and publish post", text)
        self.assertIn("Run cancelled (SIGINT)", text)

    def test_a_secret_in_a_log_line_is_blanked(self):
        self.set_outcomes(outcomes(post="failure"))
        self.log("post", "ERROR request failed with key sk-ant-api03-realvalue\n")
        _, opener, _ = self.run_alert()
        self.assertNotIn("sk-ant-api03-realvalue", opener.text())

    def test_a_failed_send_fails_the_step_so_the_watchdog_tries(self):
        self.set_outcomes(outcomes(tests="failure"))
        code, _, _ = self.run_alert(Opener(error=urllib.error.URLError("down")))
        self.assertEqual(code, 1)

    def test_without_telegram_details_nothing_is_sent(self):
        self.set_outcomes(outcomes(tests="failure"))
        self.env["TELEGRAM_BOT_TOKEN"] = ""
        code, opener, out = self.run_alert()
        self.assertEqual((code, opener.requests), (0, []))
        self.assertIn("cannot alert", out)


class WatchdogTests(unittest.TestCase):
    def jobs(self, *steps):
        return [{"steps": [{"name": name, "status": "completed", "conclusion": conclusion} for name, conclusion in steps]}]

    def test_decisions(self):
        handled = self.jobs(("Set up job", "success"), ("Run tests", "failure"), (A.ALERT_STEP_NAME, "success"))
        self.assertFalse(A.watchdog_decision("failure", handled)[0])
        self.assertFalse(A.watchdog_decision("success", None)[0])
        lost = self.jobs(("Set up job", "success"), ("Generate and publish post", "cancelled"))
        alert, why, bad = A.watchdog_decision("timed_out", lost)
        self.assertTrue(alert)
        self.assertEqual(bad, ["Generate and publish post"])
        failed_alert = self.jobs(("Set up job", "success"), ("Run tests", "failure"), (A.ALERT_STEP_NAME, "failure"))
        self.assertEqual(A.watchdog_decision("failure", failed_alert)[2], ["Run tests"])
        self.assertTrue(A.watchdog_decision("failure", None)[0])  # steps unreadable: alert rather than stay silent

    def test_only_a_cancelled_run_that_never_started_is_harmless(self):  # M1
        self.assertFalse(A.watchdog_decision("cancelled", [])[0])  # a queued run replaced by a newer one
        self.assertFalse(A.watchdog_decision("cancelled", self.jobs(("Set up job", "skipped")))[0])
        for conclusion in ("startup_failure", "failure", "timed_out"):
            alert, why, _ = A.watchdog_decision(conclusion, [])
            self.assertTrue(alert, conclusion)
            self.assertIn("before any step started", why)
        self.assertTrue(A.watchdog_decision("failure", self.jobs(("Set up job", "skipped")))[0])

    def test_a_failed_checkout_is_left_to_the_watchdog(self):  # M6
        jobs = self.jobs(("Set up job", "success"), ("Run actions/checkout@v4", "failure"), ("Show what triggered this run", "skipped"),
                         ("Generate and publish post", "skipped"), ("Save history, ledger and subscriber log", "failure"),
                         (A.ALERT_STEP_NAME, "failure"))  # the alert step cannot import autopost without the code
        alert, _, bad = A.watchdog_decision("failure", jobs)
        self.assertTrue(alert)
        self.assertEqual(bad, ["Run actions/checkout@v4", "Save history, ledger and subscriber log"])
        self.assertEqual(A._post_outcome(jobs), "skipped")

    def env(self, tmp, conclusion="timed_out"):
        return {
            "TELEGRAM_BOT_TOKEN": TOKEN, "ADMIN_CHAT_ID": CHAT, "CONCLUSION": conclusion, "RUN_ID": "555", "RUN_URL": URL,
            "RUN_EVENT": "schedule", "LEDGER_PATH": os.path.join(tmp, "ledger.json"), "GITHUB_TOKEN": "ghs_" + "a" * 36,
        }

    def watch(self, env, jobs, opener):
        fetch = jobs if callable(jobs) else (lambda e: jobs)
        with redirect_stdout(io.StringIO()) as out:
            code = A.watchdog(env, fetch=fetch, opener=opener, sleep=no_sleep)
        return code, out.getvalue()

    def test_a_run_that_died_is_reported_once_with_its_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = self.jobs(("Set up job", "success"), ("Generate and publish post", "cancelled"))
            opener = Opener()
            code, out = self.watch(self.env(tmp), jobs, opener)
            text = opener.text()
        self.assertEqual(code, 0)
        self.assertIn("timed out", text)
        self.assertIn("Generate and publish post", text)
        self.assertIn(A.NO_RECORD, text)  # the posting step ran and its record was not saved
        self.assertIn(URL, text)
        self.assertNotIn(TOKEN, text + out)
        self.assertNotIn("ghs_", text + out)

    def test_a_run_that_never_started_says_why_and_that_nothing_was_published(self):  # M1, M4
        with tempfile.TemporaryDirectory() as tmp:
            opener = Opener()
            self.watch(self.env(tmp, "startup_failure"), [], opener)
            text = opener.text()
        self.assertIn("startup failure", text)
        self.assertIn("none identified (the run failed before any step started", text)
        self.assertIn(A.NOT_RUN, text)

    def test_a_handled_run_sends_nothing_and_an_unreadable_one_still_alerts(self):
        with tempfile.TemporaryDirectory() as tmp:
            opener = Opener()
            handled = self.jobs(("Set up job", "success"), (A.ALERT_STEP_NAME, "success"))
            self.watch(self.env(tmp, "failure"), handled, opener)
            self.assertEqual(opener.requests, [])

            def broken(env):
                raise urllib.error.URLError("api down")

            self.watch(self.env(tmp, "failure"), broken, opener)
            text = opener.text()
            self.assertIn("none identified (the run's steps could not be read)", text)
            self.assertIn(A.NO_RECORD, text)


class MainMarkerTests(unittest.TestCase):
    """main.py leaves the marker only when its own alert really went out, and never sends a credential."""

    class Tg:
        fail = False
        sent: list = []

        def __init__(self, token):
            pass

        def send_message(self, chat_id, text, reply_markup=None, **kwargs):
            if MainMarkerTests.Tg.fail:
                raise main.PublishError("down")
            MainMarkerTests.Tg.sent.append(text)
            return 1

    def run_main(self, dry=False, error=None):
        config = main.Config(
            anthropic_api_key="sk-ant-api03-configvalue", tavily_api_keys=("tavily-config-key",), telegram_bot_token=TOKEN,
            telegram_channel_id="@chan", model="m", channel_handle="@chan", history_path="history.json",
            require_approval=True, admin_chat_id="42424242", approval_timeout_min=60,
        )
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        marker = os.path.join(tmp, "marker")
        env = {A.MARKER_ENV: marker, "DRY_RUN": "true" if dry else "", "FORCE_SLOT": "", "FORCE_PILLAR": "", "FORCE_EXTRA": ""}
        error = error or main.RunFailed("No unseen research results found.")
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", ["main.py"]), \
                mock.patch("dotenv.load_dotenv", lambda *a, **k: None), \
                mock.patch.object(main, "load_config", lambda dry_run: config), \
                mock.patch.object(main, "_open_slot", side_effect=error), \
                mock.patch.object(main, "_execute", side_effect=error), \
                mock.patch.object(main, "Telegram", MainMarkerTests.Tg), redirect_stdout(io.StringIO()), \
                self.assertLogs("autopost", level="ERROR") as logs:
            code = main.run()
        return code, marker, "\n".join(logs.output)

    def setUp(self):
        MainMarkerTests.Tg.fail = False
        MainMarkerTests.Tg.sent = []

    def test_a_sent_alert_leaves_the_marker_with_the_reason(self):
        code, marker, _ = self.run_main()
        self.assertEqual(code, 1)
        with open(marker, encoding="utf-8") as fh:
            self.assertIn("No unseen research results found.", fh.read())

    def test_no_marker_when_the_alert_could_not_be_sent(self):
        MainMarkerTests.Tg.fail = True
        _, marker, _ = self.run_main()
        self.assertFalse(os.path.exists(marker))

    def test_no_marker_on_a_dry_run(self):
        _, marker, _ = self.run_main(dry=True)
        self.assertFalse(os.path.exists(marker))

    def test_credentials_in_an_error_never_reach_the_alert_the_log_or_the_marker(self):  # M3
        leaky = RuntimeError(f"boom {TOKEN} sk-ant-api03-configvalue tavily-config-key chat 42424242")
        _, marker, logged = self.run_main(error=leaky)
        with open(marker, encoding="utf-8") as fh:
            written = fh.read()
        for text in (MainMarkerTests.Tg.sent[0], written):
            self.assertIn("boom", text)
            for value in (TOKEN, "sk-ant-api03-configvalue", "tavily-config-key", "42424242"):
                self.assertNotIn(value, text)
        self.assertIn("Unexpected failure: RuntimeError: boom [redacted]", logged)
        self.assertIn("Traceback (most recent call last)", logged)  # the traceback is still logged, redacted
        for value in (TOKEN, "sk-ant-api03-configvalue", "tavily-config-key", "42424242"):
            self.assertNotIn(value, logged)


class CancelHandlerTests(unittest.TestCase):
    def test_sigterm_raises_an_exception_no_ordinary_handler_catches(self):
        self.assertFalse(issubclass(main.RunCancelled, Exception))
        with self.assertRaises(main.RunCancelled):
            main._raise_cancelled(signal.SIGTERM, None)

    def test_both_signals_are_set_up_when_main_py_starts(self):
        before = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)  # as if the parent process had started it ignored
            main._install_cancel_handlers()
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
            self.assertIs(signal.getsignal(signal.SIGTERM), main._raise_cancelled)
        finally:
            signal.signal(signal.SIGINT, before[0])
            signal.signal(signal.SIGTERM, before[1])
        with open(os.path.join(ROOT, "main.py"), encoding="utf-8") as fh:
            tail = fh.read().split('if __name__ == "__main__":', 1)[1]
        self.assertLess(tail.index("_install_cancel_handlers()"), tail.index("sys.exit(run())"))


def step_script(text: str, step_id: str) -> str:
    """The `run: |` block of a workflow step, as bash receives it."""
    start = text.index(f"id: {step_id}\n")
    body = text[text.index("run: |\n", start) + len("run: |\n"):]
    lines = []
    for line in body.splitlines():
        if line.strip() and not line.startswith(" " * 10):
            break
        lines.append(line[10:])
    return "\n".join(lines).strip() + "\n"


STUB = """
import os, signal, sys, time
sys.path.insert(0, os.environ["REPO_ROOT"])
import main
main._install_cancel_handlers()  # exactly what main.py does when it starts
try:
    print("Waiting for approval", flush=True)
    with open(os.environ["STUB_READY"] + ".tmp", "w") as fh:
        fh.write(str(os.getpid()))
    os.replace(os.environ["STUB_READY"] + ".tmp", os.environ["STUB_READY"])  # the test sees it whole or not at all
    time.sleep(30)  # the approval wait
except (KeyboardInterrupt, main.RunCancelled) as exc:
    with open(os.environ["STUB_CANCELLED"], "w") as fh:
        fh.write(type(exc).__name__)
    sys.exit(130)
open(os.environ["STUB_PUBLISHED"], "w").close()
"""


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "needs Linux bash, as on the GitHub runner")
class CancelSignalTests(unittest.TestCase):
    """Runs the workflow's real posting-step script under bash and cancels it the way the GitHub runner does:
    kill(pid, SIGINT) on the step's own process only, then SIGTERM 7.5 s later (here sooner)."""

    def setUp(self):
        with open(os.path.join(ROOT, ".github", "workflows", "autopost.yml"), encoding="utf-8") as fh:
            self.workflow = fh.read()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.files = {name: os.path.join(self.tmp, name) for name in ("ready", "cancelled", "published")}

    def start(self, script: str):
        stub = os.path.join(self.tmp, "stub.py")
        with open(stub, "w", encoding="utf-8") as fh:
            fh.write(STUB)
        self.assertEqual(script.count("python main.py"), 1)
        path = os.path.join(self.tmp, "step.sh")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(script.replace("python main.py", f'"{sys.executable}" "{stub}"'))
        env = dict(os.environ, RUNNER_TEMP=self.tmp, REPO_ROOT=ROOT, STUB_READY=self.files["ready"],
                   STUB_CANCELLED=self.files["cancelled"], STUB_PUBLISHED=self.files["published"])
        # The same shell command GitHub uses for `shell: bash`.
        proc = subprocess.Popen(["bash", "--noprofile", "--norc", "-eo", "pipefail", path], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.monotonic() + 30
        while not os.path.exists(self.files["ready"]):
            self.assertIsNone(proc.poll(), "the step ended before it was ready")
            self.assertLess(time.monotonic(), deadline, "the step never got ready")
            time.sleep(0.05)
        with open(self.files["ready"], encoding="utf-8") as fh:
            return proc, int(fh.read())

    def test_cancelling_the_posting_step_stops_python_itself(self):
        proc, python_pid = self.start(step_script(self.workflow, "post"))
        self.assertEqual(python_pid, proc.pid)  # exec: Python IS the step's process, so the runner's signal reaches it
        os.kill(proc.pid, signal.SIGINT)
        try:
            code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # what the runner does 7.5 s after SIGINT
            os.kill(proc.pid, signal.SIGTERM)
            code = proc.wait(timeout=5)
        self.assertEqual(code, 130)
        self.assertTrue(os.path.exists(self.files["cancelled"]))
        self.assertFalse(os.path.exists(self.files["published"]))
        with self.assertRaises(ProcessLookupError):
            os.kill(python_pid, 0)  # nothing is left running in the background
        log, deadline = os.path.join(self.tmp, "post.log"), time.monotonic() + 5
        while time.monotonic() < deadline:  # tee writes the file on its own schedule
            with open(log, encoding="utf-8") as fh:
                if "Waiting for approval" in fh.read():
                    break
            time.sleep(0.05)
        else:
            self.fail("the output did not reach the log file")

    def test_sigterm_alone_also_stops_it(self):
        proc, _ = self.start(step_script(self.workflow, "post"))
        os.kill(proc.pid, signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=5), 130)
        with open(self.files["cancelled"], encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "RunCancelled")
        self.assertFalse(os.path.exists(self.files["published"]))

    def test_the_old_pipeline_form_would_leave_python_out_of_reach(self):
        # Why `exec` matters: with `python main.py | tee`, the step's process is bash and Python is only its child,
        # so the runner's signal (sent to that one process) never reaches Python.
        proc, python_pid = self.start('python main.py 2>&1 | tee "$RUNNER_TEMP/post.log"\n')
        try:
            self.assertNotEqual(python_pid, proc.pid)
        finally:
            os.kill(python_pid, signal.SIGKILL)
            proc.wait(timeout=5)


class WorkflowAlertTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, ".github", "workflows", "autopost.yml"), encoding="utf-8") as fh:
            cls.text = fh.read()
        with open(os.path.join(ROOT, ".github", "workflows", "autopost-watchdog.yml"), encoding="utf-8") as fh:
            cls.watchdog = fh.read()
        start = cls.text.index(f"- name: {A.ALERT_STEP_NAME}")
        cls.alert_step = cls.text[start:]

    def step(self, step_id):
        start = self.text.rindex("      - ", 0, self.text.index(f"id: {step_id}\n"))
        end = self.text.find("\n      - ", start + 1)
        return self.text[start:end if end != -1 else None]

    def test_the_alert_step_runs_on_failure_or_cancellation_with_the_standard_library(self):
        self.assertIn("if: failure() || cancelled()", self.alert_step)
        self.assertIn("run: python3 -m autopost.runalert\n", self.alert_step)
        self.assertRegex(self.alert_step, r"timeout-minutes: \d")
        self.assertEqual(self.text.count("- name: Tell the admin"), 1)
        self.assertTrue(self.text.rstrip().endswith("run: python3 -m autopost.runalert"))  # the last step of the job

    def test_every_step_the_alert_reports_has_an_id_and_an_outcome(self):
        for step, name in A.STEPS:
            self.assertRegex(self.text, rf"(?m)^\s+id: {step}\s*$")
            self.assertIn(f"OUTCOME_{step.upper()}: ${{{{ steps.{step}.outcome }}}}", self.alert_step)
            if "- name:" in self.step(step):
                self.assertIn(f"- name: {name}\n", self.step(step))  # the name the admin reads is the workflow's
        self.assertIn("JOB_STATUS: ${{ job.status }}", self.alert_step)

    def test_logged_programs_are_the_steps_own_process(self):  # H1
        programs = {"install": "pip install -r requirements.txt", "tests": "python -m unittest discover -v", "post": "python main.py"}
        for step, program in programs.items():
            self.assertIn("shell: bash", self.step(step))
            self.assertEqual(step_script(self.text, step), f'exec > >(tee "$RUNNER_TEMP/{step}.log") 2>&1\nexec {program}\n', step)
        self.assertNotRegex(self.text, r"\| tee ")  # no pipeline left that would keep a program out of the signal's reach

    def test_the_save_step_logs_its_output_and_has_a_time_limit(self):  # M5
        save = self.step("save")
        self.assertIn('exec > >(tee -a "$RUNNER_TEMP/save.log") 2>&1', save)
        self.assertIn("timeout-minutes: 3", save)
        self.assertIn("if: always()", save)

    def test_the_marker_path_is_the_same_for_main_py_and_the_alert_step(self):
        line = "AUTOPOST_ALERT_MARKER: ${{ runner.temp }}/autopost-alert-sent"
        self.assertEqual(self.text.count(line), 2)
        self.assertIn(line, self.alert_step)
        self.assertIn(line, self.step("post"))

    def test_the_alert_step_gets_secrets_only_to_send_and_to_blank_them(self):
        names = re.findall(r"(\w+): \$\{\{ secrets\.\w+ \}\}", self.alert_step)
        self.assertEqual(sorted(names), sorted(["TELEGRAM_BOT_TOKEN", "ADMIN_CHAT_ID", "SECRET_ANTHROPIC", "SECRET_TAVILY", "SECRET_TAVILY_2", "SECRET_CHANNEL"]))
        self.assertNotIn("echo", self.alert_step)

    def test_the_watchdog_only_alerts_after_autopost_runs(self):
        self.assertIn("name: Autopost\n", self.text)
        self.assertRegex(self.watchdog, r"workflow_run:\s*\n\s+workflows: \[Autopost\]\s*\n\s+types: \[completed\]")
        self.assertIn("conclusion != 'success'", self.watchdog)
        self.assertIn("actions: read", self.watchdog)
        self.assertNotIn("contents: write", self.watchdog)
        self.assertIn("ref: ${{ github.event.repository.default_branch }}", self.watchdog)  # never the run's own code
        self.assertIn("run: python3 -m autopost.runalert --watchdog", self.watchdog)
        self.assertNotRegex(self.watchdog, r"run:.*\$\{\{")  # event values reach the script only through env
        for forbidden in ("main.py", "workflow_dispatch", "gh workflow", "ANTHROPIC", "TAVILY", "TELEGRAM_CHANNEL_ID"):
            self.assertNotIn(forbidden, self.watchdog)

    def test_the_docs_say_who_alerts_when_the_checkout_fails(self):  # M6
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
            readme = fh.read()
        self.assertIn("the checkout failed (the\n  alert step needs the code)", readme)
        self.assertIn("the checkout failed (the alert step needs the code)", self.watchdog.replace("\n# ", " "))
        self.assertIn("when the checkout fails", self.alert_step)

    def test_the_alert_module_needs_nothing_outside_the_standard_library(self):
        with open(os.path.join(ROOT, "autopost", "runalert.py"), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        own = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("autopost")}
        self.assertEqual(own, {"autopost.redact"})  # the only project import, itself standard library only
        self.assertTrue(_imports("runalert.py") - {"autopost"} <= set(sys.stdlib_module_names) | {"__future__"})


if __name__ == "__main__":
    unittest.main()
