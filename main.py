"""Entry point: pick the slot's pillar, research, draft, (approve), publish, record history."""
from __future__ import annotations

import argparse
import html
import logging
import os
import signal
import sys
import time
import traceback
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone

import anthropic

from autopost import growth
from autopost import history as history_mod
from autopost import claim as claim_mod
from autopost import curriculum, instagram, ledger, ledgerdoc, lessondraft, lessonrec, lessons, notes_page, practice, resolve, sharing, starthere
from autopost import eventslot, preflight, schedule, weekpreview
from autopost.affiliates import DEFAULT_PATH as DEFAULT_AFFILIATES_PATH
from autopost.affiliates import load_affiliates, with_affiliate
from autopost.alerts import notify_failure
from autopost.approval import Decision, review
from autopost.cheatsheet import KINDS, CheatSheetDraft, draft_cheatsheet, week_lessons
from autopost.card import card_to_dict
from autopost.config import APPROVAL_IGNORED, DEFAULT_HISTORY_PATH, Config, ConfigError, approval_turned_off, load_config
from autopost.design import design_step  # light: the Anthropic client and the engine load only when DESIGN_ENGINE is on
from autopost.svgcard import with_svg_image
from autopost.validate import CAPTION_MAX_CHARS, visible_length
from autopost.drafter import Draft, DraftError, draft_post, with_image, with_notes_page
from autopost.pillars import PILLARS, SLOT_LABEL, SLOTS, Pillar, pillar_for, slot_for, to_ist
from autopost.poll import PollDraft, draft_poll
from autopost.publisher import PublishError, Telegram
from autopost.redact import redact, secret_values
from autopost.selection import prepare as prepare_sources
from autopost.research import gather_sources

log = logging.getLogger("autopost")

PREVIEW_DIR = "preview"  # dry runs save the info card here (git-ignored)


class RunFailed(RuntimeError):
    """A known failure: reported to the admin on Telegram and the run exits non-zero."""


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _is_off(value: str | None) -> bool:
    return (value or "").strip().lower() in ("0", "false", "no", "off")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate and publish a Telegram post.")
    parser.add_argument("--dry-run", action="store_true", help="Print the post; do not publish or update history.")
    parser.add_argument("--pillar", choices=sorted(PILLARS), help="Override the slot's content pillar.")
    parser.add_argument("--slot", choices=SLOTS, help="Override the slot (am = 10:00, mid = 14:00, pm = 19:00 IST).")
    parser.add_argument("--start-here", action="store_true", help="Preview the pinned welcome post in the admin chat.")
    parser.add_argument("--publish", action="store_true", help="With --start-here: post it to the channel and pin it.")
    parser.add_argument("--sharing-kit", action="store_true", help="Send LinkedIn / X / Reddit posts about this week's best lesson to the admin.")
    parser.add_argument("--record-manual", action="store_true", help="Record a post made and sent by hand (needs --headline), so the bot does not repeat the topic.")
    parser.add_argument("--headline", help="With --record-manual: the headline of the post that was sent.")
    parser.add_argument("--url", action="append", default=[], help="With --record-manual: a source link of that post (repeatable).")
    parser.add_argument("--reel", action="store_true", help="Make a voiced Instagram reel from the latest published posts and send it to the admin chat.")
    parser.add_argument("--reel-count", type=int, default=3, choices=[2, 3, 4, 5], help="With --reel: how many posts the reel covers (default 3).")
    parser.add_argument("--no-send", action="store_true", help="With --reel: only save the video, do not send it to the admin chat.")
    parser.add_argument("--growth-report", action="store_true", help="Print the subscriber growth report and exit.")
    parser.add_argument("--force", action="store_true", help="Post even if this slot is already handled in the ledger (a deliberate extra post).")
    parser.add_argument("--ledger-report", action="store_true", help="Print the slots of the last 7 days (status and delay) and exit.")
    parser.add_argument(
        "--curriculum-report", action="store_true",
        help="Print the curriculum (series progress, repeated topics, proposed weekly plan) and exit. Reads files only.",
    )
    tools = parser.add_argument_group("Read-only schedule tools (P1.2c-1; write nothing, send nothing)")
    tools.add_argument("--week-preview", action="store_true",
                       help="Print the next 7 days' 21 slots: the current schedule and what the weekly plan would schedule if live.")
    tools.add_argument("--assume-live", action="store_true",
                       help="With --week-preview: add a banner saying the HYPOTHETICAL LIVE column reads the plan as live in "
                            "memory only. That column is always shown; CURRENT still follows the real status. Changes no file.")
    tools.add_argument("--week-start", metavar="YYYY-MM-DD", help="With --week-preview: the first day (default: today, IST).")
    tools.add_argument("--domain-preflight", action="store_true",
                       help="Check that each lesson's official domains return Tavily results (one search per lesson; spends credits).")
    tools.add_argument("--preflight-limit", type=int, metavar="N", help="With --domain-preflight: check only the first N lessons.")
    lesson = parser.add_argument_group("--resolve-lesson (laptop only; writes only resolutions, acknowledgements and attributions)")
    lesson.add_argument("--resolve-lesson", nargs="?", const="", metavar="LESSON_ID",
                        help="Resolve or acknowledge a lesson's claim record on GitHub. Preview unless --yes.")
    lesson.add_argument("--quarantine", action="store_true", help="With --resolve-lesson: act on the quarantine record.")
    lesson.add_argument("--owner", help="token, unique token prefix, or token@slot_id/run_id/attempt")
    lesson.add_argument("--published", metavar="M", help="The post is in the channel as message M (or its t.me link).")
    lesson.add_argument("--not-published", action="store_true", help="Checked the channel: the post is not there.")
    lesson.add_argument("--confirm-not-published", action="store_true", help="Checked the channel for a released owner.")
    lesson.add_argument("--acknowledge-conflict", nargs="+", metavar="KEY", help="Exact open key(s), each as JSON.")
    lesson.add_argument("--primary", metavar="M", help="With a K1 key: the message that counts.")
    lesson.add_argument("--recover", metavar="KEY", help="Recover the evidence in a malformed item (a K4m key).")
    lesson.add_argument("--yes", action="store_true", help="Actually write (without it: preview only).")
    return parser.parse_args()


_RESOLVE_ONLY = ("quarantine", "owner", "published", "not_published", "confirm_not_published", "acknowledge_conflict",
                 "primary", "recover", "yes")
_NOT_WITH_RESOLVE = ("dry_run", "pillar", "slot", "force", "sharing_kit", "record_manual", "headline", "url", "reel",
                     "no_send", "growth_report", "ledger_report", "curriculum_report", "start_here", "publish")


def resolve_problem(args: argparse.Namespace) -> str:
    """'' when the --resolve-lesson options are used correctly (or not at all)."""
    used = lambda names: [n for n in names if getattr(args, n, None) not in (None, False, [], "")]  # noqa: E731
    if getattr(args, "resolve_lesson", None) is None:
        stray = used(_RESOLVE_ONLY)
        return ("--" + stray[0].replace("_", "-") + " only works with --resolve-lesson.") if stray else ""
    other = used(_NOT_WITH_RESOLVE)
    return ("--resolve-lesson cannot be combined with " + ", ".join("--" + n.replace("_", "-") for n in other) + ".") if other else ""


# Options that may never come with --start-here (D3, G30): the welcome post is fixed text and runs on its own.
_NOT_WITH_START_HERE = (
    "dry_run", "pillar", "slot", "force", "sharing_kit", "record_manual", "headline", "url", "reel", "no_send",
    "growth_report", "ledger_report", "curriculum_report", "resolve_lesson",
)


def start_here_problem(args: argparse.Namespace, env=os.environ) -> str:
    """'' when the arguments are allowed; otherwise why the run must stop (exit 2, nothing sent)."""
    if getattr(args, "publish", False) and not args.start_here:
        return "--publish only works together with --start-here."
    if not args.start_here:
        return ""
    used = [name for name in _NOT_WITH_START_HERE if getattr(args, name, None) not in (None, False, [], "")]
    if getattr(args, "reel_count", 3) != 3:
        used.append("reel_count")
    if used:
        return "--start-here cannot be combined with " + ", ".join("--" + n.replace("_", "-") for n in used) + "."
    set_env = [n for n in ("FORCE_SLOT", "FORCE_PILLAR") if env.get(n, "").strip()]
    set_env += [n for n in ("DRY_RUN", "FORCE_EXTRA") if _truthy(env.get(n))]
    if set_env:
        return "--start-here cannot run with " + ", ".join(set_env) + " set."
    return ""


