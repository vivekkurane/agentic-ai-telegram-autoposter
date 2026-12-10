from __future__ import annotations

import html
import logging

from .publisher import PublishError
from .redact import redact, secret_values

log = logging.getLogger(__name__)

MAX_REASON_CHARS = 300


def notify_failure(
    tg, admin_chat_id: str, slot_label: str, pillar_name: str, reason: str, outcome: str = "Nothing was published.",
    secrets=(),
) -> bool:
    """Tell the admin a slot failed, and whether anything reached the channel. Returns whether the alert was sent.

    `secrets` are exact values to blank out of the reason (token-shaped text is blanked anyway), before it is cut.
    Best effort: an alert problem must never mask the real failure.
    """
    reason = redact(reason, secret_values(secrets))[:MAX_REASON_CHARS]
    text = (
        f"⚠️ The {slot_label} IST post ({html.escape(pillar_name, quote=False)}) failed. "
        f"{html.escape(outcome, quote=False)}\n\n"
        f"Reason: {html.escape(reason, quote=False)}"
    )
    try:
        tg.send_message(admin_chat_id, text)
    except PublishError as exc:
        log.warning("Could not send failure alert: %s", exc)
        return False
    return True
