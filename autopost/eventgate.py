"""The gate job: decide, before a run joins the one-at-a-time `autopost` queue, whether it has anything to do (P1.2c).

GitHub delivers its cron events many hours late. Such a run posts nothing (eventslot), but while it waits in the queue
it can replace a newer queued run, such as the external scheduler's 15-minute retry, and it holds the queue while its
checkout, install and tests run. So the workflow's first job runs this, with the system Python and the standard
library only (no install, no secrets, read-only), and the posting job runs only when this prints `go=true`:

- No scheduled event (a run started by hand without `scheduled_slot`): go. Unchanged behaviour.
- An accepted event (on time): go.
- An unreadable event or a bad `SCHEDULED_SLOT`: go, so that main.py stops with the error and the run's failure alert
  reports it (the gate itself never fails a run).
- A stale event (too late or too early): go only when the ledger, read here without writing, shows a slot whose window
  closed with no run, because then main.py must record it as missed and tell the admin (the GitHub crons stay as
  backup monitors). Otherwise, or on a dry run, the run ends here and never joins the queue.
- Anything unexpected (the ledger cannot be read, the code fails): go. The posting job then decides exactly as before.

Usage (workflow): `python3 -m autopost.eventgate`. It writes `go=true` or `go=false` to $GITHUB_OUTPUT and always
exits 0.
"""
from __future__ import annotations

import copy
import os
import sys
from datetime import datetime, timezone

from . import eventslot, ledger

TRUTHY = ("1", "true", "yes", "on")


def decide(env, now: datetime, ledger_path: str) -> tuple[bool, str]:
    """(go?, why) for this run. May raise on an unreadable ledger; `main` turns that into go."""
    try:
        event = eventslot.from_env(env, now)
    except eventslot.EventError as exc:
        return True, f"{exc} The posting job will stop with this error and alert."
    if event is None:
        return True, "No scheduled event (a run started by hand): the posting job runs as usual."
    if event.accepted:
        return True, event.describe()
    if str(env.get("DRY_RUN") or "").strip().lower() in TRUTHY:
        return False, f"{event.describe()} Dry run: nothing to record."
    records = copy.deepcopy(ledger.load(ledger_path))
    missed = ledger.find_missed(records, now)  # on a copy: nothing is written here
    if missed:
        names = ", ".join(record["slot_id"] for record in missed)
        return True, f"{event.describe()} Slots to record as missed: {names}. The posting job records them."
    return False, f"{event.describe()} No slot was missed, so this run ends here without joining the queue."


def main(env=os.environ, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    path = str(env.get("LEDGER_PATH") or "").strip() or ledger.DEFAULT_PATH
    try:
        go, why = decide(env, now, path)
    except Exception as exc:  # never block a post: the posting job decides exactly as before
        go, why = True, f"The gate could not decide ({type(exc).__name__}); the posting job decides."
    print(f"{'Go' if go else 'Stop'}: {why}")
    output = str(env.get("GITHUB_OUTPUT") or "").strip()
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(f"go={'true' if go else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