# The read-only tools run on their own: no posting option, report or other command may come with them.
_TOOL_OPTIONS = ("week_preview", "domain_preflight")
_TOOL_ONLY = {"assume_live": "week_preview", "week_start": "week_preview", "preflight_limit": "domain_preflight"}
_NOT_WITH_TOOLS = (
    "dry_run", "pillar", "slot", "force", "start_here", "publish", "sharing_kit", "record_manual", "headline", "url",
    "reel", "no_send", "growth_report", "ledger_report", "curriculum_report", "resolve_lesson",
)


def tool_problem(args: argparse.Namespace) -> str:
    """'' when --week-preview / --domain-preflight and their options are used correctly (or not at all)."""
    def given(name: str) -> bool:  # 0 counts as given (so --preflight-limit 0 is refused, not ignored)
        value = getattr(args, name, None)
        return value is not None and value is not False and value != "" and value != []

    for option, owner in _TOOL_ONLY.items():
        if given(option) and not given(owner):
            return f"--{option.replace('_', '-')} only works with --{owner.replace('_', '-')}."
    tools = [name for name in _TOOL_OPTIONS if given(name)]
    if not tools:
        return ""
    if len(tools) > 1:
        return "--week-preview and --domain-preflight run separately."
    other = [name for name in _NOT_WITH_TOOLS if given(name)]
    if getattr(args, "reel_count", 3) != 3:
        other.append("reel_count")
    if other:
        return (f"--{tools[0].replace('_', '-')} cannot be combined with "
                + ", ".join("--" + n.replace("_", "-") for n in other) + ".")
    if given("preflight_limit") and args.preflight_limit < 1:
        return "--preflight-limit must be 1 or more."
    if given("week_start"):
        try:
            date.fromisoformat(args.week_start)  # the same parser --week-preview uses, so a value that passes here works there
        except ValueError:
            return "--week-start must be a date like 2026-12-14."
    return ""


def _laptop(env=os.environ) -> bool:
    """G34: anything but a GitHub Actions job (GITHUB_ACTIONS=true with an event name) is a laptop run."""
    return not (env.get("GITHUB_ACTIONS", "").strip() == "true" and env.get("GITHUB_EVENT_NAME", "").strip())


def lesson_run_problem(dry_run: bool, env=os.environ) -> str:
    """'' when a lesson or build run may go ahead. D6, then D9; both stop before the ledger is touched."""
    try:
        cur = load_curriculum()
    except (OSError, ValueError) as exc:
        return f"Could not read the curriculum: {exc}."
    if dry_run:
        return ""
    if not cur.live:
        return "lesson posts start when the weekly plan is live."
    if _laptop(env):
        return "lesson posts publish only from GitHub Actions."
    return ""


def _optional_choice(cli_value: str | None, env_name: str, valid: set[str]) -> str | None:
    value = cli_value or os.getenv(env_name, "").strip() or None
    if value == "auto":
        return None
    if value and value not in valid:
        raise ValueError(f"{env_name}={value!r} is not one of: {', '.join(sorted(valid))}")
    return value


def entry_id(tracker: ledger.Tracker | None, status: str) -> str:
    """`<slot_id>/<run_id or "local">/<attempt>/<status>`: the same event always gets the same ID (S2.2)."""
    if tracker is None:
        return ""
    record = tracker.record
    return f"{record['slot_id']}/{record.get('run_id') or 'local'}/{record.get('attempts') or 0}/{status}"


IMAGE_SOURCES = ("svg", "card", "album", "text", "design")  # the optional history field image_source (P1.3-0; "design": P1.3-1b-2a)


def image_source_of(draft) -> str | None:
    """What carried the post's picture, for history: "svg" (Claude-designed card), "card" (standard code-drawn card),
    "album" (2+ album cards), "text" (no picture), or None for a poll, which never has one. Old entries lack the field."""
    images = getattr(draft, "images", None)
    if images is not None:  # album drafts (cheat sheet, interview prep, study notes)
        return "album" if len(images) >= 2 else "text"
    if not hasattr(draft, "image"):
        return None
    if not draft.image:
        return "text"
    source = getattr(draft, "image_source", "card")
    return source if source in ("svg", "design") else "card"


def _record(
    history: list[dict], now: datetime, pillar: Pillar, slot: str, draft: Draft | PollDraft, status: str, message_id: int | None = None,
    tracker: ledger.Tracker | None = None,
) -> None:
    entry = {
        "date": to_ist(now).date().isoformat(),
        "slot": slot,
        "pillar": pillar.key,
        "headline": draft.headline,
        "urls": draft.urls,
        "status": status,
    }
    if message_id:
        entry["message_id"] = message_id  # the post's place in the channel: t.me/<channel>/<message_id>
    if tracker is not None:
        entry["entry_id"] = entry_id(tracker, status)
    for name in ("lesson_id", "series", "part", "track", "level", "subtopics", "project_notes", "page_url", "reused_urls",
                 "covers", "theme"):  # covers/theme: PRACTICE recaps (P1.2b)
        value = getattr(draft, name, None)
        if value not in (None, "", ()):
            entry[name] = list(value) if isinstance(value, tuple) else value

    # What the post taught, so the weekly cheat sheet and quiz can be built from it.
    if getattr(draft, "notes", ()):
        entry["notes"] = list(draft.notes)
    if getattr(draft, "try_it", ""):
        entry["try_it"] = draft.try_it
    if getattr(draft, "card", None):
        entry["card"] = card_to_dict(draft.card)  # lets the sharing kit draw a wide LinkedIn/X version later
    source = image_source_of(draft)
    if source:
        entry["image_source"] = source  # optional; read with entry.get("image_source"), absent on older entries
    design = getattr(draft, "design_meta", None)
    if design and getattr(draft, "image_source", "") == "design":
        entry["design"] = design_step.sanitize_meta(design)  # optional; feeds the Director's `recent` designs later
    if pillar.is_poll:
        entry["kind"] = draft.kind  # survey or quiz: the next poll takes the other one
    if getattr(draft, "affiliate", ""):
        entry["affiliate"] = draft.affiliate  # keeps links from repeating too soon or twice in a day
    history.append(entry)


def _resolve_pillar(pillar: Pillar, history: list[dict], now: datetime, practice_ctx: practice.Context | None = None) -> Pillar:
    """Albums (cheat sheet, interview prep, study notes) are built from lessons; with too few, another pillar runs.
    Lesson entries count only when PRACTICE may link them (confirmed published, known, recent: P1.2b)."""
    if pillar.is_album:
        kind = KINDS[pillar.key]
        lessons = len(week_lessons(practice.recap_history(history, practice_ctx), now, kind.lookback))
        if lessons < kind.min_lessons:
            fallback = PILLARS[kind.fallback]
            log.warning("Only %d lessons (need %d); posting %s instead of %s.", lessons, kind.min_lessons, fallback.name, pillar.name)
            return fallback
    return pillar


def _tell_admin(config: Config, text: str, *, silent: bool = False) -> None:
    """A note to the admin chat. Best effort: it never stops a run."""
    if not (config.telegram_bot_token and config.admin_chat_id):
        return
    try:
        Telegram(config.telegram_bot_token).send_message(config.admin_chat_id, text, silent=silent)
    except PublishError as exc:
        log.warning("Could not send a note to the admin: %s", exc)


