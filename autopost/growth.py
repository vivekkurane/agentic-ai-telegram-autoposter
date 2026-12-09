"""A subscriber log: the channel's member count is saved at the start of every run to subscribers.csv.

Each reading is tagged with the content type about to be posted, so a report can show which kinds of post
are followed by growth. Logging is best effort and never stops a post.
"""
from __future__ import annotations

import csv
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta

from .pillars import PILLARS, to_ist
from .publisher import PublishError

log = logging.getLogger(__name__)

DEFAULT_PATH = "subscribers.csv"
HEADER = ["timestamp", "date", "slot", "pillar", "subscribers"]
MAX_GAP_HOURS = 12  # a reading further from the next one than this says little about the post in between
REPORT_DAYS = 7


@dataclass(frozen=True)
class Sample:
    when: datetime  # IST
    slot: str
    pillar: str
    count: int


def load_samples(path: str = DEFAULT_PATH) -> list[Sample]:
    """All readings, oldest first. A missing file is empty; unreadable rows are skipped."""
    if not os.path.exists(path):
        return []
    samples: list[Sample] = []
    with open(path, encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                samples.append(Sample(
                    when=to_ist(datetime.fromisoformat(row["timestamp"])),
                    slot=row["slot"], pillar=row["pillar"], count=int(row["subscribers"]),
                ))
            except (KeyError, TypeError, ValueError):
                log.warning("Skipping an unreadable row in %s: %r", path, row)
    return sorted(samples, key=lambda s: s.when)


def append_sample(path: str, sample: Sample) -> None:
    is_new = not os.path.exists(path) or os.path.getsize(path) == 0
    when = to_ist(sample.when)
    with open(path, "a", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        if is_new:
            writer.writerow(HEADER)
        writer.writerow([when.isoformat(timespec="minutes"), when.date().isoformat(), sample.slot, sample.pillar, sample.count])


def _signed(n: int) -> str:
    return f"+{n}" if n > 0 else str(n)


def summary_line(samples: list[Sample], count: int, now: datetime) -> str:
    """e.g. '12 subscribers (+3 in 24 h)', measured against the latest reading from a day or more ago."""
    plural = "subscriber" if count == 1 else "subscribers"
    if not samples:
        return f"{count} {plural} (first reading)"
    day_ago = to_ist(now) - timedelta(hours=24)
    older = [s for s in samples if s.when <= day_ago]
    base = older[-1] if older else samples[0]
    hours = max(1, round((to_ist(now) - base.when).total_seconds() / 3600))
    window = "24 h" if older else f"{hours} h"
    return f"{count} {plural} ({_signed(count - base.count)} in {window})"


def record(tg, channel_id: str, path: str, now: datetime, slot: str, pillar: str) -> str:
    """Read the member count, save it, and return a one-line summary ('' if it could not be read)."""
    try:
        count = int(tg.get_member_count(channel_id))
    except (PublishError, TypeError, ValueError) as exc:
        log.warning("Could not read the subscriber count: %s", exc)
        return ""
    try:
        summary = summary_line(load_samples(path), count, now)
        append_sample(path, Sample(to_ist(now), slot, pillar, count))
    except OSError as exc:
        log.warning("Could not save the subscriber log: %s", exc)
        return ""
    log.info("Subscribers: %s", summary)
    return summary


def report(samples: list[Sample], now: datetime | None = None) -> str:
    if not samples:
        return "No subscriber readings yet. One is saved at the start of every real run."
    latest = samples[-1]
    lines = [f"Subscribers: {latest.count} (as of {latest.when:%d %b %Y, %H:%M} IST)"]
    lines.append(f"First reading: {samples[0].count} on {samples[0].when:%d %b %Y}. Total change: {_signed(latest.count - samples[0].count)}")

    # Per day: the last reading of each day, and the change from the day before.
    by_day: dict[str, int] = {}
    for s in samples:
        by_day[s.when.date().isoformat()] = s.count
    days = list(by_day.items())
    lines += ["", f"Last {REPORT_DAYS} days (count at the end of each day)"]
    for i, (day, count) in enumerate(days[-REPORT_DAYS:], max(0, len(days) - REPORT_DAYS)):
        change = f"{_signed(count - days[i - 1][1])}" if i > 0 else "first day"
        lines.append(f"  {day}: {count} ({change})")

    # Per content type: the change between a reading and the next one (within a half-day) is credited to the
    # content type posted at the first reading.
    gains: dict[str, list[int]] = {}
    for a, b in zip(samples, samples[1:]):
        if (b.when - a.when) <= timedelta(hours=MAX_GAP_HOURS):
            gains.setdefault(a.pillar, []).append(b.count - a.count)
    if gains:
        lines += ["", "Average change after each content type (the next reading, within 12 h)"]
        for pillar, values in sorted(gains.items(), key=lambda kv: -sum(kv[1]) / len(kv[1])):
            name = PILLARS[pillar].name if pillar in PILLARS else pillar
            lines.append(f"  {name}: {sum(values) / len(values):+.1f} per post ({len(values)} posts)")
        lines.append("  (A rough guide: it needs a few weeks of data, and promotion outside the channel also moves these numbers.)")
    return "\n".join(lines)
