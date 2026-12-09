"""Entry point: pick the slot's pillar, research, draft, (approve), publish, record history."""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime, timezone

import anthropic

from autopost import growth
from autopost import history as history_mod
from autopost import instagram, sharing, starthere
from autopost.affiliates import DEFAULT_PATH as DEFAULT_AFFILIATES_PATH
from autopost.affiliates import load_affiliates, with_affiliate
from autopost.alerts import notify_failure
from autopost.approval import Decision, review
from autopost.cheatsheet import MIN_LESSONS, CheatSheetDraft, draft_cheatsheet, week_lessons
from autopost.card import card_to_dict
from autopost.config import Config, ConfigError, load_config
from autopost import aiimage
from autopost.drafter import Draft, DraftError, draft_post, with_image, with_notes_page
from autopost.pillars import PILLARS, SLOT_LABEL, SLOTS, Pillar, pillar_for, slot_for, to_ist
from autopost.poll import PollDraft, draft_poll
from autopost.publisher import PublishError, Telegram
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
    parser.add_argument("--ai-image", action="store_true", help="With --dry-run: also make the AI image (it costs money).")
    parser.add_argument("--test-ai-image", action="store_true", help="Make one AI image, check it and send it to the admin chat.")
    parser.add_argument("--growth-report", action="store_true", help="Print the subscriber growth report and exit.")
    return parser.parse_args()


def _optional_choice(cli_value: str | None, env_name: str, valid: set[str]) -> str | None:
    value = cli_value or os.getenv(env_name, "").strip() or None
    if value == "auto":
        return None
    if value and value not in valid:
        raise ValueError(f"{env_name}={value!r} is not one of: {', '.join(sorted(valid))}")
    return value


def _record(history: list[dict], now: datetime, pillar: Pillar, slot: str, draft: Draft | PollDraft, status: str) -> None:
    entry = {
        "date": to_ist(now).date().isoformat(),
        "slot": slot,
        "pillar": pillar.key,
        "headline": draft.headline,
        "urls": draft.urls,
        "status": status,
    }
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
    """The cheat sheet recaps the week's lessons; with too few (early weeks, a quiet week) the slot runs the roundup."""
    if pillar.is_album:
        lessons = len(week_lessons(history, now))
        if lessons < MIN_LESSONS:
            log.warning("Only %d lessons this week (need %d); posting the roundup instead of a cheat sheet.", lessons, MIN_LESSONS)
            return PILLARS["roundup"]
    return pillar


def _execute(config: Config, dry_run: bool, now: datetime, slot: str, pillar: Pillar, use_ai_image: bool = False) -> int:
    history = history_mod.load_history(config.history_path)
    seen = history_mod.seen_urls(history)

    client = anthropic.Anthropic(api_key=config.anthropic_api_key)

    pillar = _resolve_pillar(pillar, history, now)
    affiliates = load_affiliates(os.getenv("AFFILIATES_PATH", "").strip() or DEFAULT_AFFILIATES_PATH)

    # AI images: only when switched on with a key. A dry run needs --ai-image because every image costs money.
    image_settings = aiimage.settings_from_env() if (not dry_run or use_ai_image) else None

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
            draft = aiimage.with_ai_image(draft, pillar, image_settings, client, config.model, now)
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

            decision, draft = review(
                tg,
                config.admin_chat_id,
                draft,
                regenerate,
                deadline=time.monotonic() + config.approval_timeout_min * 60,
                label=f"{SLOT_LABEL[slot]} IST, {pillar.name}" + (f" | {growth_note}" if growth_note else ""),
                timeout_min=config.approval_timeout_min,
            )
            if decision is Decision.EXPIRED:
                log.warning("No response within %d min; nothing published.", config.approval_timeout_min)
                return 0
            if decision is Decision.SKIPPED:
                log.info("Skipped by admin: %s", draft.headline)
                _record(history, now, pillar, slot, draft, "skipped")
                history_mod.save_history(config.history_path, history)
                return 0

        message_id = draft.send(tg, config.telegram_channel_id)
    except PublishError as exc:
        raise RunFailed(str(exc)) from exc
    log.info("Published message %s: %s", message_id, draft.headline)

    _record(history, now, pillar, slot, draft, "published")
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


def _test_ai_image() -> int:
    """Setup check: one real image from Gemini for a sample card, read back by Claude, sent to the admin chat."""
    from autopost.card import CardSpec, Point
    from autopost.imageprompt import build_prompt, expected_texts

    env = dict(os.environ, AI_IMAGES="true")
    settings = aiimage.settings_from_env(env)
    if settings is None:
        log.error("Set GEMINI_API_KEY (in .env or the environment) first.")
        return 2
    try:
        config = load_config(False)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    card = CardSpec(
        "Debug RAG: Retrieval vs Generation", "Find which half of the pipeline is failing",
        (Point("Check the chunks", "Print what the retriever returned.", "search"),
         Point("Judge the answer", "Is it faithful to those chunks?", "fact_check"),
         Point("Fix the right half", "Retriever or prompt, not both.", "build")),
        flow=("Query", "Retrieve", "Generate", "Answer"), highlight=("RAG",),
    )
    tag, try_it = "Agent workflow", "Log the top 3 chunks for one failing question."
    try:
        png = aiimage.generate_image(settings, build_prompt(card, pillar_key="workflows", try_it=try_it))
    except aiimage.ImageError as exc:
        print(f"The image service failed: {exc}")
        return 1
    problems = aiimage.check_image(
        anthropic.Anthropic(api_key=config.anthropic_api_key), config.model, png,
        expected_texts(card, try_it=try_it, tag=tag),
    )
    print("Text check: " + ("passed." if not problems else "FAILED: " + "; ".join(problems)))
    if config.admin_chat_id:
        tg = Telegram(config.telegram_bot_token)
        tg.send_photo(config.admin_chat_id, png, "Test AI image (" + ("text check passed" if not problems else "text check FAILED") + ")")
        print("Image sent to the admin chat.")
    else:
        os.makedirs(PREVIEW_DIR, exist_ok=True)
        path = os.path.join(PREVIEW_DIR, "ai-test.png")
        with open(path, "wb") as fh:
            fh.write(png)
        print(f"Image saved to {path}")
    return 0 if not problems else 1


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
    if args.test_ai_image:
        return _test_ai_image()
    if args.growth_report:
        print(growth.report(growth.load_samples(os.getenv("SUBSCRIBERS_PATH", "").strip() or growth.DEFAULT_PATH)))
        return 0
    dry_run = args.dry_run or _truthy(os.getenv("DRY_RUN"))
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

    try:
        return _execute(config, dry_run, now, slot, pillar, args.ai_image)
    except RunFailed as exc:
        reason = str(exc)
        log.error("%s", reason)
    except Exception as exc:  # anything unexpected must still alert the admin and fail the run
        reason = f"{type(exc).__name__}: {exc}"
        log.exception("Unexpected failure")

    if not dry_run and config.telegram_bot_token and config.admin_chat_id:
        notify_failure(Telegram(config.telegram_bot_token), config.admin_chat_id, SLOT_LABEL[slot], pillar.name, reason)
    return 1


if __name__ == "__main__":
    # Windows consoles default to cp1252, which can't print the post's emoji.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    sys.exit(run())