def _alert_conflicts(config: Config, tracker: ledger.Tracker) -> int:
    """S7 (rev 9 §3, C-18, B.9): open conflict keys not yet in a claim record's `alerted` go to the admin, one message
    per lesson. Only after a successful send are the keys added to `alerted` locally; the final save persists them
    with the union merge (no extra push). Best effort: it never changes claim state, slot state or channel sends.
    Returns the number of messages sent."""
    if not (config.telegram_bot_token and config.admin_chat_id):
        return 0
    try:
        doc = ledgerdoc.doc_from_records(list(tracker.records))
        v = ledgerdoc.view(doc)
    except Exception as exc:  # noqa: BLE001 - an unreadable ledger already blocks every lesson; alerts are extra
        log.warning("Lesson conflicts not checked (%s)", type(exc).__name__)
        return 0
    sent = 0
    for lesson_id, analysis in sorted(v.analyses.items()):
        keys = list(analysis.open) + (lessonrec.k5_alert_keys(analysis) if analysis.k5 else [])
        new = [k for k in keys if k not in doc.lessons[lesson_id].alerted]
        if not new:
            continue
        text = (f"⚠️ Lesson {html.escape(lesson_id)} is blocked by {len(new)} open conflict"
                f"{'' if len(new) == 1 else 's'} in ledger.json:\n"
                + "\n".join(f"<code>{html.escape(k, quote=False)}</code>" for k in new)  # copyable as-is
                + f"\nNothing is sent for it until you check the channel and run "
                  f"<code>python main.py --resolve-lesson {html.escape(lesson_id)} ...</code> on your laptop.")
        try:
            Telegram(config.telegram_bot_token).send_message(config.admin_chat_id, text)
        except PublishError as exc:
            log.warning("Could not send the conflict alert for %s: %s", lesson_id, exc)
            continue  # not recorded: the next run alerts again
        sent += 1
        _remember_alerted(tracker, lesson_id, new)
    if sent:
        try:
            ledger.save(tracker.path, tracker.records)
        except OSError as exc:  # the next run alerts again
            log.warning("Could not save the alerted keys: %s", exc)
    return sent


def _remember_alerted(tracker: ledger.Tracker, lesson_id: str, keys: list[str]) -> None:
    """Adds the keys to this lesson's claim record (the bot's only write to `alerted`)."""
    for record in tracker.records:
        if (isinstance(record, dict) and record.get("kind") == "lesson_claim" and record.get("lesson_id") == lesson_id
                and record.get("slot_id") == f"lesson:{lesson_id}" and isinstance(record.get("alerted"), list)):
            record["alerted"] = sorted(set(record["alerted"]) | set(keys))
            return


def _ledger_path() -> str:
    return os.getenv("LEDGER_PATH", "").strip() or ledger.DEFAULT_PATH


def _note_missed(config: Config, path: str, records: list[dict], now: datetime, label_for=None) -> list[dict]:
    """Record every recent slot whose window closed with no run, and tell the admin once (silently)."""
    missed = ledger.find_missed(records, now, label_for=label_for)
    if missed:
        ledger.save(path, records)
        names = "\n".join("• " + html.escape(ledger.describe(record)) for record in missed)
        log.warning("Missed slots: %s", ", ".join(record["slot_id"] for record in missed))
        _tell_admin(config, f"⚠️ Missed, nothing was posted (no run started in time):\n{names}", silent=True)
    return missed


def _ignore_stale_event(config: Config, event: eventslot.SlotEvent, now: datetime, dry_run: bool, label_for=None) -> int:
    """A scheduled event that arrived too late (or too early) posts nothing (P1.2c Option A).

    It only records slots whose window closed with no run, with one silent note to the admin; a slot that is merely
    late, or already handled, gets no note. A dry run touches nothing.
    """
    log.warning("%s Nothing to do.", event.describe())
    if dry_run:
        return 0
    try:
        _note_missed(config, _ledger_path(), ledger.load(_ledger_path()), now, label_for)
    except Exception as exc:  # the workflow's failure alert reports it
        log.error("Could not check the ledger for missed slots: %s", redact(f"{type(exc).__name__}: {exc}", _secret_values(config)))
        return 1
    return 0


def _open_slot(config: Config, now: datetime, slot: str, pillar: Pillar, force: bool, label_for=None,
               day: date | None = None) -> ledger.Tracker | None:
    """Look the slot up in the ledger before any work. Returns its tracker, or None when this run must not post.
    `label_for` names the post type of a missed slot (P1.2c-1: the same choice as the run's own schedule). `day` is
    the slot's IST date when a scheduled event named it (P1.2c Option A); otherwise today's."""
    path = _ledger_path()
    records = ledger.load(path)
    trigger = ledger.trigger_from_env()
    sid = ledger.slot_id(day or to_ist(now).date(), slot)

    _note_missed(config, path, records, now, label_for)

    verdict = ledger.decide(records, sid, trigger=trigger, now=now, force=force)
    if not verdict.run:
        log.info("%s Nothing to do.", verdict.reason)
        record = ledger.find(records, sid)
        if verdict.uncertain:
            if record is not None and not record.get("alerted"):  # said once, not by every later run
                record["alerted"] = True
                ledger.save(path, records)
                _tell_admin(
                    config,
                    f"⚠️ {html.escape(verdict.reason)} It was not posted again. Check the channel. "
                    "To post it anyway, run the workflow by hand with extra_post ticked.",
                )
        elif trigger not in ledger.SCHEDULED_TRIGGERS:  # a person asked for this run: say why nothing happened
            _tell_admin(
                config,
                f"ℹ️ {html.escape(verdict.reason)} Nothing was posted. For a deliberate extra post, run it again with "
                "extra_post ticked (or --force).",
            )
        return None

    record = ledger.begin(
        records, sid, slot=slot, pillar=pillar.key, trigger=trigger, now=now,
        run_id=os.getenv("GITHUB_RUN_ID", "").strip(), extra=force,
    )
    ledger.save(path, records)
    log.info("Slot ID: %s | trigger: %s | attempt %s", record["slot_id"], trigger, record["attempts"])
    return ledger.Tracker(path, records, record)


def _review_label(slot: str, pillar: Pillar, tracker: ledger.Tracker | None, growth_note: str, lesson_note: str = "") -> str:
    label = f"{SLOT_LABEL[slot]} IST, {pillar.name}"
    if lesson_note:
        label += f" | {lesson_note}"
    if tracker is not None:
        label += f" | slot {tracker.slot_id}"
        delay = ledger.delay_minutes(tracker.record)
        if delay is not None and delay >= 15:
            label += f", started {delay} min late"
    label += f" | {growth_note}" if growth_note else ""
    if approval_turned_off():  # G29: the admin sees that the variable is set off and ignored
        label += f" | ⚠️ {APPROVAL_IGNORED}"
    return label


