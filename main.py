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
from datetime import datetime, timezone

import anthropic

from autopost import growth
from autopost import history as history_mod
from autopost import curriculum, instagram, ledger, sharing, starthere
from autopost.affiliates import DEFAULT_PATH as DEFAULT_AFFILIATES_PATH
from autopost.affiliates import load_affiliates, with_affiliate
from autopost.alerts import notify_failure
from autopost.approval import Decision, review
from autopost.cheatsheet import KINDS, CheatSheetDraft, draft_cheatsheet, week_lessons
from autopost.card import card_to_dict
from autopost.config import DEFAULT_HISTORY_PATH, Config, ConfigError, load_config
from autopost.svgcard import with_svg_image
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
    return parser.parse_args()


def _optional_choice(cli_value: str | None, env_name: str, valid: set[str]) -> str | None:
    value = cli_value or os.getenv(env_name, "").strip() or None
    if value == "auto":
        return None
    if value and value not in valid:
        raise ValueError(f"{env_name}={value!r} is not one of: {', '.join(sorted(valid))}")
    return value


def _record(
    history: list[dict], now: datetime, pillar: Pillar, slot: str, draft: Draft | PollDraft, status: str, message_id: int | None = None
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

    # What the post taught, so the weekly cheat sheet and quiz can be built from it.
    if getattr(draft, "notes", ()):
        entry["notes"] = list(draft.notes)
    if getattr(draft, "try_it", ""):
        entry["try_it"] = draft.try_it
    if getattr(draft, "card", None):
        entry["card"] = card_to_dict(draft.card)  # lets the sharing kit draw a wide LinkedIn/X version later
    if pillar.is_poll:
        entry["kind"] = draft.kind  # survey or quiz: the next poll takes the other one
    if getattr(draft, "affiliate", ""):
        entry["affiliate"] = draft.affiliate  # keeps links from repeating too soon or twice in a day
    history.append(entry)


def _resolve_pillar(pillar: Pillar, history: list[dict], now: datetime) -> Pillar:
    """Albums (cheat sheet, interview prep, study notes) are built from lessons; with too few, another pillar runs."""
    if pillar.is_album:
        kind = KINDS[pillar.key]
        lessons = len(week_lessons(history, now, kind.lookback))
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


def _open_slot(config: Config, now: datetime, slot: str, pillar: Pillar, force: bool) -> ledger.Tracker | None:
    """Look the slot up in the ledger before any work. Returns its tracker, or None when this run must not post."""
    path = os.getenv("LEDGER_PATH", "").strip() or ledger.DEFAULT_PATH
    records = ledger.load(path)
    trigger = ledger.trigger_from_env()
    sid = ledger.slot_id(to_ist(now).date(), slot)

    missed = ledger.find_missed(records, now)
    if missed:
        ledger.save(path, records)
        names = "\n".join("• " + html.escape(ledger.describe(record)) for record in missed)
        log.warning("Missed slots: %s", ", ".join(record["slot_id"] for record in missed))
        _tell_admin(config, f"⚠️ Missed, nothing was posted (no run started in time):\n{names}", silent=True)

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
        elif trigger != ledger.SCHEDULE:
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


def _review_label(slot: str, pillar: Pillar, tracker: ledger.Tracker | None, growth_note: str) -> str:
    label = f"{SLOT_LABEL[slot]} IST, {pillar.name}"
    if tracker is not None:
        label += f" | slot {tracker.slot_id}"
        delay = ledger.delay_minutes(tracker.record)
        if delay is not None and delay >= 15:
            label += f", started {delay} min late"
    return label + (f" | {growth_note}" if growth_note else "")


def _execute(config: Config, dry_run: bool, now: datetime, slot: str, pillar: Pillar, tracker: ledger.Tracker | None = None) -> int:
    history = history_mod.load_history(config.history_path)
    seen = history_mod.seen_urls(history)

    client = anthropic.Anthropic(api_key=config.anthropic_api_key)

    pillar = _resolve_pillar(pillar, history, now)
    affiliates = load_affiliates(os.getenv("AFFILIATES_PATH", "").strip() or DEFAULT_AFFILIATES_PATH)

    growth_note = ""
    if not dry_run and config.telegram_bot_token and config.telegram_channel_id:
        # Best effort: save today's subscriber count before posting, so growth can be compared per post.
        growth_note = growth.record(
            Telegram(config.telegram_bot_token), config.telegram_channel_id,
            os.getenv("SUBSCRIBERS_PATH", "").strip() or growth.DEFAULT_PATH, now, slot, pillar.key,
        )

    if pillar.is_poll:
        # Polls need no web research: Claude writes one from the week's published posts.
        def make_draft(extra_history: list[dict]) -> Draft | PollDraft:
            return draft_poll(client, model=config.model, history=history + extra_history, now=now)

    elif pillar.is_album:
        # The cheat sheet recaps the week's own lessons, so it needs no web research either.
        def make_draft(extra_history: list[dict]) -> Draft | PollDraft | CheatSheetDraft:
            return draft_cheatsheet(
                client, model=config.model, handle=config.channel_handle, pillar=pillar,
                history=history + extra_history, now=now,
            )

    else:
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
            )
            if not dry_run:  # a dry run publishes nothing, and a Telegraph page is public
                draft = with_notes_page(draft, config.channel_handle)
            draft = with_affiliate(draft, affiliates, pillar, history + extra_history, now)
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
        notes_page = getattr(draft, "notes_page", None)
        if notes_page:
            print(f"Notes page ready ({notes_page.words} words, {len(notes_page.sections)} sections): {notes_page.title}")
            print("(Not published in a dry run; a real run adds the 'Read the full notes' link.)")
        return 0

    tg = Telegram(config.telegram_bot_token)
    try:
        if config.require_approval:

            def regenerate(rejected: list) -> Draft | PollDraft:
                return make_draft([{"headline": d.headline, "urls": d.urls, "pillar": pillar.key} for d in rejected])

            if tracker:
                tracker.mark(ledger.AWAITING, pillar=pillar.key, headline=draft.headline)
            decision, draft = review(
                tg,
                config.admin_chat_id,
                draft,
                regenerate,
                deadline=time.monotonic() + config.approval_timeout_min * 60,
                label=_review_label(slot, pillar, tracker, growth_note),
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
                _record(history, now, pillar, slot, draft, "skipped")
                history_mod.save_history(config.history_path, history)
                return 0

        if tracker:  # saved before sending: if the run dies here, the next one knows the post may be out
            tracker.mark(ledger.PUBLISHING, pillar=pillar.key, headline=draft.headline)
        try:
            message_id = draft.send(tg, config.telegram_channel_id)
        except PublishError as exc:
            if tracker and not getattr(exc, "uncertain", False):  # Telegram refused it, so nothing was posted
                tracker.mark(ledger.FAILED, reason=str(exc)[:300])
            raise
    except PublishError as exc:
        raise RunFailed(str(exc)) from exc
    if tracker:
        tracker.mark(ledger.PUBLISHED, message_id=message_id)
    log.info("Published message %s: %s", message_id, draft.headline)

    _record(history, now, pillar, slot, draft, "published", message_id)
    history_mod.save_history(config.history_path, history)

    if not _is_off(os.getenv("INSTAGRAM_KIT")) and config.admin_chat_id:
        # Best effort, after the history is saved: the card and caption to post on Instagram by hand.
        instagram.send_kit(
            tg, config.admin_chat_id, draft, pillar.key,
            os.getenv("INSTAGRAM_HANDLE", "").strip().lstrip("@") or instagram.DEFAULT_HANDLE,
        )
    if to_ist(now).weekday() == 6 and slot == "am" and config.admin_chat_id and not _is_off(os.getenv("SHARING_KIT")):
        _send_sharing_kit(client, tg, config, history, now)  # once a week, with the cheat sheet
    return 0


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


def _curriculum_report() -> int:
    """Read-only: load the curriculum and history and print the report. Needs no credentials, uses no network,
    writes nothing. No posting run reads the curriculum yet (P1.1)."""
    try:
        plan = curriculum.load(os.getenv("CURRICULUM_PATH", "").strip() or curriculum.DEFAULT_PATH)
        history = history_mod.load_history(os.getenv("HISTORY_PATH", "").strip() or DEFAULT_HISTORY_PATH)
    except (OSError, ValueError) as exc:  # CurriculumError and bad JSON are ValueErrors
        log.error("Curriculum report failed: %s", exc)
        return 2
    print(curriculum.report(plan, history))
    return 0


def run() -> int:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    args = parse_args()
    if args.start_here:
        return _start_here(args.publish)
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
    slot = forced_slot or slot_for(now)
    pillar = PILLARS[forced_pillar] if forced_pillar else pillar_for(now, slot)
    log.info(
        "Slot: %s (%s IST) | pillar: %s (%s) | model: %s | dry_run=%s | approval=%s",
        slot, SLOT_LABEL[slot], pillar.key, pillar.name, config.model, dry_run, config.require_approval,
    )

    tracker: ledger.Tracker | None = None
    secrets = _secret_values(config)
    try:
        if not dry_run:  # a dry run publishes nothing, so it never touches the ledger
            tracker = _open_slot(config, now, slot, pillar, force)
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
    if tracker.status == ledger.PUBLISHING:  # the send got no clear answer: never post this slot again blindly
        return "The post may or may not be in the channel. Check it before running this slot again."
    tracker.mark(ledger.FAILED, reason=reason[:300])
    return nothing


if __name__ == "__main__":
    # Windows consoles default to cp1252, which can't print the post's emoji.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    _install_cancel_handlers()
    sys.exit(run())
