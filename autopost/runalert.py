"""Failure alerts for the Autopost workflow: one Telegram message to the admin per failed or cancelled run.

Two places send them, and between them every way a run can end badly is covered once:

  python -m autopost.runalert             the last step of the Autopost job (runs on failure or cancellation)
  python -m autopost.runalert --watchdog  the Autopost watchdog workflow, after a run that ended without that step
                                          finishing (checkout failed, runner lost, timed out, killed, never started)

The posting step (main.py) alerts on its own failures and leaves a marker file; the last step then stays quiet for
those, so the admin never gets the same failure twice. The watchdog treats a successful last step as "already
handled". Only the standard library is used (plus autopost.redact, which is standard library only too), so an alert
still goes out when installing the dependencies failed. Alerts are plain text, credentials are blanked out of them,
and neither the request URL (it holds the token) nor anything secret is ever printed.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from autopost.redact import env_secrets, redact

ALERT_STEP_NAME = "Tell the admin when the run failed or was cancelled"
GATE_JOB = "gate"  # P1.2c: the job that runs before the posting job joins the queue (autopost/eventgate.py)
MARKER_ENV = "AUTOPOST_ALERT_MARKER"  # main.py writes this file after it has sent its own failure alert
# (step id in the workflow, the step's name there, which is also what the admin reads)
STEPS = (
    ("checkout", "Check out the code"),
    ("trigger", "Show what triggered this run"),
    ("python", "Set up Python"),
    ("install", "Install dependencies"),
    ("tests", "Run tests"),
    ("post", "Generate and publish post"),
    ("save", "Save history, ledger and subscriber log"),
)
LOGGED = ("install", "tests", "post", "save")  # steps whose output is copied to <log dir>/<id>.log
MAX_DETAIL_LINES = 10
MAX_DETAIL_CHARS = 1200
MAX_MESSAGE_CHARS = 3500  # Telegram allows 4096
HTTP_TIMEOUT = 20
MAX_SEND_ATTEMPTS = 2  # one retry, only when Telegram answered 429 or 5xx (the message was then not delivered)
MAX_RETRY_WAIT = 30
SERVER_ERROR_WAIT = 3

ERROR_LINE = re.compile(r"(^(FAIL|ERROR):|Error\b|ERROR\b|Traceback|Exception|::error::|FAILED|Missing required|No such file|not found)")
TEST_LINE = re.compile(r"^(FAIL|ERROR): |^FAILED \(")

NOT_RUN = "The posting step did not run, so nothing was published."
NO_RECORD = ("This run left no ledger record. If it got as far as approval or publishing, check the channel: "
             "a later run will offer this slot again, so skip that draft if the post is already there.")
# The record stayed on the dead runner: the next run cannot know the slot was (maybe) posted.
NOT_SAVED = " The ledger was not saved, so the next run will offer this slot again: skip that draft if the post is there."


def outcomes_from_env(env) -> dict[str, str]:
    """steps.<id>.outcome for each step, passed in as OUTCOME_<ID> ('' = the step never ran)."""
    return {step: str(env.get(f"OUTCOME_{step.upper()}", "")).strip().lower() for step, _ in STEPS}


def label(step: str) -> str:
    return dict(STEPS).get(step, step)


def failed(outcomes: dict[str, str]) -> list[str]:
    return [step for step, _ in STEPS if outcomes.get(step) == "failure"]


def should_alert(outcomes: dict[str, str], marker_exists: bool, job_status: str = "failure") -> tuple[bool, str]:
    """main.py already alerted (marker) for a posting-step failure; anything else still needs an alert."""
    if not marker_exists:
        return True, "no alert sent yet"
    if job_status == "cancelled":
        return True, "the run was cancelled after the posting step alerted"
    others = [step for step in failed(outcomes) if step != "post"]
    if others:
        return True, "other steps failed too: " + ", ".join(others)
    return False, "the posting step already sent its own alert"


def _lines(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return [line.rstrip() for line in fh if line.strip()]
    except OSError:
        return []


def details(step: str, log_dir: str, secrets=(), tail: bool = False) -> str:
    """The useful part of a step's output: failing test names, error lines, or else (and with tail=True) the last
    lines. Every line is redacted before anything is chosen or cut, so a cut can never leave part of a secret."""
    lines = [redact(line, secrets) for line in _lines(os.path.join(log_dir, f"{step}.log"))] if log_dir else []
    if not lines:
        return ""
    if tail:
        picked = []
    elif step == "tests":
        picked = [line for line in lines if TEST_LINE.search(line)]
    else:
        picked = [line for line in lines if ERROR_LINE.search(line)]
    picked = (picked or lines)[-MAX_DETAIL_LINES:]
    return "\n".join(picked)[-MAX_DETAIL_CHARS:]


class _NotePairs(dict):
    """A JSON object read for the alert: the last value wins (as before), and every occurrence of the keys that
    decide what the element is stays visible, so a duplicated or lesson-like key never passes as a slot record."""

    occurrences: dict


_WATCHED = ("slot_id", "kind", "run_id")


def _note_pairs(pairs):
    obj = _NotePairs(pairs)
    obj.occurrences = {k: [v for key, v in pairs if key == k] for k in _WATCHED}
    return obj


def _is_slot_element(r) -> bool:
    """C-41/C-41a: skip non-objects, duplicated watched keys, non-string slot_id/kind, and lesson/quarantine elements."""
    if not isinstance(r, _NotePairs):
        return False
    occ = r.occurrences
    if any(len(occ[k]) > 1 for k in _WATCHED):
        return False
    for k in ("slot_id", "kind"):
        if any(not isinstance(v, str) for v in occ[k]):
            return False
    if any(v.startswith("lesson:") or v == "lesson-quarantine" for v in occ["slot_id"]):
        return False
    return not any(v in ("lesson_claim", "lesson_quarantine") for v in occ["kind"])


def ledger_note(path: str, run_id: str, dry_run: bool = False, post_outcome: str | None = None, save_failed: bool = False) -> str:
    """Whether this run put anything in the channel. Says "nothing was published" only when that is certain: a dry
    run, a posting step that never ran, or this run's own ledger records. post_outcome None = not known.
    save_failed: the records below never reached GitHub, so the next run will not know about a (maybe) sent post."""
    if dry_run:
        return "Dry run: nothing was published."
    if post_outcome is not None and post_outcome in ("", "skipped"):
        return NOT_RUN
    try:
        with open(path, encoding="utf-8") as fh:
            records = json.load(fh, object_pairs_hook=_note_pairs)
    except Exception:  # any read or hook failure: say nothing is known (NO_RECORD), never crash the alert
        records = []
    if not isinstance(records, list):
        records = []
    mine = [r for r in records if _is_slot_element(r) and run_id and str(r.get("run_id", "")) == str(run_id)]
    if not mine:
        return NO_RECORD
    notes = []
    for record in mine:
        sid, status = record.get("slot_id", "?"), record.get("status", "?")
        if status == "published":
            notes.append(f"Slot {sid}: the post WAS published (message {record.get('message_id', '?')}). Skip any second draft for this slot."
                         + (" The ledger was not saved, so the next run will offer this slot again." if save_failed else ""))
        elif status == "publishing":
            notes.append(f"Slot {sid}: the post may or may not be in the channel. Check the channel before running this slot again."
                         + (NOT_SAVED if save_failed else ""))
        else:
            notes.append(f"Slot {sid}: {status}, nothing was published.")
    return "\n".join(notes)


def trigger_text(env) -> str:
    event = str(env.get("RUN_EVENT") or env.get("GITHUB_EVENT_NAME") or "").strip()
    cron = str(env.get("CRON", "")).strip()
    if event == "schedule":
        return f"scheduled run (cron {cron})" if cron else "scheduled run"
    external = str(env.get("SCHEDULED_SLOT", "")).strip().lower()
    if event == "workflow_dispatch" and external not in ("", "none"):
        text = f"external scheduler run (slot {external})"
    else:
        text = "manual run" if event == "workflow_dispatch" else (f"{event} run" if event else "run")
    if str(env.get("DRY_RUN", "")).strip().lower() in ("1", "true", "yes", "on"):
        text += ", dry run"
    return text


def build_message(*, status: str, trigger: str, outcomes: dict[str, str], detail: str, note: str, run_url: str,
                  secrets=(), already_reported: bool = False) -> str:
    title = "CANCELLED" if status == "cancelled" else "FAILED"
    bad = failed(outcomes)
    lines = [f"⚠️ Autopost run {title} ({trigger})"]
    if bad:
        names = [label(step) + (" (already reported in its own alert)" if already_reported and step == "post" else "") for step in bad]
        lines.append("Failed step: " + ", ".join(names))
    elif status == "cancelled":
        stopped = [label(step) for step, _ in STEPS if outcomes.get(step) == "cancelled"]
        lines.append("Stopped during: " + (", ".join(stopped) if stopped else "an early step"))
    else:
        lines.append("Failed step: not identified (see the run)")
    ran = [f"{step} {outcomes[step]}" for step, _ in STEPS if outcomes.get(step)]
    if ran:
        lines.append("Steps: " + ", ".join(ran))
    if note:
        lines.append(note)
    if detail:
        lines += ["", "Details:", detail]
    if run_url:
        lines += ["", f"Run: {run_url}"]
    text = redact("\n".join(lines), secrets)
    return text if len(text) <= MAX_MESSAGE_CHARS else text[: MAX_MESSAGE_CHARS - 1] + "…"


def _json(raw: bytes) -> dict:
    try:
        value = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _error_body(exc: urllib.error.HTTPError) -> dict:
    try:
        return _json(exc.read())
    except Exception:
        return {}


def _describe(reply: dict, secrets=()) -> str:
    """Telegram's own error text (it names the problem, never the token), redacted and short."""
    code, text = reply.get("error_code"), str(reply.get("description", "")).strip()
    described = f"{code}: {text}" if code and text else text
    return redact(described, secrets)[:200]