def _execute(config: Config, dry_run: bool, now: datetime, slot: str, pillar: Pillar, tracker: ledger.Tracker | None = None) -> int:
    history = history_mod.load_history(config.history_path)
    seen = history_mod.seen_urls(history)

    client = anthropic.Anthropic(api_key=config.anthropic_api_key)
    # P1.3-1b-2a: None unless DESIGN_ENGINE is on AND (this is a dry run OR DESIGN_ENGINE_LIVE is also on), so a normal run
    # does exactly what it did before. Every post still waits for the admin's approval.
    design = design_step.DesignStep.from_env(client, dry_run=dry_run)
    rejected_designs: list[dict] = []  # design metadata of drafts the admin rejected (regenerate fills it)

    recap_ctx = _practice_context(history, tracker, now) if (pillar.is_album or pillar.is_poll) else None
    pillar = _resolve_pillar(pillar, history, now, recap_ctx)
    if tracker is not None:  # S7: every real run reports lesson-claim conflicts nobody has been told about yet
        _alert_conflicts(config, tracker)
    lesson_ctx = None
    if pillar.track:  # LEARN / BUILD: the next curriculum lesson, or the track's fallback pillar
        pillar, lesson_ctx = _choose_lesson(config, pillar, history, seen, tracker, now, dry_run)
    affiliates = load_affiliates(os.getenv("AFFILIATES_PATH", "").strip() or DEFAULT_AFFILIATES_PATH)

    growth_note = ""
    if not dry_run and config.telegram_bot_token and config.telegram_channel_id:
        # Best effort: save today's subscriber count before posting, so growth can be compared per post.
        growth_note = growth.record(
            Telegram(config.telegram_bot_token), config.telegram_channel_id,
            os.getenv("SUBSCRIBERS_PATH", "").strip() or growth.DEFAULT_PATH, now, slot, pillar.key,
        )

    avoidance: Avoidance | None = None  # set for news and tool posts when a subtopic is saturated (P1.2b)
    if lesson_ctx is not None and lesson_ctx.lesson is not None:
        def make_draft(extra_history: list[dict]):  # Regenerate drafts the same lesson again
            draft = lessondraft.draft_lesson(
                client, model=config.model, handle=config.channel_handle, cur=lesson_ctx.cur, lesson=lesson_ctx.lesson,
                material=lesson_ctx.material, seen=seen, previous=lesson_ctx.previous,
                project_so_far=lesson_ctx.project_notes,
            )
            if design is not None:  # the design engine goes first; the SVG and standard cards below skip a drawn draft
                draft = design.apply(draft, pillar, config.channel_handle, recent=design_step.recent_designs(history),
                                     rejected=rejected_designs)
            if not _is_off(os.getenv("SVG_CARDS")):
                draft = with_svg_image(draft, pillar, config.channel_handle, client, config.model)
            return with_image(draft, pillar, config.channel_handle)

    elif pillar.is_poll:
        # Polls need no web research: Claude writes one from the week's published posts.
        def make_draft(extra_history: list[dict]) -> Draft | PollDraft:
            return draft_poll(client, model=config.model, history=history + extra_history, now=now, practice_ctx=recap_ctx)

    elif pillar.is_album:
        # The cheat sheet recaps the week's own lessons, so it needs no web research either.
        def make_draft(extra_history: list[dict]) -> Draft | PollDraft | CheatSheetDraft:
            return draft_cheatsheet(
                client, model=config.model, handle=config.channel_handle, pillar=pillar,
                history=history + extra_history, now=now, practice_ctx=recap_ctx,
            )

    else:
        avoidance = _avoidance(history, now) if pillar.key in AVOIDING_PILLARS else None
        sources = gather_sources(config.tavily_api_keys, pillar, seen)
        if not sources:
            raise RunFailed("No unseen research results found.")
        log.info("Collected %d sources", len(sources))
        if not _is_off(os.getenv("DEEP_SOURCES")):  # rank the candidates and read the best in full; falls back silently
            sources = prepare_sources(client, config.model, pillar, sources, config.tavily_api_keys)

        def make_draft(extra_history: list[dict]) -> Draft | PollDraft:
            draft = draft_post(
                client,
                model=config.model,
                handle=config.channel_handle,
                pillar=pillar,
                sources=sources,
                history=history + extra_history,
                now=now,
                # Only when a subtopic is saturated, so an ordinary post is drafted exactly as before P1.2b.
                **({"avoid": avoidance.prompt_lines, "avoid_hits": avoidance.hits} if avoidance else {}),
            )
            if not dry_run:  # a dry run publishes nothing, and a Telegraph page is public
                draft = with_notes_page(draft, config.channel_handle)
            draft = with_affiliate(draft, affiliates, pillar, history + extra_history, now)
            if design is not None:  # the design engine goes first; the SVG and standard cards below skip a drawn draft
                draft = design.apply(draft, pillar, config.channel_handle, recent=design_step.recent_designs(history),
                                     rejected=rejected_designs)
            if not _is_off(os.getenv("SVG_CARDS")):  # Claude designs the card; any failure falls back to the standard one
                draft = with_svg_image(draft, pillar, config.channel_handle, client, config.model)
            return with_image(draft, pillar, config.channel_handle)

    try:
        draft = make_draft([])
    except DraftError as exc:
        raise RunFailed(str(exc)) from exc

    if dry_run:
        print("\n----- DRAFT (dry run, not published) -----\n")
        print(draft.text)
        print("\n------------------------------------------")
        images = list(getattr(draft, "images", ())) or ([draft.image] if getattr(draft, "image", None) else [])
        os.makedirs(PREVIEW_DIR, exist_ok=True)
        for number, image in enumerate(images, 1):
            suffix = f"-{number}" if len(images) > 1 else ""
            path = os.path.join(PREVIEW_DIR, f"{pillar.key}-{slot}{suffix}.png")
            with open(path, "wb") as fh:
                fh.write(image)
            print(f"Info card saved to {path}")
        if not images and not isinstance(draft, PollDraft):
            print("No info card (this would go out as text only).")
        if images:
            print("\n----- INSTAGRAM CAPTION -----\n")
            print(instagram.build_caption(draft.text, pillar.key))
        page = getattr(draft, "page", None)
        if page is not None:
            print(f"Lesson page ready ({page.words} words): {page.title}")
            print("  " + " | ".join(page.contents))
            print("(A dry run creates no page; a real run creates it only after Approve.)")
        notes_page = getattr(draft, "notes_page", None)
        if notes_page:
            print(f"Notes page ready ({notes_page.words} words, {len(notes_page.sections)} sections): {notes_page.title}")
            print("(Not published in a dry run; a real run adds the 'Read the full notes' link.)")
        if design is not None:
            for line in design.report_lines():
                print(line)
        for note in _draft_notes(draft, avoidance):
            print(note)
        return 0

    tg = Telegram(config.telegram_bot_token)
    try:
        # Every post needs the admin's approval (REQUIRE_APPROVAL is ignored): no draft reaches the channel without it.
        def regenerate(rejected: list) -> Draft | PollDraft:
            if design is not None:
                rejected_designs[:] = design_step.rejected_designs(rejected)
            new = make_draft([{"headline": d.headline, "urls": d.urls, "pillar": pillar.key} for d in rejected])
            _send_lesson_page_preview(tg, config, new)
            _send_draft_notes(tg, config, new, avoidance)
            return new

        if tracker:
            tracker.mark(ledger.AWAITING, pillar=pillar.key, headline=draft.headline, lesson_id=getattr(draft, "lesson_id", None))
        _send_lesson_page_preview(tg, config, draft)
        _send_draft_notes(tg, config, draft, avoidance)
        decision, draft = review(
            tg,
            config.admin_chat_id,
            draft,
            regenerate,
            deadline=time.monotonic() + config.approval_timeout_min * 60,
            label=_review_label(slot, pillar, tracker, growth_note, _lesson_note(lesson_ctx, draft)),
            timeout_min=config.approval_timeout_min,
        )
        if decision is Decision.EXPIRED:
            log.warning("No response within %d min; nothing published.", config.approval_timeout_min)
            if tracker:  # no answer means skip: an automatic run never offers this slot again
                tracker.mark(ledger.EXPIRED, headline=draft.headline)
            return 0
        if decision is Decision.SKIPPED:
            log.info("Skipped by admin: %s", draft.headline)
            if tracker:
                tracker.mark(ledger.SKIPPED, headline=draft.headline)
            _record(history, now, pillar, slot, draft, "skipped", tracker=tracker)
            history_mod.save_history(config.history_path, history)
            return 0
        if decision is not Decision.APPROVED:  # only an approved draft can ever reach the channel
            raise RunFailed(f"Unexpected review outcome {decision!r}; nothing was published.")

        if isinstance(draft, lessondraft.LessonDraft):
            draft = _lesson_after_approve(config, tracker, draft, history)

        repo = None
        if tracker:  # saved before sending: if the run dies here, the next one knows the post may be out
            repo = _secure_before_send(config, tracker, draft, pillar)
            # Set immediately before the Telegram call: from here on the post may be in the channel.
            tracker.mark(ledger.PUBLISHING, send_started=ledger.stamp(tracker.clock()))
        try:
            message_id = draft.send(tg, config.telegram_channel_id)
        except PublishError as exc:
            if not getattr(exc, "uncertain", False):  # Telegram refused it, so nothing was posted
                page_url = getattr(draft, "page_url", "")
                if page_url:  # the page was made after Approve: edit it to a stub (an uncertain send keeps it)
                    _stub_page(draft)
                if tracker:
                    _claim_fact(tracker, lessonrec_released())
                    tracker.mark(ledger.FAILED, reason=str(exc)[:300], orphan_page=page_url or None)
                if page_url:
                    raise RunFailed(f"{exc} (the lesson page {page_url} was replaced by a stub)") from exc
            raise
    except PublishError as exc:
        raise RunFailed(str(exc)) from exc
    finally:
        _log_design_report(design)  # a live run: the Director's calls and spend, once, covering every regenerate
    if tracker:
        _claim_fact(tracker, lessonrec_published(message_id))
        tracker.mark(ledger.PUBLISHED, message_id=message_id)
    log.info("Published message %s: %s", message_id, draft.headline)

    _record(history, now, pillar, slot, draft, "published", message_id, tracker)
    history_mod.save_history(config.history_path, history)
    if repo is not None:
        claim_mod.push_posted(repo)  # D2: best effort; the final save step still runs

    if not _is_off(os.getenv("INSTAGRAM_KIT")) and config.admin_chat_id:
        # Best effort, after the history is saved: the card and caption to post on Instagram by hand.
        instagram.send_kit(
            tg, config.admin_chat_id, draft, pillar.key,
            os.getenv("INSTAGRAM_HANDLE", "").strip().lstrip("@") or instagram.DEFAULT_HANDLE,
        )
    if to_ist(now).weekday() == 6 and slot == "am" and config.admin_chat_id and not _is_off(os.getenv("SHARING_KIT")):
        _send_sharing_kit(client, tg, config, history, now)  # once a week, with the cheat sheet
    return 0


