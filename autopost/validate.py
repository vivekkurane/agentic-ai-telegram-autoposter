from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import brand as B
from .pillars import Pillar
from .urls import normalize_url

ALLOWED_TAGS = {"b", "i", "code", "pre", "a"}
TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)((?:\s[^<>]*)?)>")
HREF_RE = re.compile(r'href="([^"]+)"')
A_ATTRS_RE = re.compile(r'^\s+href="https?://[^"]+"\s*$')
# Escape bare ampersands; leave existing entities alone.
BARE_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);)")
HEADLINE_RE = re.compile(r"<b>(.*?)</b>", re.DOTALL)

# The caption sits under an info card that carries the detail, so it is short; Telegram also caps a
# photo caption at 1024 characters.
WORDS_MIN, WORDS_MAX = 80, 150
WORDS_TOLERANCE = 20  # outside target +/- tolerance triggers a retry
HEADLINE_MAX_WORDS = 12  # prompt asks for 10; allow a little slack before retrying
CAPTION_MAX_CHARS = 1024
# Links to Telegram itself or to our own notes page are not source links.
OWN_HOSTS = ("t.me", "telegram.me", "telegra.ph")


def footer_for(handle: str) -> str:
    return B.TEXT["caption_footer"].replace("{handle}", handle)


def ensure_footer(text: str, handle: str) -> str:
    lines = text.rstrip().splitlines()
    # Drop any footer the model wrote (and trailing blanks) so ours is exact.
    while lines and (not lines[-1].strip() or B.TEXT["caption_footer_marker"] in lines[-1]):
        lines.pop()
    return "\n".join(lines) + "\n\n" + footer_for(handle)


def clean_post(raw: str, handle: str) -> str:
    text = raw.strip()
    text = re.sub(r"^```[a-zA-Z]*\s*\n", "", text)
    text = re.sub(r"\n```\s*$", "", text).strip()
    text = BARE_AMP_RE.sub("&amp;", text)
    return ensure_footer(text, handle)


def visible_length(post: str) -> int:
    """Characters Telegram counts toward a photo caption's limit (tags and link URLs excluded)."""
    return len(html.unescape(TAG_RE.sub("", post)))


def count_words(post: str) -> int:
    text = html.unescape(TAG_RE.sub(" ", post))
    return len([w for w in text.split() if any(c.isalnum() for c in w)])


def extract_headline(post: str) -> str:
    match = HEADLINE_RE.search(post)
    if not match:
        return ""
    return html.unescape(TAG_RE.sub("", match.group(1))).strip()


def extract_urls(post: str) -> list[str]:
    """Source links in the post, excluding links to Telegram itself."""
    urls = []
    for raw in HREF_RE.findall(post):
        url = html.unescape(raw)
        if urlsplit(url).netloc.lower() in OWN_HOSTS:
            continue
        urls.append(url)
    return urls


def check_markup(post: str) -> list[str]:
    issues: list[str] = []
    if "**" in post or re.search(r"^#{1,6}\s", post, re.MULTILINE) or re.search(r"\[[^\]]+\]\(https?://", post):
        issues.append("Contains Markdown syntax; use Telegram HTML tags only.")

    stack: list[str] = []
    for match in TAG_RE.finditer(post):
        closing, name, attrs = match.group(1), match.group(2).lower(), match.group(3)
        if name not in ALLOWED_TAGS:
            issues.append(f"Disallowed HTML tag <{name}>; allowed: b, i, code, pre, a.")
            continue
        if closing:
            if not stack or stack[-1] != name:
                issues.append(f"Unbalanced closing tag </{name}>.")
            else:
                stack.pop()
        else:
            if name == "a" and not A_ATTRS_RE.match(attrs):
                issues.append('<a> tags must look exactly like <a href="https://...">.')
            elif name != "a" and attrs.strip():
                issues.append(f"<{name}> must not have attributes.")
            stack.append(name)
    if stack:
        issues.append("Unclosed tag(s): " + ", ".join(f"<{t}>" for t in stack) + ".")

    leftover = TAG_RE.sub("", post)
    if "<" in leftover or ">" in leftover:
        issues.append("Contains a raw '<' or '>' that is not part of a tag; escape as &lt; / &gt;.")
    return issues


@dataclass
class Validation:
    hard: list[str] = field(default_factory=list)  # must fix; never publish
    soft: list[str] = field(default_factory=list)  # style misses; retry, then publish anyway
    headline: str = ""
    urls: list[str] = field(default_factory=list)
    words: int = 0


def validate_post(
    post: str,
    pillar: Pillar,
    seen: set[str],
    allowed: set[str] | None = None,
) -> Validation:
    result = Validation()
    result.headline = extract_headline(post)
    result.urls = extract_urls(post)
    result.words = count_words(post)

    if not post.strip():
        result.hard.append("Post is empty.")
        return result

    result.hard.extend(check_markup(post))
    length = visible_length(post)
    if length > CAPTION_MAX_CHARS:
        result.hard.append(
            f"Post is {length} characters; a photo caption holds {CAPTION_MAX_CHARS}. Shorten the summary and bullets."
        )

    if not result.urls:
        result.hard.append("Post has no source link.")
    for url in result.urls:
        key = normalize_url(url)
        if key in seen:
            result.hard.append(f"Already published: {url}. Choose a different topic.")
        elif allowed is not None and key not in allowed:
            result.hard.append(f"Link not found in the research material: {url}. Use only provided URLs.")

    if not re.match(r"^\S{1,8}\s*<b>", post):
        result.soft.append("Post must start with a hook emoji followed by a <b>bold headline</b>, with no preamble.")
    headline_words = len(result.headline.split())
    if headline_words > HEADLINE_MAX_WORDS:
        result.soft.append(f"Headline is {headline_words} words; keep it to about 10 (max {HEADLINE_MAX_WORDS}).")
    if not (WORDS_MIN - WORDS_TOLERANCE <= result.words <= WORDS_MAX + WORDS_TOLERANCE):
        result.soft.append(f"Post is {result.words} words; target is {WORDS_MIN}-{WORDS_MAX}.")
    if pillar.is_roundup:
        if len(result.urls) < 5:
            result.soft.append("Roundup needs five items, each with its own link.")
    else:
        bullets = sum(1 for line in post.splitlines() if line.strip().startswith("•"))
        if bullets != 3:
            result.soft.append(f"Post has {bullets} bullet points; it needs exactly 3 starting with •.")
        if "🔗" not in post:
            result.soft.append('Missing the "🔗 <a href=...>Check it out here</a>" line.')
    return result