def _retry_wait(code: int, reply: dict) -> int | None:
    """Seconds to wait before the one retry, or None when the error is not worth retrying."""
    if code == 429:
        try:
            wait = int((reply.get("parameters") or {}).get("retry_after", 5))
        except (TypeError, ValueError):
            wait = 5
        return max(1, min(wait, MAX_RETRY_WAIT))
    if 500 <= code < 600:
        return SERVER_ERROR_WAIT
    return None


def send(token: str, chat_id: str, text: str, opener=urllib.request.urlopen, *, secrets=(), sleep=time.sleep) -> bool:
    """Send a plain-text message. Retries once, only after a 429 or 5xx answer. Never after a timeout or a dropped
    connection: the first message may have arrived. Prints only a short status, never the URL (it holds the token)."""
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}).encode()
    for attempt in range(1, MAX_SEND_ATTEMPTS + 1):
        request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data, method="POST")
        try:
            with opener(request, timeout=HTTP_TIMEOUT) as response:
                reply = _json(response.read())
        except urllib.error.HTTPError as exc:
            reply = _error_body(exc)
            why = _describe(reply, secrets)
            print(f"Telegram alert failed: HTTP {exc.code}" + (f" ({why})" if why else ""))
            wait = _retry_wait(exc.code, reply)
            if wait is None or attempt == MAX_SEND_ATTEMPTS:
                return False
            print(f"Retrying once in {wait} s.")
            sleep(wait)
            continue
        except Exception as exc:  # network trouble: name the kind of error only, and do not risk a second copy
            print(f"Telegram alert failed: {type(exc).__name__}")
            return False
        if reply.get("ok"):
            print("Telegram alert sent.")
            return True
        why = _describe(reply, secrets)
        print("Telegram alert was not accepted" + (f": {why}" if why else "."))
        return False
    return False