# P1.2b: news and tool posts steer away from saturated subtopics (P1.2 rev 1 §5).
# Roundup interpretation: rev 1 is contradictory. Its §2 drafter row and its §5 avoidance row list "repos, workflows,
# research, roundup", but its specific §5 row says "Roundup | Exempt from avoidance (it is a news digest), but counted".
# The specific row wins (owner decision, 2026-12-12): the roundup gets no avoidance list, yet its published posts
# still count towards saturation like any other non-recap post.
AVOIDING_PILLARS = frozenset({"repos", "workflows", "research"})


@dataclass(frozen=True)
class Avoidance:
    cur: curriculum.Curriculum
    topics: tuple[curriculum.TopicCount, ...]  # each saturated subtopic

    @property
    def prompt_lines(self) -> tuple[str, ...]:
        return tuple(f"{self.cur.subtopics[t.subtopic].name} ({t.new} posts)" for t in self.topics)

    def hits(self, texts: list[str]) -> list[str]:
        """Names of the saturated subtopics these texts touch. Advisory: on any error, none."""
        try:
            ids = curriculum.matching(self.cur, [t.subtopic for t in self.topics], [t for t in texts if isinstance(t, str)])
            return [self.cur.subtopics[i].name for i in ids]
        except Exception as exc:
            log.warning("Could not check the draft against saturated subtopics (%s).", exc)
            return []


def _avoidance(history: list[dict], now: datetime) -> Avoidance | None:
    """Saturated subtopics for this news or tool post. Best effort: without the curriculum nothing is avoided."""
    try:
        cur = load_curriculum()
        topics = tuple(curriculum.saturated(cur, history, now))
    except Exception as exc:  # advisory only: a bad curriculum or history entry must never stop a post
        log.warning("Subtopic avoidance is off for this post (%s: %s).", type(exc).__name__, exc)
        return None
    if topics:
        log.info("Saturated subtopics this week: %s", ", ".join(f"{t.subtopic} ({t.new})" for t in topics))
    return Avoidance(cur, topics) if topics else None


def _practice_context(history: list[dict], tracker: ledger.Tracker | None, now: datetime) -> practice.Context | None:
    """What PRACTICE needs for a recap. Without it a recap uses no lesson entry at all (never an unconfirmed one)."""
    try:
        return practice.build(load_curriculum(), history, _ledger_records(tracker), now)
    except Exception as exc:  # fail closed for lessons (none are used), never for the recap itself
        log.warning("This recap links no lessons: the curriculum, ledger or history could not be read (%s: %s).",
                    type(exc).__name__, exc)
        return None


def _log_design_report(design) -> None:
    """The Director's calls, spend and chosen designs for this run, in the run log. No prompts, replies, post text or keys.
    Nothing to say when the Director is off. A failure here is logged by type only and never stops a post."""
    if design is None:
        return
    try:
        for line in design.report_lines():
            log.info(line)
    except Exception as exc:
        log.warning("Could not log the design report (%s).", type(exc).__name__)


def _draft_notes(draft, avoidance: Avoidance | None) -> list[str]:
    """Lines for the admin (and the dry-run output): the lessons a recap covers, and saturated subtopics it touches."""
    notes = []
    covers = tuple(getattr(draft, "covers", ()) or ())
    if covers:
        line = "📚 Practice: covers " + ", ".join(covers)
        if getattr(draft, "theme", ""):
            line += f" (main theme {draft.theme})"
        notes.append(line)
    if avoidance is not None:
        texts = [getattr(draft, "headline", ""), *getattr(draft, "notes", ()), getattr(draft, "try_it", "")]
        hit = avoidance.hits(texts)
        if hit:
            notes.append(
                "⚠️ This draft is about " + ", ".join(hit)
                + f", already covered {curriculum.SATURATION_MIN_NEW}+ times in {curriculum.SATURATION_DAYS} days."
            )
    return notes


def _send_draft_notes(tg, config: Config, draft, avoidance: Avoidance | None) -> None:
    """Best effort, to the admin chat only, before the draft's preview."""
    notes = _draft_notes(draft, avoidance)
    if not notes or not config.admin_chat_id:
        return
    try:
        tg.send_message(config.admin_chat_id, html.escape("\n".join(notes), quote=False))
    except PublishError as exc:
        log.warning("Could not send the draft notes to the admin: %s", exc)


@dataclass(frozen=True)
class LessonContext:
    cur: curriculum.Curriculum
    lesson: curriculum.Lesson | None
    reason: str = ""
    material: lessons.LessonSources | None = None
    previous: tuple | None = None
    project_notes: list = field(default_factory=list)


def load_curriculum() -> curriculum.Curriculum:
    return curriculum.load(os.getenv("CURRICULUM_PATH", "").strip() or curriculum.DEFAULT_PATH)


def _plan_curriculum() -> curriculum.Curriculum | None:
    """The curriculum for choosing the slot's post type (P1.2c-1). None when it cannot be read: the run then uses the
    legacy schedule, exactly as before P1.2c, and never stops for this."""
    try:
        return load_curriculum()
    except Exception as exc:
        log.warning("Could not read the curriculum for the weekly plan (%s: %s); using the legacy schedule.",
                    type(exc).__name__, exc)
        return None


def _ledger_records(tracker: ledger.Tracker | None) -> list:
    if tracker is not None:
        return tracker.records
    return ledger.load(os.getenv("LEDGER_PATH", "").strip() or ledger.DEFAULT_PATH)  # read only (a dry run)


def _project_notes(cur: curriculum.Curriculum, lesson: curriculum.Lesson, history: list[dict]) -> list[str]:
    """`project_notes` of the earlier published steps of this BUILD series, in part order."""
    earlier = {l.id: l.part for l in cur.get_series(lesson.series).lessons if l.part < lesson.part}
    entries = sorted((e for e in history if isinstance(e, dict) and e.get("lesson_id") in earlier
                      and e.get("status") == "published"), key=lambda e: earlier[e["lesson_id"]])
    return [f"Step {earlier[e['lesson_id']]}: {n}" for e in entries for n in e.get("project_notes") or []]


def _choose_lesson(config: Config, pillar: Pillar, history: list[dict], seen: set, tracker, now: datetime,
                   dry_run: bool = False):
    """The track's next lesson with its official material, or the fallback pillar and the reason (rev 2 §3)."""
    cur = load_curriculum()
    records = _ledger_records(tracker)
    selection = lessons.select_lesson(cur, history, records, pillar.track, now)
    fallback = PILLARS[pillar.fallback]
    if selection.lesson is None:
        log.warning("%s; posting %s instead.", selection.reason, fallback.name)
        return fallback, LessonContext(cur, None, selection.reason)
    lesson = selection.lesson
    refusal = lessons.ensure_publishable(lesson.id, history, records)
    if refusal:
        log.warning("%s; posting %s instead.", refusal, fallback.name)
        return fallback, LessonContext(cur, None, f"Fallback: {refusal}")
    try:
        material = lessons.gather_lesson_sources(config.tavily_api_keys, cur, lesson, history, seen)
    except Exception as exc:  # search failures fall back like "no official source"
        log.warning("Official-source search failed for %s (%s)", lesson.id, type(exc).__name__)
        material = None
    if material is None or not material.sources:
        reason = f"Fallback: no official source found for {lesson.id}"
        log.warning("%s; posting %s instead.", reason, fallback.name)
        if not dry_run:  # a dry run sends nothing, not even this note
            _tell_admin(config, f"ℹ️ {html.escape(reason)} on {', '.join(lesson.sources)}. It stays next; "
                                f"{html.escape(fallback.name)} runs in this slot.", silent=True)
        return fallback, LessonContext(cur, None, reason)
    note = f"Lesson {lesson.id}"
    if selection.reason:
        note += f" ({selection.reason})"
    if selection.attempt > 1:
        note += f", offered again (attempt {selection.attempt})"
    previous = lessons.previous_link(cur, lesson, history, records)
    return pillar, LessonContext(cur, lesson, note, material, previous, _project_notes(cur, lesson, history))


