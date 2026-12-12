from __future__ import annotations

import json
import logging
import time

import requests

log = logging.getLogger(__name__)

API_URL = "https://api.telegram.org/bot{token}/{method}"
MAX_RATE_LIMIT_WAIT = 60


class PublishError(RuntimeError):
    # True when Telegram may have acted on the request: no answer (timeout, dropped connection), a server error (5xx),
    # a reply that is not Telegram's JSON, or anything else that is not a clear refusal. Only a clear refusal (HTTP 4xx
    # with ok=false) is certain, because then Telegram did nothing. When in doubt, a failure is uncertain.
    uncertain = False


def _uncertain(message: str) -> PublishError:
    error = PublishError(message)
    error.uncertain = True
    return error


def _message_id(method: str, result: object, *, first: bool = False) -> int:
    """The new message's id. Telegram said ok, so the message may exist: a reply without a usable id is uncertain."""
    try:
        item = result[0] if first else result  # type: ignore[index]
        return int(item["message_id"])  # type: ignore[index]
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        raise _uncertain(f"Telegram {method} accepted the request but its reply had no message id") from None


def _retry_after(data: dict) -> int | None:
    """Seconds Telegram asks us to wait after a 429, or None when it gives no usable number."""
    parameters = data.get("parameters")
    if not isinstance(parameters, dict):
        return None
    try:
        wait = int(parameters.get("retry_after"))
    except (TypeError, ValueError):
        return None
    return min(wait, MAX_RATE_LIMIT_WAIT) if wait > 0 else None


