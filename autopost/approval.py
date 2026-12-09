from __future__ import annotations

import html
import logging
import secrets
import time
from enum import Enum
from typing import Callable

from .drafter import Draft
from .publisher import PublishError

log = logging.getLogger(__name__)

POLL_SECONDS = 25
ERROR_BACKOFF_SECONDS = 5
APPROVE, REGENERATE, SKIP = "approve", "regenerate", "skip"


class Decision(Enum):
    APPROVED = "approved"
    SKIPPED = "skipped"
    EXPIRED = "expired"


def _keyboard(nonce: str, can_regenerate: bool) -> dict:
    def button(text: str, action: str) -> dict:
        return {"text": text, "callback_data": f"{nonce}:{action}"}

    approve = button("✅ Approve & Publish", APPROVE)
    skip = button("❌ Skip", SKIP)
    if can_regenerate:
        return {"inline_keyboard": [[approve], [button("🔄 Regenerate", REGENERATE), skip]]}
    return {"inline_keyboard": [[approve, skip]]}


def _best_effort(fn: Callable, *args) -> None:
    """Cosmetic Telegram calls (status text, clearing buttons) must never abort a review."""
    try:
        fn(*args)
    except PublishError as exc:
        log.warning("Non-critical Telegram call failed: %s", exc)


def _wait_for_tap(
    tg,
    admin_chat_id: str,
    nonce: str,
    can_regenerate: bool,
    offset: int | None,
    deadline: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> tuple[str | None, str | None, int | None]:
    """Long-poll until the admin taps a button for this preview. Returns (action, callback_id, offset)."""
    valid = {APPROVE, SKIP} | ({REGENERATE} if can_regenerate else set())
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return None, None, offset
        try:
            updates = tg.get_updates(offset, int(min(POLL_SECONDS, max(1, remaining))))
        except PublishError as exc:
            log.warning("getUpdates failed, retrying: %s", exc)
            sleep(ERROR_BACKOFF_SECONDS)
            continue

        for update in updates:
            offset = update["update_id"] + 1
            query = update.get("callback_query")
            if not query:
                continue
            if str(query.get("from", {}).get("id")) != str(admin_chat_id):
                _best_effort(tg.answer_callback_query, query["id"], "Not authorised.")
                continue
            tap_nonce, _, action = (query.get("data") or "").partition(":")
            if tap_nonce != nonce or action not in valid:
                _best_effort(tg.answer_callback_query, query["id"], "This draft has expired.")
                continue
            return action, query["id"], offset


def review(
    tg,
    admin_chat_id: str,
    draft: Draft,
    regenerate: Callable[[list[Draft]], Draft],
    *,
    deadline: float,
    label: str = "",
    timeout_min: int = 60,
    max_regens: int = 3,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[Decision, Draft]:
    """Send the draft to the admin for approval and wait for a button tap.

    Returns the decision and the draft it applies to (the latest one after any regenerations).
    """
    intro = "📝 Draft ready for review"
    if label:
        intro += f": {html.escape(label)}"
    intro += f". Tap a button below within {timeout_min} min, or it will be skipped."
    _best_effort(tg.send_message, admin_chat_id, intro)

    rejected: list[Draft] = []
    regens = 0
    offset: int | None = None

    while True:
        nonce = secrets.token_hex(4)
        can_regenerate = regens < max_regens
        note = getattr(draft, "image_note", "")
        if note:  # e.g. why the standard card is shown instead of the SVG design
            _best_effort(tg.send_message, admin_chat_id, "🖼 " + html.escape(note))
        message_id = draft.send(tg, admin_chat_id, _keyboard(nonce, can_regenerate))
        action, callback_id, offset = _wait_for_tap(
            tg, admin_chat_id, nonce, can_regenerate, offset, deadline, clock, sleep
        )

        _best_effort(tg.clear_keyboard, admin_chat_id, message_id)

        if action is None:
            _best_effort(tg.send_message, admin_chat_id, "⏰ No response in time. Nothing was published.")
            return Decision.EXPIRED, draft

        if action == APPROVE:
            _best_effort(tg.answer_callback_query, callback_id, "Publishing…")
            _best_effort(tg.send_message, admin_chat_id, "✅ Approved. Publishing now.")
            return Decision.APPROVED, draft

        if action == SKIP:
            _best_effort(tg.answer_callback_query, callback_id, "Skipped.")
            _best_effort(tg.send_message, admin_chat_id, "❌ Skipped. Nothing was published.")
            return Decision.SKIPPED, draft

        # Regenerate
        _best_effort(tg.answer_callback_query, callback_id, "Regenerating…")
        _best_effort(tg.send_message, admin_chat_id, "🔄 Regenerating, one moment…")
        regens += 1
        rejected.append(draft)
        try:
            draft = regenerate(rejected)
        except Exception as exc:  # keep the slot alive: show the previous draft again
            log.warning("Regeneration failed: %s", exc)
            draft = rejected.pop()
            _best_effort(
                tg.send_message,
                admin_chat_id,
                "⚠️ Couldn't produce another draft (" + html.escape(str(exc)[:200]) + "). Here is the previous one again.",
            )