def _lesson_note(ctx, draft) -> str:
    if ctx is None:
        return ""
    if ctx.lesson is None:
        return ctx.reason
    series = ctx.cur.get_series(ctx.lesson.series)
    note = (f"{ctx.reason} · {series.title} · part {ctx.lesson.part}/{series.parts} · "
            f"{ctx.cur.levels[ctx.lesson.level].name}")
    if getattr(draft, "reused_from", ""):
        note += f" | Reuses docs URL first cited in {draft.reused_from}"
    return note


def _send_lesson_page_preview(tg: Telegram, config: Config, draft) -> None:
    """The lesson page goes to the admin as a file with the preview: no Telegraph page exists before Approve."""
    page = getattr(draft, "page", None)
    if page is None or not config.admin_chat_id:
        return
    try:
        tg.send_document(config.admin_chat_id, notes_page.lesson_html(page, config.channel_handle), "lesson-page.html",
                         caption=html.escape("📄 Lesson page (created only after you approve): " + " | ".join(page.contents))[:1000])
    except PublishError as exc:
        log.warning("Could not send the lesson page preview: %s", exc)


def _lesson_after_approve(config: Config, tracker, draft, history: list[dict]):
    """Approve → ensure_publishable again → the Telegraph page → the link in the caption (rev 2 §B, rev 6 §1.2)."""
    def fail(reason: str, page=None, stub=None):
        if stub is not None:
            try:
                stub()
            except notes_page.NotesError as exc:
                log.warning("Could not stub the lesson page: %s", exc)
        if tracker:
            tracker.mark(ledger.FAILED, reason=reason[:300], orphan_page=page.url if page is not None else None)
        raise RunFailed(reason + ". Nothing was sent.")

    refusal = lessons.ensure_publishable(draft.lesson_id, history, _ledger_records(tracker))
    if refusal:
        fail(refusal)
    try:
        created = notes_page.create_lesson_page(draft.page, handle=config.channel_handle)
    except notes_page.NotesError as exc:
        log.warning("Lesson page failed: %s", exc)
        fail("lesson page could not be created")
    stub = _page_stubber(created, draft.headline)
    if tracker:
        tracker.stub_page = stub  # lets _close_failed stub it if the run stops before the send (audit M1)
        tracker.mark(ledger.AWAITING, page_url=created.url, lesson_id=draft.lesson_id)
    text = lessondraft.add_page_link(draft.text, created.url)
    if visible_length(text) > CAPTION_MAX_CHARS:  # G38: fail closed; never drop the lesson's page link
        fail(f"the caption is over {CAPTION_MAX_CHARS} characters with the lesson-page link", page=created, stub=stub)
    return replace(draft, text=text, page_url=created.url, stub_page=stub)


def _page_stubber(created, title: str):
    """Replaces the page by a stub at most once, however many failure paths ask for it."""
    done: list = []

    def stub() -> None:
        if done:
            return
        done.append(True)
        notes_page.stub_lesson_page(created, title)
    return stub


def lessonrec_published(message_id: int) -> dict:
    return {"kind": "published", "by": "bot", "message_id": message_id}


def lessonrec_released() -> dict:
    return {"kind": "released", "by": "bot"}


def _claim_fact(tracker: ledger.Tracker, fact: dict) -> None:
    """Add a bot fact to this run's own owner entry (never another owner's). No-op without a pushed claim."""
    copy = getattr(tracker, "claim_copy", None)
    if not copy or not tracker.record.get("lesson_id"):
        return
    tracker.records.append(claim_mod.with_fact(copy, fact))


def _secure_before_send(config: Config, tracker: ledger.Tracker, draft, pillar: Pillar):
    """Mark the attempt `publishing` and make that durable on GitHub before the send (D1), or claim the lesson (D8).

    Returns the repo for the post-send push (None for a laptop run, which never pushes). Raises RunFailed, with
    nothing sent, when the state cannot be confirmed on GitHub or the lesson claim is refused.
    """
    repo = claim_mod.repo_from_env(tracker.path)
    lesson_id = getattr(draft, "lesson_id", None)
    fields = {"pillar": pillar.key, "headline": draft.headline}
    if lesson_id:
        fields.update(lesson_id=lesson_id, series=getattr(draft, "series", None), part=getattr(draft, "part", None),
                      page_url=getattr(draft, "page_url", None), urls=list(getattr(draft, "urls", ()) or ()) or None)
    if repo is not None:
        fields["checkpoint"] = True
    tracker.mark(ledger.PUBLISHING, **fields)
    if repo is None:
        log.info("Local run: nothing is pushed. Commit history.json, ledger.json and subscribers.csv afterwards.")
        return None
    record = tracker.record
    if lesson_id:
        notes: list[str] = []

        def keep(copy: dict) -> None:  # our owner entry may be on GitHub from now on (audit M1)
            tracker.claim_copy = copy
            tracker.records.append(copy)

        outcome = claim_mod.claim(repo, lesson_id=lesson_id, tracker=tracker, now_stamp=ledger.stamp(tracker.clock()),
                                  on_refused_push=notes.append, on_pushed=keep)
        if outcome.pushed and getattr(tracker, "claim_copy", None) is None:
            keep(outcome.copies[0])
        if outcome.status == "confirmed":
            tracker.mark(ledger.PUBLISHING, claim_token=outcome.identity[3])
            return repo
        _stub_page(draft)
        if outcome.status == "refused":
            tracker.mark(ledger.FAILED, reason=outcome.reason[:300])
            _tell_admin(config, f"⛔ Approved, but not published: {html.escape(outcome.reason)}. Nothing was sent.")
            raise RunFailed(outcome.reason)
        if outcome.status == "selfcheck":
            tracker.mark(ledger.FAILED, reason=outcome.reason[:300])
            _tell_admin(config, f"⛔ Approved, but not published: {html.escape(outcome.reason)}. Nothing was sent.")
            raise RunFailed(outcome.reason)
        if outcome.pushed:
            _claim_fact(tracker, lessonrec_released())  # nothing reached the channel: end our own liveness
        log.warning("Lesson claim not confirmed: %s", outcome.reason)
    elif claim_mod.checkpoint(repo, record["slot_id"], str(record.get("run_id") or ""), int(record.get("attempts") or 0)):
        return repo
    else:
        _stub_page(draft)
    tracker.mark(ledger.FAILED, reason=claim_mod.NOT_CONFIRMED, checkpoint_unconfirmed=True)
    _tell_admin(config, "⛔ Approved, but not published: the state could not be saved to GitHub. Nothing was sent.")
    raise RunFailed(claim_mod.NOT_CONFIRMED)


def _stub_page(draft) -> None:
    """A lesson page made after Approve whose post was not sent is replaced by a stub (best effort)."""
    stub = getattr(draft, "stub_page", None)
    if callable(stub):
        try:
            stub()
        except Exception as exc:  # never hides the real outcome
            log.warning("Could not stub the lesson page: %s", exc)


def _send_sharing_kit(client, tg: Telegram, config: Config, history: list[dict], now: datetime) -> bool:
    """LinkedIn / X / Reddit posts about the week's best lesson, sent to the admin. Best effort."""
    try:
        kit = sharing.draft_sharing(
            client, model=config.model, lessons=sharing.candidates(history, now), now=now,
            channel_url=f"https://t.me/{config.channel_handle.lstrip('@')}",
        )
        sharing.send_kit(tg, config.admin_chat_id, kit, config.channel_handle)
    except Exception as exc:  # never costs a post: the channel post is already out
        log.warning("Could not make the sharing kit: %s", exc)
        return False
    return True


def _sharing_kit_command() -> int:
    try:
        config = load_config(False)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    if not config.admin_chat_id:
        log.error("Missing required environment variable: ADMIN_CHAT_ID")
        return 2
    ok = _send_sharing_kit(
        anthropic.Anthropic(api_key=config.anthropic_api_key), Telegram(config.telegram_bot_token), config,
        history_mod.load_history(config.history_path), datetime.now(timezone.utc),
    )
    print("Sharing kit sent to the admin chat." if ok else "No sharing kit made (see the log above).")
    return 0 if ok else 1


