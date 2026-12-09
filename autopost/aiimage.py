"""Automatic AI infographics: Gemini draws the image, Claude reads it back to check the text, and anything that
fails the check, goes over budget or errors falls back to the code-drawn card. A post is never lost.

Settings (environment): AI_IMAGES (on/off), GEMINI_API_KEY, GEMINI_IMAGE_MODEL, GEMINI_IMAGE_ASPECT,
GEMINI_IMAGE_COST_USD (estimated cost of one image, for the budget), IMAGE_MONTHLY_CAP_USD, IMAGE_SPEND_PATH.
"""
from __future__ import annotations

import base64
import csv
import io
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime

import requests

from .imageprompt import build_prompt, expected_texts
from .jsonutil import extract_json
from .pillars import to_ist

log = logging.getLogger(__name__)

API_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
API_REVISION = "2026-05-20"
DEFAULT_MODEL = "gemini-3.1-flash-image"  # model names change: GEMINI_IMAGE_MODEL overrides this
DEFAULT_ASPECT = "3:4"  # the shape the docs show for portrait; the result is cropped to the 4:5 card
DEFAULT_COST = 0.07  # dollars per image, a deliberately cautious estimate
DEFAULT_CAP = 10.0  # dollars per month
DEFAULT_SPEND_PATH = "image_spend.csv"
OUT_WIDTH, OUT_HEIGHT = 1080, 1350
MAX_ATTEMPTS = 3
HTTP_TIMEOUT = 180
CHECK_MAX_TOKENS = 8000
SAFE_MARGIN_NOTE = (
    "Keep the top 6% and the bottom 6% of the image free of text, because the image is cropped slightly to 4:5."
)


class ImageError(RuntimeError):
    """The image service failed. `retry` says whether trying again could help."""

    def __init__(self, message: str, retry: bool = False):
        super().__init__(message)
        self.retry = retry


@dataclass(frozen=True)
class Settings:
    api_key: str
    model: str = DEFAULT_MODEL
    aspect: str = DEFAULT_ASPECT
    cost: float = DEFAULT_COST
    cap: float = DEFAULT_CAP
    spend_path: str = DEFAULT_SPEND_PATH


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _number(value: str | None, default: float) -> float:
    try:
        number = float((value or "").strip())
    except ValueError:
        return default
    return number if number >= 0 else default


def settings_from_env(env=os.environ) -> Settings | None:
    """None unless AI images are switched on and a key is present."""
    key = (env.get("GEMINI_API_KEY") or "").strip()
    if not _truthy(env.get("AI_IMAGES")) or not key:
        return None
    return Settings(
        api_key=key,
        model=(env.get("GEMINI_IMAGE_MODEL") or "").strip() or DEFAULT_MODEL,
        aspect=(env.get("GEMINI_IMAGE_ASPECT") or "").strip() or DEFAULT_ASPECT,
        cost=_number(env.get("GEMINI_IMAGE_COST_USD"), DEFAULT_COST),
        cap=_number(env.get("IMAGE_MONTHLY_CAP_USD"), DEFAULT_CAP),
        spend_path=(env.get("IMAGE_SPEND_PATH") or "").strip() or DEFAULT_SPEND_PATH,
    )


# --------------------------------------------------------------------------------------------------
# Budget: every image the service returns is logged with its estimated cost.

def _month(when: datetime) -> str:
    return to_ist(when).strftime("%Y-%m")