class Telegram:
    """Minimal Telegram Bot API client. The token never appears in errors or logs."""

    def __init__(self, token: str):
        self._token = token

    def _call(
        self, method: str, payload: dict, http_timeout: float = 30, files: dict | None = None,
        *, rate_limit_may_be_partial: bool = False,
    ) -> object:
        """One Bot API call. `rate_limit_may_be_partial`: a 429 may come after part of the request was carried out
        (an album), so it is uncertain and never retried."""
        url = API_URL.format(token=self._token, method=method)
        for attempt in (1, 2):
            try:
                if files:
                    # Uploads are multipart forms, so structured values (keyboards) travel as JSON strings.
                    form = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in payload.items()}
                    resp = requests.post(url, data=form, files=files, timeout=max(http_timeout, 60))
                else:
                    resp = requests.post(url, json=payload, timeout=http_timeout)
            except requests.RequestException as exc:
                # Never include the URL: it contains the bot token.
                raise _uncertain(f"Telegram {method} request failed: {type(exc).__name__}") from None
            status = resp.status_code
            try:
                data = resp.json()
            except ValueError:
                # A proxy's HTML error page or a cut-off body: the request may still have been carried out.
                raise _uncertain(f"Telegram {method} returned non-JSON (HTTP {status})") from None
            if not isinstance(data, dict):
                raise _uncertain(f"Telegram {method} returned an unexpected reply (HTTP {status})")

            if data.get("ok") is True:
                if "result" not in data:
                    raise _uncertain(f"Telegram {method} accepted the request but returned no result (HTTP {status})")
                return data["result"]

            if data.get("ok") is not False or not isinstance(status, int) or not 400 <= status < 500:
                # A server error (5xx) or a reply that is neither a success nor a clear refusal.
                raise _uncertain(
                    f"Telegram {method} error {data.get('error_code')} (HTTP {status}, may have been carried out): "
                    f"{data.get('description')}"
                )

            if status == 429 and rate_limit_may_be_partial:
                # An album is sent item by item inside Telegram, so a 429 can come after some items are already
                # out. It is never retried: resending would repeat the items that did go out.
                raise _uncertain(
                    f"Telegram {method} was rate limited (HTTP 429) and part of it may already be in the chat: "
                    f"{data.get('description')}"
                )

            # A clear refusal (4xx): Telegram did nothing. A 429 is retried once after the wait Telegram asks for.
            wait = _retry_after(data) if status == 429 and attempt == 1 else None
            if wait is not None:
                log.warning("Rate limited by Telegram; sleeping %ds", wait)
                time.sleep(wait)
                continue
            raise PublishError(f"Telegram {method} error {data.get('error_code')}: {data.get('description')}")
        raise PublishError(f"Telegram {method} failed")

    def send_message(
        self, chat_id: str, text: str, reply_markup: dict | None = None, *, preview: bool = True, silent: bool = False
    ) -> int:
        """Send an HTML message (preview=False hides the link preview card; silent=True makes no sound). Returns the new message id."""
        payload: dict = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if silent:
            payload["disable_notification"] = True
        if not preview:
            payload["link_preview_options"] = {"is_disabled": True}
        result = self._call("sendMessage", payload)
        return _message_id("sendMessage", result)

    def pin_message(self, chat_id: str, message_id: int) -> None:
        """Pin a message without notifying anyone. The bot needs the 'Pin messages' admin right."""
        self._call("pinChatMessage", {"chat_id": chat_id, "message_id": message_id, "disable_notification": True})

    def get_member_count(self, chat_id: str) -> int:
        """Number of subscribers of a channel."""
        return int(self._call("getChatMemberCount", {"chat_id": chat_id}))  # type: ignore[arg-type]

    def send_photo(self, chat_id: str, image: bytes, caption: str, reply_markup: dict | None = None) -> int:
        """Send a PNG with an HTML caption (Telegram allows 1024 characters). Returns the message id."""
        payload: dict = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        result = self._call("sendPhoto", payload, files={"photo": ("card.png", image, "image/png")})
        return _message_id("sendPhoto", result)

    def send_document(self, chat_id: str, data: bytes, filename: str, caption: str = "") -> int:
        """Send a file as-is (an image sent this way is not recompressed). Returns the message id."""
        payload: dict = {"chat_id": chat_id}
        if caption:
            payload["caption"] = caption
        result = self._call("sendDocument", payload, files={"document": (filename, data, "image/png")})
        return _message_id("sendDocument", result)

    def send_video(self, chat_id: str, data: bytes, filename: str, caption: str = "", *, width: int = 1080, height: int = 1920) -> int:
        """Send an MP4 as a video (streamable, 9:16). Telegram allows 50 MB from bots. Returns the message id."""
        payload: dict = {"chat_id": chat_id, "supports_streaming": "true", "width": width, "height": height}
        if caption:
            payload.update({"caption": caption, "parse_mode": "HTML"})
        result = self._call("sendVideo", payload, files={"video": (filename, data, "video/mp4")}, http_timeout=120)
        return _message_id("sendVideo", result)

    def send_media_group(self, chat_id: str, images: list[bytes], caption: str) -> int:
        """Send 2-10 PNGs as one swipeable album; the caption goes on the first. Returns the first message id."""
        media = [{"type": "photo", "media": f"attach://card{i}"} for i in range(len(images))]
        media[0].update({"caption": caption, "parse_mode": "HTML"})
        files = {f"card{i}": (f"card{i}.png", image, "image/png") for i, image in enumerate(images)}
        result = self._call("sendMediaGroup", {"chat_id": chat_id, "media": media}, files=files, rate_limit_may_be_partial=True)
        return _message_id("sendMediaGroup", result, first=True)

    def send_poll(
        self,
        chat_id: str,
        question: str,
        options: list[str],
        reply_markup: dict | None = None,
        *,
        correct_option_id: int | None = None,
        explanation: str = "",
    ) -> int:
        """Send a single-answer poll (anonymous, as channels require), or a quiz when correct_option_id is given.

        A quiz shows the explanation after someone votes. Returns the message id.
        """
        payload: dict = {
            "chat_id": chat_id,
            "question": question,
            "options": [{"text": option} for option in options],
            "is_anonymous": True,
        }
        if correct_option_id is not None:
            payload.update({"type": "quiz", "correct_option_id": correct_option_id, "explanation": explanation})
        if reply_markup:
            payload["reply_markup"] = reply_markup
        result = self._call("sendPoll", payload)
        return _message_id("sendPoll", result)

    def get_updates(self, offset: int | None, timeout: int = 25) -> list[dict]:
        """Long-poll for button taps."""
        payload: dict = {"timeout": timeout, "allowed_updates": ["callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return self._call("getUpdates", payload, http_timeout=timeout + 15)  # type: ignore[return-value]

    def answer_callback_query(self, callback_id: str, text: str = "") -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    def clear_keyboard(self, chat_id: str, message_id: int) -> None:
        self._call(
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
        )