def _run_url(env) -> str:
    server, repo, run_id = (str(env.get(k, "")).strip() for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    return f"{server}/{repo}/actions/runs/{run_id}" if server and repo and run_id else ""


def in_run(env=os.environ, opener=urllib.request.urlopen, sleep=time.sleep) -> int:
    """The last step of the Autopost job. Exit 0 when the alert is sent or not needed; 1 when sending failed
    (the step then shows as failed and the watchdog tries again)."""
    outcomes = outcomes_from_env(env)
    status = str(env.get("JOB_STATUS", "failure")).strip().lower() or "failure"
    marker = str(env.get(MARKER_ENV, "")).strip()
    reported = bool(marker) and os.path.exists(marker)
    alert, why = should_alert(outcomes, reported, status)
    print(f"Alert needed: {'yes' if alert else 'no'} ({why})")
    if not alert:
        return 0
    token, chat = str(env.get("TELEGRAM_BOT_TOKEN", "")).strip(), str(env.get("ADMIN_CHAT_ID", "")).strip()
    if not token or not chat:
        print("No Telegram bot token or admin chat configured; cannot alert.")
        return 0
    secrets = env_secrets(env)
    log_dir = str(env.get("ALERT_LOG_DIR", "")).strip()
    parts = [details(step, log_dir, secrets) for step in failed(outcomes) if step in LOGGED and not (reported and step == "post")]
    parts += [details(step, log_dir, secrets, tail=True) for step in LOGGED if outcomes.get(step) == "cancelled"]
    dry = str(env.get("DRY_RUN", "")).strip().lower() in ("1", "true", "yes", "on")
    note = ledger_note(str(env.get("LEDGER_PATH", "") or "ledger.json"), str(env.get("GITHUB_RUN_ID", "")), dry,
                       outcomes.get("post", ""), save_failed=outcomes.get("save") != "success")
    text = build_message(
        status=status, trigger=trigger_text(env), outcomes=outcomes, detail="\n".join(filter(None, parts)), note=note,
        run_url=_run_url(env), secrets=secrets, already_reported=reported,
    )
    return 0 if send(token, chat, text, opener, secrets=secrets, sleep=sleep) else 1


def _fetch_jobs(env) -> list[dict]:
    api = str(env.get("GITHUB_API_URL", "https://api.github.com")).rstrip("/")
    url = f"{api}/repos/{env.get('GITHUB_REPOSITORY', '')}/actions/runs/{env.get('RUN_ID', '')}/jobs"
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {env.get('GITHUB_TOKEN', '')}", "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8")).get("jobs", [])


def _steps(jobs: list[dict]) -> list[dict]:
    return [step for job in jobs for step in job.get("steps") or []]


def watchdog_decision(conclusion: str, jobs: list[dict] | None) -> tuple[bool, str, list[str]]:
    """(alert?, reason, names of failed or cancelled steps) for a finished Autopost run."""
    if conclusion in ("success", "skipped", "neutral", ""):
        return False, f"the run ended with '{conclusion or 'no conclusion'}'", []
    if jobs is None:
        return True, "the run's steps could not be read", []
    steps = _steps(jobs)
    # The gate job always runs first, so "before it started" means before the posting job started (P1.2c).
    posting = _steps([job for job in jobs if job.get("name") != GATE_JOB])
    if not any(step.get("conclusion") in ("success", "failure", "cancelled") for step in posting):
        if conclusion == "cancelled":  # a queued run replaced by a newer one: nothing was lost
            return False, "the run was cancelled before it started", []
        if not any(step.get("conclusion") in ("success", "failure", "cancelled") for step in steps):
            return True, "the run failed before any step started (check the workflow file and the run page)", []
    for step in steps:
        if step.get("name") == ALERT_STEP_NAME and step.get("conclusion") == "success":
            return False, "the run's own alert step already handled it", []
    bad = [str(step.get("name")) for step in steps
           if step.get("conclusion") in ("failure", "cancelled") and step.get("name") != ALERT_STEP_NAME]
    return True, "the run ended without its own alert", bad


def _post_outcome(jobs: list[dict] | None) -> str | None:
    """How the posting step ended, from the run's steps: 'skipped' only when GitHub says so, else None if unknown."""
    if jobs is None:
        return None
    steps = _steps([job for job in jobs if job.get("name") != GATE_JOB])  # the posting job's steps only (P1.2c)
    if not any(step.get("conclusion") in ("success", "failure", "cancelled") for step in steps):
        return "skipped"  # no step of the posting job started, so the posting step cannot have run either
    for step in steps:
        if step.get("name") == label("post"):
            return "skipped" if step.get("conclusion") == "skipped" else str(step.get("conclusion") or "unknown")
    return None


def watchdog(env=os.environ, fetch=_fetch_jobs, opener=urllib.request.urlopen, sleep=time.sleep) -> int:
    conclusion = str(env.get("CONCLUSION", "")).strip().lower()
    try:
        jobs = fetch(env)
    except Exception as exc:
        print(f"Could not read the run's steps: {type(exc).__name__}")
        jobs = None
    alert, why, bad = watchdog_decision(conclusion, jobs)
    print(f"Alert needed: {'yes' if alert else 'no'} ({why})")
    if not alert:
        return 0
    token, chat = str(env.get("TELEGRAM_BOT_TOKEN", "")).strip(), str(env.get("ADMIN_CHAT_ID", "")).strip()
    if not token or not chat:
        print("No Telegram bot token or admin chat configured; cannot alert.")
        return 0
    secrets = env_secrets(env)
    lines = [f"⚠️ Autopost run ended badly ({conclusion.replace('_', ' ')}, {trigger_text(env)}) and could not send its own alert."]
    lines.append("Failed or stopped steps: " + (", ".join(bad) if bad else f"none identified ({why})"))
    lines.append(ledger_note(str(env.get("LEDGER_PATH", "") or "ledger.json"), str(env.get("RUN_ID", "")), post_outcome=_post_outcome(jobs)))
    if env.get("RUN_URL"):
        lines += ["", f"Run: {env['RUN_URL']}"]
    return 0 if send(token, chat, redact("\n".join(lines), secrets), opener, secrets=secrets, sleep=sleep) else 1


if __name__ == "__main__":
    sys.exit(watchdog() if "--watchdog" in sys.argv[1:] else in_run())