def month_spend(path: str, now: datetime) -> float:
    if not os.path.exists(path):
        return 0.0
    total, month = 0.0, _month(now)
    with open(path, encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                if row["month"] == month:
                    total += float(row["cost"])
            except (KeyError, TypeError, ValueError):
                continue
    return total


def record_spend(path: str, now: datetime, kind: str, cost: float) -> None:
    is_new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        if is_new:
            writer.writerow(["timestamp", "month", "kind", "cost"])
        writer.writerow([to_ist(now).isoformat(timespec="minutes"), _month(now), kind, f"{cost:.4f}"])


def within_budget(settings: Settings, now: datetime) -> bool:
    return month_spend(settings.spend_path, now) + settings.cost <= settings.cap + 1e-9


# --------------------------------------------------------------------------------------------------
# The image service.

def extract_image(data: dict) -> bytes | None:
    """The first image in a response: the Interactions shape, or the older candidates/parts shape."""
    for step in data.get("steps") or []:
        if isinstance(step, dict) and step.get("type") == "model_output":
            for part in step.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "image" and part.get("data"):
                    return base64.b64decode(part["data"])
    for candidate in data.get("candidates") or []:
        for part in (candidate.get("content") or {}).get("parts") or []:
            blob = part.get("inlineData") or part.get("inline_data") or {}
            if blob.get("data"):
                return base64.b64decode(blob["data"])
    return None


def fit_to_card(raw: bytes) -> bytes:
    """Scale and centre-crop whatever the service returned to the card's 1080x1350 PNG."""
    from PIL import Image

    image = Image.open(io.BytesIO(raw)).convert("RGB")
    scale = max(OUT_WIDTH / image.width, OUT_HEIGHT / image.height)
    resized = image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
    left, top = (resized.width - OUT_WIDTH) // 2, (resized.height - OUT_HEIGHT) // 2
    out = io.BytesIO()
    resized.crop((left, top, left + OUT_WIDTH, top + OUT_HEIGHT)).save(out, "PNG", optimize=True)
    return out.getvalue()


def generate_image(settings: Settings, prompt: str, post=requests.post) -> bytes:
    """One image from the service as 1080x1350 PNG bytes. Raises ImageError (the key never appears in it)."""
    body = {
        "model": settings.model,
        "input": [{"type": "text", "text": prompt}],
        "response_format": {"type": "image", "mime_type": "image/png", "aspect_ratio": settings.aspect, "image_size": "1K"},
    }
    headers = {"x-goog-api-key": settings.api_key, "Content-Type": "application/json", "Api-Revision": API_REVISION}
    try:
        response = post(API_URL, json=body, headers=headers, timeout=HTTP_TIMEOUT)
    except requests.RequestException as exc:
        raise ImageError(f"Gemini request failed: {type(exc).__name__}", retry=True) from None
    if response.status_code != 200:
        try:
            detail = (response.json().get("error") or {}).get("message", "")
        except ValueError:
            detail = ""
        raise ImageError(
            f"Gemini returned HTTP {response.status_code}: {detail[:200]}",
            retry=response.status_code == 429 or response.status_code >= 500,
        )
    try:
        raw = extract_image(response.json())
    except (ValueError, TypeError) as exc:
        raise ImageError(f"Gemini reply could not be read ({type(exc).__name__})") from None
    if not raw:
        raise ImageError("Gemini returned no image (it may have refused the prompt)", retry=True)
    try:
        return fit_to_card(raw)
    except Exception as exc:
        raise ImageError(f"Gemini image could not be decoded ({type(exc).__name__})") from None


# --------------------------------------------------------------------------------------------------
# Read-back check with Claude's vision.

def _check_prompt(texts: list[str]) -> str:
    listed = "\n".join(f"- {t}" for t in texts)
    return f"""This image is a social-media infographic. Read ALL the text in it and compare it with the text it is meant to contain.

EXPECTED TEXT (each item should appear, spelled exactly as written):
{listed}

Also allowed: the category label, the handles @AgenticAIGenAI and @agenticai.genai, "t.me/AgenticAIGenAI", the words "Follow", "Join", "Save", "Forward", and the footer sentence about posts every day.

Reply with ONLY a JSON object: {{"ok": true or false, "problems": ["..."]}}.
Set ok to false if any expected item is missing, misspelled or garbled; if the image shows other words, numbers, statistics or logos with their own text; or if text is cut off or overlaps other text. List each problem briefly."""


def check_image(client, model: str, png: bytes, texts: list[str]) -> list[str]:
    """Problems found reading the image back; empty means it passed. Any failure of the check itself counts as a problem."""
    from .drafter import request_options

    media, data = "image/png", png
    if len(png) > 4_000_000:  # the API limit is 5 MB: send a high-quality JPEG instead
        from PIL import Image

        buffer = io.BytesIO()
        Image.open(io.BytesIO(png)).convert("RGB").save(buffer, "JPEG", quality=90)
        media, data = "image/jpeg", buffer.getvalue()
    try:
        response = client.messages.create(
            model=model, max_tokens=CHECK_MAX_TOKENS, **request_options(model),
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media, "data": base64.b64encode(data).decode()}},
                {"type": "text", "text": _check_prompt(texts)},
            ]}],
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        verdict = extract_json(raw)
    except Exception as exc:  # fail closed: an image nobody could check is not used
        return [f"the text check could not run ({type(exc).__name__})"]
    if verdict.get("ok") is True:
        return []
    problems = [str(p) for p in verdict.get("problems") or [] if p]
    return problems or ["the text check rejected the image"]


# --------------------------------------------------------------------------------------------------

def make_ai_image(
    settings: Settings, claude, claude_model: str, card, *, pillar_key: str, tag: str, try_it: str,
    now: datetime, kind: str = "post", post=requests.post, sleep=time.sleep,
) -> tuple[bytes | None, str]:
    """(png, '') when an image passed the check, else (None, reason) and the caller draws the code card."""
    prompt = build_prompt(card, pillar_key=pillar_key, try_it=try_it) + "\n" + SAFE_MARGIN_NOTE
    texts = expected_texts(card, try_it=try_it, tag=tag)
    last = "no attempt was made"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if not within_budget(settings, now):
            return None, f"AI image skipped: monthly cap of ${settings.cap:.0f} reached"
        try:
            png = generate_image(settings, prompt, post=post)
        except ImageError as exc:
            log.warning("AI image attempt %d failed: %s", attempt, exc)
            last = str(exc)
            if not exc.retry:
                break
            sleep(5)
            continue
        try:
            record_spend(settings.spend_path, now, kind, settings.cost)  # the service returned an image: it is billed
        except OSError as exc:
            log.warning("Could not record image spend: %s", exc)
        problems = check_image(claude, claude_model, png, texts)
        if not problems:
            log.info("AI image accepted on attempt %d", attempt)
            return png, ""
        log.warning("AI image attempt %d rejected: %s", attempt, " | ".join(problems))
        last = "text check failed: " + "; ".join(problems)[:160]
    return None, f"AI image skipped ({last})"


def with_ai_image(
    draft, pillar, settings: Settings | None, claude, claude_model: str, now: datetime, **kw
):
    """Attach an AI-drawn image when it is switched on and passes the check; otherwise return the draft unchanged
    (the code-drawn card is added next) with a note saying why. Never raises: an image problem must not cost a post."""
    from dataclasses import replace

    from .card import label_text

    if settings is None or getattr(draft, "card", None) is None:
        return draft
    try:
        png, reason = make_ai_image(
            settings, claude, claude_model, draft.card, pillar_key=pillar.key,
            tag=label_text(pillar.label), try_it=draft.try_it, now=now, **kw,
        )
    except Exception as exc:
        log.warning("AI image step failed: %s", exc)
        return replace(draft, image_note=f"AI image skipped ({type(exc).__name__}); using the code-drawn card")
    if png is None:
        return replace(draft, image_note=reason + "; using the code-drawn card")
    return replace(draft, image=png, image_source="ai", image_note="AI image, text checked")
