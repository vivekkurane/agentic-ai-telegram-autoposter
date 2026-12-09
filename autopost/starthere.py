"""The pinned "Start here" post: tells a new visitor what the channel gives and how to get the most from it.

It is fixed text (no AI, no research), sent by hand rather than on a schedule:
  python main.py --start-here             preview it in the admin chat
  python main.py --start-here --publish   post it to the channel and pin it
"""
from __future__ import annotations

import logging

from .instagram import DEFAULT_HANDLE as INSTAGRAM_HANDLE
from .pillars import SLOT_LABEL, SLOTS
from .publisher import PublishError

log = logging.getLogger(__name__)


def build_text(instagram_handle: str = INSTAGRAM_HANDLE) -> str:
    times = ", ".join(SLOT_LABEL[slot] for slot in SLOTS)
    return f"""👋 <b>Welcome to Agentic AI &amp; Gen AI | Tools &amp; Workflows</b>

One practical AI tool, workflow or research idea at a time, built to teach: what it is, how it works, and one thing you can try today.

<b>⏰ What you get</b>
Three posts a day ({times} IST): open-source tools 🧰, agent workflows ⚙️ and research explained simply 🔬.

<b>📚 Inside every post</b>
🖼 An info card with the key steps. Save it.
💡 A "Try it" you can do today.
🔗 A link to the original source.

<b>🗓 Every week</b>
• Saturday: a Top 5 roundup 📅
• Sunday: a cheat sheet that recaps the week, plus a poll or quiz to test what you learned

<b>🚀 Get the most out of it</b>
1. Save the cards you want to keep.
2. Forward a post to a friend who builds with AI.
3. Take the Sunday quiz.

📸 Also on Instagram: instagram.com/{instagram_handle}

📲 Know someone building with AI? Forward this message."""


def preview(tg, admin_chat_id: str, instagram_handle: str = INSTAGRAM_HANDLE) -> int:
    """Send the exact text to the admin chat, then a note on how to publish."""
    message_id = tg.send_message(admin_chat_id, build_text(instagram_handle), preview=False)
    tg.send_message(
        admin_chat_id,
        "☝️ Preview of the pinned Start here post. To post it to the channel and pin it, run: "
        "<code>python main.py --start-here --publish</code>",
    )
    return message_id


def publish(tg, channel_id: str, instagram_handle: str = INSTAGRAM_HANDLE) -> tuple[int, bool]:
    """Post it to the channel and pin it. Returns (message id, whether it was pinned).

    Pinning needs the bot's "Pin messages" admin right; without it the post stays unpinned (pin it by hand).
    """
    message_id = tg.send_message(channel_id, build_text(instagram_handle), preview=False)
    try:
        tg.pin_message(channel_id, message_id)
    except PublishError as exc:
        log.warning("Posted, but could not pin it (%s). Pin the message by hand.", exc)
        return message_id, False
    return message_id, True
