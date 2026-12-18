"""Instagram kit: after a post goes out, the card image(s) and a ready-to-paste Instagram caption are sent to the admin.

Instagram does not make links in captions clickable, so the caption has none: it ends with "link in bio"
(the bio carries the Telegram link). It is built from the post that was just published, so it can never say
anything the Telegram post did not. Sending the kit is best effort and never affects the channel post.
"""
from __future__ import annotations

import html
import logging
import re

from . import brand as B
from .imageprompt import build_prompt

log = logging.getLogger(__name__)

DEFAULT_HANDLE = B.INSTAGRAM_HANDLE.lstrip("@")
CAPTION_MAX = 2200  # Instagram's limit
MAX_HASHTAGS = 15  # the limit is 30, but a focused dozen reaches the right people better
BASE_TAGS = ("#AI", "#GenAI", "#AgenticAI", "#LLM", "#AITools", "#MachineLearning", "#ArtificialIntelligence", "#Developers")
PILLAR_TAGS = {
    "repos": ("#OpenSource", "#GitHub"),
    "workflows": ("#Automation", "#AIAgents"),
    "research": ("#AIResearch", "#Tech"),
    "roundup": ("#AINews", "#LearnAI"),
    "cheatsheet": ("#LearnAI", "#CheatSheet"),
    "interview": ("#InterviewPrep", "#AIInterview"),
    "studynotes": ("#LearnAI", "#StudyNotes"),
}
LINK_LINE_STARTS = ("🔗", "📖", "🤝", "📲")  # source / notes / affiliate links and the Telegram footer
TAG_RE = re.compile(r"<[^>]+>")
HASHTAG_LINE_RE = re.compile(r"^(#\w+\s*)+$")
SELF_PROMO = "👉 Follow @{handle} for a new AI tool or workflow every day.\n📲 Join our Telegram channel for 3 posts a day: link in bio."


def plain_text(telegram_html: str) -> tuple[str, list[str]]:
    """The post as plain text with its link lines and footer removed, plus the hashtags it used."""
    tags: list[str] = []
    lines: list[str] = []
    for line in html.unescape(TAG_RE.sub("", telegram_html)).split("\n"):
        stripped = line.strip()
        if stripped.startswith(LINK_LINE_STARTS):
            continue
        if stripped and HASHTAG_LINE_RE.match(stripped):
            tags.extend(stripped.split())
            continue
        lines.append(re.sub(r"\s*\(link\)", "", line.rstrip()))  # roundup items end with a "(link)" anchor
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip(), tags


def build_caption(telegram_html: str, pillar_key: str, handle: str = DEFAULT_HANDLE) -> str:
    body, post_tags = plain_text(telegram_html)
    tags: list[str] = []
    for tag in (*post_tags, *PILLAR_TAGS.get(pillar_key, ()), *BASE_TAGS):
        if tag.lower() not in {t.lower() for t in tags}:
            tags.append(tag)
    tag_line = " ".join(tags[:MAX_HASHTAGS])
    promo = SELF_PROMO.format(handle=handle)
    caption = f"{body}\n\n{promo}\n\n{tag_line}"
    if len(caption) > CAPTION_MAX:  # drop the extra hashtags first, then trim the body
        short_tags = " ".join(tags[:5])
        room = CAPTION_MAX - len(promo) - len(short_tags) - len("...\n\n\n\n")
        caption = f"{body[:room].rstrip()}...\n\n{promo}\n\n{short_tags}"
    return caption


def images_of(draft) -> list[bytes]:
    images = list(getattr(draft, "images", ()) or ())
    single = getattr(draft, "image", None)
    return images or ([single] if single else [])


def send_kit(tg, admin_chat_id: str, draft, pillar_key: str, handle: str = DEFAULT_HANDLE) -> bool:
    """Send the card(s) as files (full quality, ready to save) and the caption as a tap-to-copy message."""
    images = images_of(draft)
    if not images or not admin_chat_id:
        return False  # polls and text-only posts have nothing to post on Instagram
    try:
        for number, image in enumerate(images, 1):
            note = f"📸 Instagram card {number} of {len(images)}: save it and post on @{handle}" if number == 1 else ""
            tg.send_document(admin_chat_id, image, f"{pillar_key}-{number}.png", note)
        caption = build_caption(draft.text, pillar_key, handle)
        tg.send_message(admin_chat_id, f"<pre>{html.escape(caption, quote=False)}</pre>")
        card = getattr(draft, "card", None)
        if card is not None and getattr(draft, "image_source", "card") != "svg":  # an SVG card is already the rich version
            prompt = build_prompt(card, pillar_key=pillar_key, try_it=getattr(draft, "try_it", ""), instagram=f"@{handle}")
            tg.send_message(
                admin_chat_id,
                "🎨 <b>Optional richer image.</b> Paste this prompt into ChatGPT or Gemini, check the spelling, "
                "and post that image instead of the card above.\n" + f"<pre>{html.escape(prompt, quote=False)}</pre>",
            )
    except Exception as exc:  # the channel post is already out; nothing here may turn it into a failed run
        log.warning("Could not send the Instagram kit: %s", exc)
        return False
    return True