def _reel_command(count: int, send: bool) -> int:
    """Build a reel from the newest published posts, save it under reels/ and send it to the admin chat."""
    from autopost import reel as reel_mod

    try:
        config = load_config(False)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    handle = "@" + (os.getenv("INSTAGRAM_HANDLE", "").strip().lstrip("@") or instagram.DEFAULT_HANDLE)
    os.makedirs("reels", exist_ok=True)
    out = os.path.join("reels", f"{to_ist(datetime.now(timezone.utc)).date().isoformat()}-reel.mp4")
    try:
        made = reel_mod.create(
            anthropic.Anthropic(api_key=config.anthropic_api_key), config.model, history_mod.load_history(config.history_path), handle, out,
            count=count, voice=os.getenv("REEL_VOICE", "").strip() or reel_mod.DEFAULT_VOICE,
        )
    except Exception as exc:
        log.error("Could not make the reel: %s", exc)
        return 1
    print(f"Reel saved: {made['path']} ({made['seconds']} s)")
    if made.get("cover"):
        print(f"Cover saved: {made['cover']}")
    print(f"\nCaption:\n{made['caption']}")
    if send and config.admin_chat_id:
        try:
            tg = Telegram(config.telegram_bot_token)
            with open(out, "rb") as handle_file:
                tg.send_video(config.admin_chat_id, handle_file.read(), os.path.basename(out))
            if made.get("cover"):
                with open(made["cover"], "rb") as cover_file:  # as a file, so Telegram does not recompress it
                    tg.send_document(config.admin_chat_id, cover_file.read(), os.path.basename(made["cover"]), "Cover image: pick it as the cover when you post the reel.")
            tg.send_message(config.admin_chat_id, "Reel caption (tap to copy):\n\n<code>" + html.escape(made["caption"]) + "</code>", preview=False)
            print("Sent to the admin chat.")
        except Exception as exc:
            log.error("The reel was saved but could not be sent: %s", exc)
            return 1
    return 0


def _record_manual(headline: str | None, urls: list[str], now: datetime | None = None) -> int:
    """Remember a post sent by hand (from the Telegram studio skill) so the bot never covers the same topic or link."""
    headline = (headline or "").strip()
    if not headline:
        log.error("--record-manual needs --headline")
        return 2
    path = os.getenv("HISTORY_PATH", "").strip() or DEFAULT_HISTORY_PATH
    history = history_mod.load_history(path)
    when = to_ist(now or datetime.now(timezone.utc))
    history.append({
        "date": when.date().isoformat(), "slot": "manual", "pillar": "manual", "headline": headline,
        "urls": [u.strip() for u in urls if u.strip()], "status": "published",
    })
    history_mod.save_history(path, history)
    print(f"Recorded: {headline}")
    return 0


def _start_here(publish: bool) -> int:
    """The one-off pinned welcome post: previewed in the admin chat, then posted and pinned on request."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    target_name = "TELEGRAM_CHANNEL_ID" if publish else "ADMIN_CHAT_ID"
    target = os.getenv(target_name, "").strip()
    if not token or not target:
        log.error("Missing required environment variables: TELEGRAM_BOT_TOKEN and %s", target_name)
        return 2
    handle = os.getenv("INSTAGRAM_HANDLE", "").strip().lstrip("@") or instagram.DEFAULT_HANDLE
    tg = Telegram(token)
    try:
        if publish:
            message_id, pinned = starthere.publish(tg, target, handle)
            print(f"Posted message {message_id}." + ("" if pinned else " It could not be pinned: pin it by hand."))
        else:
            starthere.preview(tg, target, handle)
            print("Preview sent to the admin chat. Add --publish to post it to the channel and pin it.")
    except PublishError as exc:
        log.error("%s", exc)
        return 1
    return 0


def _resolve_lesson(args: argparse.Namespace) -> int:
    """--resolve-lesson: a laptop command that sends nothing; it reads and writes GitHub's ledger with your git access."""
    ledger_path = os.getenv("LEDGER_PATH", "").strip() or ledger.DEFAULT_PATH
    try:
        plan = curriculum.load(os.getenv("CURRICULUM_PATH", "").strip() or curriculum.DEFAULT_PATH)
    except (OSError, ValueError) as exc:
        log.error("Could not read the curriculum: %s", exc)
        return 2
    cwd = os.path.dirname(os.path.abspath(ledger_path))
    return resolve.run(resolve.request_from_args(args), cwd, branch=os.getenv("RESOLVE_BRANCH", "").strip() or "main",
                       lesson_ids=set(plan.lessons))


def _curriculum_report() -> int:
    """Read-only: load the curriculum and history and print the report. Needs no credentials, uses no network,
    writes nothing."""
    try:
        plan = curriculum.load(os.getenv("CURRICULUM_PATH", "").strip() or curriculum.DEFAULT_PATH)
        history = history_mod.load_history(os.getenv("HISTORY_PATH", "").strip() or DEFAULT_HISTORY_PATH)
    except (OSError, ValueError) as exc:  # CurriculumError and bad JSON are ValueErrors
        log.error("Curriculum report failed: %s", exc)
        return 2
    print(curriculum.report(plan, history))
    # Consistency of the lesson claim records (B.9): read-only, local file, no network; the exit code stays 0.
    ledger_path = os.getenv("LEDGER_PATH", "").strip() or ledger.DEFAULT_PATH
    try:
        data = b"[]"
        if os.path.exists(ledger_path):
            with open(ledger_path, "rb") as fh:
                data = fh.read()
        lines = resolve.consistency_report(ledgerdoc.parse_doc(data), history)
    except ValueError as exc:
        lines = ["Problems: 1", f"  ledger.json could not be read: {exc}"]
    print("\nLesson claim records\n" + "\n".join(lines))
    return 0


def _week_preview(start_text: str | None, assume_live: bool) -> int:
    """--week-preview: read-only. Reads curriculum.json, history.json and ledger.json and prints; writes nothing,
    sends nothing, calls no model, searches nothing. Exit 0, or 1 when the plan has missing or invalid entries."""
    now = datetime.now(timezone.utc)
    problem_reading = ""
    try:
        plan = load_curriculum()
    except Exception as exc:
        plan, problem_reading = None, f"{type(exc).__name__}: {exc}"
    try:
        history = history_mod.load_history(os.getenv("HISTORY_PATH", "").strip() or DEFAULT_HISTORY_PATH)
        records = ledger.load(os.getenv("LEDGER_PATH", "").strip() or ledger.DEFAULT_PATH)
    except (OSError, ValueError) as exc:
        log.warning("Lesson state left out: history or ledger could not be read (%s).", exc)
        history, records = [], []
    text, problems = weekpreview.render(plan, weekpreview.week_start(start_text, now), history, records,
                                        assume_live=assume_live, now=now, problem_reading=problem_reading)
    print(text)
    return 1 if problems else 0


def _domain_preflight(limit: int | None) -> int:
    """--domain-preflight: one Tavily search per lesson, limited to its official domains. Writes nothing and sends
    nothing. Needs only TAVILY_API_KEY (TAVILY_API_KEY_2 as backup). Exit 0 when every checked lesson passed, else 1."""
    try:
        plan = load_curriculum()
    except Exception as exc:
        log.error("Could not read the curriculum: %s", exc)
        return 2
    keys = tuple(dict.fromkeys(k for k in (os.getenv("TAVILY_API_KEY", "").strip(), os.getenv("TAVILY_API_KEY_2", "").strip()) if k))
    if not keys:
        log.error("--domain-preflight needs TAVILY_API_KEY. Nothing was searched.")
        return 2
    count = min(limit, plan.lesson_count) if limit else plan.lesson_count
    print(f"Domain pre-flight: {count} lesson(s), one Tavily search each (advanced depth). Read-only.")
    from autopost.research import KeyPool
    checks = preflight.run(plan, KeyPool.from_keys(keys), limit)
    print(preflight.report(checks))
    return 0 if all(c.passed for c in checks) else 1


