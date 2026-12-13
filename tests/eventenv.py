"""Test helper (P1.2c): the event payload of a GitHub cron run, for tests that drive main.run() as a scheduled run.

Since P1.2c a scheduled run reads its cron from the event payload (GITHUB_EVENT_PATH) and is ignored when it arrived
too late. Tests written before that only set GITHUB_EVENT_NAME=schedule; they now also get the payload of the cron that
would really have started a run at that moment (the main cron, or the backup cron when that one is closer).
"""
from __future__ import annotations

import json
import os
from datetime import datetime

from autopost import eventslot


def fixed_clock(moment: datetime) -> type:
    """A datetime class whose now() is `moment`, to patch over main.datetime."""
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment if tz is None else moment.astimezone(tz)
    return Clock


def cron_for(at: datetime) -> str:
    """The slot cron whose event, arriving at `at`, is accepted with the least delay. Raises if there is none."""
    accepted = [(eventslot.for_cron(cron, at).lateness, cron) for cron in eventslot.CRON_TABLE
                if eventslot.for_cron(cron, at).accepted]
    if not accepted:
        raise AssertionError(f"no slot cron is on time at {at.isoformat()}")
    return min(accepted, key=lambda pair: abs(pair[0]))[1]


def schedule_env(directory: str, at: datetime, cron: str | None = None) -> dict:
    """Environment variables for a GitHub cron run at `at`: the event name and a payload file in `directory`."""
    path = os.path.join(directory, "github-event.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"schedule": cron or cron_for(at)}, fh)
    return {"GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_PATH": path}