def run() -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    args = parse_args()
    problem = tool_problem(args) or start_here_problem(args) or resolve_problem(args)
    if problem:
        log.error("%s Nothing was sent.", problem)
        return 2
    if args.week_preview:
        return _week_preview(args.week_start, args.assume_live)
    if args.domain_preflight:
        return _domain_preflight(args.preflight_limit)
    if args.start_here:
        return _start_here(args.publish)
    if args.resolve_lesson is not None:
        return _resolve_lesson(args)
    if args.sharing_kit:
        return _sharing_kit_command()
    if args.reel:
        return _reel_command(args.reel_count, not args.no_send)
    if args.record_manual:
        return _record_manual(args.headline, args.url)
    if args.growth_report:
        print(growth.report(growth.load_samples(os.getenv("SUBSCRIBERS_PATH", "").strip() or growth.DEFAULT_PATH)))
        return 0
    if args.ledger_report:
        print(ledger.report(ledger.load(os.getenv("LEDGER_PATH", "").strip() or ledger.DEFAULT_PATH)))
        return 0
    if args.curriculum_report:
        return _curriculum_report()
    dry_run = args.dry_run or _truthy(os.getenv("DRY_RUN"))
    force = args.force or _truthy(os.getenv("FORCE_EXTRA"))
    try:
        forced_pillar = _optional_choice(args.pillar, "FORCE_PILLAR", set(PILLARS))
        forced_slot = _optional_choice(args.slot, "FORCE_SLOT", set(SLOTS))
    except ValueError as exc:
        log.error("%s", exc)
        return 2

    try:
        config = load_config(dry_run)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    now = datetime.now(timezone.utc)
    # P1.2c Option A + B: a GitHub cron event or an external scheduler dispatch names its own slot and date, and is
    # ignored when it arrived too late. A run without such an event (a person's dispatch, a laptop) is unchanged.
    try:
        event = eventslot.from_env(os.environ, now)
    except eventslot.EventError as exc:
        log.error("%s Nothing was sent.", exc)
        return 2
    if event is not None and forced_slot and forced_slot != event.slot:
        log.error("FORCE_SLOT=%s does not match the slot of this %s event (%s). Nothing was sent.", forced_slot, event.kind, event.slot)
        return 2
    slot = event.slot if event is not None else (forced_slot or slot_for(now))
    # P1.2c-1: the legacy SLOT_SCHEDULE while weekly_plan.status is "proposed" (unchanged behaviour); the plan once live.
    plan = _plan_curriculum()
    if event is not None and not event.accepted:
        return _ignore_stale_event(config, event, now, dry_run, label_for=schedule.labeller(plan))
    # An accepted event's slot date is always today's IST date (every slot window closes by 23:30 the same day), so
    # its pillar is the same as for any other run at this moment.
    pillar = PILLARS[forced_pillar] if forced_pillar else schedule.schedule_for(now, slot, plan)
    if pillar.track:
        problem = lesson_run_problem(dry_run)
        if problem:
            log.error("%s Nothing was sent.", problem)
            return 2
    log.info(
        "Slot: %s (%s IST) | pillar: %s (%s) | model: %s | dry_run=%s | approval=%s",
        slot, SLOT_LABEL[slot], pillar.key, pillar.name, config.model, dry_run, config.require_approval,
    )
    if event is not None:
        log.info("%s", event.describe())

    tracker: ledger.Tracker | None = None
    secrets = _secret_values(config)
    try:
        if not dry_run:  # a dry run publishes nothing, so it never touches the ledger
            day = {"day": event.day} if event is not None else {}  # a run without an event: exactly as before
            tracker = _open_slot(config, now, slot, pillar, force, label_for=schedule.labeller(plan), **day)
            if tracker is None:
                return 0
        return _execute(config, dry_run, now, slot, pillar, tracker)
    except (KeyboardInterrupt, RunCancelled) as exc:
        return _stop_cancelled(tracker, exc)
    except RunFailed as exc:
        reason = redact(str(exc), secrets)
        log.error("%s", reason)
    except Exception as exc:  # anything unexpected must still alert the admin and fail the run
        reason = redact(f"{type(exc).__name__}: {exc}", secrets)
        # The traceback goes to the log redacted too: an exception message can quote anything.
        log.error("Unexpected failure: %s\n%s", reason, redact("".join(traceback.format_exception(exc)), secrets).rstrip())

    outcome = _close_failed(tracker, reason)
    if not dry_run and config.telegram_bot_token and config.admin_chat_id:
        tg = Telegram(config.telegram_bot_token)
        if notify_failure(tg, config.admin_chat_id, SLOT_LABEL[slot], pillar.name, reason, outcome, secrets=secrets):
            _leave_alert_marker(reason)
    return 1


class RunCancelled(BaseException):
    """Raised by the SIGTERM handler. Like KeyboardInterrupt (SIGINT), it is not an Exception, so no handler meant for
    ordinary errors swallows it and the run stops where it is."""


def _raise_cancelled(signum, frame) -> None:
    raise RunCancelled(f"signal {signum}")


def _install_cancel_handlers() -> None:
    """A cancelled GitHub run sends SIGINT, then SIGTERM 7.5 s later: both stop the run the same safe way.

    SIGINT is set explicitly because Python leaves it ignored when the parent process started it ignored.
    """
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, _raise_cancelled)


def _stop_cancelled(tracker: ledger.Tracker | None, exc: BaseException) -> int:
    """The run was cancelled (GitHub sends SIGINT, then SIGTERM). Stop here, publish nothing more, and record it.

    A slot still before publishing becomes `failed` ("Run cancelled"); `publishing` and `published` stay as they are,
    because the post may be (or is) in the channel, and so do `skipped` and `expired` (the admin's answer, or the
    timeout, already settled the slot). No alert here: the workflow's last step reports the cancellation.
    """
    what = "SIGINT" if isinstance(exc, KeyboardInterrupt) else str(exc) or "SIGTERM"
    if tracker is not None and tracker.status in (ledger.SKIPPED, ledger.EXPIRED):
        log.warning("Run cancelled (%s) after the slot was %s. Nothing was published.", what, tracker.status)
        return 130
    outcome = _close_failed(tracker, f"Run cancelled ({what}) before it finished.")
    log.warning("Run cancelled (%s). %s", what, outcome)
    return 130


def _secret_values(config: Config) -> list[str]:
    """Exact credential values to blank out of anything this run reports."""
    return secret_values([
        config.telegram_bot_token, config.admin_chat_id, config.telegram_channel_id, config.anthropic_api_key,
        *config.tavily_api_keys,
    ])


def _leave_alert_marker(reason: str) -> None:
    """Tell the workflow's last step that this failure was already reported, so the admin gets one alert, not two."""
    path = os.getenv("AUTOPOST_ALERT_MARKER", "").strip()
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(reason[:300] + "\n")
    except OSError as exc:  # then the last step alerts as well: a duplicate is better than silence
        log.warning("Could not write the alert marker: %s", exc)


def _close_failed(tracker: ledger.Tracker | None, reason: str) -> str:
    """Record the failure in the ledger and say, for the alert, whether anything reached the channel."""
    nothing = "Nothing was published."
    if tracker is None:
        return nothing
    if tracker.status == ledger.PUBLISHED:  # the post is out; only a later step (saving, the kits) failed
        return "The post WAS published; a later step failed."
    if tracker.status == ledger.PUBLISHING:
        if tracker.record.get("checkpoint") and not tracker.record.get("send_started"):
            # Stopped after the checkpoint or claim but before the Telegram call: nothing reached the channel.
            _claim_fact(tracker, lessonrec_released())
            _stub_tracker_page(tracker)
            tracker.mark(ledger.FAILED, reason=reason[:300])
            return nothing + _unlinked_page(tracker)
        # The send got no clear answer: never post this slot again blindly (the lesson page is kept).
        return "The post may or may not be in the channel. Check it before running this slot again."
    _stub_tracker_page(tracker)  # nothing was sent: a lesson page made after Approve is replaced by a stub
    tracker.mark(ledger.FAILED, reason=reason[:300])
    return nothing + _unlinked_page(tracker)


def _stub_tracker_page(tracker: ledger.Tracker) -> None:
    stub = getattr(tracker, "stub_page", None)
    if callable(stub):
        try:
            stub()
        except Exception as exc:  # noqa: BLE001 - best effort; the failure note still names the page
            log.warning("Could not stub the lesson page: %s", type(exc).__name__)


def _unlinked_page(tracker: ledger.Tracker) -> str:
    page = tracker.record.get("page_url") or tracker.record.get("orphan_page")
    return f" The lesson page {page} was made but no post links to it." if page else ""


if __name__ == "__main__":
    # Windows consoles default to cp1252, which can't print the post's emoji.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    _install_cancel_handlers()
    sys.exit(run())
